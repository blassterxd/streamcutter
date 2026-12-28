# -*- coding: utf-8 -*-
"""Главы (таймкоды) для длинных видео."""
from __future__ import annotations

import json
import re
from typing import List, Optional, Sequence


def _fmt_ts(seconds: float) -> str:
    total = max(0, int(round(float(seconds or 0.0))))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _clean_words_for_title(words: Sequence[str], limit: int = 42) -> str:
    text = re.sub(r"\s+", " ", " ".join(words)).strip(" .,;:—-«»\"'")
    if not text:
        return ""
    if len(text) > limit:
        cut = text[:limit]
        pos = cut.rfind(" ")
        text = cut[:pos].rstrip(" .,;:—-") if pos >= int(limit * 0.5) else cut.rstrip()
    text = text.strip(" .,;:—-")
    return (text[0].upper() + text[1:]) if text else ""


def _blocks(words: Sequence[dict]) -> List[dict]:
    """Группирует слова в фразы по паузам и знакам конца предложения."""
    blocks: List[dict] = []
    cur: List[dict] = []

    def flush() -> None:
        if not cur:
            return
        blocks.append({
            "start": float(cur[0]["start"]),
            "end": float(cur[-1]["end"]),
            "text": " ".join(str(x["word"]) for x in cur),
        })
        cur.clear()

    for w in sorted(words or [], key=lambda item: float(item.get("start", 0.0) or 0.0)):
        text = str(w.get("word") or "").strip()
        if not text:
            continue
        try:
            start = float(w.get("start", 0.0) or 0.0)
            end = max(start, float(w.get("end", start) or start))
        except (TypeError, ValueError):
            continue
        if cur:
            gap = start - float(cur[-1]["end"])
            prev_text = str(cur[-1]["word"]).rstrip()
            if gap >= 1.6 or prev_text.endswith((".", "!", "?", "…")):
                flush()
        cur.append({"start": start, "end": end, "word": text})
    flush()
    return blocks


def _keywords_title(text: str, limit: int = 42) -> str:
    """Осмысленное название главы по ключевым словам фрагмента (без LLM)."""
    try:
        from .chat_analyzer import STOPWORDS
    except Exception:  # noqa: BLE001
        STOPWORDS = set()
    words = re.findall(r"[A-Za-zА-Яа-яЁё0-9-]+", str(text or "").lower())
    meaningful = [w for w in words if len(w) >= 4 and w not in STOPWORDS and not w.isdigit()]
    if not meaningful:
        return _clean_words_for_title(str(text or "").split()[:6], limit) or "Обсуждение"
    counts: dict = {}
    order: dict = {}
    for idx, word in enumerate(meaningful):
        counts[word] = counts.get(word, 0) + 1
        order.setdefault(word, idx)
    ranked = sorted(counts, key=lambda w: (-counts[w], order[w], -len(w)))[:3]
    # Сохраняем порядок появления в речи, чтобы название читалось естественно.
    ranked.sort(key=lambda w: order[w])
    title = ", ".join(ranked)
    title = "Обсуждают: " + title
    if len(title) > limit:
        title = title[:limit].rstrip(" ,")
    return title[0].upper() + title[1:] if title else "Обсуждение"


def _llm_chapter_titles(chapters: Sequence[dict], segments: Sequence[str], settings: dict, log=None) -> Optional[List[str]]:
    if not settings or not settings.get("llm_enabled") or not settings.get("chapters_ai", True):
        return None
    try:
        from . import titles as titles_mod
        payload = {
            "chapters": [
                {"index": i + 1, "time": _fmt_ts(ch.get("time", 0)), "speech": (segments[i] if i < len(segments) else ch.get("title") or "")[:700]}
                for i, ch in enumerate(chapters)
            ]
        }
        system = (
            "Ты редактор YouTube-нарезок. Придумай короткие осмысленные названия глав (2–5 слов, до 42 символов) "
            "на русском: о чём именно говорят в этом отрезке. Без мата, эмодзи и общих слов «часть», «начало», «обсуждение». "
            "Верни строго JSON: {\"chapters\":[{\"index\":1,\"title\":\"...\"}]}"
        )
        raw = titles_mod._llm_request(settings, system, json.dumps(payload, ensure_ascii=False))
        items = raw.get("chapters") if isinstance(raw, dict) else None
        if not isinstance(items, list):
            return None
        out: List[str] = []
        for idx in range(len(chapters)):
            title = ""
            for it in items:
                if isinstance(it, dict) and int(it.get("index") or 0) == idx + 1:
                    title = str(it.get("title") or "").strip()
                    break
            if title:
                title = re.sub(r"\s+", " ", title).strip(" .,;:—-")[:42]
                if title:
                    title = title[0].upper() + title[1:]
            out.append(title)
        return out
    except Exception as exc:  # noqa: BLE001
        if log:
            try:
                log(f"Названия глав через LLM не получены: {exc}", "debug")
            except Exception:
                pass
        return None


def build_chapters(
    words: Sequence[dict],
    duration: float,
    target_count: int = 4,
    settings: Optional[dict] = None,
    log=None,
) -> List[dict]:
    """Строит 3–5 глав по фразам, начиная с 0:00 (для длинных роликов)."""
    dur = float(duration or 0.0)
    if dur < 180.0 or not words:
        return []
    blocks = _blocks(words)
    if len(blocks) < 3:
        return []
    count = max(3, min(5, int(target_count)))
    if dur < 300:
        count = min(count, 3)
    step = dur / float(count)
    chapters: List[dict] = [{"time": 0.0, "title": "Начало"}]
    used_times = {0.0}
    for i in range(1, count):
        target = step * i
        lo = target - step * 0.48
        hi = target + step * 0.48
        candidates = [b for b in blocks if lo <= b["start"] <= hi and b["start"] < dur - 20.0]
        if not candidates:
            candidates = [b for b in blocks if b["start"] <= target < b["end"]]
        if not candidates:
            continue
        block = min(candidates, key=lambda b: abs(b["start"] - target))
        start = round(float(block["start"]), 2)
        if start < 10.0 or any(abs(start - t) < 25.0 for t in used_times):
            continue
        chapter_words = str(block.get("text") or "").split()[:8]
        title = _keywords_title(str(block.get("text") or ""), 42) or _clean_words_for_title(chapter_words, 42) or f"Часть {i + 1}"
        chapters.append({"time": start, "title": title})
        used_times.add(start)
    if len(chapters) < 3:
        # при густой речи без пауз добавим равномерные главы, если фраз не хватило
        for i in range(1, 3):
            t = round(step * i, 2)
            if all(abs(t - c["time"]) > 20.0 for c in chapters) and t < dur - 20.0:
                chapters.append({"time": t, "title": f"Часть {i + 1}"})
    chapters.sort(key=lambda c: c["time"])
    if len(chapters) < 2:
        return []
    # Собираем текст каждого отрезка для LLM и запасного названия по ключевым словам.
    segments: List[str] = []
    for i, ch in enumerate(chapters):
        start = float(ch.get("time") or 0.0)
        end = float(chapters[i + 1].get("time") or dur) if i + 1 < len(chapters) else dur
        text = " ".join(
            str(b.get("text") or "") for b in blocks
            if float(b.get("end") or 0) > start and float(b.get("start") or 0) < end
        )
        segments.append(text)
        if text.strip():
            ch["title"] = _keywords_title(text, 42)
    llm_titles = _llm_chapter_titles(chapters, segments, settings or {}, log=log)
    if llm_titles:
        for ch, title in zip(chapters, llm_titles):
            if title:
                ch["title"] = title
    return chapters


def format_chapters(chapters: Sequence[dict]) -> str:
    if not chapters:
        return ""
    lines = ["Главы:"]
    for ch in chapters:
        lines.append(f"{_fmt_ts(ch.get('time', 0.0))} {ch.get('title') or ''}".rstrip())
    return "\n".join(lines)
