# -*- coding: utf-8 -*-
"""Оркестратор полного цикла: поиск моментов → скачивание → распознавание →
монтаж → цензура → заголовок → сохранение."""
from __future__ import annotations

import bisect
import json
import math
import os
import re
import shutil
import subprocess
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from . import audio_censor, audio_events, chapters, editor, feedback, long_edits, shorts, stt, stream_start, subtitles, thumbnails, titles, youtube_source
from .chat_analyzer import (
    MIN_LONG_SECONDS,
    SPEECH_DONATION_RE,
    analyze_chat,
    find_long_windows,
    speech_donation_ranges,
    top_phrase,
)
from .config import CACHE_DIR, DATA_DIR, OUTPUT_DIR, ensure_dirs, ffmpeg_exe, ffprobe_exe, load_settings, normalize_settings
from .history import _write as write_history, add_history, load_history
from .profanity import ProfanityFilter, is_noise_word, profane_intervals, strip_whisper_noise
from .twitch_gql import TwitchError, TwitchGQL, detect_input, normalize_login

PERIOD_RU = {"day": "за сутки", "week": "за неделю", "month": "за месяц", "all": "за всё время"}


class PipelineError(RuntimeError):
    """Понятная пользователю ошибка пайплайна."""


class GreetingWindowRejected(Exception):
    """Кандидат оказался приветствием/началом стрима — пропускаем без рендера."""


class LowSpeechRejected(Exception):
    """В окне почти нет речи (музыка/заставка) — пропускаем без рендера."""


class JobCancelled(PipelineError):
    """Задачу отменили — прекращаем работу без сохранения результата."""


def _greeting_speech_info(
    words: Sequence[dict],
    shift: float,
    abs_start: float,
    abs_end: float,
    total_duration: float,
) -> Tuple[bool, dict]:
    """Проверяет распознанную речь окна на приветствие (таймкоды слов — относительно raw)."""
    if not words:
        return False, {}
    sh = float(shift or 0.0)
    a_s = float(abs_start or 0.0)
    a_e = max(a_s, float(abs_end or 0.0))
    span = max(0.0, a_e - a_s)
    abs_words = []
    for w in words:
        try:
            ws = float(w.get("start", 0.0) or 0.0)
            we = max(ws, float(w.get("end", ws) or ws))
        except (TypeError, ValueError):
            continue
        if we <= sh + 0.01 or ws >= sh + span - 0.01:
            continue
        item = dict(w)
        item["start"] = round(a_s + (ws - sh), 3)
        item["end"] = round(a_s + (we - sh), 3)
        abs_words.append(item)
    if not abs_words:
        return False, {}
    total = max(float(total_duration or 0.0), a_e)
    return stream_start.is_greeting_window(a_s, a_e, total, words=abs_words)


def _ensure_not_cancelled(job) -> None:
    if getattr(job, "cancelled", False):
        raise JobCancelled("Задача отменена пользователем")


def _low_speech_info(words: Sequence[dict], duration: float, transcript: str = "") -> Tuple[bool, dict]:
    """Определяет музыкальную заставку/пустое окно: почти нет речи или она только в конце."""
    dur = max(0.1, float(duration or 0.0))
    items = []
    for w in words or []:
        text = str(w.get("word") or "").strip()
        if not text:
            continue
        try:
            ws = float(w.get("start", 0.0) or 0.0)
            we = max(ws, float(w.get("end", ws) or ws))
        except (TypeError, ValueError):
            continue
        items.append((ws, we, text))
    items.sort(key=lambda x: x[0])
    n = len(items)
    wps = n / dur
    text = transcript or " ".join(t for _, _, t in items)
    letters = re.findall(r"[A-Za-zА-Яа-яЁё]", text)
    latin = sum(1 for ch in letters if "a" <= ch.lower() <= "z")
    latin_ratio = latin / float(max(1, len(letters)))
    leading = items[0][0] if items else dur
    speech_ratio = sum(max(0.0, we - ws) for ws, we, _ in items) / dur
    low = bool(
        dur >= 20.0
        and (
            wps < 0.30
            or speech_ratio < 0.10
            or (leading >= max(12.0, dur * 0.30) and wps < 1.0)
            or (latin_ratio > 0.55 and wps < 0.9)
        )
    )
    return low, {
        "words": n, "wps": round(wps, 2), "leading_sec": round(leading, 1),
        "speech_ratio": round(speech_ratio, 3), "latin_ratio": round(latin_ratio, 2),
    }


def _pause_point(job) -> None:
    """Мягкая пауза и проверка отмены между шагами пайплайна."""
    try:
        fn = getattr(job, "wait_if_paused", None)
        if callable(fn):
            if fn() is False:
                raise JobCancelled("Задача отменена пользователем")
    except JobCancelled:
        raise
    except Exception:  # noqa: BLE001
        pass
    _ensure_not_cancelled(job)


def _selection_features(words: Sequence[dict], duration: float, ctx: dict) -> dict:
    """Признаки выбранного момента: хук, границы, вода, паузы, плотность речи, чат, длина."""
    dur = max(0.1, float(duration or 0.0))
    items = []
    for w in words or []:
        try:
            s = float(w.get("start", 0.0) or 0.0)
            e = max(s, float(w.get("end", s) or s))
        except (TypeError, ValueError):
            continue
        txt = str(w.get("word") or "").strip()
        if txt:
            items.append((s, e, txt))
    items.sort(key=lambda x: x[0])
    filler_set = {"э", "эм", "ээ", "ну", "типа", "короче", "вот", "блин", "мм", "значит"}
    hook_re = re.compile(
        r"\b(что|как|почему|зачем|представь|смотри|глянь|оказывается|внезапно|"
        r"серьёзно|реально|просто|заметь|главное|секрет|правда|никогда|всегда|"
        r"должен|нельзя|невозможно|офигеть|жесть|срочно|стоп)\b", re.IGNORECASE,
    )
    head = " ".join(t for s, _, t in items if s <= 2.5)[:200]
    hook = 1.0 if (hook_re.search(head) or "?" in head or "!" in head) else 0.0
    sentence = 1.0 if items and (items[0][2][:1].isupper() or items[0][2].endswith((".", "!", "?", "…"))) else 0.0
    n = len(items)
    low = [t.lower().strip(".,!?;:—-\"'()") for _, _, t in items]
    filler = sum(1 for t in low if t in filler_set) / float(max(1, n))
    gaps = [items[i][0] - items[i - 1][1] for i in range(1, n)]
    silence = sum(max(0.0, g - 1.2) for g in gaps) / dur
    density = min(1.0, n / max(1.0, dur * 2.5))  # 150 слов/мин → 1.0
    try:
        score = float(ctx.get("score") or 0.0)
    except (TypeError, ValueError):
        score = 0.0
    chat = min(1.0, math.log1p(max(0.0, score)) / math.log1p(1000.0))
    return {
        "hook": round(hook, 3),
        "sentence": round(sentence, 3),
        "filler": round(min(1.0, filler), 3),
        "silence": round(min(1.0, silence), 3),
        "density": round(density, 3),
        "chat": round(chat, 3),
        "duration": round(dur / 60.0, 2),
    }


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------
def fmt_ts(seconds: float) -> str:
    seconds = int(max(0, round(float(seconds or 0))))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _safe_filename(text: str, max_len: int = 46) -> str:
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", text or "")
    text = re.sub(r"\s+", "_", text.strip())
    text = re.sub(r"_+", "_", text).strip("._")
    return text[:max_len].rstrip("._") or "clip"


def _workdir(prefix: str) -> Path:
    d = CACHE_DIR / "work" / f"{prefix}_{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _cleanup(path: Optional[Path]) -> None:
    if path and Path(path).exists():
        shutil.rmtree(path, ignore_errors=True)


def _record_path(out_dir: Path, index: int, title: str) -> Path:
    base = f"{index:02d}_{_safe_filename(title)}"
    path = out_dir / f"{base}.mp4"
    n = 2
    while path.exists():
        path = out_dir / f"{base}_{n}.mp4"
        n += 1
    return path


def _meta_text(text) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _embed_video_metadata(
    video_path: Path,
    title: str,
    description: str,
    hashtags: Sequence[str] = (),
    channel: str = "",
    log=None,
) -> bool:
    """Прописывает смысловые название/описание/теги в метаданные MP4 (без перекодирования)."""
    ffmpeg = ffmpeg_exe()
    src = Path(video_path)
    if not ffmpeg or not src.is_file():
        return False
    tmp = src.with_name(src.stem + "_meta_tmp.mp4")
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src), "-map", "0", "-c", "copy", "-map_metadata", "0",
        "-metadata", f"title={_meta_text(title)}",
        "-metadata", f"description={_meta_text(description)}",
        "-metadata", f"comment={_meta_text(description)}",
        "-metadata", f"artist={_meta_text(channel)}",
        "-metadata", f"keywords={_meta_text(', '.join(str(h) for h in (hashtags or [])))}",
        "-metadata", "genre=Twitch Highlights",
    ]
    if src.suffix.lower() in (".mp4", ".mov", ".m4v"):
        cmd += ["-movflags", "+faststart"]
    cmd.append(str(tmp))
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=900,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0 or not tmp.is_file() or tmp.stat().st_size < 1024:
            if log:
                try:
                    log("Метаданные видео не записаны — оставляю файл как есть", "debug")
                except Exception:
                    pass
            return False
        tmp.replace(src)
        return True
    except Exception as e:  # noqa: BLE001
        if log:
            try:
                log(f"Метаданные видео не записаны: {e}", "debug")
            except Exception:
                pass
        return False
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _write_description_file(
    video_path: Path,
    title: str,
    description: str,
    hashtags: Sequence[str] = (),
    channel: str = "",
    source_url: str = "",
    vod_time: str = "",
    source_video: Optional[dict] = None,
) -> Optional[Path]:
    """Сохраняет смысловую подпись к видео рядом с файлом: <имя>.description.txt."""
    path = Path(video_path).with_suffix(".description.txt")
    tags = " ".join(str(t).strip() for t in (hashtags or []) if str(t).strip())
    lines = [str(title or "").strip() or "Без названия"]
    desc = str(description or "").strip()
    if desc:
        lines += ["", desc]
    source_lines = youtube_source.source_video_lines(source_video)
    if source_lines:
        lines += [""] + source_lines
    lines.append("")
    if tags:
        lines.append("Теги: " + tags)
    if channel:
        lines.append("Канал: " + str(channel))
    if source_url:
        src = str(source_url)
        if vod_time:
            src += f" ({vod_time})"
        lines.append("Источник: " + src)
    try:
        path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
        return path
    except OSError:
        return None


def _chat_samples(messages: List[dict], times: List[float], start: float, end: float, limit: int = 5) -> List[str]:
    lo = bisect.bisect_left(times, start)
    hi = bisect.bisect_right(times, end)
    samples: List[str] = []
    seen = set()
    for msg in messages[lo:hi]:
        text = re.sub(r"\s+", " ", (msg.get("text") or "").strip())
        if len(text) < 6 or len(text) > 90 or text.startswith(("!", "@", "/", "http")):
            continue
        low = text.lower()
        if low in seen:
            continue
        seen.add(low)
        samples.append(text)
        if len(samples) >= limit:
            break
    return samples


def _pct_between(a: float, b: float, frac: float) -> float:
    return a + (b - a) * max(0.0, min(1.0, float(frac)))


def _trim_long_keep(
    keep: Sequence[Tuple[float, float]],
    words: Sequence[dict],
    duration: float,
    min_final: float = MIN_LONG_SECONDS,
) -> Tuple[List[Tuple[float, float]], dict]:
    """Обрезает тишину/звуки игры в начале и конце длинного ролика по словам речи.

    Возвращает новые keep-диапазоны и info со срезанными секундами.
    Итоговая длительность не опускается ниже min_final (если исходное окно длиннее).
    """
    info = {"start_trim": 0.0, "end_trim": 0.0, "speech_start": None, "speech_end": None}
    ranges = sorted(
        (float(s), float(e)) for s, e in (keep or []) if float(e) - float(s) > 0.05
    )
    if not ranges:
        return [], info
    total_before = sum(e - s for s, e in ranges)
    if not words or total_before <= 0:
        return ranges, info
    t0, t1 = ranges[0][0], ranges[-1][1]
    spans: List[Tuple[float, float]] = []
    for w in words:
        word = str(w.get("word") or "").strip()
        if not word:
            continue
        try:
            ws = float(w.get("start", 0.0))
            we = max(ws, float(w.get("end", ws)))
        except (TypeError, ValueError):
            continue
        if we <= t0 or ws >= t1:
            continue
        spans.append((max(t0, ws), min(t1, we)))
    if not spans:
        return ranges, info
    speech_start = min(a for a, _ in spans)
    speech_end = max(b for _, b in spans)
    info["speech_start"] = round(speech_start, 2)
    info["speech_end"] = round(speech_end, 2)
    desired_start = max(t0, speech_start - 0.5) if (speech_start - t0) > 1.5 else t0
    desired_end = min(t1, speech_end + 1.2) if (t1 - speech_end) > 2.5 else t1
    start_trim = desired_start - t0
    end_trim = t1 - desired_end
    min_needed = min(float(min_final), total_before)
    new_total = total_before - start_trim - end_trim
    if new_total < min_needed:
        excess = min_needed - new_total
        restore = min(excess, start_trim)
        start_trim -= restore
        excess -= restore
        if excess > 0:
            end_trim = max(0.0, end_trim - excess)
    start_trim = max(0.0, start_trim)
    end_trim = max(0.0, end_trim)
    if start_trim < 0.05 and end_trim < 0.05:
        return ranges, info
    new_start = t0 + start_trim
    new_end = t1 - end_trim
    if new_end - new_start < 0.5:
        return ranges, info
    ranges[0] = (new_start, ranges[0][1])
    ranges[-1] = (ranges[-1][0], new_end)
    info["start_trim"] = round(start_trim, 2)
    info["end_trim"] = round(end_trim, 2)
    return ranges, info


def _snap_keep_to_sentences(
    keep: Sequence[Tuple[float, float]],
    words: Sequence[dict],
    duration: float,
    target_start: float,
    target_end: float,
    min_final: float = MIN_LONG_SECONDS,
) -> Tuple[List[Tuple[float, float]], dict]:
    """Сдвигает начало/конец длинного окна на ближайшие границы фраз."""
    ranges = sorted((float(s), float(e)) for s, e in (keep or []) if float(e) - float(s) > 0.05)
    if not ranges or not words:
        return _trim_long_keep(keep, words, duration, min_final)
    blocks = chapters._blocks(words)
    if len(blocks) < 2:
        return _trim_long_keep(keep, words, duration, min_final)
    first_s, first_e = ranges[0]
    last_s, last_e = ranges[-1]
    start_blocks = [b for b in blocks if b["start"] >= first_s - 0.05 and b["end"] <= first_e + 0.05]
    end_blocks = [b for b in blocks if b["start"] >= last_s - 0.05 and b["end"] <= last_e + 0.05]
    if not start_blocks or not end_blocks:
        return _trim_long_keep(keep, words, duration, min_final)

    hook_re = re.compile(
        r"\b(что|как|почему|зачем|представь|смотри|глянь|оказывается|внезапно|"
        r"серьёзно|реально|просто|заметь|главное|секрет|правда|никогда|всегда|"
        r"должен|нельзя|невозможно|офигеть|жесть|срочно|стоп)\b",
        re.IGNORECASE,
    )

    try:
        weights = feedback.selection_weights()
    except Exception:  # noqa: BLE001
        weights = {"hook": 1.0, "sentence": 1.0}

    def start_priority(b: dict) -> float:
        text = str(b.get("text") or "")
        bonus = (2.2 * float(weights.get("hook", 1.0))) if hook_re.search(" ".join(text.split()[:6])) else 0.0
        if text.rstrip().endswith(("!", "?")):
            bonus += 1.0 * float(weights.get("sentence", 1.0))
        return abs(float(b["start"]) - target_start) - bonus

    def end_priority(b: dict) -> float:
        text = str(b.get("text") or "").strip()
        bonus = (1.4 * float(weights.get("sentence", 1.0))) if text.endswith(("!", "?", "…")) else 0.0
        return abs(float(b["end"]) - target_end) - bonus

    near_start = [b for b in start_blocks if abs(b["start"] - target_start) <= 9.0]
    start_block = min(near_start or start_blocks, key=start_priority)
    near_end = [b for b in end_blocks if abs(b["end"] - target_end) <= 9.0]
    end_block = min(near_end or end_blocks, key=end_priority)
    new_start = max(first_s, min(first_e - 1.0, start_block["start"] - 0.25))
    new_end = min(last_e, max(last_s + 1.0, end_block["end"] + 0.35))
    total_before = sum(e - s for s, e in ranges)
    if new_end - new_start < float(min_final):
        new_start = max(first_s, min(new_start, new_end - float(min_final)))
        if new_end - new_start < float(min_final):
            new_end = min(last_e, new_start + float(min_final))
        if new_end - new_start < float(min_final):
            return _trim_long_keep(keep, words, duration, min_final)
    if new_start >= first_e - 0.4 or new_end <= last_s + 0.4:
        return _trim_long_keep(keep, words, duration, min_final)
    ranges[0] = (new_start, ranges[0][1])
    ranges[-1] = (ranges[-1][0], new_end)
    info = {
        "start_trim": round(new_start - first_s, 2),
        "end_trim": round(last_e - new_end, 2),
        "speech_start": round(blocks[0]["start"], 2),
        "speech_end": round(blocks[-1]["end"], 2),
        "snapped": True,
        "target_start": round(float(target_start), 2),
        "target_end": round(float(target_end), 2),
        "kept_before": round(total_before, 2),
    }
    return ranges, info


def _speech_blocks(words: Sequence[dict], min_gap: float = 3.2) -> List[dict]:
    """Склеивает слова в смысловые блоки речи: паузы короче min_gap остаются внутри блока."""
    blocks: List[dict] = []
    for w in words or []:
        text = str(w.get("word") or "").strip()
        if not text:
            continue
        try:
            ws = float(w.get("start", 0.0))
            we = max(ws, float(w.get("end", ws)))
        except (TypeError, ValueError):
            continue
        if blocks and ws - blocks[-1]["end"] <= min_gap:
            blocks[-1]["end"] = max(blocks[-1]["end"], we)
            blocks[-1]["words"] += 1
        else:
            blocks.append({"start": ws, "end": we, "words": 1})
    return blocks


def _plan_donation_cuts(
    words: Sequence[dict],
    donations_rel: Sequence[dict],
    duration: float,
    keep_interesting: bool = True,
) -> Tuple[List[Tuple[float, float]], List[str], dict]:
    """Планирует вырезание донатов вместе с чтением и ответом стримера (по смыслу).

    Возвращает (cut_ranges, notes, stats). Донат считается «супер-интересным»,
    если так его оценил чат (флаг interesting) И у стримера есть содержательный
    ответ (не меньше 6 слов и 3,5 с речи) — такой донат остаётся в клипе.
    """
    duration = float(duration or 0.0)
    blocks = _speech_blocks(words, min_gap=3.2)
    has_speech = bool(blocks)
    keyword_starts: List[float] = []
    for w in words or []:
        if SPEECH_DONATION_RE.search(str(w.get("word") or "")):
            try:
                keyword_starts.append(float(w.get("start", 0.0)))
            except (TypeError, ValueError):
                pass

    cut_ranges: List[Tuple[float, float]] = []
    notes: List[str] = []
    kept = 0
    cut = 0

    for d in donations_rel or []:
        rel = float(d.get("t", 0.0))
        interesting = bool(d.get("interesting"))
        amount = str(d.get("amount") or "")
        amount_note = f" {amount}" if amount else ""
        # 1) блок, в котором стример явно упоминает донат рядом с событием
        block = None
        for b in blocks:
            if b["end"] < rel - 3.0 or b["start"] > rel + 35.0:
                continue
            if any(b["start"] - 0.3 <= ks <= b["end"] + 0.3 for ks in keyword_starts):
                block = b
                break
        # 2) блок, который идёт в момент доната или сразу после него (чтение + ответ)
        if block is None:
            cands = [b for b in blocks if b["end"] >= rel - 1.0 and b["start"] <= rel + 25.0]
            inside = [b for b in cands if b["start"] <= rel <= b["end"]]
            after = [b for b in cands if b["start"] > rel]
            if inside:
                block = inside[0]
            elif after:
                block = after[0]
            elif cands:
                block = cands[-1]

        answer_quality = True
        if has_speech:
            answer_quality = bool(
                block is not None and block["words"] >= 6 and (block["end"] - block["start"]) >= 3.5
            )

        if keep_interesting and interesting and answer_quality:
            kept += 1
            notes.append(
                f"Донат{amount_note} (t={fmt_ts(max(0.0, rel))}): интересный, с хорошим ответом — оставляю в клипе"
            )
            continue

        if block is not None:
            s = max(0.0, block["start"] - 1.2)
            e = min(duration, block["end"] + 1.2)
            if rel >= 0.0:
                s = max(0.0, min(s, rel - 2.0))
                e = max(e, min(duration, rel + 12.0))
                e = min(e, duration, rel + 75.0)
            if e - s > 0.3:
                cut_ranges.append((s, e))
                cut += 1
                notes.append(
                    f"Донат{amount_note} (t={fmt_ts(max(0.0, rel))}): вырезаю вместе с ответом стримера ({e - s:.0f} с)"
                )
        else:
            s = max(0.0, rel - 2.0)
            e = min(duration, rel + 12.0)
            if e - s > 0.3:
                cut_ranges.append((s, e))
                cut += 1
                notes.append(f"Донат{amount_note} (t={fmt_ts(max(0.0, rel))}): вырезаю ({e - s:.0f} с)")

    if not donations_rel:
        # донатов в чате нет, но в речи явно упоминаются — режем смысловые блоки с упоминанием
        for b in blocks:
            if any(b["start"] - 0.3 <= ks <= b["end"] + 0.3 for ks in keyword_starts):
                s = max(0.0, b["start"] - 1.2)
                e = min(duration, b["end"] + 1.2, b["start"] + 60.0)
                if e - s > 0.3:
                    cut_ranges.append((s, e))
                    cut += 1
        if cut:
            notes.append(f"Донаты в речи: вырезаю {cut} фрагм. вместе с ответами")

    stats = {"cut": cut, "kept": kept}
    return cut_ranges, notes, stats


# ---------------------------------------------------------------------------
# Обработка одного скачанного фрагмента
# ---------------------------------------------------------------------------
def process_media(
    job,
    settings: dict,
    raw_path,
    workdir,
    out_dir,
    index: int,
    ctx: dict,
    used_titles: set,
    pct_range: Tuple[float, float],
) -> dict:
    """Распознаёт, монтирует, цензурирует и сохраняет один клип."""
    _pause_point(job)
    raw_path = Path(raw_path)
    workdir = Path(workdir)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ctx = dict(ctx or {})
    long_mode = bool(ctx.get("long_mode"))
    a, b = pct_range

    def setp(frac_val: float, stage: Optional[str] = None) -> None:
        job.set_progress(_pct_between(a, b, frac_val), stage)

    def log(msg: str, level: str = "info") -> None:
        job.log(msg, level)

    info = editor.probe_media(raw_path)
    duration = float(info.get("duration") or 0)
    if duration <= 1.0:
        raise PipelineError("Скачанный фрагмент пустой или повреждён")

    pf = ProfanityFilter(str(settings.get("censor_extra_words") or ""))
    censor_enabled = bool(settings.get("censor_enabled", True))
    dmode = str(ctx.get("donation_mode") or settings.get("donation_mode") or "cut").lower()
    cut_pauses = bool(settings.get("cut_pauses", True)) and ctx.get("cut_pauses", True) is not False
    subtitles_enabled = bool(settings.get("subtitles_enabled", True))
    need_stt = censor_enabled or cut_pauses or dmode == "cut" or subtitles_enabled

    words: List[dict] = []
    transcript = ""
    cached_stt = ctx.get("cached_stt") if isinstance(ctx.get("cached_stt"), dict) else None
    if cached_stt and (need_stt or ctx.get("long_mode")):
        words = [
            w for w in (cached_stt.get("words") or [])
            if not is_noise_word(str(w.get("word", "")))
        ]
        transcript = strip_whisper_noise(str(cached_stt.get("transcript") or ""))
        log(f"Речь взята из черновика: слов {len(words)}")
    elif need_stt:
        stt_device = str(settings.get("stt_device") or "auto")
        use_gpu_stt = stt.gpu_enabled(stt_device)
        stt_stage = "Распознавание речи (GPU, Vulkan)" if use_gpu_stt else "Распознавание речи (Whisper, CPU)"
        setp(0.03, stt_stage)

        def stt_progress(frac_val: float, total: float = 0.0) -> None:
            setp(0.05 + 0.25 * float(frac_val), stt_stage)

        try:
            tr = stt.transcribe(
                raw_path,
                model_name=str(settings.get("stt_model") or "small"),
                language=str(settings.get("stt_language") or "ru"),
                progress_cb=stt_progress,
                device=stt_device,
                log=log,
                hotwords=stt.build_stt_prompt(
                    str(settings.get("stt_hotwords") or ""),
                    str(ctx.get("channel_display") or ctx.get("channel") or ""),
                    str(ctx.get("game") or ""),
                    str(ctx.get("source_title") or ""),
                ),
            )
            words = [
                w for w in (tr.get("words") or [])
                if not is_noise_word(str(w.get("word", "")))
            ]
            transcript = strip_whisper_noise(tr.get("text") or "")
            eng = tr.get("engine") or "cpu"
            eng_ru = {
                "gpu-vulkan": "GPU (Vulkan)",
                "cpu-fallback": "CPU (фолбэк с GPU)",
                "cpu": "CPU (faster-whisper)",
            }.get(eng, eng)
            log(f"Распознано слов: {len(words)} — {eng_ru}, {float(tr.get('elapsed') or 0):.1f} с")
        except stt.STTError as e:
            if censor_enabled:
                raise PipelineError(f"Не удалось распознать речь для цензуры мата: {e}") from e
            log(f"Распознавание речи недоступно: {e}", "warn")

    # --- отбраковка приветствия/старта стрима после распознавания речи ---
    guard = ctx.get("greeting_guard")
    if isinstance(guard, dict) and words:
        hit, ginfo = _greeting_speech_info(
            words,
            float(guard.get("shift") or 0.0),
            float(guard.get("start") or 0.0),
            float(guard.get("end") or 0.0),
            float(guard.get("duration") or 0.0),
        )
        if hit:
            raise GreetingWindowRejected(ginfo)

    # --- отбраковка музыкальной заставки/пустого окна в коротких VOD-клипах ---
    if not long_mode and str(ctx.get("source_type") or "") == "vod":
        low_hit, low_info = _low_speech_info(words, duration, transcript)
        if low_hit:
            raise LowSpeechRejected(low_info)

    _pause_point(job)
    # --- мат в исходном таймлайне ---
    prof_raw: List[Tuple[float, float]] = []
    prof_words: List[str] = []
    if censor_enabled:
        prof_raw = profane_intervals(words, pf)
        prof_words = [str(w.get("word", "")) for w in words if pf.word_matches(str(w.get("word", "")))]
        if prof_words:
            log(f"Найдено матерных слов: {len(prof_words)} → «{pf.mask(' '.join(prof_words))[:90]}»")
        else:
            log("Матерных слов в распознанной речи не найдено")

    setp(0.34, "Планирование монтажа")

    # --- что вырезаем: донаты (по смыслу — вместе с чтением и ответом стримера) ---
    remove_ranges: List[Tuple[float, float]] = []
    donation_stats: dict = {"mode": dmode, "cut": 0, "kept": 0, "cuts": [], "notes": []}
    if dmode == "cut":
        donations_rel = ctx.get("donations_rel")
        if donations_rel is not None:
            cut_ranges, notes, dstats = _plan_donation_cuts(
                words,
                donations_rel,
                duration,
                keep_interesting=bool(settings.get("donation_keep_interesting", True)),
            )
            remove_ranges.extend(cut_ranges)
            donation_stats.update({
                "cut": int(dstats.get("cut", 0)),
                "kept": int(dstats.get("kept", 0)),
                "cuts": [[round(a, 2), round(b, 2)] for a, b in cut_ranges],
                "notes": list(notes[:6]),
            })
            for note in notes:
                log(note, "info")
        else:
            # совместимость со старым вызовом: режем блоки речи с упоминанием донатов
            for s, e in speech_donation_ranges(words):
                s = max(0.0, float(s))
                e = min(duration, float(e))
                if e - s > 0.3:
                    remove_ranges.append((s, e))

    silence_ranges = []
    if cut_pauses and words:
        try:
            silence_ranges = audio_events.detect_silences(raw_path, log=log)
        except Exception as exc:  # noqa: BLE001
            log(f"Анализ тишины не удался ({exc}) — режу паузы по словам", "debug")
            silence_ranges = []
    keep = editor.build_keep_ranges(
        duration,
        words if cut_pauses else [],
        cut_pauses=cut_pauses,
        pause_min=float(settings.get("pause_min_sec") or 1.6),
        remove_ranges=remove_ranges,
        silences=silence_ranges,
    )
    long_trim = None
    draft_keep = ctx.get("draft_keep")
    if ctx.get("long_mode"):
        if isinstance(draft_keep, (list, tuple)) and len(draft_keep) == 2:
            try:
                ds = max(0.0, min(duration, float(draft_keep[0])))
                de = max(ds + 0.5, min(duration, float(draft_keep[1])))
                keep = [(ds, de)]
                long_trim = {
                    "draft_keep": True,
                    "start_trim": round(ds, 2),
                    "end_trim": round(duration - de, 2),
                }
                log(f"Границы из черновика: {fmt_ts(ds)}–{fmt_ts(de)} (таймлайн исходного фрагмента)")
            except (TypeError, ValueError):
                draft_keep = None
        elif isinstance(ctx.get("target_window"), (list, tuple)) and len(ctx.get("target_window")) == 2:
            try:
                tw0, tw1 = float(ctx["target_window"][0]), float(ctx["target_window"][1])
                keep, long_trim = _snap_keep_to_sentences(keep, words, duration, tw0, tw1, MIN_LONG_SECONDS)
            except (TypeError, ValueError):
                keep, long_trim = _trim_long_keep(keep, words, duration, MIN_LONG_SECONDS)
            if long_trim and (abs(long_trim.get("start_trim", 0.0)) > 0.5 or abs(long_trim.get("end_trim", 0.0)) > 0.5):
                log(
                    f"Смысловые границы: начало {long_trim.get('start_trim', 0):+.1f} с, "
                    f"конец {long_trim.get('end_trim', 0):+.1f} с "
                    f"(осталось {sum(e - s for s, e in keep):.1f} с)"
                )
        elif not draft_keep:
            keep, long_trim = _trim_long_keep(keep, words, duration, MIN_LONG_SECONDS)
            if long_trim and (long_trim["start_trim"] > 0.5 or long_trim["end_trim"] > 0.5):
                log(
                    f"Обрезка тишины/звуков игры: начало −{long_trim['start_trim']:.1f} с, "
                    f"конец −{long_trim['end_trim']:.1f} с "
                    f"(осталось {sum(e - s for s, e in keep):.1f} с)"
                )
    # --- длинные ролики: вырезаем рекламу, длинные паузы и «воду» внутри ---
    cleanup_info = None
    if ctx.get("long_mode") and settings.get("long_cleanup", True) and not draft_keep:
        try:
            try:
                cleanup_silences = audio_events.detect_silences(raw_path, log=log)
            except Exception as exc:  # noqa: BLE001
                log(f"Проверка тишины для чистки не удалась ({exc}) — паузы не режу", "debug")
                cleanup_silences = []
            cleaned_keep, cleanup_info = long_edits.plan_long_cleanup(
                words, keep, duration, min_final=MIN_LONG_SECONDS,
                silence_ranges=cleanup_silences,
            )
            if cleanup_info and cleanup_info.get("removed_sec", 0.0) > 0.5:
                keep = cleaned_keep
                log(
                    "Чистка длинного: реклама — {ads}, паузы — {silences}, вода — {filler}; "
                    "убрано {removed_sec:.1f} с".format(**cleanup_info)
                )
        except Exception as e:  # noqa: BLE001
            log(f"Чистка длинного не удалась: {e}", "debug")
            cleanup_info = None
    total_dur = sum(e - s for s, e in keep)
    if ctx.get("long_mode") and duration >= MIN_LONG_SECONDS - 0.5 and total_dur < MIN_LONG_SECONDS - 0.5:
        log(
            f"Длинный ролик после монтажа короче 8 минут ({total_dur:.1f} с) — "
            "сохраняю доступные фрагменты без обрезки границ",
            "warn",
        )
        fallback_keep = editor.build_keep_ranges(
            duration, [], cut_pauses=False, remove_ranges=remove_ranges,
        )
        if fallback_keep:
            keep = fallback_keep
        long_trim = None
        total_dur = sum(e - s for s, e in keep)
    elif ctx.get("long_mode") and duration < MIN_LONG_SECONDS - 0.5:
        log(f"Исходный фрагмент короче 8 минут ({duration:.1f} с) — ролик будет {total_dur:.1f} с", "warn")
    if len(keep) > 1 or total_dur < duration - 0.5:
        log(f"Монтаж: {len(keep)} фрагм., оставлено {total_dur:.1f} с из {duration:.1f} с")

    # --- таймкоды мата после склейки, слова в финальном таймлайне и главы ---
    mapped = audio_censor.remap_intervals(prof_raw, keep) if prof_raw else []
    mapped_words = shorts.remap_words(words, keep) if words else []
    chapters_list = chapters.build_chapters(
        mapped_words, total_dur, target_count=4,
        settings=settings if settings.get("chapters_ai", True) else None,
        log=log,
    ) if ctx.get("long_mode") else []
    reaction_zoom = bool(settings.get("reaction_zoom", False))
    energy_peaks = []
    if (ctx.get("long_mode") and mapped_words) or reaction_zoom:
        try:
            energy_peaks = audio_events.analyze_audio_energy(raw_path, keep=keep, log=log)
            if energy_peaks:
                log(f"Звук: найдено громких реакций — {len(energy_peaks)}")
        except Exception as exc:  # noqa: BLE001
            log(f"Анализ звука не удался: {exc}", "debug")
    highlights = long_edits.find_highlights(
        mapped_words, total_dur, energy_peaks=energy_peaks,
    ) if ctx.get("long_mode") else []
    zoom_times: Optional[List[float]] = None
    zoom_vertical = False
    if reaction_zoom:
        zoom_times = audio_events.zoom_times_from_peaks(energy_peaks, total_dur, limit=3) or None
        if not zoom_times and highlights:
            zoom_times = [
                float(h["time"]) for h in highlights[:3]
                if h.get("time") is not None and 0.0 <= float(h["time"]) <= total_dur
            ] or None
        zoom_vertical = True
        if zoom_times:
            log(f"Авто-зум на реакциях: {len(zoom_times)} момент(ов)")
    elif long_mode and settings.get("long_zoom", True) and highlights:
        zoom_times = [h["time"] for h in highlights]
        if zoom_times:
            log(f"Лёгкий зум на реакциях: {len(zoom_times)} момент(ов)")

    # --- автосубтитры (ASS, спокойный стиль) ---
    fmt_val = str(settings.get("format") or "source").lower()
    subs_info = None
    subs_path = None
    sub_style = str(settings.get("subtitles_style") or "calm").lower()
    if sub_style not in ("calm", "bold", "highlight", "pop"):
        sub_style = "calm"
    style_ru = {
        "calm": "спокойный", "bold": "крупный",
        "highlight": "подсветка слова", "pop": "анимированные слова (Shorts)",
    }.get(sub_style, sub_style)
    if subtitles_enabled:
        if words:
            try:
                raw_w = int(info.get("width") or 0)
                raw_h = int(info.get("height") or 0)
                if fmt_val == "vertical":
                    out_w, out_h = 1080, 1920
                else:
                    mh = int(settings.get("max_height") or 1080)
                    if raw_w > 0 and raw_h > mh:
                        out_w = int(round(raw_w * (mh / float(raw_h)) / 2.0) * 2)
                        out_h = mh
                    else:
                        out_w, out_h = raw_w, raw_h
                subs_path = workdir / "subs.ass"
                subs_info = subtitles.write_subtitle_file(
                    subs_path, words, keep,
                    pf=pf, mask=censor_enabled,
                    width=out_w or 1920, height=out_h or 1080,
                    font=str(settings.get("subtitles_font") or "Segoe UI"),
                    vertical=(fmt_val == "vertical"),
                    style=sub_style,
                )
                if subs_info:
                    log(f"Субтитры: {subs_info['cues']} реплик ({style_ru} стиль, шрифт {settings.get('subtitles_font') or 'Segoe UI'})")
            except Exception as e:  # noqa: BLE001
                log(f"Субтитры не созданы: {e}", "warn")
                subs_info = None
                subs_path = None
        else:
            log("Субтитры: нет распознанной речи — пропускаю", "debug")

    # --- заголовок (для длинных роликов — с определением темы) ---
    _pause_point(job)
    setp(0.45, "Генерация названия")
    wpm = round(len(words) / max(total_dur / 60.0, 0.05), 1) if words else 0.0
    context = {
        "channel": ctx.get("channel") or "",
        "channel_display": ctx.get("channel_display") or ctx.get("channel") or "Twitch",
        "game": ctx.get("game") or "",
        "kind": ctx.get("kind") or "chat",
        "reasons": ctx.get("reasons") or [],
        "top_phrase": ctx.get("top_phrase") or "",
        "top_words": ctx.get("top_words") or [],
        "chat_samples": ctx.get("chat_samples") or [],
        "transcript": transcript,
        "original_title": ctx.get("original_title") or "",
        "amount": ctx.get("amount") or "",
        "source_type": ctx.get("source_type") or "vod",
        "vod_time": ctx.get("vod_time") or "",
        "source_url": ctx.get("source_url") or "",
        "duration_minutes": round(total_dur / 60.0, 1),
        "words_count": len(words),
        "wpm": wpm,
        "chat_msgs": ctx.get("chat_msgs") or 0,
        "chat_users": ctx.get("chat_users") or 0,
    }
    topic = ""
    cancel_cb = lambda: bool(getattr(job, "cancelled", False))
    if long_mode:
        bundle = titles.generate_long_bundle(context, settings, pf, log, cancel_cb=cancel_cb)
        _pause_point(job)
        title = titles.ensure_unique_title(bundle["title"], used_titles)
        record_kind = bundle.get("long_kind") or "topic"
        topic = bundle.get("topic") or ""
        kind_ru = {"story": "история", "reaction": "реакция на видео", "topic": "обсуждение"}.get(record_kind, record_kind)
        log(f"Тема ролика: «{topic or '—'}» (тип: {kind_ru})")
    else:
        bundle = titles.generate_bundle(context, settings, pf, log, cancel_cb=cancel_cb)
        _pause_point(job)
        title = titles.ensure_unique_title(bundle["title"], used_titles)
        record_kind = ctx.get("kind") or "chat"

    override_title = str(ctx.get("override_title") or "").strip()
    if override_title:
        clean_override = titles.sanitize_title(override_title, pf, 88)
        if clean_override:
            title = titles.ensure_unique_title(clean_override, used_titles)
            bundle["title"] = title
    if ctx.get("override_description") is not None:
        bundle["description"] = str(ctx.get("override_description") or "").strip()

    # --- оригинальное YouTube-видео для реакций ---
    source_video = None
    if long_mode:
        setp(0.50, "Поиск оригинального видео")
        try:
            source_video = youtube_source.find_source_video(
                transcript=transcript,
                bundle=bundle,
                ctx=ctx,
                pf=pf,
                log=log,
            )
        except Exception as e:  # noqa: BLE001
            log(f"Поиск оригинального видео не удался: {e}", "debug")
            source_video = None
        if source_video:
            sv_title = str(source_video.get("title") or "").strip()
            sv_url = str(source_video.get("url") or "").strip()
            label = sv_title or sv_url
            if sv_title and sv_url:
                label += f" — {sv_url}"
            log(f"Оригинальное видео (YouTube): {label}")
            if record_kind == "reaction" and not override_title:
                refined = titles.refine_reaction_title(
                    title, source_video,
                    ctx.get("channel_display") or ctx.get("channel") or "",
                    pf,
                )
                if refined and refined != title:
                    title = titles.ensure_unique_title(refined, used_titles)
                    bundle["title"] = title
                    log(f"Заголовок уточнён по оригиналу: {title}")

    variant_candidates = list(ctx.get("override_title_variants") or bundle.get("title_variants") or [title])
    variants: List[str] = []
    for v in [title] + [str(x).strip() for x in variant_candidates if str(x).strip()]:
        if v.casefold() not in {x.casefold() for x in variants}:
            variants.append(v)
    bundle["title_variants"] = variants[:3]

    # --- рендер ---
    _pause_point(job)
    _ensure_not_cancelled(job)
    setp(0.55, "Монтаж и формат")
    edited_tmp = workdir / "edited.mp4"
    editor.render_keep_ranges(
        raw_path,
        keep,
        edited_tmp,
        fmt=str(settings.get("format") or "source"),
        vertical_mode=str(settings.get("vertical_mode") or "blur"),
        max_height=int(settings.get("max_height") or 1080),
        encoder=str(settings.get("encoder") or "auto"),
        subs_path=(subs_info["path"] if subs_info else None),
        log=log,
        zoom_times=zoom_times,
        zoom_vertical=zoom_vertical,
        cancel_cb=lambda: bool(getattr(job, "cancelled", False)),
    )
    _pause_point(job)
    final_path = _record_path(out_dir, index, title)

    # --- цензура звука / сохранение ---
    setp(0.82, "Цензура звука" if mapped else "Сохранение")
    if mapped and censor_enabled:
        audio_censor.censor_audio(
            edited_tmp,
            final_path,
            mapped,
            mode=str(settings.get("censor_mode") or "mute"),
            duration=total_dur,
            log=log,
        )
        log(f"Цензура: обработано интервалов — {len(mapped)} (режим {settings.get('censor_mode')})")
    else:
        shutil.copyfile(edited_tmp, final_path)

    # --- превью, метаданные, история ---
    _pause_point(job)
    thumb_path = final_path.with_suffix(".jpg")
    thumb_rel = ""
    if editor.make_thumbnail(final_path, thumb_path, at_sec=min(0.8, max(0.1, total_dur / 3.0))):
        thumb_rel = thumb_path.relative_to(OUTPUT_DIR).as_posix()
    try:
        final_info = editor.probe_media(final_path)
        final_dur = float(final_info.get("duration") or total_dur)
        final_w = int(final_info.get("width") or 0)
        final_h = int(final_info.get("height") or 0)
    except Exception:
        final_dur, final_w, final_h = total_dur, 0, 0

    # --- превью-обложка 1280×720 для длинных видео ---
    preview_rel = ""
    preview_variants: List[str] = []
    if long_mode and final_path.is_file():
        preview_path = final_path.with_name(final_path.stem + "_preview.jpg")
        preview_at = ctx.get("preview_at_sec")
        try:
            preview_at_val = float(preview_at) if preview_at is not None else None
        except (TypeError, ValueError):
            preview_at_val = None
        if preview_at_val is not None and preview_at_val <= 0:
            preview_at_val = None
        avoid_ranges = []
        if settings.get("cover_avoid_alerts", True):
            dons = ctx.get("donations_rel") or []
            if dons:
                raw_windows = []
                for d in dons:
                    try:
                        dt = float(d.get("t", 0.0))
                    except (TypeError, ValueError):
                        continue
                    raw_windows.append((max(0.0, dt - 2.0), min(duration, dt + 18.0)))
                if raw_windows:
                    avoid_ranges = audio_censor.remap_intervals(raw_windows, keep)
        preview_ok = thumbnails.make_long_preview(
            final_path, preview_path, title,
            channel=ctx.get("channel_display") or ctx.get("channel") or "",
            minutes=total_dur / 60.0,
            duration_sec=final_dur,
            at_sec=preview_at_val,
            log=log,
            avoid_ranges=avoid_ranges,
            cover_title=bundle.get("cover_title") or "",
            reaction_times=[float(h["time"]) for h in highlights if h.get("time") is not None],
            use_theme_art=bool(settings.get("cover_theme_images", True)),
            theme_game=str(ctx.get("game") or ""),
            theme_title=title,
        )
        if preview_ok:
            preview_rel = preview_path.relative_to(OUTPUT_DIR).as_posix()
            log(f"Превью 1280×720: {preview_rel}")
            if settings.get("cover_variants", True):
                try:
                    main_opt = preview_path.with_name(preview_path.stem + "_opt1.jpg")
                    shutil.copyfile(preview_path, main_opt)
                    opts = [main_opt]
                    for vi in (1, 2):
                        opt_path = preview_path.with_name(preview_path.stem + f"_opt{vi + 1}.jpg")
                        if thumbnails.make_long_preview(
                            final_path, opt_path, title,
                            channel=ctx.get("channel_display") or ctx.get("channel") or "",
                            minutes=total_dur / 60.0,
                            duration_sec=final_dur,
                            at_sec=preview_at_val,
                            log=log,
                            avoid_ranges=avoid_ranges,
                            cover_title=bundle.get("cover_title") or "",
                            reaction_times=[float(h["time"]) for h in highlights if h.get("time") is not None],
                            variant=vi,
                            use_theme_art=bool(settings.get("cover_theme_images", True)),
                            theme_game=str(ctx.get("game") or ""),
                            theme_title=title,
                        ):
                            opts.append(opt_path)
                    preview_variants = [p.relative_to(OUTPUT_DIR).as_posix() for p in opts]
                    log(f"Варианты обложки для A/B: {len(preview_variants)}")
                except Exception as e:  # noqa: BLE001
                    log(f"Варианты обложки не созданы: {e}", "debug")

    # --- вертикальные Shorts из лучших речевых моментов ---
    shorts_list: List[dict] = []
    make_shorts = bool(settings.get("make_shorts", True)) and not ctx.get("no_shorts")
    source_type = str(ctx.get("source_type") or "")
    can_shorts = long_mode or source_type in ("vod", "clip", "local")
    if can_shorts and make_shorts and final_path.is_file():
        setp(0.95, "Вертикальные Shorts")
        try:
            shorts_list = shorts.generate_shorts(
                job, settings, final_path, out_dir, title, mapped_words, pf,
                total_duration=final_dur,
                count=int(ctx.get("shorts_count") or (2 if long_mode else 1)),
                subtitles_enabled=subtitles_enabled,
                censor_enabled=censor_enabled,
                log=log,
            )
            if shorts_list:
                log(f"Вертикальные Shorts: {len(shorts_list)} шт.")
        except Exception as e:  # noqa: BLE001
            log(f"Вертикальные Shorts не созданы: {e}", "warn")
            shorts_list = []

    # --- смысловые подписи: метаданные MP4 + текстовый файл описания ---
    description_text = str(bundle.get("description") or "").strip()
    hashtags = [str(t) for t in (bundle.get("hashtags") or [])]
    channel_display = ctx.get("channel_display") or ctx.get("channel") or ""
    chapters_text = chapters.format_chapters(chapters_list)
    highlights_text = ""
    if highlights:
        highlights_text = "Ключевые моменты:\n" + "\n".join(
            f"{fmt_ts(h['time'])} — {h['text']}" for h in highlights[:4]
        )
    description_file_text = description_text + ("\n\n" + chapters_text if chapters_text else "")
    if highlights_text:
        description_file_text += "\n\n" + highlights_text
    meta_ok = _embed_video_metadata(
        final_path, title, description_text, hashtags, channel_display, log=log,
    )
    description_rel = ""
    desc_path = _write_description_file(
        final_path, title, description_file_text, hashtags,
        channel=channel_display,
        source_url=ctx.get("source_url") or "",
        vod_time=ctx.get("vod_time") or "",
        source_video=source_video,
    )
    if desc_path is not None:
        description_rel = desc_path.relative_to(OUTPUT_DIR).as_posix()
        log(f"Подпись по смыслу сохранена: {desc_path.name}")
    elif meta_ok:
        log("Метаданные видео записаны (title/description/теги)", "debug")

    now_iso = datetime.now().astimezone().isoformat(timespec="seconds")
    selection_features = _selection_features(mapped_words, total_dur, ctx)
    record = {
        "id": uuid.uuid4().hex[:10],
        "created_at": now_iso,
        "mode": ctx.get("source_type") or "vod",
        "channel": ctx.get("channel") or "",
        "channel_display": ctx.get("channel_display") or ctx.get("channel") or "",
        "game": ctx.get("game") or "",
        "source_title": ctx.get("source_title") or "",
        "source_url": ctx.get("source_url") or "",
        "title": title,
        "title_variants": list(bundle.get("title_variants") or [title]),
        "cover_title": bundle.get("cover_title") or "",
        "chapters": chapters_list,
        "highlights": highlights,
        "features": selection_features,
        "shorts": shorts_list,
        "description": bundle.get("description") or "",
        "hashtags": bundle.get("hashtags") or [],
        "source_video": source_video,
        "kind": record_kind,
        "topic": topic,
        "score": ctx.get("score"),
        "reasons": ctx.get("reasons") or [],
        "file": final_path.relative_to(OUTPUT_DIR).as_posix(),
        "thumbnail": thumb_rel,
        "preview": preview_rel,
        "preview_variants": preview_variants,
        "description_file": description_rel,
        "metadata_embedded": bool(meta_ok),
        "duration": round(final_dur, 2),
        "width": final_w,
        "height": final_h,
        "size_bytes": final_path.stat().st_size,
        "vod_time": ctx.get("vod_time") or "",
        "title_source": "manual" if override_title else (bundle.get("source") or "fallback"),
        "censor": {
            "enabled": censor_enabled,
            "mode": settings.get("censor_mode"),
            "profane_words": len(prof_words),
            "intervals": len(mapped),
            "masked_words": pf.mask(" ".join(prof_words))[:200],
            "title_masked": bool(censor_enabled and bundle.get("title") != title and pf.contains(bundle.get("title") or "")),
        },
        "montage": {
            "cut_pauses": cut_pauses,
            "keep_ranges": len(keep),
            "donations_cut": bool(dmode == "cut" and remove_ranges),
            "duration_before": round(duration, 2),
        },
        "donations": donation_stats,
        "format": settings.get("format") or "source",
        "subtitles": {
            "enabled": subtitles_enabled,
            "burned": bool(subs_info),
            "cues": int(subs_info["cues"]) if subs_info else 0,
            "font": settings.get("subtitles_font") or "Segoe UI",
            "style": sub_style,
        },
        "long": (
            {"topic": topic, "wpm": wpm, "words": len(words), "trim": long_trim, "cleanup": cleanup_info}
            if long_mode else None
        ),
    }

    meta = {
        "record": record,
        "topic": topic,
        "preview": preview_rel,
        "transcript_masked": pf.mask(transcript)[:4000],
        "words_count": len(words),
        # Реальные пословные таймкоды финального ролика — для эталона качества и обучения.
        "words": [
            {"start": round(float(w.get("start", 0.0) or 0.0), 3),
             "end": round(float(w.get("end", w.get("start", 0.0)) or 0.0), 3),
             "word": str(w.get("word") or "")}
            for w in (mapped_words or [])[:25000]
        ],
        "keep_ranges": keep,
        "profanity_intervals_source": prof_raw,
        "profanity_intervals_final": mapped,
        "chat_samples": ctx.get("chat_samples") or [],
        "chapters": chapters_list,
        "highlights": highlights,
        "features": selection_features,
        "shorts": shorts_list,
        "generated_at": now_iso,
    }
    try:
        final_path.with_suffix(".json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass

    add_history(record)
    setp(1.0, f"Готово: {title}")
    log(f"Клип сохранён: {final_path.relative_to(OUTPUT_DIR).as_posix()} ({fmt_ts(final_dur)})", "success")
    return record


# ---------------------------------------------------------------------------
# Режим «Клипы канала»
# ---------------------------------------------------------------------------
def _process_clip_items(job, settings: dict, clips: List[dict], login: str, display: str) -> List[dict]:
    log = job.log
    results: List[dict] = []
    errors: List[str] = []
    used_titles: set = set()
    n = len(clips)
    for i, clip in enumerate(clips):
        if job.cancelled:
            break
        base_pct = 8 + (i / max(1, n)) * 88
        span = 88.0 / max(1, n)
        job.set_progress(base_pct, f"Клип {i + 1}/{n}: скачивание")
        log(f"[{i + 1}/{n}] «{clip.get('title') or 'клип'}» — {clip.get('view_count', 0)} просмотров")
        wd = _workdir(f"clip_{i + 1}")
        try:
            raw = editor.download_clip(
                clip["url"], wd,
                max_height=int(settings.get("max_height") or 1080),
                log=log,
                cancel_cb=lambda: bool(job.cancelled),
            )
            created = (clip.get("created_at") or "")[:10] or datetime.now().strftime("%Y-%m-%d")
            out_dir = OUTPUT_DIR / (login or "clips") / "clips" / created
            ctx = {
                "source_type": "clip",
                "channel": login,
                "channel_display": display,
                "game": clip.get("game") or "",
                "source_title": clip.get("title") or "",
                "source_url": clip.get("url") or "",
                "kind": "clip",
                "reasons": [f"клип Twitch, {clip.get('view_count', 0)} просмотров", "выбран зрителями канала"],
                "top_phrase": "",
                "original_title": clip.get("title") or "",
                "donation_mode": "keep",
                # готовый клип уже короткий и смонтирован зрителями — паузы не режем
                "cut_pauses": False,
                "score": clip.get("view_count"),
            }
            rec = process_media(job, settings, raw, wd, out_dir, i + 1, ctx, used_titles, (base_pct, base_pct + span))
            results.append(rec)
        except PipelineError:
            raise
        except Exception as e:  # noqa: BLE001
            errors.append(f"«{clip.get('title') or 'клип'}»: {e}")
            log(f"Клип «{clip.get('title') or 'клип'}» пропущен: {e}", "error")
        finally:
            _cleanup(wd)
    if not results and errors:
        raise PipelineError("Не удалось обработать ни один клип. Первая ошибка: " + errors[0])
    return results


def _run_channel_clips(job, settings: dict, gql: TwitchGQL, login: str, period: str) -> List[dict]:
    log = job.log
    count = int(settings.get("clip_count") or 5)
    period = (period or "week").lower()
    job.set_progress(4, "Получение данных канала")
    user = gql.get_user(login, with_stream=True)
    display = user.get("displayName") or login
    login = (user.get("login") or login).lower()
    stream = user.get("stream")
    if stream:
        log(f"Канал {display} сейчас в эфире: «{stream.get('title') or ''}» ({stream.get('viewers') or 0} зрителей)")
    else:
        log(f"Канал {display}: не в эфире")
    job.set_progress(6, "Поиск клипов канала")
    log(f"Ищу клипы канала {display} ({PERIOD_RU.get(period, period)})")
    clips_all = gql.get_clips(login, period=period, first=min(100, max(30, count * 4)))
    if not clips_all:
        raise PipelineError(
            f"У канала {display} нет клипов {PERIOD_RU.get(period, 'за выбранный период')}. "
            "Попробуйте другой период или режим «Хайлайты из VOD»."
        )
    clips = clips_all[:count]
    log(f"Найдено клипов: {len(clips_all)}, беру топ-{len(clips)} по просмотрам")
    return _process_clip_items(job, settings, clips, login, display)


def _run_url_clip(job, settings: dict, gql: TwitchGQL, slug: str, target: str) -> List[dict]:
    log = job.log
    m = re.search(r"twitch\.tv/([A-Za-z0-9_]+)/clip/", target or "", re.IGNORECASE)
    login = (m.group(1).lower() if m else "")
    job.set_progress(4, "Получение данных клипа")
    meta = gql.get_clip_meta(slug)
    if not meta:
        meta = {
            "id": "", "slug": slug, "url": f"https://clips.twitch.tv/{slug}",
            "title": "Клип Twitch", "view_count": 0, "duration": 0.0, "created_at": "",
            "thumbnail_url": "",
        }
    login = (meta.get("broadcaster_login") or login or "").lower()
    display = meta.get("broadcaster_name") or login or "Twitch"
    log(f"Клип: «{meta.get('title') or slug}»" + (f" • {display}" if display else ""))
    return _process_clip_items(job, settings, [meta], login, display)


# ---------------------------------------------------------------------------
# Общие шаги для VOD: метаданные и загрузка чата
# ---------------------------------------------------------------------------
def _resolve_vod_meta(job, gql: TwitchGQL, login: Optional[str], video_id: Optional[str]) -> dict:
    """Находит VOD (последний у канала или по ID) и возвращает его метаданные."""
    log = job.log
    if not video_id:
        if not login:
            raise PipelineError("Не указан канал или ссылка на VOD")
        job.set_progress(4, "Поиск последнего VOD")
        videos = gql.get_videos(login, first=5)
        if not videos:
            raise PipelineError(
                f"У канала {login} нет сохранённых VOD. Попробуйте режим «Лучшие клипы канала»."
            )
        latest = videos[0]
        video_id = latest["id"]
        log(f"Последний VOD: «{latest.get('title')}» ({fmt_ts(latest.get('length_seconds') or 0)})")
    job.set_progress(6, "Метаданные VOD")
    meta = gql.get_video(video_id)
    duration = float(meta.get("length_seconds") or 0)
    if duration <= 0:
        raise PipelineError("Не удалось определить длительность VOD")
    creator_login = meta.get("creator_login") or login or ""
    creator_name = meta.get("creator_name") or creator_login or "Twitch"
    game = meta.get("game") or ""
    source_title = meta.get("title") or f"VOD {video_id}"
    out = {
        "video_id": str(video_id),
        "duration": duration,
        "creator_login": creator_login,
        "creator_name": creator_name,
        "game": game,
        "source_title": source_title,
        "source_url": f"https://www.twitch.tv/videos/{video_id}",
        "created_at": meta.get("created_at") or "",
    }
    log(f"VOD «{source_title}» • {creator_name} • {fmt_ts(duration)}" + (f" • {game}" if game else ""))
    return out


def _fetch_chat(
    job, settings: dict, gql: TwitchGQL, video_id: str, duration: float,
    pct_from: float = 9.0, pct_to: float = 34.0,
) -> List[dict]:
    """Загружает чат-реплей VOD с обновлением прогресса."""
    log = job.log
    analysis_hours = float(settings.get("analysis_hours") or 0)
    start_offset = max(0.0, duration - analysis_hours * 3600.0) if analysis_hours > 0 else 0.0
    if start_offset > 0:
        log(f"Анализирую последние {analysis_hours:g} ч чата (с {fmt_ts(start_offset)})")
    job.set_progress(pct_from, "Загрузка чат-реплея")
    max_messages = int(settings.get("max_messages") or 60000)

    def chat_progress(n_msgs: int, offset: int) -> None:
        frac = min(1.0, n_msgs / max(1.0, float(max_messages)))
        job.set_progress(pct_from + (pct_to - pct_from) * frac, f"Загрузка чата: {n_msgs} сообщений, {fmt_ts(offset)}")

    messages = gql.get_chat_messages(
        video_id, duration,
        start_offset=start_offset, max_messages=max_messages,
        progress_cb=chat_progress, cancel_cb=lambda: job.cancelled,
    )
    log(f"Загружено сообщений чата: {len(messages)}")
    return messages


def _audio_prescan_vod(job, settings: dict, video_id: str, duration: float, log) -> List[dict]:
    """Предварительный анализ громкости VOD с кэшем по video_id/длительности."""
    if not settings.get("audio_prescan", True):
        return []
    max_min = float(settings.get("audio_prescan_max_minutes") or 0.0)
    if max_min > 0 and float(duration) > max_min * 60.0:
        log(f"Аудио-анализ VOD пропущен: длительность больше {max_min:g} мин (настройка audio_prescan_max_minutes)", "debug")
        return []
    cache_dir = CACHE_DIR / "audio_prescan"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"{video_id}_{int(round(float(duration or 0)))}.json"
    try:
        if cache_file.is_file():
            peaks = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(peaks, list):
                log(f"Звук VOD взят из кэша: реакций — {len(peaks)}", "debug")
                return peaks
    except Exception:
        pass
    wd = _workdir(f"audio_{video_id}")
    try:
        job.set_progress(35, "Анализ громкости звука VOD")
        path = editor.download_vod_audio(
            video_id, wd,
            timeout=min(1800, max(180, int(float(duration or 0) / 2.0))),
            log=log, cancel_cb=lambda: bool(job.cancelled),
        )
        if not path:
            return []
        peaks = audio_events.analyze_audio_energy(path, log=log)
        try:
            cache_file.write_text(json.dumps(peaks, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
        log(f"Звук VOD: найдено громких реакций — {len(peaks)}")
        return peaks
    except Exception as e:  # noqa: BLE001
        if job.cancelled:
            raise JobCancelled("Задача отменена пользователем") from e
        log(f"Предварительный анализ звука VOD не удался: {e} — работаю по чату", "warn")
        return []
    finally:
        _cleanup(wd)


# ---------------------------------------------------------------------------
# Режим «Хайлайты из VOD»
# ---------------------------------------------------------------------------
def _run_vod(
    job,
    settings: dict,
    gql: TwitchGQL,
    login: Optional[str] = None,
    video_id: Optional[str] = None,
    selected_window: Optional[Sequence[float]] = None,
) -> List[dict]:
    log = job.log
    count = int(settings.get("clip_count") or 5)
    meta = _resolve_vod_meta(job, gql, login, video_id)
    video_id = meta["video_id"]
    duration = meta["duration"]
    creator_login = meta["creator_login"]
    creator_name = meta["creator_name"]
    game = meta["game"]
    source_title = meta["source_title"]
    source_url = meta["source_url"]

    messages = _fetch_chat(job, settings, gql, video_id, duration, 9.0, 34.0)
    if job.cancelled:
        return []

    audio_peaks = _audio_prescan_vod(job, settings, video_id, duration, log)
    job.set_progress(36, "Анализ чата и звука, поиск моментов")
    analysis = analyze_chat(
        messages,
        duration,
        options={
            "clip_count": count,
            "clip_min_sec": settings.get("clip_min_sec"),
            "clip_max_sec": settings.get("clip_max_sec"),
            "donation_mode": settings.get("donation_mode"),
            "keep_interesting": bool(settings.get("donation_keep_interesting", True)),
            "donation_window_before": 4.0,
            "donation_window_after": 14.0,
            "audio_peaks": audio_peaks,
        },
    )
    for warning in analysis.get("warnings") or []:
        log(warning, "warn")
    donations = analysis.get("donations") or []
    moments = analysis.get("moments") or []
    stats = analysis.get("stats") or {}
    log(
        f"Чат: {stats.get('messages', 0)} сообщений, донат-событий: {len(donations)}, "
        f"найдено моментов: {len(moments)} (порог {stats.get('threshold', '-')})"
    )
    if selected_window:
        try:
            sw0, sw1 = float(selected_window[0]), float(selected_window[1])
            sw0 = max(0.0, min(duration - 1.0, sw0))
            sw1 = max(sw0 + 5.0, min(duration, sw1))
            moments = [{
                "start": round(sw0, 2), "end": round(sw1, 2), "score": None,
                "reasons": ["Выбрано вручную по списку кандидатов"],
                "top_phrase": "", "top_words": [], "msgs": 0, "unique_users": 0,
            }]
            log(f"Выбранный вручную момент: {fmt_ts(sw0)}–{fmt_ts(sw1)}")
        except (TypeError, ValueError, IndexError):
            pass
    if settings.get("donation_mode") == "cut" and donations:
        interesting_n = sum(1 for d in donations if d.get("interesting"))
        if settings.get("donation_keep_interesting", True):
            log(
                f"Режим донатов: «вырезать» вместе с ответом стримера; "
                f"супер-интересных по реакции чата: {interesting_n} — останутся, если ответ содержательный"
            )
        else:
            log("Режим донатов: «вырезать» — события донатов будут исключены из нарезок")
    elif settings.get("donation_mode") == "separate" and donations:
        log(f"Режим донатов: «отдельными клипами» — {len(donations)} событий")
    if not moments:
        raise PipelineError(
            "Не удалось найти хайповые моменты в чате этого VOD. "
            "Попробуйте другой VOD, увеличьте число клипов или используйте готовые клипы канала."
        )

    moments = moments[:count]
    n = len(moments)
    times = [m["t"] for m in messages]
    results: List[dict] = []
    errors: List[str] = []
    used_titles: set = set()
    greeting_skipped = 0
    low_speech_skipped = 0

    for i, moment in enumerate(moments):
        if job.cancelled:
            break
        base_pct = 40 + (i / n) * 56
        span = 56.0 / n
        start = float(moment["start"])
        end = float(moment["end"])
        job.set_progress(base_pct, f"Момент {i + 1}/{n}: скачивание фрагмента")
        reasons_txt = " • ".join(moment.get("reasons") or [])
        log(f"[{i + 1}/{n}] {fmt_ts(start)}–{fmt_ts(end)} (счёт {moment.get('score')}): {reasons_txt}")
        wd = _workdir(f"vod_{video_id}_{i + 1}")
        try:
            raw = editor.download_vod_section(
                video_id, start, end, wd,
                max_height=int(settings.get("max_height") or 1080),
                log=log,
                cache_limit_gb=float(settings.get("vod_cache_limit_gb") or 0.0),
                cancel_cb=lambda: bool(job.cancelled),
            )
            raw_info = editor.probe_media(raw)
            raw_dur = float(raw_info.get("duration") or (end - start))

            related_dons = [
                d for d in (analysis.get("donations") or [])
                if float(d.get("t", 0.0)) - 2.0 <= end and float(d.get("t", 0.0)) + 75.0 >= start
            ]
            donations_rel = [
                {
                    "t": round(float(d.get("t", 0.0)) - start, 2),
                    "interesting": bool(d.get("interesting")),
                    "interest_score": d.get("interest_score"),
                    "reaction_ratio": d.get("reaction_ratio"),
                    "amount": d.get("amount") or "",
                    "user": d.get("user") or "",
                    "text": (d.get("text") or "")[:140],
                }
                for d in related_dons
            ]
            amount = ""
            for d in related_dons:
                if d.get("amount"):
                    amount = str(d["amount"])
                    break

            ctx = {
                "source_type": "vod",
                "channel": creator_login,
                "channel_display": creator_name,
                "game": game,
                "source_title": source_title,
                "source_url": source_url,
                "kind": moment.get("kind") or "chat",
                "reasons": moment.get("reasons") or [],
                "top_phrase": moment.get("top_phrase") or "",
                "top_words": moment.get("top_words") or [],
                "chat_samples": _chat_samples(messages, times, start, end),
                "original_title": source_title,
                "amount": amount,
                "donations_rel": donations_rel,
                "score": moment.get("score"),
                "vod_time": f"{fmt_ts(start)}–{fmt_ts(end)}",
                "greeting_guard": {
                    "shift": 0.0,
                    "start": start,
                    "end": end,
                    "duration": duration,
                },
            }
            date_part = (meta.get("created_at") or "")[:10] or "video"
            out_dir = OUTPUT_DIR / (creator_login or "vod") / "vod" / f"{video_id}_{date_part}"
            rec = process_media(job, settings, raw, wd, out_dir, i + 1, ctx, used_titles, (base_pct, base_pct + span))
            results.append(rec)
        except GreetingWindowRejected:
            greeting_skipped += 1
            log(
                f"Момент {i + 1} ({fmt_ts(start)}) пропущен: речь похожа на приветствие в начале стрима",
                "warn",
            )
        except LowSpeechRejected as low_exc:
            low_speech_skipped += 1
            log(
                f"Момент {i + 1} ({fmt_ts(start)}) пропущен: в окне почти нет речи "
                f"(музыка/заставка; {low_exc.args[0] if low_exc.args else ''})",
                "warn",
            )
        except PipelineError:
            raise
        except Exception as e:  # noqa: BLE001
            if getattr(job, "cancelled", False):
                raise JobCancelled("Задача отменена пользователем") from e
            errors.append(f"момент {fmt_ts(start)}: {e}")
            log(f"Момент {i + 1} ({fmt_ts(start)}) пропущен: {e}", "error")
        finally:
            _cleanup(wd)

    if low_speech_skipped:
        log(
            f"Пропущено музыкальных/пустых моментов: {low_speech_skipped}. "
            f"Клипов создано: {len(results)} из {n}.",
            "warn" if len(results) < n else "info",
        )
    if not results and errors:
        raise PipelineError("Не удалось обработать ни один момент. Первая ошибка: " + errors[0])
    if not results and greeting_skipped:
        raise PipelineError(
            "Все найденные моменты оказались приветствием/началом стрима — "
            "попробуйте другой VOD или увеличьте число клипов."
        )
    if not results and low_speech_skipped:
        raise PipelineError(
            "Все найденные моменты оказались музыкальной заставкой или почти без речи — "
            "попробуйте другой VOD или увеличивайте длину клипа."
        )
    return results


# ---------------------------------------------------------------------------
# Режим «Длинные видео»: истории, реакции на видео, обсуждения (3–90 минут,
# при long_minutes=0 длина подбирается автоматически по активности чата)
# ---------------------------------------------------------------------------
def _run_long(
    job,
    settings: dict,
    gql: TwitchGQL,
    login: Optional[str] = None,
    video_id: Optional[str] = None,
) -> List[dict]:
    log = job.log
    long_count = int(settings.get("long_count") or 0)
    long_minutes = float(settings.get("long_minutes") or 0)
    meta = _resolve_vod_meta(job, gql, login, video_id)
    video_id = meta["video_id"]
    duration = meta["duration"]
    creator_login = meta["creator_login"]
    creator_name = meta["creator_name"]
    game = meta["game"]
    source_title = meta["source_title"]
    source_url = meta["source_url"]

    messages = _fetch_chat(job, settings, gql, video_id, duration, 8.0, 30.0)
    if job.cancelled:
        return []

    audio_peaks = _audio_prescan_vod(job, settings, video_id, duration, log)
    job.set_progress(32, "Поиск длинных тем в чате и звуке")
    count_txt = "авто" if long_count <= 0 else str(long_count)
    if long_minutes <= 0:
        log(f"Ищу длинные окна: авто-длительность (8–60 мин), количество роликов: {count_txt}")
    else:
        log(f"Ищу длинные окна (~{long_minutes:g} мин), количество роликов: {count_txt}")
    analysis = find_long_windows(
        messages, duration,
        options={
            "long_minutes": long_minutes,
            "long_count": long_count,
            "donation_mode": settings.get("donation_mode"),
            "keep_interesting": bool(settings.get("donation_keep_interesting", True)),
            "audio_peaks": audio_peaks,
        },
    )
    for warning in analysis.get("warnings") or []:
        log(warning, "warn")
    moments = analysis.get("moments") or []
    stats = analysis.get("stats") or {}
    if stats.get("auto"):
        log(f"Авто-длина: выбрано окно ~{float(stats.get('target_minutes') or 0):g} мин")
    if stats.get("auto_count"):
        log(f"Авто-количество: выбрано роликов — {len(moments)}")
    log(f"Найдено длинных окон: {len(moments)} (сообщений в чате: {stats.get('messages', 0)})")
    if not moments:
        raise PipelineError(
            "Не удалось подобрать длинные окна по чату этого VOD. "
            "Попробуйте увеличить глубину анализа или выбрать другой VOD."
        )

    if long_count > 0:
        moments = moments[:long_count]
    n = len(moments)
    times = [m["t"] for m in messages]
    results: List[dict] = []
    errors: List[str] = []
    used_titles: set = set()
    greeting_skipped = 0

    for i, moment in enumerate(moments):
        if job.cancelled:
            break
        base_pct = 34 + (i / n) * 64
        span = 64.0 / n
        start = float(moment["start"])
        end = float(moment["end"])
        job.set_progress(base_pct, f"Ролик {i + 1}/{n}: скачивание ({fmt_ts(start)}–{fmt_ts(end)})")
        reasons_txt = " • ".join(moment.get("reasons") or [])
        log(
            f"[{i + 1}/{n}] Длинный фрагмент {fmt_ts(start)}–{fmt_ts(end)} "
            f"(~{(end - start) / 60.0:.1f} мин), счёт {moment.get('score')}: {reasons_txt}"
        )
        wd = _workdir(f"long_{video_id}_{i + 1}")
        try:
            # небольшой запас до/после окна, чтобы начало и конец попали на границы фраз
            pad_pre = 10.0
            pad_post = 10.0
            dl_start = max(0.0, start - pad_pre)
            dl_end = min(duration, end + pad_post)
            shift = start - dl_start
            dl_timeout = max(1200, int((dl_end - dl_start) * 4))
            raw = editor.download_vod_section(
                video_id, dl_start, dl_end, wd,
                max_height=int(settings.get("max_height") or 1080),
                timeout=dl_timeout, log=log,
                cache_limit_gb=float(settings.get("vod_cache_limit_gb") or 0.0),
                cancel_cb=lambda: bool(job.cancelled),
            )
            raw_info = editor.probe_media(raw)
            raw_dur = float(raw_info.get("duration") or (dl_end - dl_start))

            related_dons = [
                d for d in (analysis.get("donations") or [])
                if float(d.get("t", 0.0)) - 2.0 <= end and float(d.get("t", 0.0)) + 75.0 >= start
            ]
            donations_rel = [
                {
                    "t": round(float(d.get("t", 0.0)) - start + shift, 2),
                    "interesting": bool(d.get("interesting")),
                    "interest_score": d.get("interest_score"),
                    "reaction_ratio": d.get("reaction_ratio"),
                    "amount": d.get("amount") or "",
                    "user": d.get("user") or "",
                    "text": (d.get("text") or "")[:140],
                }
                for d in related_dons
            ]
            amount = ""
            for d in related_dons:
                if d.get("amount"):
                    amount = str(d["amount"])
                    break

            ctx = {
                "source_type": "long",
                "channel": creator_login,
                "channel_display": creator_name,
                "game": game,
                "source_title": source_title,
                "source_url": source_url,
                "kind": "long",
                "long_mode": True,
                # длинный ролик не режем по паузам — сохраняем связность рассказа
                "cut_pauses": False,
                "reasons": moment.get("reasons") or [],
                "top_phrase": moment.get("top_phrase") or "",
                "top_words": moment.get("top_words") or [],
                "chat_samples": _chat_samples(messages, times, start, end),
                "youtube_links": youtube_source.scan_chat_youtube_links(messages, start, end),
                "chat_hints": youtube_source.collect_chat_hints(messages, start, end),
                "original_title": source_title,
                "amount": amount,
                "donations_rel": donations_rel,
                "score": moment.get("score"),
                "vod_time": f"{fmt_ts(start)}–{fmt_ts(end)}",
                "chat_msgs": moment.get("msgs") or 0,
                "chat_users": moment.get("unique_users") or 0,
                "target_window": (shift, shift + (end - start)),
                "window_shift": shift,
                "shorts_count": 2,
                "greeting_guard": {
                    "shift": shift,
                    "start": start,
                    "end": end,
                    "duration": duration,
                },
            }
            date_part = (meta.get("created_at") or "")[:10] or "video"
            out_dir = OUTPUT_DIR / (creator_login or "vod") / "long" / f"{video_id}_{date_part}"
            rec = process_media(job, settings, raw, wd, out_dir, i + 1, ctx, used_titles, (base_pct, base_pct + span))
            results.append(rec)
        except GreetingWindowRejected:
            greeting_skipped += 1
            log(
                f"Ролик {i + 1} ({fmt_ts(start)}) пропущен: речь похожа на приветствие в начале стрима",
                "warn",
            )
        except PipelineError:
            raise
        except Exception as e:  # noqa: BLE001
            errors.append(f"фрагмент {fmt_ts(start)}: {e}")
            log(f"Ролик {i + 1} ({fmt_ts(start)}) пропущен: {e}", "error")
        finally:
            _cleanup(wd)

    if not results and errors:
        raise PipelineError("Не удалось обработать ни один длинный фрагмент. Первая ошибка: " + errors[0])
    if not results and greeting_skipped:
        raise PipelineError(
            "Все найденные длинные окна оказались приветствием/началом стрима — попробуйте другой VOD."
        )
    return results


def _run_long_draft(
    job,
    settings: dict,
    gql: TwitchGQL,
    login: Optional[str] = None,
    video_id: Optional[str] = None,
) -> List[dict]:
    """Черновик длинных роликов: скачивает окна, распознаёт речь и отдаёт план на правку без рендера."""
    log = job.log
    long_count = int(settings.get("long_count") or 0)
    long_minutes = float(settings.get("long_minutes") or 0)
    meta = _resolve_vod_meta(job, gql, login, video_id)
    video_id = meta["video_id"]
    duration = meta["duration"]
    creator_login = meta["creator_login"]
    creator_name = meta["creator_name"]
    game = meta["game"]
    source_title = meta["source_title"]
    source_url = meta["source_url"]

    messages = _fetch_chat(job, settings, gql, video_id, duration, 8.0, 30.0)
    if job.cancelled:
        return []
    audio_peaks = _audio_prescan_vod(job, settings, video_id, duration, log)
    job.set_progress(30, "Поиск длинных тем в чате и звуке")
    analysis = find_long_windows(
        messages, duration,
        options={
            "long_minutes": long_minutes,
            "long_count": long_count,
            "donation_mode": settings.get("donation_mode"),
            "keep_interesting": bool(settings.get("donation_keep_interesting", True)),
            "audio_peaks": audio_peaks,
        },
    )
    for warning in analysis.get("warnings") or []:
        log(warning, "warn")
    moments = analysis.get("moments") or []
    if not moments:
        raise PipelineError(
            "Не удалось подобрать длинные окна по чату этого VOD. "
            "Попробуйте увеличить глубину анализа или выбрать другой VOD."
        )
    if long_count > 0:
        moments = moments[:long_count]
    n = len(moments)
    times = [m["t"] for m in messages]
    pf = ProfanityFilter(str(settings.get("censor_extra_words") or ""))
    drafts_root = DATA_DIR / "drafts"
    drafts_root.mkdir(parents=True, exist_ok=True)
    date_part = (meta.get("created_at") or "")[:10] or "video"
    results: List[dict] = []
    errors: List[str] = []
    greeting_skipped = 0
    for i, moment in enumerate(moments):
        if job.cancelled:
            break
        start = float(moment["start"])
        end = float(moment["end"])
        base_pct = 32 + (i / max(1, n)) * 64
        span = 64.0 / max(1, n)
        lvl = lambda frac, st: job.set_progress(_pct_between(base_pct, base_pct + span, frac), st)
        log(f"[{i + 1}/{n}] Черновик {fmt_ts(start)}–{fmt_ts(end)}")
        draft_id = uuid.uuid4().hex[:12]
        dd = drafts_root / draft_id
        dd.mkdir(parents=True, exist_ok=True)
        try:
            lvl(0.02, f"Черновик {i + 1}/{n}: скачивание фрагмента")
            dl_start = max(0.0, start - 10.0)
            dl_end = min(duration, end + 10.0)
            shift = start - dl_start
            dl_timeout = max(1200, int((dl_end - dl_start) * 4))
            raw = editor.download_vod_section(
                video_id, dl_start, dl_end, dd,
                max_height=int(settings.get("max_height") or 1080),
                timeout=dl_timeout, log=log,
                cache_limit_gb=float(settings.get("vod_cache_limit_gb") or 0.0),
                cancel_cb=lambda: bool(job.cancelled),
            )
            raw_info = editor.probe_media(raw)
            raw_dur = float(raw_info.get("duration") or (dl_end - dl_start))
            lvl(0.25, f"Черновик {i + 1}/{n}: распознавание речи")
            tr = stt.transcribe(
                raw,
                model_name=str(settings.get("stt_model") or "small"),
                language=str(settings.get("stt_language") or "ru"),
                progress_cb=lambda frac, total=0: lvl(0.25 + 0.35 * float(frac), f"Черновик {i + 1}/{n}: распознавание речи"),
                device=str(settings.get("stt_device") or "auto"),
                log=log,
                hotwords=stt.build_stt_prompt(
                    str(settings.get("stt_hotwords") or ""),
                    str(creator_name or ""), str(game or ""), str(source_title or ""),
                ),
            )
            words = [
                w for w in (tr.get("words") or [])
                if not is_noise_word(str(w.get("word", "")))
            ]
            transcript = strip_whisper_noise(tr.get("text") or "")
            _is_greet, _g_info = _greeting_speech_info(words, shift, start, end, duration)
            if _is_greet:
                greeting_skipped += 1
                log(
                    f"Черновик {i + 1} ({fmt_ts(start)}–{fmt_ts(end)}) пропущен: "
                    "речь похожа на приветствие в начале стрима",
                    "warn",
                )
                shutil.rmtree(dd, ignore_errors=True)
                continue
            (dd / "stt.json").write_text(
                json.dumps({"words": words, "transcript": transcript}, ensure_ascii=False),
                encoding="utf-8",
            )
            keep = [(0.0, raw_dur)]
            try:
                keep, _ = _snap_keep_to_sentences(
                    keep, words, raw_dur, shift, shift + (end - start), MIN_LONG_SECONDS,
                )
            except Exception:
                keep, _ = _trim_long_keep(keep, words, raw_dur, MIN_LONG_SECONDS)
            if not keep:
                keep = [(0.0, raw_dur)]
            s_rel, e_rel = float(keep[0][0]), float(keep[-1][1])
            if e_rel - s_rel < min(MIN_LONG_SECONDS, raw_dur):
                s_rel, e_rel = 0.0, raw_dur
            related_dons = [
                d for d in (analysis.get("donations") or [])
                if float(d.get("t", 0.0)) - 2.0 <= end and float(d.get("t", 0.0)) + 75.0 >= start
            ]
            donations_rel = [
                {
                    "t": round(float(d.get("t", 0.0)) - start + shift, 2),
                    "interesting": bool(d.get("interesting")),
                    "interest_score": d.get("interest_score"),
                    "reaction_ratio": d.get("reaction_ratio"),
                    "amount": d.get("amount") or "",
                    "user": d.get("user") or "",
                    "text": (d.get("text") or "")[:140],
                }
                for d in related_dons
            ]
            amount = next((str(d.get("amount")) for d in related_dons if d.get("amount")), "")
            dur_est = max(0.05, e_rel - s_rel)
            ctx = {
                "source_type": "long",
                "channel": creator_login,
                "channel_display": creator_name,
                "game": game,
                "source_title": source_title,
                "source_url": source_url,
                "kind": "long",
                "long_mode": True,
                "cut_pauses": False,
                "reasons": moment.get("reasons") or [],
                "top_phrase": moment.get("top_phrase") or "",
                "top_words": moment.get("top_words") or [],
                "chat_samples": _chat_samples(messages, times, start, end),
                "youtube_links": youtube_source.scan_chat_youtube_links(messages, start, end),
                "chat_hints": youtube_source.collect_chat_hints(messages, start, end),
                "original_title": source_title,
                "amount": amount,
                "donations_rel": donations_rel,
                "score": moment.get("score"),
                "vod_time": f"{fmt_ts(start)}–{fmt_ts(end)}",
                "chat_msgs": moment.get("msgs") or 0,
                "chat_users": moment.get("unique_users") or 0,
                "duration_minutes": round(dur_est / 60.0, 1),
                "words_count": len(words),
                "wpm": round(len(words) / max(dur_est / 60.0, 0.05), 1) if words else 0.0,
                "transcript": transcript,
            }
            lvl(0.66, f"Черновик {i + 1}/{n}: название")
            bundle = titles.generate_long_bundle(ctx, settings, pf, log, cancel_cb=lambda: bool(job.cancelled))
            _pause_point(job)
            title = bundle["title"]
            frames = []
            for fi, frac in enumerate((0.2, 0.5, 0.8), 1):
                t_rel = s_rel + (e_rel - s_rel) * frac
                fp = dd / f"frame_{fi}.jpg"
                if thumbnails._extract_frame(raw, fp, t_rel):
                    frames.append({
                        "index": fi,
                        "time": round(t_rel, 3),
                        "url": f"/api/drafts/{draft_id}/frame_{fi}.jpg",
                    })
            safe_settings = {k: v for k, v in settings.items() if k != "llm_api_key"}
            draft_meta = {
                "draft_id": draft_id,
                "job_id": getattr(job, "id", ""),
                "raw_name": raw.name,
                "frame_time": round(float(frames[0]["time"]), 3) if frames else None,
                "video_id": video_id,
                "date_part": date_part,
                "channel": creator_login,
                "channel_display": creator_name,
                "game": game,
                "source_title": source_title,
                "source_url": source_url,
                "vod_min": round(dl_start, 2),
                "vod_max": round(dl_end, 2),
                "vod_start": round(dl_start + s_rel, 2),
                "vod_end": round(dl_start + e_rel, 2),
                "raw_duration": round(raw_dur, 2),
                "raw_file": raw.relative_to(DATA_DIR).as_posix(),
                "title": title,
                "title_variants": bundle.get("title_variants") or [title],
                "cover_title": bundle.get("cover_title") or "",
                "description": bundle.get("description") or "",
                "hashtags": bundle.get("hashtags") or [],
                "topic": bundle.get("topic") or "",
                "long_kind": bundle.get("long_kind") or "topic",
                "source_query": bundle.get("source_query") or "",
                "reasons": ctx["reasons"],
                "score": ctx["score"],
                "top_phrase": ctx["top_phrase"],
                "top_words": ctx["top_words"],
                "chat_samples": ctx["chat_samples"],
                "youtube_links": ctx["youtube_links"],
                "chat_hints": ctx["chat_hints"],
                "amount": amount,
                "donations_rel": donations_rel,
                "vod_time": ctx["vod_time"],
                "chat_msgs": ctx["chat_msgs"],
                "chat_users": ctx["chat_users"],
                "frame_options": frames,
                "greeting_warning": False,
                "render_settings": safe_settings,
            }
            (dd / "draft.json").write_text(json.dumps(draft_meta, ensure_ascii=False, indent=2), encoding="utf-8")
            lvl(0.96, f"Черновик {i + 1}/{n}: готово")
            out_item = dict(draft_meta)
            out_item.pop("render_settings", None)
            out_item.pop("raw_file", None)
            out_item.update({
                "draft": True,
                "index": i + 1,
                "duration": round(e_rel - s_rel, 2),
                "transcript_excerpt": transcript[:600],
                "video_url": f"/api/drafts/{draft_id}/{raw.name}",
            })
            results.append(out_item)
        except Exception as e:  # noqa: BLE001
            errors.append(f"черновик {i + 1}: {e}")
            log(f"Черновик {i + 1} пропущен: {e}", "error")
            shutil.rmtree(dd, ignore_errors=True)
    if not results and errors:
        raise PipelineError("Не удалось подготовить черновики: " + errors[0])
    if not results and greeting_skipped:
        raise PipelineError(
            "Все найденные длинные окна оказались приветствием/началом стрима — попробуйте другой VOD."
        )
    return results


def render_drafts(job, payload) -> List[dict]:
    """Рендерит подтверждённые пользователем черновики с новыми границами/названием/кадром."""
    ensure_dirs()
    drafts_in = payload.get("drafts") if isinstance(payload, dict) else payload
    if not isinstance(drafts_in, list) or not drafts_in:
        raise PipelineError("Нет черновиков для рендера")
    log = job.log
    used_titles: set = set()
    results: List[dict] = []
    errors: List[str] = []
    n = len(drafts_in)
    for idx, item in enumerate(drafts_in):
        _pause_point(job)
        if job.cancelled:
            break
        did = str((item or {}).get("draft_id") or "").strip()
        if not re.fullmatch(r"[a-f0-9]{8,32}", did):
            errors.append("некорректный идентификатор черновика")
            continue
        dd = DATA_DIR / "drafts" / did
        df = dd / "draft.json"
        if not df.is_file():
            errors.append(f"черновик {did} не найден")
            continue
        try:
            draft = json.loads(df.read_text(encoding="utf-8"))
            raw_path = DATA_DIR / str(draft.get("raw_file") or "")
            if not raw_path.is_file():
                raise PipelineError("исходный файл черновика не найден")
            try:
                merged = dict(load_settings())
                merged.update(draft.get("render_settings") or {})
                settings = normalize_settings(merged)
            except Exception:
                settings = normalize_settings(dict(draft.get("render_settings") or {}))
            dl_start = float(draft.get("vod_min") or 0.0)
            dl_end = float(draft.get("vod_max") or 0.0)
            try:
                vs = float(item.get("start", draft.get("vod_start", dl_start)))
                ve = float(item.get("end", draft.get("vod_end", dl_end)))
            except (TypeError, ValueError):
                vs, ve = float(draft.get("vod_start", dl_start)), float(draft.get("vod_end", dl_end))
            vs = max(dl_start, min(dl_end - 0.5, vs))
            ve = max(vs + 0.5, min(dl_end, ve))
            if ve - vs < MIN_LONG_SECONDS - 0.5 and dl_end - dl_start >= MIN_LONG_SECONDS - 0.5:
                log(f"Границы короче 8 минут — расширяю до минимума", "warn")
                ve = min(dl_end, vs + MIN_LONG_SECONDS)
                if ve - vs < MIN_LONG_SECONDS - 0.5:
                    vs = max(dl_start, ve - MIN_LONG_SECONDS)
            keep_rel = (vs - dl_start, ve - dl_start)
            try:
                stt_data = json.loads((dd / "stt.json").read_text(encoding="utf-8"))
            except Exception:
                stt_data = {}
            preview_at = None
            try:
                ft = float(item.get("frame_time")) if item.get("frame_time") is not None else None
                if ft is not None and keep_rel[0] <= ft <= keep_rel[1]:
                    preview_at = max(0.2, ft - keep_rel[0])
            except (TypeError, ValueError):
                preview_at = None
            ctx = {
                "source_type": draft.get("source_type") or "long",
                "channel": draft.get("channel") or "",
                "channel_display": draft.get("channel_display") or draft.get("channel") or "",
                "game": draft.get("game") or "",
                "source_title": draft.get("source_title") or "",
                "source_url": draft.get("source_url") or "",
                "kind": "long",
                "long_mode": True,
                "cut_pauses": False,
                "reasons": draft.get("reasons") or [],
                "top_phrase": draft.get("top_phrase") or "",
                "top_words": draft.get("top_words") or [],
                "chat_samples": draft.get("chat_samples") or [],
                "youtube_links": draft.get("youtube_links") or [],
                "chat_hints": draft.get("chat_hints") or [],
                "original_title": draft.get("source_title") or "",
                "amount": draft.get("amount") or "",
                "donations_rel": draft.get("donations_rel") if draft.get("donations_rel") is not None else None,
                "score": draft.get("score"),
                "vod_time": draft.get("vod_time") or "",
                "chat_msgs": draft.get("chat_msgs") or 0,
                "chat_users": draft.get("chat_users") or 0,
                "draft_keep": keep_rel,
                "cached_stt": stt_data,
                "override_title": item.get("title") or draft.get("title") or "",
                "override_description": item.get("description") if "description" in item else draft.get("description") or "",
                "override_title_variants": item.get("title_variants") or draft.get("title_variants") or [],
                "preview_at_sec": preview_at,
                "shorts_count": 2,
            }
            out_dir = OUTPUT_DIR / (draft.get("channel") or "vod") / "long" / f"{draft.get('video_id')}_{draft.get('date_part') or 'video'}"
            base = 5.0 + (idx / max(1, n)) * 90.0
            span = 90.0 / max(1, n)
            log(f"[{idx + 1}/{n}] Рендер черновика: {item.get('title') or draft.get('title') or ''}")
            rec = process_media(job, settings, raw_path, dd, out_dir, idx + 1, ctx, used_titles, (base, base + span))
            results.append(rec)
            try:
                shutil.rmtree(dd, ignore_errors=True)
            except OSError:
                pass
        except Exception as e:  # noqa: BLE001
            errors.append(f"черновик {idx + 1}: {e}")
            log(f"Черновик {idx + 1} не отрендерен: {e}", "error")
    if not results and errors:
        raise PipelineError("Не удалось отрендерить черновики: " + errors[0])
    return results


def update_record_meta(record_id: str, data: dict, settings: Optional[dict] = None) -> Optional[dict]:
    """Меняет название/описание/варианты готовой записи без перерендера видео."""
    target = str(record_id or "").strip()
    if not target:
        return None
    settings = settings or load_settings()
    items = load_history()
    rec = next((r for r in items if str(r.get("id") or "") == target), None)
    if not rec:
        return None
    pf = ProfanityFilter(str(settings.get("censor_extra_words") or ""))
    if data.get("regenerate_variants") and settings.get("llm_enabled", True):
        ctx = {
            "channel": rec.get("channel") or "",
            "channel_display": rec.get("channel_display") or rec.get("channel") or "",
            "game": rec.get("game") or "",
            "kind": rec.get("kind") or "long",
            "reasons": rec.get("reasons") or [],
            "top_phrase": rec.get("topic") or "",
            "top_words": [],
            "chat_samples": [],
            "transcript": "",
            "original_title": rec.get("source_title") or "",
            "amount": "",
            "source_type": rec.get("mode") or "long",
            "vod_time": rec.get("vod_time") or "",
            "source_url": rec.get("source_url") or "",
            "duration_minutes": round(float(rec.get("duration") or 0) / 60.0, 1),
        }
        try:
            bundle = titles.generate_long_bundle(ctx, settings, pf, None)
            rec["title_variants"] = list(bundle.get("title_variants") or [rec.get("title") or ""])[:3]
        except Exception:
            pass
    if "title" in data and data["title"] is not None:
        new_title = titles.sanitize_title(str(data.get("title") or ""), pf, 100)
        if new_title:
            rec["title"] = new_title
            rec["title_source"] = "manual"
    if "description" in data and data["description"] is not None:
        rec["description"] = str(data.get("description") or "").strip()[:3000]
    if isinstance(data.get("title_variants"), list):
        variants = []
        for v in [rec.get("title") or ""] + [str(x).strip() for x in data["title_variants"] if str(x).strip()]:
            if v and v.casefold() not in {x.casefold() for x in variants}:
                variants.append(v[:100])
        rec["title_variants"] = variants[:3]
    else:
        variants = list(rec.get("title_variants") or [])
        if rec.get("title") and rec["title"] not in variants:
            variants.insert(0, rec["title"])
        rec["title_variants"] = variants[:3]
    rel = str(rec.get("file") or "").replace("\\", "/")
    video = OUTPUT_DIR / rel if rel else None
    if video and video.is_file():
        chapters_text = chapters.format_chapters(rec.get("chapters") or [])
        full_desc = str(rec.get("description") or "") + ("\n\n" + chapters_text if chapters_text else "")
        _write_description_file(
            video, rec.get("title") or "", full_desc,
            rec.get("hashtags") or [], channel=rec.get("channel_display") or rec.get("channel") or "",
            source_url=rec.get("source_url") or "", vod_time=rec.get("vod_time") or "",
            source_video=rec.get("source_video"),
        )
        try:
            rec["metadata_embedded"] = _embed_video_metadata(
                video, rec.get("title") or "", str(rec.get("description") or ""),
                rec.get("hashtags") or [], rec.get("channel_display") or rec.get("channel") or "",
            )
        except Exception:
            pass
        try:
            jpath = video.with_suffix(".json")
            if jpath.is_file():
                meta = json.loads(jpath.read_text(encoding="utf-8"))
                if isinstance(meta.get("record"), dict):
                    meta["record"].update({
                        "title": rec.get("title"), "description": rec.get("description"),
                        "title_variants": rec.get("title_variants"),
                    })
                jpath.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
    write_history(items)
    return rec


def render_shorts_for_record(job, settings: dict, record_id: str) -> List[dict]:
    """Досоздаёт вертикальные Shorts для уже готового ролика из истории."""
    ensure_dirs()
    log = job.log
    items = load_history()
    rec = next((r for r in items if str(r.get("id") or "") == str(record_id)), None)
    if not rec:
        raise PipelineError("Запись истории не найдена")
    rel = str(rec.get("file") or "").replace("\\", "/")
    video = OUTPUT_DIR / rel
    if not rel or not video.is_file():
        raise PipelineError("Видеофайл не найден на диске")
    pf = ProfanityFilter(str(settings.get("censor_extra_words") or ""))
    job.set_progress(5, "Распознавание речи для Shorts")
    tr = stt.transcribe(
        video,
        model_name=str(settings.get("stt_model") or "small"),
        language=str(settings.get("stt_language") or "ru"),
        progress_cb=lambda frac, total=0: job.set_progress(5 + 25 * float(frac), "Распознавание речи для Shorts"),
        device=str(settings.get("stt_device") or "auto"),
        log=log,
        hotwords=stt.build_stt_prompt(
            str(settings.get("stt_hotwords") or ""),
            str(rec.get("channel_display") or rec.get("channel") or ""),
            str(rec.get("game") or ""), str(rec.get("title") or ""),
        ),
    )
    words = [w for w in (tr.get("words") or []) if not is_noise_word(str(w.get("word", "")))]
    info = editor.probe_media(video)
    dur = float(info.get("duration") or rec.get("duration") or 0.0)
    mapped_words = shorts.remap_words(words, [(0.0, dur)]) if words else []
    job.set_progress(38, "Рендер вертикальных Shorts")
    new_shorts = shorts.generate_shorts(
        job, settings, video, video.parent, rec.get("title") or "",
        mapped_words, pf, total_duration=dur,
        count=int(settings.get("shorts_count") or 2),
        subtitles_enabled=bool(settings.get("subtitles_enabled", True)),
        censor_enabled=bool(settings.get("censor_enabled", True)),
        log=log,
    )
    if not new_shorts:
        raise PipelineError("Не удалось подобрать моменты для Shorts")
    existing = [s for s in (rec.get("shorts") or []) if isinstance(s, dict)]
    existing_files = {str(s.get("file") or "") for s in existing}
    rec["shorts"] = existing + [s for s in new_shorts if str(s.get("file") or "") not in existing_files]
    patched = False
    for it in items:
        if str(it.get("id") or "") == str(record_id):
            it["shorts"] = rec["shorts"]
            patched = True
            break
    if patched:
        write_history(items)
    try:
        jpath = video.with_suffix(".json")
        if jpath.is_file():
            d = json.loads(jpath.read_text(encoding="utf-8"))
            if isinstance(d.get("record"), dict):
                d["record"]["shorts"] = rec["shorts"]
            d["shorts"] = rec["shorts"]
            jpath.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    job.set_progress(98, "Shorts готовы")
    log(f"Shorts созданы: {len(new_shorts)}", "success")
    return [rec]


# ---------------------------------------------------------------------------
# Точка входа
# ---------------------------------------------------------------------------
def _local_chunks(words: Sequence[dict], duration: float, settings: dict,
                  audio_peaks: Optional[Sequence[dict]] = None) -> List[Tuple[float, float]]:
    """Разбивает локальный файл на длинные окна (от 8 минут) по настройкам."""
    dur = float(duration or 0.0)
    if dur <= 1.0:
        return []
    min_len = float(MIN_LONG_SECONDS)
    if dur <= min_len:
        return [(0.0, dur)]
    long_minutes = float(settings.get("long_minutes") or 0.0)
    long_count = int(settings.get("long_count") or 0)
    target = (long_minutes * 60.0) if long_minutes > 0 else (dur if dur <= 3600.0 else 1800.0)
    target = max(min_len, min(dur, target))
    if long_minutes > 0 and target < dur - 0.5:
        seg_len = target
        if long_count > 0:
            n = min(long_count, max(1, int(dur // min_len)), 12)
        else:
            n = min(max(1, int((dur + seg_len - 0.01) // seg_len)), max(1, int(dur // min_len)), 12)
        if n * seg_len <= dur + 0.5 and n > 1:
            # Берём n окон нужной длины, распределённых по файлу (первое и последнее — у краёв).
            step = (dur - seg_len) / float(n - 1)
            return [(round(i * step, 2), round(i * step + seg_len, 2)) for i in range(n)]
        first = 0.0
        for w in words or []:
            try:
                ws = float(w.get("start", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            first = max(0.0, ws - 0.4)
            break
        if n > 1 and n * seg_len > dur + 0.5:
            # Окна не помещаются без наложения — делим файл на n равных частей.
            bounds = [dur * i / float(n) for i in range(n + 1)]
        else:
            start = min(max(0.0, first), max(0.0, dur - seg_len))
            return [(round(start, 2), round(min(dur, start + seg_len), 2))]
    else:
        if long_count > 0:
            n = min(long_count, max(1, int(dur // min_len)), 12)
        elif dur <= 3600.0:
            n = 1
        else:
            n = min(max(1, int((dur + target - 0.01) // target)), 5, max(1, int(dur // min_len)))
        if n <= 1:
            return [(0.0, dur)]
        bounds = [dur * i / float(n) for i in range(n + 1)]
    if words:
        blocks = chapters._blocks(words)
        if blocks:
            aligned = [0.0]
            for b in bounds[1:-1]:
                near = min(blocks, key=lambda x: abs(float(x["start"]) - b))
                cand = float(near["start"]) - 0.25
                if abs(float(near["start"]) - b) <= 20.0 and cand - aligned[-1] >= min_len and dur - cand >= min_len:
                    aligned.append(cand)
                else:
                    aligned.append(b)
            aligned.append(dur)
            bounds = aligned
    if any(bounds[i + 1] - bounds[i] < min_len - 0.2 for i in range(len(bounds) - 1)):
        bounds = [dur * i / float(n) for i in range(n + 1)]
    out: List[Tuple[float, float]] = []
    for i in range(len(bounds) - 1):
        s, e = max(0.0, float(bounds[i])), min(dur, float(bounds[i + 1]))
        if e - s > 0.5:
            out.append((round(s, 2), round(e, 2)))
    # Сдвигаем окна к громким реакциям/смеху, сохраняя длину и не накладывая соседей.
    if audio_peaks and len(out) > 1:
        refined: List[Tuple[float, float]] = []
        for idx, (s, e) in enumerate(out):
            length = e - s
            best_t, best_sc = None, 0.0
            for pk in audio_peaks:
                try:
                    ps = float(pk.get("start", pk.get("time", 0.0)) or 0.0)
                    pe = float(pk.get("end", ps) or ps)
                    sc = float(pk.get("score") or 0.0)
                except (TypeError, ValueError):
                    continue
                if pe <= ps:
                    pe = ps + 2.5
                if pe < s or ps > e:
                    continue
                if sc > best_sc:
                    best_sc = sc
                    best_t = (max(ps, s) + min(pe, e)) / 2.0
            if best_t is not None:
                ns = max(0.0, min(dur - length, best_t - length * 0.35))
                ne = ns + length
                prev_end = refined[-1][1] if refined else 0.0
                next_start = out[idx + 1][0] if idx + 1 < len(out) else dur
                if ns < prev_end - 0.5 or ne > next_start + 0.5:
                    ns, ne = s, e
                s, e = ns, ne
            refined.append((round(s, 2), round(e, 2)))
        out = [item for item in refined if item[1] - item[0] > 0.5]
    return out or [(0.0, dur)]


def _run_local_draft(job, settings: dict, src: Path, display_name: str, duration: float,
                     words: Sequence[dict], transcript: str, chunks: Sequence[Tuple[float, float]]) -> List[dict]:
    """Готовит черновики длинных роликов из локального файла (без копирования гигабайтов)."""
    log = job.log
    pf = ProfanityFilter(str(settings.get("censor_extra_words") or ""))
    drafts_root = DATA_DIR / "drafts"
    drafts_root.mkdir(parents=True, exist_ok=True)
    date_part = datetime.now().strftime("%Y-%m-%d")
    stem = Path(display_name).stem[:70] or "local"
    safe_settings = {k: v for k, v in settings.items() if k != "llm_api_key"}
    used_titles: set = set()
    results: List[dict] = []
    errors: List[str] = []
    n = len(chunks)
    for i, (cs, ce) in enumerate(chunks):
        _pause_point(job)
        if job.cancelled:
            break
        lvl = lambda frac, st, i=i, n=n: job.set_progress(_pct_between(30.0 + (i / max(1, n)) * 66.0, 30.0 + ((i + 1) / max(1, n)) * 66.0, frac), st)
        lvl(0.05, f"Черновик {i + 1}/{n}: подготовка")
        draft_id = uuid.uuid4().hex[:12]
        dd = drafts_root / draft_id
        dd.mkdir(parents=True, exist_ok=True)
        try:
            raw_name = "raw" + (src.suffix or ".mp4")
            raw_dest = dd / raw_name
            try:
                os.link(src, raw_dest)
            except OSError:
                shutil.copy2(src, raw_dest)
            (dd / "stt.json").write_text(
                json.dumps({"words": list(words), "transcript": transcript}, ensure_ascii=False),
                encoding="utf-8",
            )
            frames = []
            for fi, frac in ((1, 0.2), (2, 0.5), (3, 0.8)):
                t_rel = cs + (ce - cs) * frac
                fp = dd / f"frame_{fi}.jpg"
                try:
                    if thumbnails._extract_frame(src, fp, t_rel):
                        frames.append({"index": fi, "time": round(t_rel, 3), "url": f"/api/drafts/{draft_id}/frame_{fi}.jpg"})
                except Exception:  # noqa: BLE001
                    continue
            chunk_words = [
                w for w in words
                if float(w.get("end", 0.0) or 0.0) > cs and float(w.get("start", 0.0) or 0.0) < ce
            ]
            chunk_text = " ".join(str(w.get("word") or "") for w in chunk_words)[:4000] or transcript[:4000]
            chunk_greeting, _g_info = stream_start.is_greeting_window(cs, ce, duration, words=chunk_words)
            local_reasons = ["Локальный видеофайл"]
            if chunk_greeting:
                local_reasons.append("Похоже на приветствие в начале стрима")
            ctx = {
                "channel": "local", "channel_display": stem, "game": "", "kind": "long",
                "duration_minutes": round(max(0.1, (ce - cs) / 60.0), 1),
                "reasons": local_reasons, "top_phrase": "", "top_words": [],
                "chat_samples": [], "transcript": chunk_text, "original_title": display_name,
                "amount": "", "source_type": "local", "vod_time": f"{fmt_ts(cs)}–{fmt_ts(ce)}",
                "source_url": "",
            }
            try:
                bundle = titles.generate_long_bundle(ctx, settings, pf, log, cancel_cb=lambda: bool(job.cancelled))
                _pause_point(job)
            except JobCancelled:
                raise
            except Exception:  # noqa: BLE001
                bundle = titles.fallback_long_bundle(ctx, pf)
            title = titles.ensure_unique_title(str(bundle.get("title") or f"{stem} — {fmt_ts(cs)}"), used_titles)
            draft_meta = {
                "draft_id": draft_id,
                "job_id": getattr(job, "id", ""),
                "raw_name": raw_name,
                "frame_time": round(float(frames[0]["time"]), 3) if frames else round(cs, 3),
                "video_id": "local",
                "date_part": date_part,
                "channel": "local",
                "channel_display": stem,
                "game": "",
                "source_title": display_name,
                "source_url": "",
                "source_type": "local",
                "vod_min": 0.0,
                "vod_max": round(duration, 2),
                "vod_start": round(cs, 2),
                "vod_end": round(ce, 2),
                "raw_duration": round(duration, 2),
                "raw_file": f"drafts/{draft_id}/{raw_name}",
                "title": title,
                "title_variants": bundle.get("title_variants") or [title],
                "cover_title": bundle.get("cover_title") or "",
                "description": bundle.get("description") or "",
                "hashtags": bundle.get("hashtags") or [],
                "topic": bundle.get("topic") or "",
                "long_kind": bundle.get("long_kind") or "topic",
                "source_query": "",
                "reasons": local_reasons,
                "greeting_warning": bool(chunk_greeting),
                "score": None,
                "top_phrase": "",
                "top_words": [],
                "chat_samples": [],
                "youtube_links": [],
                "chat_hints": [],
                "amount": "",
                "donations_rel": None,
                "vod_time": f"{fmt_ts(cs)}–{fmt_ts(ce)}",
                "chat_msgs": 0,
                "chat_users": 0,
                "frame_options": frames,
                "render_settings": safe_settings,
            }
            (dd / "draft.json").write_text(json.dumps(draft_meta, ensure_ascii=False, indent=2), encoding="utf-8")
            out_item = dict(draft_meta)
            out_item.pop("render_settings", None)
            out_item.pop("raw_file", None)
            out_item.update({
                "draft": True, "index": i + 1,
                "duration": round(ce - cs, 2),
                "transcript_excerpt": chunk_text[:600],
                "video_url": f"/api/drafts/{draft_id}/{raw_name}",
            })
            results.append(out_item)
            lvl(0.95, f"Черновик {i + 1}/{n}: готово")
        except Exception as e:  # noqa: BLE001
            errors.append(f"черновик {i + 1}: {e}")
            log(f"Локальный черновик {i + 1} пропущен: {e}", "error")
            shutil.rmtree(dd, ignore_errors=True)
    if not results and errors:
        raise PipelineError("Не удалось подготовить черновики локального файла: " + errors[0])
    return results


def _run_local_vod(job, settings: dict, params: dict) -> List[dict]:
    """Нарезает локальный видеофайл (MP4/MKV/…): речь → длинные ролики → Shorts."""
    log = job.log
    fid = str(params.get("file_id") or "").strip()
    if not re.fullmatch(r"[a-f0-9]{8,32}", fid):
        raise PipelineError("Некорректный идентификатор загруженного файла")
    folder = DATA_DIR / "imports"
    matches = sorted(p for p in folder.glob(f"{fid}.*") if p.is_file()) if folder.is_dir() else []
    if not matches:
        raise PipelineError("Загруженный видеофайл не найден — загрузите его заново")
    src = matches[0]
    display_name = str(params.get("name") or src.name).strip() or src.name
    log(f"Локальный файл: {display_name}")
    info = editor.probe_media(src)
    duration = float(info.get("duration") or 0.0)
    if duration <= 1.0:
        raise PipelineError("Видеофайл пустой или повреждён")
    job.set_progress(3, "Распознавание речи локального файла")
    words: List[dict] = []
    transcript = ""
    try:
        tr = stt.transcribe(
            src,
            model_name=str(settings.get("stt_model") or "small"),
            language=str(settings.get("stt_language") or "ru"),
            progress_cb=lambda frac, total=0: job.set_progress(3 + 24 * float(frac), "Распознавание речи локального файла"),
            device=str(settings.get("stt_device") or "auto"),
            log=log,
            hotwords=stt.build_stt_prompt(
                str(settings.get("stt_hotwords") or ""), str(display_name or ""),
            ),
        )
        words = [w for w in (tr.get("words") or []) if not is_noise_word(str(w.get("word", "")))]
        transcript = strip_whisper_noise(tr.get("text") or "")
        log(f"Локальный файл: распознано слов — {len(words)}")
    except stt.STTError as e:
        if settings.get("censor_enabled", True):
            raise PipelineError(f"Не удалось распознать речь для цензуры: {e}") from e
        log(f"Распознавание речи недоступно: {e}", "warn")
    local_peaks = []
    try:
        job.set_progress(27, "Анализ громкости локального файла")
        local_peaks = audio_events.analyze_audio_energy(src, log=log)
        if local_peaks:
            log(f"Локальный файл: громких реакций — {len(local_peaks)}")
    except Exception as e:  # noqa: BLE001
        log(f"Анализ звука локального файла не удался: {e}", "debug")
    chunks = _local_chunks(words, duration, settings, audio_peaks=local_peaks)
    log(f"Локальный файл: окон для рендера — {len(chunks)} ({fmt_ts(duration)})")
    if params.get("draft"):
        log("Локальный файл: готовлю черновики перед рендером")
        return _run_local_draft(job, settings, src, display_name, duration, words, transcript, chunks)
    out_dir = OUTPUT_DIR / "local" / _safe_filename(Path(display_name).stem or "video", 46)
    used_titles: set = set()
    results: List[dict] = []
    errors: List[str] = []
    n = len(chunks)
    for i, (cs, ce) in enumerate(chunks):
        _pause_point(job)
        if job.cancelled:
            break
        base = 30.0 + (i / max(1, n)) * 66.0
        span = 66.0 / max(1, n)
        log(f"[{i + 1}/{n}] Локальный ролик {fmt_ts(cs)}–{fmt_ts(ce)} ({fmt_ts(ce - cs)})")
        workdir = _workdir("local")
        ctx = {
            "source_type": "local",
            "channel": "local",
            "channel_display": Path(display_name).stem[:70] or "Локальный файл",
            "game": "",
            "source_title": display_name,
            "source_url": "",
            "kind": "long",
            "long_mode": True,
            "cut_pauses": False,
            "reasons": ["Локальный видеофайл"],
            "top_phrase": "",
            "top_words": [],
            "chat_samples": [],
            "original_title": display_name,
            "amount": "",
            "donations_rel": None,
            "score": None,
            "vod_time": f"{fmt_ts(cs)}–{fmt_ts(ce)}",
            "chat_msgs": 0,
            "chat_users": 0,
            "draft_keep": (float(cs), float(ce)),
            "cached_stt": {"words": words, "transcript": transcript},
            "shorts_count": 2,
        }
        try:
            rec = process_media(job, settings, src, workdir, out_dir, i + 1, ctx, used_titles, (base, base + span))
            results.append(rec)
        except Exception as e:  # noqa: BLE001
            errors.append(f"ролик {i + 1}: {e}")
            log(f"Локальный ролик {i + 1} не создан: {e}", "error")
        finally:
            _cleanup(workdir)
    if not results and errors:
        raise PipelineError("Не удалось обработать локальный файл: " + errors[0])
    return results
class _SilentJob:
    """Мини-объект для анализа кандидатов без запуска очереди и логов."""

    def __init__(self):
        self.cancelled = False

    def log(self, msg: str, level: str = "info") -> None:
        pass

    def set_progress(self, pct: float, stage: str = "") -> None:
        pass


def analyze_candidate_moments(
    settings: dict,
    channel: str = "",
    video_id: Optional[str] = None,
    url: str = "",
    count: int = 8,
) -> dict:
    """Возвращает лучшие моменты VOD с оценкой и причинами — для выбора до рендера."""
    gql = TwitchGQL(timeout=20)
    job = _SilentJob()
    login = normalize_login(channel or "") or None
    vod_id = str(video_id or "").strip() or None
    if url:
        info = detect_input(str(url))
        if info.get("type") == "vod" and not vod_id:
            vod_id = info.get("video_id")
        elif info.get("type") == "channel" and not login:
            login = info.get("login")
    if not login and not vod_id:
        raise PipelineError("Укажите канал Twitch или ссылку на VOD")
    meta = _resolve_vod_meta(job, gql, login, vod_id)
    messages = _fetch_chat(job, settings, gql, meta["video_id"], meta["duration"], 4.0, 45.0)
    n = max(1, min(20, int(count or 8)))
    analysis = analyze_chat(
        messages, meta["duration"],
        options={
            "clip_count": n + 3,
            "clip_min_sec": settings.get("clip_min_sec"),
            "clip_max_sec": settings.get("clip_max_sec"),
            "donation_mode": settings.get("donation_mode"),
            "keep_interesting": bool(settings.get("donation_keep_interesting", True)),
            "donation_window_before": 4.0,
            "donation_window_after": 14.0,
        },
    )
    candidates = []
    for idx, moment in enumerate((analysis.get("moments") or [])[:n], 1):
        try:
            s, e = float(moment.get("start") or 0.0), float(moment.get("end") or 0.0)
        except (TypeError, ValueError):
            continue
        if e <= s:
            continue
        candidates.append({
            "index": idx,
            "start": round(s, 2),
            "end": round(e, 2),
            "duration": round(e - s, 2),
            "score": moment.get("score"),
            "reasons": list(moment.get("reasons") or []),
            "top_phrase": str(moment.get("top_phrase") or ""),
            "top_words": list(moment.get("top_words") or [])[:8],
            "chat_msgs": moment.get("msgs") or 0,
            "chat_users": moment.get("unique_users") or 0,
        })
    return {
        "video_id": meta["video_id"],
        "title": meta["source_title"],
        "channel": meta["creator_login"],
        "channel_display": meta["creator_name"],
        "game": meta["game"],
        "duration": meta["duration"],
        "candidates": candidates,
        "warnings": list(analysis.get("warnings") or []),
        "weights": feedback.selection_weights(),
    }


def run(job, params: dict, settings: dict) -> List[dict]:
    """Запускает задачу. settings уже содержит применения параметров запуска."""
    ensure_dirs()
    if not ffmpeg_exe() or not ffprobe_exe():
        raise PipelineError("ffmpeg/ffprobe не найдены. Запустите install.bat или положите ffmpeg в tools\\ffmpeg.")
    gql = TwitchGQL()
    mode = str((params or {}).get("mode") or "url").lower()
    try:
        if mode == "clips":
            login = normalize_login(params.get("channel") or settings.get("twitch_channel") or "")
            if not login:
                raise PipelineError("Укажите канал Twitch (логин)")
            return _run_channel_clips(job, settings, gql, login, str(params.get("period") or "week"))
        if mode == "vod":
            login = normalize_login(params.get("channel") or settings.get("twitch_channel") or "")
            if not login:
                raise PipelineError("Укажите канал Twitch (логин)")
            vod_id = str(params.get("video_id") or "").strip() or None
            return _run_vod(
                job, settings, gql, login=login, video_id=vod_id,
                selected_window=params.get("selected_window"),
            )
        if mode == "long":
            login = normalize_login(params.get("channel") or settings.get("twitch_channel") or "")
            if not login:
                raise PipelineError("Укажите канал Twitch (логин)")
            vod_id = str(params.get("video_id") or "").strip() or None
            if params.get("draft"):
                return _run_long_draft(job, settings, gql, login=login, video_id=vod_id)
            return _run_long(job, settings, gql, login=login, video_id=vod_id)
        if mode == "local":
            return _run_local_vod(job, settings, params)
        if mode == "url":
            target = str(params.get("url") or "").strip()
            if not target:
                raise PipelineError("Вставьте ссылку на VOD, клип или канал Twitch")
            info = detect_input(target)
            if info["type"] == "clip":
                return _run_url_clip(job, settings, gql, info["slug"], target)
            if info["type"] == "vod":
                return _run_vod(job, settings, gql, login=None, video_id=info["video_id"])
            if info["type"] == "channel":
                login = info["login"]
                job.set_progress(3, "Проверка канала")
                videos = gql.get_videos(login, first=1)
                if videos:
                    return _run_vod(job, settings, gql, login=login, video_id=videos[0]["id"])
                return _run_channel_clips(job, settings, gql, login, str(params.get("period") or "week"))
            raise PipelineError(
                "Не удалось распознать ссылку. Поддерживаются ссылки на VOD (twitch.tv/videos/…), "
                "клип (clips.twitch.tv/… или twitch.tv/канал/clip/…) и канал (twitch.tv/канал)."
            )
        raise PipelineError(f"Неизвестный режим запуска: {mode}")
    except TwitchError as e:
        raise PipelineError(f"Ошибка Twitch: {e}") from e
