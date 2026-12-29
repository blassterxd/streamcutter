# -*- coding: utf-8 -*-
"""Вертикальные Shorts (9:16) из лучших речевых моментов длинного видео."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

from . import audio_events, editor, stream_start, subtitles
from .config import OUTPUT_DIR
from .profanity import ProfanityFilter


def remap_words(words: Sequence[dict], keep: Sequence[Tuple[float, float]]) -> List[dict]:
    """Пересчитывает таймкоды слов из исходного таймлайна в итоговый после склейки keep."""
    out: List[dict] = []
    offset = 0.0
    clean_keep = [(float(s), float(e)) for s, e in (keep or []) if float(e) > float(s)]
    src = sorted(
        (w for w in (words or []) if str(w.get("word") or "").strip()),
        key=lambda w: float(w.get("start", 0.0) or 0.0),
    )
    for s, e in clean_keep:
        for w in src:
            try:
                ws = float(w.get("start", 0.0) or 0.0)
                we = max(ws, float(w.get("end", ws) or ws))
            except (TypeError, ValueError):
                continue
            if we <= s + 0.01 or ws >= e - 0.01:
                continue
            ns = max(ws, s) - s + offset
            ne = min(we, e) - s + offset
            if ne - ns < 0.04:
                continue
            item = dict(w)
            item["start"] = round(ns, 3)
            item["end"] = round(ne, 3)
            out.append(item)
        offset += e - s
    out.sort(key=lambda w: float(w.get("start", 0.0) or 0.0))
    return out


def pick_short_windows(
    words: Sequence[dict],
    duration: float,
    count: int = 2,
    window_sec: float = 40.0,
    min_sec: float = 24.0,
    max_sec: float = 56.0,
    energy_peaks: Optional[Sequence[dict]] = None,
) -> List[Tuple[float, float]]:
    """Выбирает 1–3 непересекающихся окна с максимально плотной и живой речью."""
    dur = float(duration or 0.0)
    if dur < min_sec or not words:
        return []
    items = []
    for w in sorted(words or [], key=lambda x: float(x.get("start", 0.0) or 0.0)):
        text = str(w.get("word") or "").strip()
        if not text:
            continue
        try:
            s = float(w.get("start", 0.0) or 0.0)
            e = max(s, float(w.get("end", s) or s))
        except (TypeError, ValueError):
            continue
        if s < dur:
            items.append((max(0.0, s), min(dur, e), text))
    if not items:
        return []
    count = max(1, min(int(count or 2), 3))
    try:
        from .feedback import selection_weights
        weights = selection_weights()
    except Exception:  # noqa: BLE001
        weights = {"hook": 1.0, "sentence": 1.0, "filler": 1.0, "silence": 1.0, "chat": 1.0, "length": 1.0}
    w_hook = float(weights.get("hook", 1.0))
    w_sentence = float(weights.get("sentence", 1.0))
    w_filler = float(weights.get("filler", 1.0))
    w_silence = float(weights.get("silence", 1.0))
    w_length = float(weights.get("length", 1.0))
    base_win = min(float(window_sec), max(min_sec, dur))
    max_allowed = min(float(max_sec or 56.0), max(float(min_sec), dur))
    win_options = {max(float(min_sec), min(max_allowed, base_win))}
    for delta in (-12.0, -6.0, 6.0, 10.0):
        cand = base_win + delta
        if float(min_sec) <= cand <= max_allowed:
            win_options.add(round(cand, 2))
    if dur <= max_allowed and dur >= float(min_sec):
        win_options.add(round(dur, 2))
    filler_words = {"э", "эм", "ээ", "ну", "типа", "короче", "вот", "так", "это", "как-то", "блин", "мм"}
    hook_re = re.compile(
        r"\b(что|как|почему|зачем|представь|смотри|глянь|оказывается|внезапно|"
        r"серьёзно|реально|просто|заметь|главное|секрет|правда|никогда|всегда|"
        r"должен|нельзя|невозможно|офигеть|жесть|срочно|стоп)\b",
        re.IGNORECASE,
    )

    def sentence_start(idx: int) -> bool:
        if idx <= 0:
            return True
        prev = items[idx - 1]
        if re_sentence_end(prev[2]):
            return True
        return (items[idx][0] - prev[1]) >= 1.1

    def refine_start(first: float, seg_idx: int) -> float:
        # Сдвигаем начало к началу законченной фразы (не более 3 слов назад).
        for j in range(seg_idx, max(-1, seg_idx - 4), -1):
            if sentence_start(j):
                return max(0.0, items[j][0] - 0.25)
        return max(0.0, first)

    candidates: List[Tuple[float, float, float]] = []
    for win in sorted(win_options):
        step = max(2.0, float(win) * 0.18)
        t = 0.0
        while t + min_sec <= dur:
            w_end = min(dur, t + float(win))
            seg = [(i, it) for i, it in enumerate(items) if it[1] > t and it[0] < w_end]
            if seg:
                first_idx = seg[0][0]
                last_idx = seg[-1][0]
                first = refine_start(max(t, seg[0][1][0] - 0.3), first_idx)
                last = min(w_end, seg[-1][1][1] + 0.7)
                # Если конец окна обрывает фразу — ищем конец предложения чуть дальше.
                next_limit = min(dur, first + float(max_sec or 56))
                for j in range(last_idx, min(len(items), last_idx + 4)):
                    if re_sentence_end(items[j][2]):
                        cand = min(next_limit, items[j][1] + 0.65)
                        if cand >= last:
                            last = cand
                            break
                if max_sec and last - first > max_sec:
                    last = first + max_sec
                if last - first < min_sec:
                    last = min(dur, max(last, first + min_sec))
                    if last - first < min_sec:
                        first = max(0.0, last - min_sec)
                words_in = [it for it in items if it[0] >= first and it[1] <= last]
                if words_in and last - first >= min_sec and (not max_sec or last - first <= max_sec + 0.01):
                    duration = max(0.1, last - first)
                    score = len(words_in) * 1.0
                    score += sum(1.6 * w_sentence for it in words_in if re_sentence_end(it[2]))
                    score += len({it[2].lower().strip(".,!?;:") for it in words_in if len(it[2]) > 3}) * 0.08
                    # Бонус за начало с законченной фразы и за «крючок» в первых секундах.
                    if sentence_start(first_idx):
                        score += 3.0 * w_sentence
                    else:
                        score -= 1.6 * w_sentence
                    head_words = [it[2] for it in words_in if it[0] <= first + 2.2][:8]
                    head_text = " ".join(head_words or [it[2] for it in words_in[:12]])
                    if hook_re.search(head_text):
                        score += 3.2 * w_hook
                    if "?" in head_text or "!" in head_text:
                        score += 1.2 * w_hook
                    if energy_peaks:
                        e_score = audio_events.score_window(energy_peaks, first, last)
                        if e_score > 0:
                            score += 15.0 * e_score * w_hook
                    # Штраф за длинные паузы, воду/болтовню и растянутость.
                    gaps = [items[i][0] - items[i - 1][1] for i in range(1, len(items)) if first <= items[i][0] <= last]
                    silence = sum(max(0.0, g - 1.2) for g in gaps)
                    score -= silence * 1.1 * w_silence
                    low_words = [it[2].lower().strip(".,!?;:") for it in words_in]
                    filler_ratio = sum(1 for w in low_words if w in filler_words) / max(1, len(low_words))
                    score *= max(0.15, 1.0 - min(0.85, filler_ratio * 1.4 * w_filler))
                    score -= max(0.0, duration - 32.0) * 0.06 * max(0.0, w_length - 1.0)
                    # Если слов мало относительно длины — штраф.
                    score *= min(1.15, max(0.55, len(words_in) / max(1.0, duration * 0.45)))
                    # Не делаем Shorts из приветствия/старта стрима.
                    win_dicts = [
                        {"word": it[2], "start": it[0], "end": it[1]} for it in words_in
                    ]
                    is_greeting, _ = stream_start.is_greeting_window(first, last, dur, words=win_dicts)
                    if is_greeting:
                        score -= 10000.0
                    candidates.append((score, first, last))
            if t + float(win) >= dur:
                break
            t += step
    candidates.sort(key=lambda x: -x[0])
    selected: List[Tuple[float, float]] = []
    for score, s, e in candidates:
        if score <= -9000.0:
            continue
        if all(e <= a - 4.0 or s >= b + 4.0 for a, b in selected):
            selected.append((round(s, 2), round(e, 2)))
        if len(selected) >= count:
            break
    selected.sort()
    return selected


def re_sentence_end(word: str) -> bool:
    return str(word or "").rstrip().endswith((".", "!", "?", "…"))


def generate_shorts(
    job,
    settings: dict,
    video_path,
    out_dir,
    base_title: str,
    mapped_words: Sequence[dict],
    pf: ProfanityFilter,
    total_duration: Optional[float] = None,
    count: int = 2,
    subtitles_enabled: bool = True,
    censor_enabled: bool = True,
    log: Optional[Callable[[str, str], None]] = None,
) -> List[dict]:
    """Рендерит вертикальные Shorts из финального длинного видео и возвращает метаданные."""
    video_path = Path(video_path)
    out_dir = Path(out_dir)
    shorts_dir = out_dir / "shorts"
    shorts_dir.mkdir(parents=True, exist_ok=True)
    try:
        info = editor.probe_media(video_path)
        dur = float(total_duration or info.get("duration") or 0.0)
    except Exception:
        dur = float(total_duration or 0.0)
    if dur <= 0:
        return []

    def emit(msg: str, level: str = "info") -> None:
        if log:
            try:
                log(msg, level)
            except Exception:
                pass

    energy_peaks = []
    try:
        energy_peaks = audio_events.analyze_audio_energy(video_path, log=log)
        if energy_peaks:
            emit(f"Звук: найдено громких реакций — {len(energy_peaks)}", "debug")
    except Exception as exc:  # noqa: BLE001
        emit(f"Анализ звука не удался: {exc}", "debug")
    windows = pick_short_windows(mapped_words, dur, count=count, energy_peaks=energy_peaks)
    if not windows:
        emit("Shorts: не удалось найти подходящие речевые окна", "debug")
        return []
    shorts: List[dict] = []
    font = str(settings.get("subtitles_font") or "Segoe UI")
    sub_style = str(settings.get("shorts_subtitles_style") or "pop").lower()
    if sub_style not in ("pop", "calm", "bold", "highlight"):
        sub_style = "pop"
    reaction_zoom = bool(settings.get("reaction_zoom", False))
    vmode = str(settings.get("vertical_mode") or "blur")
    auto_crop = bool(settings.get("shorts_auto_crop", True))
    encoder = str(settings.get("encoder") or "auto")
    max_height = int(settings.get("max_height") or 1080)
    stem = video_path.stem[:34]
    for idx, (s, e) in enumerate(windows, 1):
        if getattr(job, "cancelled", False):
            break
        short_path = shorts_dir / f"{stem}_short_{idx}.mp4"
        subs_path = None
        try:
            emit(f"Shorts {idx}/{len(windows)}: {s:.0f}–{e:.0f} с → 9:16")
            focus_x = None
            use_mode = vmode
            crop_keyframes = None
            if auto_crop:
                length = max(0.5, float(e) - float(s))
                track = editor.detect_crop_track(video_path, s, e, samples=8)
                if track:
                    keyframes = [(max(0.0, float(t) - float(s)), float(fx)) for t, fx in track]
                    keyframes = [k for k in keyframes if 0.0 <= k[0] <= length + 0.5 and k[1] is not None]
                    if keyframes:
                        use_mode = "crop"
                        focus_x = keyframes[0][1]
                        if len(keyframes) >= 2 and max(v for _, v in keyframes) - min(v for _, v in keyframes) >= 0.045:
                            crop_keyframes = keyframes
                            emit(
                                f"Shorts {idx}: динамическое кадрирование — {len(keyframes)} точек фокуса "
                                f"(от {min(v for _, v in keyframes) * 100:.0f}% до {max(v for _, v in keyframes) * 100:.0f}%)"
                            )
                else:
                    focus_x = editor.detect_face_focus_x(
                        video_path,
                        (s + length * 0.15, s + length * 0.45, s + length * 0.78),
                    )
                    if focus_x is not None:
                        use_mode = "crop"
                    else:
                        emit(f"Shorts {idx}: фокус не найден — {('размытый фон' if vmode == 'blur' else 'кроп по центру')}", "debug")
            if subtitles_enabled and mapped_words:
                try:
                    ass = shorts_dir / f".{stem}_short_{idx}.ass"
                    si = subtitles.write_subtitle_file(
                        ass, mapped_words, [(s, e)], pf=pf, mask=censor_enabled,
                        width=1080, height=1920, font=font, vertical=True, style=sub_style,
                    )
                    if si:
                        subs_path = ass
                except Exception as exc:  # noqa: BLE001
                    emit(f"Shorts: субтитры не созданы ({exc})", "debug")
                    subs_path = None
            short_zoom_times = None
            if reaction_zoom and energy_peaks:
                local_peaks = []
                for pk in energy_peaks:
                    try:
                        ps = float(pk.get("start", 0.0) or 0.0)
                        pe = max(ps, float(pk.get("end", ps) or ps))
                        pt = float(pk.get("time", (ps + pe) / 2.0) or 0.0)
                    except (TypeError, ValueError):
                        continue
                    if pe < float(s) or ps > float(e):
                        continue
                    lo, hi = max(ps, float(s)), min(pe, float(e))
                    if hi <= lo:
                        continue
                    local_peaks.append({
                        "start": round(lo - float(s), 3),
                        "end": round(hi - float(s), 3),
                        "time": round(max(0.0, min(float(e) - float(s), pt - float(s))), 3),
                        "score": pk.get("score"),
                    })
                short_zoom_times = audio_events.zoom_times_from_peaks(
                    local_peaks, max(0.1, float(e) - float(s)), limit=2,
                ) or None
                if short_zoom_times:
                    emit(f"Shorts {idx}: авто-зум на реакциях — {len(short_zoom_times)}")
            editor.render_keep_ranges(
                video_path, [(float(s), float(e))], short_path,
                fmt="vertical", vertical_mode=use_mode, max_height=max_height,
                encoder=encoder, subs_path=subs_path, log=log, crop_x=focus_x,
                crop_keyframes=crop_keyframes, zoom_times=short_zoom_times,
                zoom_vertical=True,
            )
            thumb = short_path.with_suffix(".jpg")
            try:
                editor.make_thumbnail(short_path, thumb, at_sec=min(0.8, max(0.1, (e - s) / 3.0)))
            except Exception:
                pass
            rel_file = short_path.relative_to(OUTPUT_DIR).as_posix() if short_path.is_relative_to(OUTPUT_DIR) else str(short_path)
            rel_thumb = thumb.relative_to(OUTPUT_DIR).as_posix() if thumb.is_file() and thumb.is_relative_to(OUTPUT_DIR) else ""
            title_text = (str(base_title or "Shorts").strip()[:56] + " #shorts").strip()
            hook_words = []
            for w in mapped_words or []:
                try:
                    wt = float(w.get("start", 0.0) or 0.0)
                except (TypeError, ValueError):
                    continue
                if float(s) <= wt < min(float(e), float(s) + 2.2):
                    txt = str(w.get("word") or "").strip()
                    if txt:
                        hook_words.append(txt)
            hook_text = " ".join(hook_words)[:120]
            if hook_text:
                emit(f"Shorts {idx}: хук в начале — «{hook_text}»", "debug")
            shorts.append({
                "title": title_text,
                "file": rel_file,
                "preview": rel_thumb,
                "duration": round(float(e) - float(s), 2),
                "start": round(float(s), 2),
                "end": round(float(e), 2),
                "format": "vertical",
                "hook": hook_text,
                "crop": "dynamic" if crop_keyframes else use_mode,
            })
            emit(f"Shorts {idx}: готово ({e - s:.0f} с)", "success")
        except Exception as exc:  # noqa: BLE001
            emit(f"Shorts {idx} не создан: {exc}", "warn")
        finally:
            try:
                if subs_path and Path(subs_path).is_file():
                    Path(subs_path).unlink()
            except OSError:
                pass
    return shorts
