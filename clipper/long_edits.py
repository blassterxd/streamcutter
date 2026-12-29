# -*- coding: utf-8 -*-
"""Дополнительная чистка длинных роликов: реклама, паузы, «вода» и ключевые моменты."""
from __future__ import annotations

import re
from typing import Dict, List, Sequence, Tuple

from .chat_analyzer import MIN_LONG_SECONDS

AD_RE = re.compile(
    r"(промокод|на\s+правах\s+реклам|спонсор|рекламн|по\s+ссылке\s+в\s+описании|"
    r"ссылка\s+в\s+описании|подключайся|розыгрыш|скидк|партнёрск|партнерск|"
    r"пользуйся\s+промокодом|переходи\s+по\s+ссылке)",
    re.IGNORECASE,
)
FILLER_WORDS = {
    "э", "эм", "ээ", "эээ", "ну", "типа", "короче", "вот", "блин", "значит",
    "как", "бы", "так", "сказать", "в", "общем", "это", "самое", "реально",
    "просто", "понимаешь", "понимаете", "слушай", "слушайте", "короче", "мм",
}
HOOK_RE = re.compile(
    r"\b(что|как|почему|зачем|представь|смотри|глянь|оказывается|внезапно|"
    r"серьёзно|реально|просто|заметь|главное|секрет|правда|никогда|всегда|"
    r"должен|нельзя|невозможно|офигеть|жесть|срочно|стоп|слушай)\b",
    re.IGNORECASE,
)


def speech_blocks(words: Sequence[dict], min_gap: float = 2.2) -> List[dict]:
    blocks: List[dict] = []
    for w in words or []:
        text = str(w.get("word") or "").strip()
        if not text:
            continue
        try:
            ws = float(w.get("start", 0.0) or 0.0)
            we = max(ws, float(w.get("end", ws) or ws))
        except (TypeError, ValueError):
            continue
        if blocks and ws - blocks[-1]["end"] <= min_gap:
            blocks[-1]["end"] = max(blocks[-1]["end"], we)
            blocks[-1]["words"].append((ws, we, text))
        else:
            blocks.append({"start": ws, "end": we, "words": [(ws, we, text)]})
    return blocks


def _overlap_len(a: float, b: float, ranges: Sequence[Tuple[float, float]]) -> float:
    total = 0.0
    for s, e in ranges:
        lo = max(a, float(s))
        hi = min(b, float(e))
        if hi > lo:
            total += hi - lo
    return total


def plan_long_cleanup(
    words: Sequence[dict],
    keep: Sequence[Tuple[float, float]],
    duration: float,
    min_final: float = MIN_LONG_SECONDS,
    silence_ranges: Optional[Sequence[Tuple[float, float]]] = None,
) -> Tuple[List[Tuple[float, float]], dict]:
    """Возвращает новые keep-диапазоны без рекламы, длинных пауз и «воды».

    Удаляет не больше, чем позволяет минимальная длительность 8 минут.
    """
    ranges = sorted((float(s), float(e)) for s, e in (keep or []) if float(e) - float(s) > 0.1)
    info = {"ads": 0, "silences": 0, "filler": 0, "removed_sec": 0.0, "cuts": []}
    if not ranges or not words:
        return ranges, info
    total_before = sum(e - s for s, e in ranges)
    available = max(0.0, total_before - min(float(min_final), total_before))
    if available < 1.0:
        return ranges, info
    blocks = speech_blocks(words)
    candidates: List[Dict[str, object]] = []

    def add_cut(start: float, end: float, priority: int, kind: str) -> None:
        start = max(0.0, min(float(duration), float(start)))
        end = max(0.0, min(float(duration), float(end)))
        overlap = _overlap_len(start, end, ranges)
        if end - start < 1.2 or overlap < 1.0:
            return
        candidates.append({"start": start, "end": end, "priority": priority, "kind": kind, "len": overlap})

    for b in blocks:
        text = " ".join(x[2] for x in b["words"])
        hits = {m.group(0).lower() for m in AD_RE.finditer(text)}
        if "промокод" in text.lower() or "на правах реклам" in text.lower() or len(hits) >= 2:
            add_cut(b["start"] - 0.7, b["end"] + 0.9, 0, "ads")

    for s, e in ranges:
        ws = [(ws, we, text) for ws, we, text in
              ((float(w.get("start", 0.0) or 0.0), max(float(w.get("start", 0.0) or 0.0), float(w.get("end", 0.0) or 0.0)), str(w.get("word") or "").strip())
               for w in words) if text and we > s and ws < e]
        ws.sort(key=lambda x: x[0])
        for prev, nxt in zip(ws, ws[1:]):
            gap = nxt[0] - prev[1]
            if gap >= 3.2:
                if silence_ranges is not None:
                    # Режем разрыв только если там действительно тишина, а не
                    # звук игры/смотримое видео без речи (иначе теряется контекст).
                    lo, hi = prev[1] + 0.35, nxt[0] - 0.35
                    if hi <= lo:
                        continue
                    silence_ov = _overlap_len(lo, hi, silence_ranges)
                    if silence_ov < max(1.5, gap * 0.6):
                        continue
                add_cut(prev[1] + 0.35, nxt[0] - 0.35, 1, "silences")

        for b in blocks:
            if b["end"] <= s or b["start"] >= e:
                continue
            tokens = [x[2].lower().strip(".,!?;:—-\"'()") for x in b["words"]]
            tokens = [t for t in tokens if t]
            if len(tokens) < 10 or (b["end"] - b["start"]) < 5.5:
                continue
            filler = sum(1 for t in tokens if t in FILLER_WORDS)
            unique = len(set(tokens))
            if filler / len(tokens) >= 0.42 and unique / len(tokens) <= 0.62:
                add_cut(b["start"] - 0.35, b["end"] + 0.45, 2, "filler")

    if not candidates:
        return ranges, info
    candidates.sort(key=lambda c: (int(c["priority"]), float(c["start"]), float(c["end"])))
    merged: List[Dict[str, object]] = []
    for c in candidates:
        if merged and float(c["start"]) <= float(merged[-1]["end"]) + 0.4:
            merged[-1]["end"] = max(float(merged[-1]["end"]), float(c["end"]))
            merged[-1]["priority"] = min(int(merged[-1]["priority"]), int(c["priority"]))
            merged[-1]["kinds"] = set(merged[-1].get("kinds", {merged[-1]["kind"]})) | {c["kind"]}
        else:
            merged.append({"start": float(c["start"]), "end": float(c["end"]), "priority": int(c["priority"]), "kind": c["kind"], "kinds": {c["kind"]}})
    accepted: List[Tuple[float, float]] = []
    used = 0.0
    for c in merged:
        length = _overlap_len(float(c["start"]), float(c["end"]), ranges)
        if length < 1.0:
            continue
        if used + length > available + 0.05:
            continue
        used += length
        accepted.append((float(c["start"]), float(c["end"])))
        for kind in c.get("kinds", {c["kind"]}):
            if kind in ("ads", "silences", "filler"):
                info[kind] += 1
        info["cuts"].append({"start": round(float(c["start"]), 2), "end": round(float(c["end"]), 2), "kinds": sorted(c.get("kinds", {c["kind"]}))})
    if not accepted:
        return ranges, info
    # Вычитаем принятые куски из keep-диапазонов.
    new_keep = editor_subtract(ranges, accepted)
    new_keep = [(round(s, 3), round(e, 3)) for s, e in new_keep if e - s > 0.4]
    if not new_keep:
        return ranges, {"ads": 0, "silences": 0, "filler": 0, "removed_sec": 0.0, "cuts": []}
    info["removed_sec"] = round(total_before - sum(e - s for s, e in new_keep), 2)
    return new_keep, info


def editor_subtract(ranges: Sequence[Tuple[float, float]], removes: Sequence[Tuple[float, float]]) -> List[Tuple[float, float]]:
    result = [(float(a), float(b)) for a, b in ranges]
    for rs, re_ in remove_merge(removes):
        new_result: List[Tuple[float, float]] = []
        for s, e in result:
            if re_ <= s + 0.01 or rs >= e - 0.01:
                new_result.append((s, e))
                continue
            if rs > s + 0.01:
                new_result.append((s, min(rs, e)))
            if re_ < e - 0.01:
                new_result.append((max(re_, s), e))
        result = new_result
    return sorted((s, e) for s, e in result if e - s > 0.3)


def remove_merge(ranges: Sequence[Tuple[float, float]]) -> List[Tuple[float, float]]:
    items = sorted((float(s), float(e)) for s, e in ranges if float(e) > float(s))
    merged: List[List[float]] = []
    for s, e in items:
        if merged and s <= merged[-1][1] + 0.05:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return [(a, b) for a, b in merged]


def find_highlights(words: Sequence[dict], duration: float, limit: int = 4,
                    energy_peaks: Optional[Sequence[dict]] = None) -> List[dict]:
    """Находит 2–4 выразительных момента (вопрос/восклицание/крючок/громкая реакция)."""
    from . import audio_events

    dur = float(duration or 0.0)
    if dur <= 0 or not words:
        return []
    blocks = speech_blocks(words, min_gap=1.4)
    scored: List[dict] = []
    for b in blocks:
        text = " ".join(x[2] for x in b["words"]).strip()
        if not text or (b["end"] - b["start"]) < 0.8:
            continue
        score = 0.0
        if "?" in text:
            score += 2.6
        if "!" in text:
            score += 2.0
        if HOOK_RE.search(text):
            score += 1.6
        if len(text.split()) >= 5:
            score += 0.4
        if energy_peaks:
            e_score = audio_events.score_window(energy_peaks, float(b["start"]), float(b["end"]))
            if e_score > 0:
                score += 3.0 * e_score
        if score <= 0:
            continue
        start = max(0.0, min(dur, float(b["start"])))
        scored.append({
            "time": round(start, 2),
            "text": re.sub(r"\s+", " ", text)[:140],
            "score": round(score, 2),
        })
    scored.sort(key=lambda x: (-x["score"], x["time"]))
    out: List[dict] = []
    for item in scored:
        if any(abs(item["time"] - x["time"]) < 8.0 for x in out):
            continue
        out.append(item)
        if len(out) >= max(1, int(limit)):
            break
    out.sort(key=lambda x: x["time"])
    return out
