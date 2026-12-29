# -*- coding: utf-8 -*-
"""Распознавание речи: GPU (whisper.cpp Vulkan) с автоматическим фолбэком на CPU (faster-whisper).

GPU-движок использует готовую сборку whisper.cpp с Vulkan-бэкендом:
tools\\whisper-cpp\\whisper-server.exe + ggml-vulkan.dll; модели — ggml-*.bin
в models\\whisper.cpp. Сервер запускается по требованию один раз и остаётся
в памяти процесса; запросы идут через HTTP /inference (verbose_json,
разбивка по словам через -ml 1 -sow).
"""
from __future__ import annotations

import atexit
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Dict, List, Optional

import requests

from .config import CACHE_DIR, MODELS_DIR, TOOLS_DIR, ffmpeg_exe

LogFn = Optional[Callable[[str, str], None]]


class STTError(RuntimeError):
    """Ошибка распознавания речи."""


# ---------------------------------------------------------------------------
# Пути GPU-движка
# ---------------------------------------------------------------------------
WHISPER_CPP_DIR = TOOLS_DIR / "whisper-cpp"
WHISPER_SERVER_EXE = WHISPER_CPP_DIR / "whisper-server.exe"
WHISPER_VULKAN_DLL = WHISPER_CPP_DIR / "ggml-vulkan.dll"
GGML_MODELS_DIR = MODELS_DIR / "whisper.cpp"
GGML_BASE_URL = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main"
WHISPER_VULKAN_URL = (
    "https://github.com/p3k22/whisper-vulkan-win-x64/releases/download/"
    "v1.8.6-vulkan/whisper-vulkan-win-x64.zip"
)
GGML_FILENAMES = {
    "tiny": "ggml-tiny.bin",
    "base": "ggml-base.bin",
    "small": "ggml-small.bin",
    "medium": "ggml-medium.bin",
    "large-v3": "ggml-large-v3.bin",
}
GGML_SIZE_HINTS = {
    "tiny": "75 МБ", "base": "142 МБ", "small": "466 МБ",
    "medium": "1,5 ГБ", "large-v3": "3,1 ГБ",
}
# Эта обработка применяется ТОЛЬКО к временной дорожке для распознавания речи.
# Исходное аудио и итоговый ролик не изменяются.
STT_AUDIO_FILTER = (
    "highpass=f=70,lowpass=f=7800,"
    "acompressor=threshold=-20dB:ratio=2.5:attack=10:release=220,"
    "dynaudnorm=f=250:g=12:p=0.9,alimiter=limit=0.95"
)


def build_stt_prompt(hotwords: str = "", *contexts: str) -> str:
    """Собирает подсказку распознавания: ручные слова + канал, игра, название."""
    items: List[str] = []

    def add_chunk(chunk: str) -> None:
        text = re.sub(r"\s+", " ", str(chunk or "")).strip(" ,;.\t")
        if not text or len(text) < 2:
            return
        if text.lower() not in {x.lower() for x in items}:
            items.append(text[:80])

    for chunk in re.split(r"[,;\n]+", str(hotwords or "")):
        add_chunk(chunk)
    for raw in contexts:
        text = str(raw or "").strip()
        if not text:
            continue
        add_chunk(text)
        # Из длинного названия берём и отдельные значимые слова, но без служебных.
        if len(text) > 32 or " " in text:
            for token in re.findall(r"[A-Za-zА-Яа-яЁё0-9_]{3,}", text):
                add_chunk(token)
        if len(items) >= 24:
            break
    return ", ".join(items)[:700]


def _log_call(log: LogFn, message: str, level: str = "info") -> None:
    if log:
        try:
            log(message, level)
        except Exception:
            pass


def gpu_engine_installed() -> bool:
    return WHISPER_SERVER_EXE.is_file() and WHISPER_VULKAN_DLL.is_file()


def ggml_model_path(model_name: str) -> Optional[Path]:
    name = (model_name or "").strip()
    if name in GGML_FILENAMES:
        return GGML_MODELS_DIR / GGML_FILENAMES[name]
    p = Path(name)
    if p.suffix.lower() == ".bin":
        return p
    return None


def ggml_model_ready(model_name: str) -> bool:
    path = ggml_model_path(model_name)
    try:
        return bool(path and path.is_file() and path.stat().st_size > 1024 * 1024)
    except OSError:
        return False


def gpu_enabled(device: str = "auto", model_name: Optional[str] = None) -> bool:
    """Будет ли использоваться GPU-распознавание при данных настройках."""
    dev = (device or "auto").lower()
    if dev == "cpu":
        return False
    if dev == "gpu":
        return True
    return gpu_engine_installed()


def engine_status(model_name: str = "small") -> dict:
    path = ggml_model_path(model_name)
    return {
        "dir": str(WHISPER_CPP_DIR),
        "gpu_installed": gpu_engine_installed(),
        "gpu_model": str(path) if path else "",
        "gpu_model_ready": ggml_model_ready(model_name),
        "gpu_ready": gpu_engine_installed() and ggml_model_ready(model_name),
    }


def install_gpu_engine(log: LogFn = None) -> bool:
    """Скачивает Vulkan-сборку whisper.cpp (whisper-server.exe + DLL), если её нет."""
    if gpu_engine_installed():
        return True
    import zipfile

    WHISPER_CPP_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    zip_path = CACHE_DIR / "whisper-vulkan-win-x64.zip"
    _log_call(log, "Скачиваю Vulkan-сборку whisper.cpp (~18 МБ)…")
    try:
        with requests.get(WHISPER_VULKAN_URL, stream=True, timeout=60) as r:
            r.raise_for_status()
            with open(zip_path, "wb") as f:
                for chunk in r.iter_content(1 << 18):
                    if chunk:
                        f.write(chunk)
        with zipfile.ZipFile(zip_path) as zf:
            for name in zf.namelist():
                base = Path(name).name
                if base.lower().endswith((".exe", ".dll", ".txt", ".md")):
                    with zf.open(name) as src, open(WHISPER_CPP_DIR / base, "wb") as dst:
                        shutil.copyfileobj(src, dst)
        ok = gpu_engine_installed()
        _log_call(
            log,
            "Vulkan-сборка whisper.cpp готова" if ok else "В архиве не нашлись whisper-server.exe/ggml-vulkan.dll",
            "info" if ok else "warn",
        )
        return ok
    except Exception as e:  # noqa: BLE001
        _log_call(log, f"Не удалось установить Vulkan-сборку whisper.cpp: {e}", "warn")
        return False
    finally:
        try:
            zip_path.unlink(missing_ok=True)
        except OSError:
            pass


def ensure_ggml_model(model_name: str, log: LogFn = None) -> Path:
    """Возвращает путь к ggml-модели для GPU, скачивая её при необходимости."""
    path = ggml_model_path(model_name)
    if path is None:
        raise STTError(
            f"Для GPU-распознавания нет модели «{model_name}». "
            f"Доступны: {', '.join(GGML_FILENAMES)}."
        )
    try:
        if path.is_file() and path.stat().st_size > 1024 * 1024:
            return path
    except OSError:
        pass
    if not gpu_engine_installed():
        raise STTError("Vulkan-движок whisper.cpp не установлен (tools\\whisper-cpp)")
    GGML_MODELS_DIR.mkdir(parents=True, exist_ok=True)
    url = f"{GGML_BASE_URL}/{path.name}"
    part = path.with_suffix(path.suffix + ".part")
    hint = GGML_SIZE_HINTS.get(model_name, "")
    _log_call(log, f"Скачиваю модель для GPU {path.name}{(' (~' + hint + ')') if hint else ''} — один раз…")
    try:
        with requests.get(url, stream=True, timeout=60) as r:
            r.raise_for_status()
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            last = 0.0
            with open(part, "wb") as f:
                for chunk in r.iter_content(1 << 20):
                    if not chunk:
                        continue
                    f.write(chunk)
                    done += len(chunk)
                    now = time.time()
                    if total and now - last > 5:
                        last = now
                        _log_call(log, f"Загрузка {path.name}: {done * 100 // total}% ({done // 1048576} / {total // 1048576} МБ)")
        part.replace(path)
    except Exception as e:  # noqa: BLE001
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise STTError(f"Не удалось скачать модель {path.name}: {e}") from e
    _log_call(log, f"Модель {path.name} готова ({path.stat().st_size // 1048576} МБ)")
    return path


# ---------------------------------------------------------------------------
# CPU: faster-whisper (локальные модели)
# ---------------------------------------------------------------------------
_model_lock = threading.Lock()
_models: Dict[str, object] = {}


def local_model_path(model_name: str) -> Optional[Path]:
    """Ищет локальную папку с моделью faster-whisper (скачанную заранее)."""
    if not model_name:
        return None
    direct = Path(model_name)
    if direct.is_dir() and (direct / "model.bin").is_file():
        return direct
    for candidate in (
        MODELS_DIR / f"faster-whisper-{model_name}",
        MODELS_DIR / model_name,
    ):
        if candidate.is_dir() and (candidate / "model.bin").is_file():
            return candidate
    hf_dir = MODELS_DIR / f"models--Systran--faster-whisper-{model_name}"
    snaps = hf_dir / "snapshots"
    if snaps.is_dir():
        for snap in reversed(sorted(snaps.iterdir())):
            if (snap / "model.bin").is_file():
                return snap
    return None


def model_available(model_name: str) -> bool:
    return local_model_path(model_name) is not None


def _get_model(model_name: str):
    try:
        from faster_whisper import WhisperModel
    except Exception as e:  # noqa: BLE001
        raise STTError(f"Не установлен faster-whisper ({e}). Запустите install.bat") from e

    with _model_lock:
        if model_name in _models:
            return _models[model_name]
        local = local_model_path(model_name)
        kwargs = dict(
            device="cpu",
            compute_type="int8",
            cpu_threads=max(2, min(8, os.cpu_count() or 4)),
        )
        try:
            if local is not None:
                model = WhisperModel(str(local), **kwargs)
            else:
                MODELS_DIR.mkdir(parents=True, exist_ok=True)
                model = WhisperModel(model_name, download_root=str(MODELS_DIR), **kwargs)
        except Exception as e:  # noqa: BLE001
            raise STTError(f"Не удалось загрузить модель распознавания «{model_name}»: {e}") from e
        _models[model_name] = model
        return model


def _decode_audio_16k(media_path) -> "object":
    """Декодирует звук в моно 16 кГц float32 через ffmpeg (без PyAV)."""
    ffmpeg = ffmpeg_exe()
    if not ffmpeg:
        raise STTError("ffmpeg не найден — нечем декодировать звук для распознавания речи")
    try:
        proc = subprocess.run(
            [
                ffmpeg, "-v", "error", "-nostdin", "-i", str(media_path),
                "-af", STT_AUDIO_FILTER,
                "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "1", "-ar", "16000", "-",
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=600,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as e:
        raise STTError("ffmpeg не успел декодировать звук") from e
    if proc.returncode != 0 or not proc.stdout:
        err = (proc.stderr or b"").decode("utf-8", "replace").strip()
        raise STTError(f"Не удалось декодировать звук: {err[-300:] or 'в файле нет аудиодорожки'}")
    try:
        import numpy as np
    except Exception as e:  # noqa: BLE001
        raise STTError(f"Не установлен numpy ({e}) — запустите install.bat") from e
    audio = np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    if audio.size == 0:
        raise STTError("В файле нет звуковой дорожки")
    return np.ascontiguousarray(audio, dtype=np.float32)


_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_SENTENCE_HALLUCINATION_RE = re.compile(
    r"(?i)(продолжение\s+следует|спасибо\s+за\s+просмотр|подписывайтесь\s+на\s+канал|"
    r"ставьте\s+лайк|субтитры\s+(?:сделал|делал)|dimatorzok|редактор\s+субтитров|"
    r"спасибо\s+за\s+внимание)"
)


def _clean_transcript_text(text: str) -> str:
    """Чистит пробелы, невидимые символы и явные зацикленные повторы Whisper."""
    t = _ZERO_WIDTH_RE.sub("", str(text or ""))
    t = re.sub(r"\s+", " ", t).strip()
    if not t:
        return ""
    # Один и тот же короткий фрагмент 3+ раза подряд — типичный цикл decoding.
    t = re.sub(r"(?i)(\b[^.!?]{2,35}?)(?:[\s,.;:-]+\1){2,}", r"\1", t)
    # Точные фразы-галлюцинации, если модель выдала только их (не вырезаем живую речь).
    if len(t) <= 100 and _SENTENCE_HALLUCINATION_RE.fullmatch(t):
        return ""
    return t.strip()


def _postprocess_words(words: List[dict], total: float = 0.0) -> List[dict]:
    """Приводит слова к монотонным таймкодам и убирает пустые/шумовые токены."""
    out: List[dict] = []
    for w in sorted(words or [], key=lambda x: float(x.get("start", 0.0) or 0.0)):
        word = re.sub(r"\s+", " ", str(w.get("word") or "")).strip()
        word = _ZERO_WIDTH_RE.sub("", word)
        if not word or not re.search(r"[0-9A-Za-zА-Яа-яЁё]", word):
            continue
        try:
            start = max(0.0, float(w.get("start", 0.0) or 0.0))
            end = max(start, float(w.get("end", start) or start))
        except (TypeError, ValueError):
            continue
        if total > 0:
            if start >= total + 2.0:
                continue
            start = min(start, total)
            end = min(total, max(start, end))
        if end - start > 20.0:
            # Слишком длинный «токен» — почти наверняка ошибка сегментации.
            continue
        end = max(start + 0.03, end)
        if out and start < out[-1]["start"]:
            start = out[-1]["start"]
            end = max(end, start + 0.03)
        out.append({"start": round(start, 3), "end": round(end, 3), "word": word})
    # Схлопываем подряд идущие одинаковые токены длинных циклов (5+ -> 2).
    cleaned: List[dict] = []
    i = 0
    while i < len(out):
        j = i + 1
        while j < len(out) and out[j]["word"].lower() == out[i]["word"].lower():
            j += 1
        run = out[i:j]
        if len(run) >= 5:
            run = run[:2]
        cleaned.extend(run)
        i = j
    return cleaned


def postprocess_transcript(result: dict) -> dict:
    """Единая постобработка результата GPU/CPU: текст, слова, таймкоды."""
    res = dict(result or {})
    total = 0.0
    try:
        total = float(res.get("duration") or 0.0)
    except (TypeError, ValueError):
        total = 0.0
    words = _postprocess_words(list(res.get("words") or []), total=total)
    text = _clean_transcript_text(res.get("text") or "")
    if not text and words:
        text = _clean_transcript_text(" ".join(str(w["word"]) for w in words))
    res["words"] = words
    res["text"] = text
    return res


def _transcribe_cpu(
    media_path,
    model_name: str,
    language: str,
    progress_cb: Optional[Callable[[float, float], None]],
    hotwords: str = "",
) -> dict:
    t0 = time.time()
    model = _get_model(model_name)
    lang = None if (not language or language.lower() in ("auto", "авто")) else language.lower()
    audio = _decode_audio_16k(media_path)
    total = float(audio.shape[0]) / 16000.0
    prompt = str(hotwords or "").strip()[:800]
    base_kwargs = dict(
        language=lang,
        word_timestamps=True,
        vad_filter=True,
        beam_size=5,
        condition_on_previous_text=False,
    )
    enhanced_kwargs = dict(
        base_kwargs,
        best_of=5,
        patience=1.0,
        repetition_penalty=1.03,
        no_repeat_ngram_size=0,
        temperature=[0.0, 0.2, 0.4],
        compression_ratio_threshold=2.4,
        log_prob_threshold=-1.0,
        no_speech_threshold=0.6,
        vad_parameters={"min_silence_duration_ms": 500, "speech_pad_ms": 200},
        initial_prompt=(f"Имена, игры и термины: {prompt}" if prompt else None),
        hotwords=(prompt or None),
    )
    try:
        try:
            segments, info = model.transcribe(audio, **enhanced_kwargs)
        except TypeError:
            # Совместимость со старыми версиями faster-whisper без hotwords/temperature-list.
            fallback_kwargs = dict(base_kwargs)
            fallback_kwargs["vad_parameters"] = {"min_silence_duration_ms": 500, "speech_pad_ms": 200}
            fallback_kwargs["initial_prompt"] = enhanced_kwargs["initial_prompt"]
            segments, info = model.transcribe(audio, **fallback_kwargs)
        words: List[dict] = []
        parts: List[str] = []
        for seg in segments:
            text = (seg.text or "").strip()
            if text:
                parts.append(text)
            for w in (seg.words or []):
                word = (w.word or "").strip()
                if not word:
                    continue
                start = max(0.0, float(w.start))
                end = max(start, float(w.end))
                words.append({"start": round(start, 3), "end": round(end, 3), "word": word})
            if progress_cb and total > 0:
                try:
                    progress_cb(min(1.0, max(0.0, float(seg.end) / total)), total)
                except Exception:
                    pass
        return postprocess_transcript({
            "text": " ".join(parts).strip(),
            "words": words,
            "language": getattr(info, "language", lang or ""),
            "duration": round(total, 3),
            "engine": "cpu",
            "elapsed": round(time.time() - t0, 2),
        })
    except STTError:
        raise
    except Exception as e:  # noqa: BLE001
        raise STTError(f"Ошибка распознавания речи: {e}") from e


# ---------------------------------------------------------------------------
# GPU: whisper.cpp Vulkan (whisper-server)
# ---------------------------------------------------------------------------
class _VulkanServer:
    """Локальный whisper-server.exe (Vulkan) с разбивкой на слова."""

    def __init__(self, model_path: Path, model_key: str, threads: int):
        self.model_path = model_path
        self.model_key = model_key
        self.threads = threads
        self.proc: Optional[subprocess.Popen] = None
        self.port: Optional[int] = None
        self.log_path: Optional[Path] = None
        self._log_fh = None
        self.lock = threading.Lock()

    @staticmethod
    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    def _log_tail(self, n: int = 6) -> str:
        try:
            if self.log_path and self.log_path.is_file():
                data = self.log_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
                return " | ".join(line.strip() for line in data[-n:] if line.strip())[:500]
        except OSError:
            pass
        return ""

    def start(self) -> None:
        self.stop()
        if not gpu_engine_installed():
            raise STTError("Vulkan-движок whisper.cpp не установлен (tools\\whisper-cpp)")
        port = self._free_port()
        log_dir = CACHE_DIR / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = log_dir / f"whisper-server_{port}.log"
        self._log_fh = open(self.log_path, "wb")
        cmd = [
            str(WHISPER_SERVER_EXE), "-m", str(self.model_path),
            "--host", "127.0.0.1", "--port", str(port),
            "-t", str(self.threads), "-l", "ru", "-ml", "1", "-sow", "-bs", "5",
        ]
        self.proc = subprocess.Popen(
            cmd,
            stdout=self._log_fh,
            stderr=subprocess.STDOUT,
            cwd=str(WHISPER_CPP_DIR),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.port = port
        deadline = time.time() + 240
        while time.time() < deadline:
            if self.proc.poll() is not None:
                tail = self._log_tail()
                self.stop()
                raise STTError(f"Vulkan-движок whisper.cpp не запустился: {tail or 'процесс завершился'}")
            try:
                r = requests.get(f"http://127.0.0.1:{port}/", timeout=1.0)
                if r.status_code < 500:
                    return
            except Exception:  # noqa: BLE001
                time.sleep(0.3)
        self.stop()
        raise STTError("Vulkan-движок whisper.cpp не ответил за 240 с")

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None and self.port is not None

    def stop(self) -> None:
        try:
            if self.proc is not None and self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=4)
                except Exception:  # noqa: BLE001
                    self.proc.kill()
        except Exception:  # noqa: BLE001
            pass
        self.proc = None
        self.port = None
        try:
            if self._log_fh is not None:
                self._log_fh.close()
        except Exception:  # noqa: BLE001
            pass
        self._log_fh = None
        try:
            if self.log_path is not None:
                self.log_path.unlink(missing_ok=True)
        except OSError:
            pass
        self.log_path = None

    def infer(self, wav_path: Path, language: str, timeout: float, prompt: str = "") -> dict:
        if not self.alive():
            self.start()
        data = {"response_format": "verbose_json", "language": language or "auto"}
        prompt_text = str(prompt or "").strip()[:800]
        if prompt_text:
            data["prompt"] = f"Слова и имена: {prompt_text}"
        try:
            with open(wav_path, "rb") as f:
                r = requests.post(
                    f"http://127.0.0.1:{self.port}/inference",
                    files={"file": ("audio.wav", f, "audio/wav")},
                    data=data,
                    timeout=timeout,
                )
        except requests.RequestException as e:
            raise STTError(f"Vulkan-движок whisper.cpp не ответил: {e}") from e
        if r.status_code != 200:
            raise STTError(f"whisper-server вернул HTTP {r.status_code}: {r.text[:200]}")
        try:
            return r.json()
        except ValueError as e:
            raise STTError(f"whisper-server вернул некорректный JSON: {e}") from e


_gpu_lock = threading.Lock()
_gpu_server: Optional[_VulkanServer] = None


def _get_gpu_server(model_name: str, log: LogFn = None) -> _VulkanServer:
    global _gpu_server
    md_path = ensure_ggml_model(model_name, log=log)
    key = str(md_path)
    with _gpu_lock:
        if _gpu_server is None or _gpu_server.model_key != key or not _gpu_server.alive():
            if _gpu_server is not None:
                _gpu_server.stop()
            threads = max(2, min(8, os.cpu_count() or 4))
            srv = _VulkanServer(md_path, key, threads)
            srv.start()
            _gpu_server = srv
        return _gpu_server


def shutdown_gpu_server() -> None:
    global _gpu_server
    with _gpu_lock:
        if _gpu_server is not None:
            _gpu_server.stop()
            _gpu_server = None


atexit.register(shutdown_gpu_server)


def _extract_wav_16k(media_path, wav_path: Path) -> None:
    ffmpeg = ffmpeg_exe()
    if not ffmpeg:
        raise STTError("ffmpeg не найден — нечем декодировать звук для распознавания речи")
    try:
        proc = subprocess.run(
            [
                ffmpeg, "-v", "error", "-nostdin", "-y", "-i", str(media_path),
                "-af", STT_AUDIO_FILTER,
                "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(wav_path),
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=900,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as e:
        raise STTError("ffmpeg не успел декодировать звук") from e
    if proc.returncode != 0 or not wav_path.is_file() or wav_path.stat().st_size < 1000:
        err = (proc.stderr or b"").decode("utf-8", "replace").strip()
        raise STTError(f"Не удалось декодировать звук: {err[-300:] or 'в файле нет аудиодорожки'}")


def _segments_to_words(segments) -> List[dict]:
    """Преобразует сегменты verbose_json (при -ml 1 -sow это слова) в список слов с таймкодами."""
    words: List[dict] = []
    for seg in segments or []:
        text = re.sub(r"\s+", " ", str(seg.get("text") or "")).strip()
        if not text:
            continue
        try:
            start = max(0.0, float(seg.get("start", 0.0)))
            end = max(start, float(seg.get("end", start)))
        except (TypeError, ValueError):
            continue
        parts = text.split(" ")
        if len(parts) == 1:
            words.append({"start": round(start, 3), "end": round(end, 3), "word": text})
            continue
        total_chars = sum(len(p) for p in parts) or 1
        cur = start
        dur = end - start
        for part in parts:
            share = dur * len(part) / total_chars
            words.append({"start": round(cur, 3), "end": round(cur + share, 3), "word": part})
            cur += share
    words.sort(key=lambda w: w["start"])
    return words


def _transcribe_gpu(
    media_path,
    model_name: str,
    language: str,
    progress_cb: Optional[Callable[[float, float], None]],
    log: LogFn = None,
    hotwords: str = "",
) -> dict:
    t0 = time.time()
    tmp_dir = CACHE_DIR / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    wav_path = tmp_dir / f"stt_{uuid.uuid4().hex[:10]}.wav"
    try:
        _extract_wav_16k(media_path, wav_path)
        try:
            wav_seconds = max(1.0, (wav_path.stat().st_size - 44) / 32000.0)
        except OSError:
            wav_seconds = 60.0
        if progress_cb:
            try:
                progress_cb(0.5, wav_seconds)
            except Exception:
                pass
        server = _get_gpu_server(model_name, log=log)
        lang = language if language and language.lower() not in ("", "auto", "авто") else "auto"
        timeout = max(600.0, wav_seconds * 20.0)
        with server.lock:
            data = server.infer(wav_path, lang, timeout=timeout, prompt=hotwords)
        words = _segments_to_words(data.get("segments"))
        text = " ".join(w["word"] for w in words).strip()
        duration = float(data.get("duration") or wav_seconds or 0.0)
        if progress_cb:
            try:
                progress_cb(1.0, duration)
            except Exception:
                pass
        return postprocess_transcript({
            "text": text,
            "words": words,
            "language": data.get("language") or language,
            "duration": round(duration, 3),
            "engine": "gpu-vulkan",
            "elapsed": round(time.time() - t0, 2),
        })
    finally:
        try:
            wav_path.unlink(missing_ok=True)
        except OSError:
            pass


def transcribe(
    media_path,
    model_name: str = "small",
    language: str = "ru",
    progress_cb: Optional[Callable[[float, float], None]] = None,
    device: str = "auto",
    log: LogFn = None,
    hotwords: str = "",
) -> dict:
    """Распознаёт речь. Возвращает {"text", "words": [{start,end,word}], "language", "duration",
    "engine": "gpu-vulkan"|"cpu"|"cpu-fallback", "elapsed"}."""
    dev = (device or "auto").lower()
    if dev == "cpu":
        return _transcribe_cpu(media_path, model_name, language, progress_cb, hotwords=hotwords)
    if dev == "gpu" or (dev == "auto" and gpu_engine_installed()):
        if not gpu_engine_installed():
            raise STTError(
                "GPU-движок whisper.cpp не установлен (tools\\whisper-cpp). "
                "Запустите install.bat или выберите «Только CPU» в настройках."
            )
        try:
            return _transcribe_gpu(media_path, model_name, language, progress_cb, log=log, hotwords=hotwords)
        except STTError as e:
            if dev == "gpu":
                raise
            _log_call(log, f"GPU-распознавание недоступно ({e}) — перехожу на CPU", "warn")
            res = _transcribe_cpu(media_path, model_name, language, progress_cb, hotwords=hotwords)
            res["engine"] = "cpu-fallback"
            return res
    return _transcribe_cpu(media_path, model_name, language, progress_cb, hotwords=hotwords)
