# -*- coding: utf-8 -*-
"""Эталонный набор моментов и оценка качества их выбора.

Формат data/reference_sets.json:
[{"name": "...", "duration": 480, "transcript": "...", "expected": [[start, end], ...],
  "words": [{"start": 0, "end": .4, "word": "..."}]}]
Если words нет, они равномерно строятся из transcript — этого достаточно для
сравнения версий эвристик между собой.
"""
from __future__ import annotations

import json
import re
import sys
import threading
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .config import DATA_DIR, OUTPUT_DIR
from .history import load_history

REFERENCE_PATH = DATA_DIR / "reference_sets.json"
_LOCK = threading.RLock()


def load_reference_sets() -> List[dict]:
    if not REFERENCE_PATH.is_file():
        return []
    try:
        data = json.loads(REFERENCE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_reference_sets(items: Sequence[dict]) -> List[dict]:
    clean = []
    for raw in items or []:
        if isinstance(raw, dict):
            clean.append(raw)
    REFERENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = REFERENCE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(REFERENCE_PATH)
    return clean


def words_from_transcript(transcript: str, duration: float) -> List[dict]:
    """Строит приблизительные пословные таймкоды из текста для сравнения версий."""
    dur = float(duration or 0.0)
    if dur <= 0 or not transcript:
        return []
    tokens = re.findall(r"[A-Za-zА-Яа-яЁё0-9]+(?:[.!?…]+)?", str(transcript))
    if not tokens:
        return []
    start = min(0.5, dur * 0.02)
    end = max(start + 0.1, dur - 0.5)
    step = (end - start) / float(len(tokens))
    words = []
    for i, tok in enumerate(tokens):
        ws = start + i * step
        we = ws + max(0.12, step * 0.78)
        words.append({"start": round(ws, 3), "end": round(min(end, we), 3), "word": tok})
    return words


def build_starter_sets(limit: int = 3) -> List[dict]:
    """Собирает стартовый эталон из готовых длинных роликов и их Shorts-окон."""
    out: List[dict] = []
    for rec in load_history():
        if len(out) >= limit:
            break
        if str(rec.get("mode") or "") not in ("long", "local"):
            continue
        try:
            dur = float(rec.get("duration") or 0.0)
        except (TypeError, ValueError):
            continue
        if dur < 180.0:
            continue
        rel = str(rec.get("file") or "").replace("\\", "/")
        if not rel:
            continue
        meta_path = (OUTPUT_DIR / rel).with_suffix(".json")
        transcript = ""
        meta_words = []
        try:
            if meta_path.is_file():
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                transcript = str(meta.get("transcript_masked") or "")
                if isinstance(meta.get("words"), list):
                    meta_words = [w for w in meta.get("words") if isinstance(w, dict) and w.get("word")]
        except Exception:
            transcript = ""
        if len(transcript) < 80:
            transcript = str(rec.get("description") or "")
        if len(transcript) < 40 and not meta_words:
            continue
        expected: List[List[float]] = []
        for sh in rec.get("shorts") or []:
            if not isinstance(sh, dict):
                continue
            try:
                s, e = float(sh.get("start") or 0.0), float(sh.get("end") or 0.0)
            except (TypeError, ValueError):
                continue
            if e > s + 1.0 and 0 <= s < dur:
                expected.append([round(s, 2), round(min(dur, e), 2)])
        if not expected:
            # Нет Shorts — берём окно из vod_time, если оно есть.
            m = re.search(r"(\d+):(\d+)[–-](\d+):(\d+)", str(rec.get("vod_time") or ""))
            if m:
                s = int(m.group(1)) * 60 + int(m.group(2))
                e = int(m.group(3)) * 60 + int(m.group(4))
                if 0 <= s < e <= dur + 1:
                    expected.append([float(s), float(min(dur, e))])
        if not expected:
            continue
        entry = {
            "name": f"{rec.get('channel') or 'stream'}_{rec.get('id') or len(out) + 1}",
            "record_id": rec.get("id") or "",
            "title": str(rec.get("title") or ""),
            "duration": round(dur, 2),
            "transcript": transcript[:12000],
            "expected": expected[:3],
            "source": "starter_from_existing_shorts",
        }
        if meta_words:
            entry["words"] = meta_words[:25000]
        out.append(entry)
    return out


def _iou(a: Tuple[float, float], b: Tuple[float, float]) -> float:
    inter = max(0.0, min(float(a[1]), float(b[1])) - max(float(a[0]), float(b[0])))
    union = max(float(a[1]), float(b[1])) - min(float(a[0]), float(b[0]))
    return inter / union if union > 0 else 0.0


def evaluate_set(raw: dict) -> dict:
    from . import shorts

    name = str(raw.get("name") or "reference")
    duration = float(raw.get("duration") or 0.0)
    expected = []
    for pair in raw.get("expected") or []:
        try:
            s, e = float(pair[0]), float(pair[1])
        except (TypeError, ValueError, IndexError):
            continue
        if e > s + 1.0:
            expected.append((max(0.0, s), min(duration or e, e)))
    predicted = None
    long_mode = raw.get("kind") == "long" and isinstance(raw.get("messages"), list)
    if long_mode:
        from .chat_analyzer import find_long_windows

        opts = dict(raw.get("options") or {"long_minutes": 0, "long_count": 0})
        res = find_long_windows(raw.get("messages") or [], duration, opts)
        predicted = [
            (float(m["start"]), float(m["end"]))
            for m in (res.get("moments") or [])
            if isinstance(m, dict) and "start" in m and "end" in m
        ]
        words = [{"start": 0.0, "end": 1.0, "word": "chat"}]
    else:
        words = raw.get("words") if isinstance(raw.get("words"), list) and raw.get("words") else None
        if not words:
            words = words_from_transcript(str(raw.get("transcript") or ""), duration)
    if not expected or duration <= 0 or not words:
        return {
            "name": name, "error": "нет слов/ожидаемых окон/длительности",
            "expected": [[a, b] for a, b in expected], "predicted": [],
            "avg_iou": 0.0, "recall": 0.0, "precision": 0.0, "f1": 0.0,
        }
    if predicted is None:
        predicted = shorts.pick_short_windows(words, duration, count=len(expected), window_sec=40.0)
    pairs = []
    for exp in expected:
        best_iou, best_pred = 0.0, None
        for pred in predicted:
            val = _iou(exp, pred)
            if val > best_iou:
                best_iou, best_pred = val, pred
        pairs.append({"expected": [round(exp[0], 2), round(exp[1], 2)],
                      "predicted": [round(best_pred[0], 2), round(best_pred[1], 2)] if best_pred else None,
                      "iou": round(best_iou, 3)})
    hit_threshold = 0.35
    hits = sum(1 for p in pairs if p["iou"] >= hit_threshold)
    recall = hits / float(len(expected))
    matched_pred = 0
    for pred in predicted:
        if max((_iou(pred, exp) for exp in expected), default=0.0) >= hit_threshold:
            matched_pred += 1
    precision = matched_pred / float(len(predicted)) if predicted else 0.0
    f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    avg_iou = sum(p["iou"] for p in pairs) / float(len(pairs)) if pairs else 0.0
    return {
        "name": name,
        "record_id": raw.get("record_id") or "",
        "duration": round(duration, 2),
        "expected": [[round(a, 2), round(b, 2)] for a, b in expected],
        "predicted": [[round(a, 2), round(b, 2)] for a, b in predicted],
        "matches": pairs,
        "avg_iou": round(avg_iou, 3),
        "recall": round(recall, 3),
        "precision": round(precision, 3),
        "f1": round(f1, 3),
        "words_source": "long_chat" if long_mode else ("provided" if raw.get("words") else "transcript_approx"),
    }


def evaluate_all(sets: Optional[Sequence[dict]] = None) -> dict:
    items = list(sets) if sets is not None else load_reference_sets()
    results = [evaluate_set(raw) for raw in items]
    valid = [r for r in results if not r.get("error")]
    if valid:
        avg = lambda key: round(sum(float(r.get(key) or 0.0) for r in valid) / len(valid), 3)
        summary = {"avg_iou": avg("avg_iou"), "recall": avg("recall"), "precision": avg("precision"), "f1": avg("f1")}
    else:
        summary = {"avg_iou": 0.0, "recall": 0.0, "precision": 0.0, "f1": 0.0}
    return {"ok": True, "count": len(results), "summary": summary, "results": results}


def add_reference_entry(raw: dict) -> dict:
    """Добавляет ручной эталон (в т.ч. длинные окна с чатом) в reference_sets.json."""
    if not isinstance(raw, dict):
        raise ValueError("эталон должен быть JSON-объектом")
    duration = float(raw.get("duration") or 0.0)
    expected = []
    for pair in raw.get("expected") or []:
        try:
            s, e = float(pair[0]), float(pair[1])
        except (TypeError, ValueError, IndexError):
            continue
        if e > s + 1.0 and 0.0 <= s < e <= max(duration + 1.0, e):
            expected.append([round(s, 2), round(e, 2)])
    if duration <= 0 or not expected:
        raise ValueError("нужны duration > 0 и корректные expected-окна")
    entry = dict(raw)
    entry["name"] = str(raw.get("name") or f"manual_{len(load_reference_sets()) + 1}")
    entry["duration"] = duration
    entry["expected"] = expected
    entry["source"] = raw.get("source") or "manual"
    sets = load_reference_sets()
    sets = [s for s in sets if str(s.get("name") or "") != entry["name"]]
    sets.append(entry)
    save_reference_sets(sets)
    return entry


def quality_statistics() -> dict:
    """Сводка по истории, эталонам и оценкам пользователей."""
    items = load_history()
    by_mode: Dict[str, dict] = {}
    for rec in items:
        mode = str(rec.get("mode") or "other")
        info = by_mode.setdefault(mode, {"count": 0, "duration_sum": 0.0, "with_shorts": 0})
        info["count"] += 1
        try:
            info["duration_sum"] += float(rec.get("duration") or 0.0)
        except (TypeError, ValueError):
            pass
        if rec.get("shorts"):
            info["with_shorts"] += 1
    for info in by_mode.values():
        info["avg_duration"] = round(info["duration_sum"] / max(1, info["count"]), 1)
        info.pop("duration_sum", None)
    feedback = {"up": 0, "down": 0, "by_mode": {}}
    try:
        from . import feedback as fb_mod
        for entry in fb_mod.load_feedback():
            rating = int(entry.get("rating") or 0)
            if rating > 0:
                feedback["up"] += 1
            elif rating < 0:
                feedback["down"] += 1
            mode = str((entry.get("meta") or {}).get("mode") or (entry.get("record") or {}).get("mode") or "other")
            bm = feedback["by_mode"].setdefault(mode, {"up": 0, "down": 0})
            if rating > 0:
                bm["up"] += 1
            elif rating < 0:
                bm["down"] += 1
    except Exception:
        pass
    refs = load_reference_sets()
    return {
        "records": len(items),
        "by_mode": by_mode,
        "feedback": feedback,
        "references": len(refs),
        "long_references": sum(1 for r in refs if r.get("kind") == "long" or r.get("messages")),
    }


def _main(argv: Sequence[str]) -> int:
    if "--build-starter" in argv:
        sets = build_starter_sets(limit=3)
        save_reference_sets(sets)
        print(f"Сохранено эталонных наборов: {len(sets)} ({REFERENCE_PATH})")
    if "--stats" in argv:
        print(json.dumps(quality_statistics(), ensure_ascii=False, indent=2))
        return 0
    if "--add-reference" in argv:
        idx = list(argv).index("--add-reference")
        if idx + 1 >= len(argv):
            print("Укажите путь к JSON-файлу эталона")
            return 2
        raw = json.loads(Path(argv[idx + 1]).read_text(encoding="utf-8"))
        entry = add_reference_entry(raw)
        print(f"Добавлен эталон «{entry['name']}» ({len(entry['expected'])} окон)")
        return 0
    result = evaluate_all()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
