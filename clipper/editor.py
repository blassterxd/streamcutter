# -*- coding: utf-8 -*-
"""Работа с видео через ffmpeg/ffprobe и yt-dlp.

- скачивание фрагментов VOD и клипов Twitch;
- «умная» склейка keep-интервалов (вырезание пауз/донатов);
- вертикальный формат 9:16 (размытый фон или кроп);
- превью (постер).
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .config import CACHE_DIR, ffmpeg_dir, ffmpeg_exe, ffprobe_exe

LogFn = Optional[Callable[[str, str], None]]


def _log(log: LogFn, msg: str, level: str = "debug") -> None:
    if log:
        try:
            log(msg, level)
        except Exception:
            pass


def _run(cmd: List[str], timeout: int = 900, cwd: Optional[str] = None,
         cancel_cb: Optional[Callable[[], bool]] = None) -> subprocess.CompletedProcess:
    if cancel_cb is None:
        return subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            cwd=cwd,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    deadline = time.time() + max(1.0, float(timeout))
    while True:
        if cancel_cb():
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                proc.communicate(timeout=2)
            except Exception:
                pass
            raise RuntimeError("Операция отменена пользователем")
        try:
            out, err = proc.communicate(timeout=0.25)
            return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
        except subprocess.TimeoutExpired:
            if time.time() >= deadline:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    proc.communicate(timeout=2)
                except Exception:
                    pass
                raise subprocess.TimeoutExpired(cmd, timeout)


# ---------------------------------------------------------------------------
# ffprobe
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Аппаратное кодирование (GPU): AMF (AMD), NVENC (NVIDIA), QSV (Intel)
# ---------------------------------------------------------------------------
_hw_encoder_cache: Optional[dict] = None


def _hw_encode_args(encoder: str) -> List[str]:
    if encoder == "h264_amf":
        return ["-quality", "balanced", "-rc", "cqp", "-qp_i", "20", "-qp_p", "22", "-qp_b", "24", "-profile:v", "high"]
    if encoder == "h264_nvenc":
        return ["-preset", "p4", "-rc", "vbr", "-cq", "21", "-b:v", "0"]
    if encoder == "h264_qsv":
        return ["-preset", "veryfast", "-global_quality", "22"]
    return []


def detect_hw_encoder() -> dict:
    """Определяет лучший доступный аппаратный H.264-энкодер и проверяет его тестовым энкодом."""
    global _hw_encoder_cache
    if _hw_encoder_cache is not None:
        return dict(_hw_encoder_cache)
    result = {"ok": False, "encoder": "", "label": "CPU (libx264)", "vendor": ""}
    ffmpeg = ffmpeg_exe()
    if ffmpeg:
        try:
            p = _run([ffmpeg, "-hide_banner", "-encoders"], timeout=30)
            text = (p.stdout or b"").decode("utf-8", "replace")
            for enc, vendor, label in (
                ("h264_nvenc", "nvidia", "NVIDIA NVENC"),
                ("h264_amf", "amd", "AMD AMF"),
                ("h264_qsv", "intel", "Intel Quick Sync"),
            ):
                if enc not in text:
                    continue
                try:
                    test = _run(
                        [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                         "-i", "color=c=black:s=256x144:r=30:d=0.4", "-c:v", enc]
                        + _hw_encode_args(enc) + ["-pix_fmt", "yuv420p", "-f", "null", "-"],
                        timeout=45,
                    )
                except Exception:  # noqa: BLE001
                    continue
                if test.returncode == 0:
                    result = {"ok": True, "encoder": enc, "label": label, "vendor": vendor}
                    break
        except Exception:  # noqa: BLE001
            pass
    _hw_encoder_cache = dict(result)
    return dict(result)


def reset_hw_encoder_cache() -> None:
    global _hw_encoder_cache
    _hw_encoder_cache = None


_probe_cache: Dict[tuple, Dict[str, object]] = {}
_probe_lock = threading.Lock()


def clear_probe_cache() -> None:
    with _probe_lock:
        _probe_cache.clear()


def probe_media(path) -> Dict[str, object]:
    """Длительность, размеры, наличие звука/видео (с кэшем по пути+mtime+размеру)."""
    p = Path(str(path))
    cache_key = None
    try:
        st = p.stat()
        cache_key = (str(p.resolve()), int(st.st_mtime_ns), int(st.st_size))
        with _probe_lock:
            cached = _probe_cache.get(cache_key)
        if cached is not None:
            return dict(cached)
    except OSError:
        cache_key = None
    ffprobe = ffprobe_exe()
    if not ffprobe:
        raise RuntimeError("ffprobe не найден")
    proc = _run([
        ffprobe, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ], timeout=120)
    if proc.returncode != 0:
        raise RuntimeError("ffprobe не смог прочитать файл: " + (proc.stderr or b"").decode("utf-8", "replace")[-300:])
    data = json.loads(proc.stdout.decode("utf-8", "replace") or "{}")
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    duration = 0.0
    for source in (fmt.get("duration"), (v or {}).get("duration")):
        try:
            duration = float(source)
            if duration > 0:
                break
        except (TypeError, ValueError):
            continue
    try:
        size = int(fmt.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    result = {
        "duration": round(duration, 3),
        "width": int((v or {}).get("width") or 0),
        "height": int((v or {}).get("height") or 0),
        "vcodec": str((v or {}).get("codec_name") or "").lower(),
        "has_video": v is not None,
        "has_audio": a is not None,
        "size": size,
        "fps": (v or {}).get("r_frame_rate") or "",
    }
    if cache_key is not None:
        with _probe_lock:
            if len(_probe_cache) >= 256:
                _probe_cache.clear()
            _probe_cache[cache_key] = dict(result)
    return result


# ---------------------------------------------------------------------------
# Скачивание (yt-dlp)
# ---------------------------------------------------------------------------
def _find_downloaded(workdir: Path, stem: str) -> Optional[Path]:
    for ext in ("mp4", "mkv", "ts", "webm", "mov", "m4a", "mp3", "opus", "ogg", "aac", "wav"):
        p = workdir / f"{stem}.{ext}"
        if p.is_file() and p.stat().st_size > 0:
            return p
    return None


def download_vod_audio(
    video_id: str,
    workdir,
    timeout: int = 600,
    log: LogFn = None,
    cancel_cb: Optional[Callable[[], bool]] = None,
) -> Optional[Path]:
    """Скачивает только звук VOD (для предварительного анализа реакций)."""
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    url = f"https://www.twitch.tv/videos/{video_id}"
    out_tmpl = str(workdir / "prescan.%(ext)s")
    ffmpeg = ffmpeg_exe()
    if not ffmpeg:
        return None
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-playlist", "--newline", "--no-colors",
        "--ffmpeg-location", ffmpeg_dir(),
        "--retries", "2", "--fragment-retries", "5",
        "--socket-timeout", "20",
        "-f", "worstaudio/bestaudio",
        "-o", out_tmpl, url,
    ]
    try:
        proc = _run(cmd, timeout=timeout, cancel_cb=cancel_cb)
    except Exception as e:  # noqa: BLE001
        _log(log, f"Предварительный аудио-анализ: не удалось скачать звук ({e})", "debug")
        return None
    if proc.returncode != 0:
        _log(log, "Предварительный аудио-анализ: yt-dlp не скачал звук", "debug")
        return None
    return _find_downloaded(workdir, "prescan")


def _base_ytdlp_cmd(max_height: int = 1080) -> List[str]:
    exe = ffmpeg_exe()
    if not exe:
        raise RuntimeError("ffmpeg не найден — скачайте его через install.bat")
    return [
        sys.executable, "-m", "yt_dlp",
        "--no-playlist", "--newline", "--no-colors",
        "--ffmpeg-location", ffmpeg_dir(),
        "--retries", "3", "--fragment-retries", "10",
        "--socket-timeout", "20",
        "-f", "b", "-S", f"res:{int(max_height)},vcodec:h264",
    ]


def enforce_vod_cache_limit(
    limit_gb: Optional[float] = None,
    keep: Optional[Path] = None,
    cache_dir: Optional[Path] = None,
) -> dict:
    """Удаляет самые старые фрагменты кэша VOD, если он превышает лимит."""
    folder = Path(cache_dir) if cache_dir is not None else (CACHE_DIR / "vod")
    if limit_gb is None:
        try:
            from .config import load_settings
            limit_gb = float(load_settings().get("vod_cache_limit_gb") or 0.0)
        except Exception:  # noqa: BLE001
            limit_gb = 0.0
    result = {"removed": 0, "freed_bytes": 0, "remaining_bytes": 0}
    if not folder.is_dir():
        return result
    try:
        files = [p for p in folder.iterdir() if p.is_file() and not p.name.endswith(".tmp")]
    except OSError:
        return result
    entries = []
    total = 0
    for p in files:
        try:
            st = p.stat()
        except OSError:
            continue
        total += st.st_size
        entries.append((st.st_mtime, st.st_size, p))
    if limit_gb <= 0:
        result["remaining_bytes"] = total
        return result
    limit_bytes = int(float(limit_gb) * 1024 * 1024 * 1024)
    keep_resolved = None
    if keep is not None:
        try:
            keep_resolved = Path(keep).resolve()
        except OSError:
            keep_resolved = None
    entries.sort(key=lambda x: x[0])
    for _mtime, size, path in entries:
        if total <= limit_bytes:
            break
        try:
            if keep_resolved is not None and path.resolve() == keep_resolved:
                continue
            path.unlink(missing_ok=True)
            total -= size
            result["removed"] += 1
            result["freed_bytes"] += size
        except OSError:
            continue
    result["remaining_bytes"] = total
    return result


def download_vod_section(
    video_id: str,
    start: float,
    end: float,
    workdir,
    max_height: int = 1080,
    timeout: int = 900,
    log: LogFn = None,
    cache_limit_gb: Optional[float] = None,
    cancel_cb: Optional[Callable[[], bool]] = None,
) -> Path:
    """Скачивает только нужный фрагмент VOD (секунды от начала VOD)."""
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    start = max(0.0, float(start))
    end = max(start + 0.5, float(end))
    url = f"https://www.twitch.tv/videos/{video_id}"
    out_tmpl = str(workdir / "raw.%(ext)s")
    cache_dir = CACHE_DIR / "vod"
    cache_file = cache_dir / f"vod_{video_id}_{start:.3f}_{end:.3f}_{int(max_height)}.mp4"
    # Кэш уже скачанных окон VOD: при повторном черновике/перезапуске не тянем заново.
    try:
        if cache_file.is_file() and cache_file.stat().st_size > 2048:
            cached = probe_media(cache_file)
            if float(cached.get("duration") or 0) > 0.4:
                dest = workdir / ("raw" + (cache_file.suffix or ".mp4"))
                if not dest.is_file() or dest.stat().st_size != cache_file.stat().st_size:
                    shutil.copyfile(cache_file, dest)
                _log(log, f"Фрагмент VOD взят из кэша: {cache_file.name}")
                return dest
    except Exception:  # noqa: BLE001
        pass
    cmd = _base_ytdlp_cmd(max_height) + [
        "--download-sections", f"*{start:.3f}-{end:.3f}",
        "-o", out_tmpl, url,
    ]
    _log(log, f"Скачиваю фрагмент VOD {video_id}: {start:.1f}–{end:.1f} с")
    path = None
    last_err = ""
    for attempt in range(1, 4):
        if attempt > 1:
            _log(log, f"Повтор загрузки VOD ({attempt}/3)…", "warn")
            for old in workdir.glob("raw.*"):
                try:
                    old.unlink()
                except OSError:
                    pass
        proc = _run(cmd, timeout=timeout, cancel_cb=cancel_cb)
        path = _find_downloaded(workdir, "raw")
        if proc.returncode == 0 and path is not None:
            break
        err = (proc.stderr or b"").decode("utf-8", "replace").strip()
        if not err:
            err = (proc.stdout or b"").decode("utf-8", "replace").strip()
        last_err = "\n".join(err.splitlines()[-6:])
        if attempt < 3:
            time.sleep(min(4.0, 1.2 * attempt))
    if path is None:
        raise RuntimeError(f"Не удалось скачать фрагмент VOD: {last_err[-500:]}")
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        tmp_cache = cache_file.with_suffix(".tmp")
        shutil.copyfile(path, tmp_cache)
        tmp_cache.replace(cache_file)
        pruned = enforce_vod_cache_limit(cache_limit_gb, keep=cache_file, cache_dir=cache_dir)
        if pruned.get("removed"):
            _log(
                log,
                f"Кэш VOD очищен: удалено {pruned['removed']} старых фрагментов, "
                f"освобождено {pruned.get('freed_bytes', 0) / (1024 * 1024):.1f} МБ",
            )
    except OSError:
        pass
    return path


def download_clip(url: str, workdir, max_height: int = 1080, timeout: int = 300, log: LogFn = None,
                  cancel_cb: Optional[Callable[[], bool]] = None) -> Path:
    """Скачивает готовый Twitch-клип."""
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    out_tmpl = str(workdir / "clip.%(ext)s")
    cmd = _base_ytdlp_cmd(max_height) + ["-o", out_tmpl, url]
    _log(log, f"Скачиваю клип: {url}")
    proc = _run(cmd, timeout=timeout, cancel_cb=cancel_cb)
    path = _find_downloaded(workdir, "clip")
    if proc.returncode != 0 or path is None:
        err = (proc.stderr or b"").decode("utf-8", "replace").strip()
        if not err:
            err = (proc.stdout or b"").decode("utf-8", "replace").strip()
        tail = "\n".join(err.splitlines()[-6:])
        raise RuntimeError(f"Не удалось скачать клип: {tail[-500:]}")
    return path


# ---------------------------------------------------------------------------
# Планирование монтажа
# ---------------------------------------------------------------------------
def _subtract_ranges(
    ranges: Sequence[Tuple[float, float]],
    removes: Sequence[Tuple[float, float]],
) -> List[Tuple[float, float]]:
    result: List[Tuple[float, float]] = [(float(a), float(b)) for a, b in ranges]
    for rs, re_ in removes:
        new_result: List[Tuple[float, float]] = []
        for s, e in result:
            if re_ <= s or rs >= e:
                new_result.append((s, e))
                continue
            if rs > s:
                new_result.append((s, min(rs, e)))
            if re_ < e:
                new_result.append((max(re_, s), e))
        result = new_result
    return result


def _normalize_ranges(
    ranges: Sequence[Tuple[float, float]],
    duration: float,
    min_piece: float = 0.6,
    merge_gap: float = 0.12,
) -> List[Tuple[float, float]]:
    clean: List[Tuple[float, float]] = []
    for s, e in sorted((max(0.0, min(duration, float(a))), max(0.0, min(duration, float(b)))) for a, b in ranges):
        if e - s >= min_piece:
            clean.append((s, e))
    merged: List[List[float]] = []
    for s, e in clean:
        if merged and s <= merged[-1][1] + merge_gap:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return [(a, b) for a, b in merged]


def _silence_cut_bounds(
    prev_end: float,
    next_start: float,
    silences: Optional[Sequence[Tuple[float, float]]] = None,
    fallback_pad: float = 0.18,
) -> Tuple[float, float]:
    """Границы разреза паузы: по центру реальной тишины, если она есть."""
    gap_start, gap_end = float(prev_end), float(next_start)
    default_s = gap_start + max(0.08, float(fallback_pad))
    default_e = gap_end - max(0.08, float(fallback_pad))
    best = None
    for ss, se in silences or []:
        try:
            a, b = float(ss), float(se)
        except (TypeError, ValueError):
            continue
        lo, hi = max(a, gap_start), min(b, gap_end)
        if hi - lo < 0.35:
            continue
        if best is None or (hi - lo) > best[0]:
            best = (hi - lo, lo, hi)
    if best is None:
        return default_s, default_e
    _, lo, hi = best
    margin = min(0.08, max(0.0, (hi - lo) * 0.15))
    cut_s, cut_e = lo + margin, hi - margin
    if cut_e - cut_s < 0.12:
        return default_s, default_e
    return cut_s, cut_e


def build_keep_ranges(
    duration: float,
    words: Optional[Sequence[dict]],
    cut_pauses: bool = True,
    pause_min: float = 1.6,
    remove_ranges: Optional[Sequence[Tuple[float, float]]] = None,
    min_piece: float = 0.6,
    min_total: float = 6.0,
    lead: float = 0.35,
    tail: float = 0.6,
    silences: Optional[Sequence[Tuple[float, float]]] = None,
) -> List[Tuple[float, float]]:
    """Строит интервалы, которые останутся в клипе.

    - cut_pauses: вырезает паузы длиннее pause_min (по словам транскрипта);
    - silences: интервалы реальной тишины из звука — границы реза привязываются к ним;
    - remove_ranges: интервалы, которые нужно вырезать всегда (например, донаты);
    - если после обрезки остаётся слишком мало — возвращает фрагмент целиком.
    """
    duration = float(duration or 0.0)
    if duration <= 0:
        return []
    pause_min = max(0.4, float(pause_min))

    removes = _normalize_ranges(
        [(float(s), float(e)) for s, e in (remove_ranges or []) if float(e) > float(s)],
        duration, min_piece=0.15, merge_gap=0.08,
    )

    if cut_pauses and words:
        cleaned: List[Tuple[float, float]] = []
        for w in words:
            word = str(w.get("word") or "").strip()
            if not word:
                continue
            try:
                ws = max(0.0, float(w.get("start", 0.0)))
                we = max(ws, float(w.get("end", ws)))
            except (TypeError, ValueError):
                continue
            if ws >= duration:
                continue
            cleaned.append((ws, min(duration, we)))
        cleaned.sort()
        blocks: List[List[float]] = []
        for ws, we in cleaned:
            if blocks and ws - blocks[-1][1] <= pause_min:
                blocks[-1][1] = max(blocks[-1][1], we)
            else:
                blocks.append([ws, we])
        if blocks:
            keep: List[Tuple[float, float]] = []
            last_idx = len(blocks) - 1
            for i, (bs, be) in enumerate(blocks):
                s = max(0.0, bs - (lead if i == 0 else 0.2))
                if i > 0:
                    cut_s, cut_e = _silence_cut_bounds(blocks[i - 1][1], bs, silences)
                    if keep:
                        prev_start = keep[-1][0]
                        end_s = max(prev_start + 0.08, min(cut_s, bs - 0.08))
                        keep[-1] = (prev_start, end_s)
                    s = max(0.0, min(cut_e, bs - 0.04))
                e = min(duration, be + (tail if i == last_idx else 0.25))
                keep.append((s, e))
            keep = _normalize_ranges(keep, duration, min_piece=min_piece)
        else:
            keep = [(0.0, duration)]
    else:
        keep = [(0.0, duration)]

    if removes:
        keep = _normalize_ranges(_subtract_ranges(keep, removes), duration, min_piece=min_piece)

    total = sum(e - s for s, e in keep)
    if total < min_total or not keep:
        # Слишком агрессивная нарезка — откатываемся к целому фрагменту (с учётом remove_ranges)
        fallback = _normalize_ranges(_subtract_ranges([(0.0, duration)], removes), duration, min_piece=min_piece) if removes else [(0.0, duration)]
        if sum(e - s for s, e in fallback) >= min(min_total, 3.0):
            keep = fallback
        else:
            keep = [(0.0, duration)]

    return [(round(s, 3), round(e, 3)) for s, e in keep if e - s > 0.05]


# ---------------------------------------------------------------------------
# Рендер
# ---------------------------------------------------------------------------
def _crop_x_for_focus(src_width: int, src_height: int, focus_x: Optional[float]) -> int:
    """Пиксельное смещение окна 1080×1920 после scale=...:increase по центру лица."""
    if focus_x is None or src_width <= 0 or src_height <= 0:
        return 0
    scaled_w = max(1080, int(round(1920.0 * float(src_width) / float(src_height))))
    x = int(round(max(0.0, min(1.0, float(focus_x))) * scaled_w - 540.0))
    return max(0, min(max(0, scaled_w - 1080), x))


def build_crop_x_expression(pixel_keyframes: Sequence[Tuple[float, int]]) -> str:
    """Строит ступенчатое выражение ffmpeg crop x(t) по точкам (время, x в пикселях)."""
    pts = sorted((max(0.0, float(t)), int(x)) for t, x in (pixel_keyframes or []))
    if not pts:
        return ""
    expr = str(pts[-1][1])
    for k in range(len(pts) - 1, 0, -1):
        expr = f"if(lt(t,{pts[k][0]:.2f}),{pts[k - 1][1]},{expr})"
    return expr


def detect_crop_track(video_path, start_sec: float, end_sec: float, samples: int = 8) -> List[Tuple[float, float]]:
    """Отслеживает фокус (лицо/активная зона) по кадрам короткого окна.

    Возвращает [(абсолютное время, доля ширины 0..1)]. Если лицо пропало,
    фокус переключается на самую детальную/подвижную область геймплея.
    """
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except Exception:  # noqa: BLE001
        return []
    t0 = max(0.0, float(start_sec))
    t1 = float(end_sec)
    if t1 - t0 < 1.0:
        return []
    try:
        cascade_path = str(Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml")
        detector = cv2.CascadeClassifier(cascade_path)
        use_detector = not detector.empty()
        cap = cv2.VideoCapture(str(video_path))
        if not cap.isOpened():
            return []
        n = max(2, min(16, int(samples)))
        times = [t0 + (t1 - t0) * (0.08 + 0.84 * i / max(1, n - 1)) for i in range(n)]
        track: List[Tuple[float, float]] = []
        try:
            for sec in times:
                cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, sec) * 1000.0)
                ok, frame = cap.read()
                if not ok or frame is None:
                    continue
                h, w = frame.shape[:2]
                if w <= 0 or h <= 0:
                    continue
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                ratio: Optional[float] = None
                if use_detector:
                    min_side = max(24, int(min(w, h) * 0.05))
                    faces = detector.detectMultiScale(
                        gray, scaleFactor=1.1, minNeighbors=4, minSize=(min_side, min_side),
                    )
                    if len(faces) > 0:
                        x, y, fw, fh = max(faces, key=lambda r: int(r[2]) * int(r[3]))
                        ratio = float(x + fw / 2.0) / float(w)
                if ratio is None:
                    # Активная зона геймплея: полоса с максимальной плотностью краёв.
                    small_w = 160
                    small_h = max(16, int(round(small_w * h / float(w))))
                    small = cv2.resize(gray, (small_w, small_h), interpolation=cv2.INTER_AREA)
                    edges = cv2.Canny(small, 55, 150).astype("float32")
                    energy = edges.mean(axis=0)
                    crop_ratio = min(0.85, max(0.25, 0.5625 * float(h) / float(w)))
                    win_w = max(6, min(small_w, int(round(small_w * crop_ratio))))
                    if win_w >= small_w:
                        ratio = 0.5
                    else:
                        kernel = np.ones(win_w, dtype="float32") / float(win_w)
                        conv = np.convolve(energy, kernel, mode="valid")
                        idx = int(np.argmax(conv))
                        ratio = (idx + win_w / 2.0) / float(small_w)
                track.append((round(sec, 2), round(max(0.08, min(0.92, float(ratio))), 4)))
        finally:
            cap.release()
        # Убираем мелкий дрожащий шум, сохраняя реальные переключения фокуса.
        cleaned: List[Tuple[float, float]] = []
        for sec, val in track:
            if cleaned and abs(val - cleaned[-1][1]) < 0.035:
                continue
            cleaned.append((sec, val))
        return cleaned
    except Exception:  # noqa: BLE001
        return []


def detect_face_focus_x(video_path, at_secs: Sequence[float] = (0.2, 1.0, 2.0)) -> Optional[float]:
    """Ищет лицо в нескольких кадрах и возвращает его центр по горизонтали (0..1).

    Если OpenCV или каскад недоступны, либо лицо не найдено — None: вызывающий код
    использует обычное размытие фона/центр. Ошибки кадрирования не должны ломать рендер.
    """
    try:
        import cv2  # type: ignore
    except Exception:  # noqa: BLE001
        return None
    try:
        cascade_path = str(Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml")
        detector = cv2.CascadeClassifier(cascade_path)
        if detector.empty():
            return None
        cap = cv2.VideoCapture(str(video_path))
        if not cap.isOpened():
            return None
        centers: List[Tuple[float, float]] = []
        try:
            for sec in at_secs or ():
                cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, float(sec)) * 1000.0)
                ok, frame = cap.read()
                if not ok or frame is None:
                    continue
                h, w = frame.shape[:2]
                if w <= 0 or h <= 0:
                    continue
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                min_side = max(24, int(min(w, h) * 0.055))
                faces = detector.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=4, minSize=(min_side, min_side))
                if len(faces) == 0:
                    continue
                # Берём самое крупное лицо (обычно лицо стримера в веб-камере).
                x, y, fw, fh = max(faces, key=lambda r: int(r[2]) * int(r[3]))
                centers.append((float(x + fw / 2.0) / float(w), float(fw * fh)))
        finally:
            cap.release()
        if not centers:
            return None
        weight_sum = sum(wt for _, wt in centers) or 1.0
        focus = sum(cx * wt for cx, wt in centers) / weight_sum
        return round(max(0.05, min(0.95, focus)), 4)
    except Exception:  # noqa: BLE001
        return None


def build_zoom_windows(
    zoom_times: Sequence[float],
    duration: float,
    before: float = 0.7,
    after: float = 1.4,
) -> List[Tuple[float, float]]:
    """Окна акцентного зума вокруг таймкодов реакций (в финальном таймлайне)."""
    dur = max(0.0, float(duration or 0.0))
    windows: List[Tuple[float, float]] = []
    if dur <= 0.2:
        return windows
    for zt in sorted(float(x) for x in (zoom_times or []) if x is not None):
        a, b = zt - float(before), zt + float(after)
        if b <= 0 or a >= dur:
            continue
        a, b = max(0.0, a), min(dur, b)
        if b - a < 0.15:
            continue
        if windows and a <= windows[-1][1] + 0.2:
            windows[-1] = (windows[-1][0], max(windows[-1][1], b))
        else:
            windows.append((a, b))
    return windows


def render_keep_ranges(
    input_path,
    keep_ranges: Sequence[Tuple[float, float]],
    output_path,
    fmt: str = "source",
    vertical_mode: str = "blur",
    max_height: int = 1080,
    encoder: str = "auto",
    subs_path=None,
    log: LogFn = None,
    crop_x: Optional[float] = None,
    zoom_times: Optional[Sequence[float]] = None,
    crop_keyframes: Optional[Sequence[Tuple[float, float]]] = None,
    zoom_vertical: bool = False,
    cancel_cb: Optional[Callable[[], bool]] = None,
) -> None:
    """Вырезает keep_ranges, склеивает их и применяет нужный формат.

    subs_path — необязательный ASS-файл субтитров: вжигается через libass (filter ass)
    во время перекодирования.
    """
    input_path = Path(input_path).resolve()
    output_path = Path(output_path).resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    info = probe_media(input_path)
    duration = float(info["duration"] or 0.0)
    width = int(info["width"] or 0)
    height = int(info["height"] or 0)
    has_audio = bool(info["has_audio"])
    vcodec = str(info.get("vcodec") or "").lower()
    if duration <= 0:
        raise RuntimeError("Не удалось определить длительность видео")

    keep = _normalize_ranges([(float(a), float(b)) for a, b in (keep_ranges or [(0.0, duration)])], duration)
    if not keep:
        keep = [(0.0, duration)]
    full = len(keep) == 1 and keep[0][0] <= 0.05 and keep[0][1] >= duration - 0.05

    fmt = (fmt or "source").lower()
    vertical = fmt == "vertical"
    need_scale = height > int(max_height) and not vertical
    # H.264 — универсальный кодек для браузеров, Shorts/Reels и монтажек;
    # HEVC/AV1 из Twitch-клипов перекодируем, чтобы клипы точно открывались.
    need_codec = vcodec not in ("h264", "")
    need_subs = bool(subs_path and Path(subs_path).is_file())
    need_zoom = bool(zoom_times) and (not vertical or bool(zoom_vertical))
    need_format = vertical or need_scale or need_codec or need_subs or need_zoom

    if full and not need_format:
        if input_path.resolve() != output_path.resolve():
            shutil.copyfile(input_path, output_path)
        _log(log, "Монтаж не требуется — файл скопирован")
        return

    ffmpeg = ffmpeg_exe()
    if not ffmpeg:
        raise RuntimeError("ffmpeg не найден")

    n = len(keep)
    graph_parts: List[str] = []
    if n == 1:
        s, e = keep[0]
        graph_parts.append(f"[0:v:0]trim=start={s:.3f}:end={e:.3f},setpts=PTS-STARTPTS[vc]")
        if has_audio:
            graph_parts.append(f"[0:a:0]atrim=start={s:.3f}:end={e:.3f},asetpts=PTS-STARTPTS[ac]")
    else:
        concat_inputs = ""
        for i, (s, e) in enumerate(keep):
            graph_parts.append(f"[0:v:0]trim=start={s:.3f}:end={e:.3f},setpts=PTS-STARTPTS[v{i}]")
            if has_audio:
                graph_parts.append(f"[0:a:0]atrim=start={s:.3f}:end={e:.3f},asetpts=PTS-STARTPTS[a{i}]")
            concat_inputs += f"[v{i}]" + (f"[a{i}]" if has_audio else "")
        if has_audio:
            graph_parts.append(f"{concat_inputs}concat=n={n}:v=1:a=1[vc][ac]")
        else:
            graph_parts.append(f"{concat_inputs}concat=n={n}:v=1:a=0[vc]")

    if vertical:
        if (vertical_mode or "blur").lower() == "crop":
            dynamic_expr = ""
            if crop_keyframes and len(crop_keyframes) >= 2:
                px_points = [
                    (max(0.0, float(t)), _crop_x_for_focus(width, height, fx))
                    for t, fx in crop_keyframes if fx is not None
                ]
                dynamic_expr = build_crop_x_expression(px_points)
            if dynamic_expr:
                _log(log, f"Динамическое авто-кадрирование 9:16: {len(crop_keyframes)} точек фокуса")
                graph_parts.append(
                    "[vc]scale=1080:1920:force_original_aspect_ratio=increase,"
                    f"crop=w=1080:h=1920:x='{dynamic_expr}':y=0,setsar=1,format=yuv420p[vfmt]"
                )
            else:
                x_px = _crop_x_for_focus(width, height, crop_x) if crop_x is not None else 0
                if crop_x is not None:
                    _log(log, f"Авто-кадрирование 9:16: центр лица x≈{float(crop_x) * 100:.0f}% (сдвиг {x_px}px)")
                graph_parts.append(
                    f"[vc]scale=1080:1920:force_original_aspect_ratio=increase,"
                    f"crop=1080:1920:{x_px}:0,setsar=1,format=yuv420p[vfmt]"
                )
        else:
            graph_parts.append("[vc]split=2[bgs][fgs]")
            graph_parts.append(
                "[bgs]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,"
                "boxblur=8:2,scale=1080:1920,eq=brightness=-0.08[bg]"
            )
            graph_parts.append("[fgs]scale=1080:-2:flags=lanczos,setsar=1[fg]")
            graph_parts.append("[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1,format=yuv420p[vfmt]")
    else:
        if need_scale:
            graph_parts.append(f"[vc]scale=-2:{int(max_height)},format=yuv420p[vfmt]")
        else:
            graph_parts.append("[vc]format=yuv420p[vfmt]")

    video_label = "[vfmt]"
    if zoom_times and (not vertical or zoom_vertical):
        output_duration = sum(e - s for s, e in keep)
        windows = build_zoom_windows(zoom_times, output_duration)
        if windows:
            enable = "+".join(f"between(t,{a:.2f},{b:.2f})" for a, b in windows)
            graph_parts.append(f"{video_label}split=2[zbase][zsrc]")
            graph_parts.append(
                "[zsrc]scale=trunc(iw*1.05/2)*2:trunc(ih*1.05/2)*2,"
                "crop=iw/1.05:ih/1.05[zzoom]"
            )
            graph_parts.append(f"[zbase][zzoom]overlay=enable='{enable}'[vzoom]")
            video_label = "[vzoom]"
            _log(log, f"Акцентный зум на {len(windows)} реакциях")
    run_cwd = None
    if need_subs:
        subs_file = Path(subs_path)
        run_cwd = str(subs_file.parent)
        graph_parts.append(f"{video_label}ass=filename={subs_file.name}[vout]")
        video_label = "[vout]"

    if has_audio:
        graph_parts.append("[ac]aresample=48000[aout]")

    graph = ";".join(graph_parts)
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(input_path),
        "-filter_complex", graph,
        "-map", video_label,
    ]
    if has_audio:
        cmd += ["-map", "[aout]", "-c:a", "aac", "-b:a", "192k", "-ar", "48000"]
    else:
        cmd += ["-an"]

    enc_choice = (encoder or "auto").lower()
    hw = detect_hw_encoder() if enc_choice in ("auto", "gpu") else {"ok": False, "encoder": "", "label": "CPU (libx264)"}
    use_hw = bool(hw.get("ok")) and enc_choice != "cpu"
    if use_hw:
        codec_args = ["-c:v", hw["encoder"]] + _hw_encode_args(hw["encoder"]) + ["-pix_fmt", "yuv420p"]
        _log(log, f"Кодирование видео: {hw['label']} ({hw['encoder']})")
    else:
        if enc_choice == "gpu":
            _log(log, "GPU-кодер недоступен — кодирую на CPU (libx264)", "warn")
        codec_args = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]

    cmd += codec_args + ["-movflags", "+faststart", str(output_path)]
    _log(log, f"Рендер: фрагментов {n}, формат {'9:16 ' + (vertical_mode or 'blur') if vertical else 'исходный'}"
              + (", субтитры" if need_subs else ""))
    proc = _run(cmd, timeout=2400, cwd=run_cwd, cancel_cb=cancel_cb)
    if proc.returncode != 0 or not output_path.is_file():
        err = (proc.stderr or b"").decode("utf-8", "replace").strip()
        raise RuntimeError(f"ffmpeg не смог смонтировать видео: {err[-700:]}")


def make_thumbnail(video_path, out_jpg, at_sec: float = 0.7) -> bool:
    """Сохраняет кадр-превью (jpg). Ошибки не критичны."""
    ffmpeg = ffmpeg_exe()
    if not ffmpeg:
        return False
    try:
        proc = _run([
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-ss", f"{max(0.0, float(at_sec)):.2f}", "-i", str(video_path),
            "-frames:v", "1", "-vf", "scale=960:-2", "-q:v", "3", str(out_jpg),
        ], timeout=120)
        return proc.returncode == 0 and Path(out_jpg).is_file()
    except Exception:
        return False
