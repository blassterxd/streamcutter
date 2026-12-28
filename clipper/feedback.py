# -*- coding: utf-8 -*-
"""Оценки готовых роликов и веса выбора моментов по обратной связи."""
from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from .config import DATA_DIR

FEEDBACK_PATH = DATA_DIR / "feedback.json"
_LOCK = threading.RLock()

REASON_LABELS = {
    "boring": "Скучно / вода",
    "mid_sentence": "Начало с середины фразы",
    "low_chat": "Мало чата / реакции",
    "too_long": "Слишком растянуто",
    "bad_hook": "Слабый хук в начале",
    "good": "Хороший момент",
    "good_hook": "Зацепило начало",
    "good_cut": "Удачные границы",
}


def _load() -> List[dict]:
    if not FEEDBACK_PATH.is_file():
        return []
    try:
        data = json.loads(FEEDBACK_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save(items: List[dict]) -> None:
    FEEDBACK_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = FEEDBACK_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(FEEDBACK_PATH)


def load_feedback() -> List[dict]:
    with _LOCK:
        return _load()


def record_feedback(record_id: str, rating: int, reasons: Optional[List[str]] = None, record: Optional[dict] = None) -> dict:
    """Сохраняет/обновляет оценку записи (+1 — нравится, -1 — нет)."""
    rid = str(record_id or "").strip()
    try:
        val = 1 if int(rating) > 0 else (-1 if int(rating) < 0 else 0)
    except (TypeError, ValueError):
        val = 0
    if not rid:
        raise ValueError("Не указан идентификатор записи")
    clean_reasons = []
    for r in reasons or []:
        key = str(r or "").strip()
        if key and key not in clean_reasons:
            clean_reasons.append(key[:40])
    with _LOCK:
        items = _load()
        prev = next((x for x in items if str(x.get("record_id") or "") == rid), None)
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        features = {}
        raw_feats = (record or {}).get("features") if isinstance((record or {}).get("features"), dict) else (prev or {}).get("features")
        if isinstance(raw_feats, dict):
            for key in ("hook", "sentence", "filler", "silence", "density", "chat", "duration"):
                if key in raw_feats:
                    try:
                        features[key] = round(float(raw_feats[key]), 3)
                    except (TypeError, ValueError):
                        pass
        entry = {
            "record_id": rid,
            "rating": val,
            "reasons": clean_reasons,
            "features": features,
            "updated_at": now,
            "created_at": (prev or {}).get("created_at") or now,
            "title": str((record or prev or {}).get("title") or "")[:160],
            "channel": str((record or prev or {}).get("channel") or "")[:80],
            "mode": str((record or prev or {}).get("mode") or "")[:40],
        }
        if val == 0 and not clean_reasons:
            items = [x for x in items if str(x.get("record_id") or "") != rid]
        elif prev is not None:
            prev.update(entry)
        else:
            items.append(entry)
        _save(items[:2000])
        return entry


def feedback_map() -> Dict[str, int]:
    return {str(x.get("record_id") or ""): int(x.get("rating") or 0) for x in load_feedback() if x.get("record_id")}


def selection_weights() -> Dict[str, float]:
    """Веса эвристик выбора моментов, слегка подстроенные под оценки пользователя."""
    weights = {
        "hook": 1.0,
        "sentence": 1.0,
        "filler": 1.0,
        "silence": 1.0,
        "chat": 1.0,
        "length": 1.0,
    }
    items = load_feedback()
    neg = [x for x in items if int(x.get("rating") or 0) < 0]
    pos = [x for x in items if int(x.get("rating") or 0) > 0]
    reason_count: Dict[str, int] = {}
    for x in neg:
        for r in x.get("reasons") or []:
            reason_count[str(r)] = reason_count.get(str(r), 0) + 1
    # Негативные оценки усиливают соответствующие фильтры; положительные — слегка смягчают.
    weights["filler"] += min(0.6, 0.12 * reason_count.get("boring", 0))
    weights["hook"] += min(0.6, 0.12 * (reason_count.get("bad_hook", 0) + reason_count.get("boring", 0)))
    weights["sentence"] += min(0.7, 0.15 * reason_count.get("mid_sentence", 0))
    weights["chat"] += min(0.7, 0.15 * reason_count.get("low_chat", 0))
    weights["length"] += min(0.5, 0.1 * reason_count.get("too_long", 0))
    if pos:
        damp = 1.0 / (1.0 + 0.04 * len(pos))
        for key in ("filler", "hook", "sentence", "chat", "length"):
            if weights[key] > 1.0:
                weights[key] = 1.0 + (weights[key] - 1.0) * max(0.4, damp)
    # Обучение на сохранённых признаках моментов: сравниваем средние у хороших и плохих.
    def _mean(group: List[dict], key: str):
        vals = [float((x.get("features") or {}).get(key)) for x in group if (x.get("features") or {}).get(key) is not None]
        return (sum(vals) / len(vals)) if vals else None

    if pos and neg:
        for key, weight_key, gain in (
            ("hook", "hook", 0.35), ("sentence", "sentence", 0.35),
            ("density", "hook", 0.18), ("chat", "chat", 0.4),
            ("filler", "filler", 0.5), ("silence", "silence", 0.45),
            ("duration", "length", 0.12),
        ):
            pm, nm = _mean(pos, key), _mean(neg, key)
            if pm is None or nm is None:
                continue
            diff = (pm - nm) if key in ("hook", "sentence", "density", "chat") else (nm - pm)
            if diff:
                weights[weight_key] += max(-0.25, min(gain, diff * gain))
    elif neg:
        # Если хороших оценок ещё нет — осторожно усиливаем проблемные признаки.
        avg_filler = _mean(neg, "filler")
        avg_silence = _mean(neg, "silence")
        avg_hook = _mean(neg, "hook")
        avg_dur = _mean(neg, "duration")
        if avg_filler is not None and avg_filler > 0.2:
            weights["filler"] += min(0.3, avg_filler * 0.5)
        if avg_silence is not None and avg_silence > 0.12:
            weights["silence"] += min(0.3, avg_silence * 0.8)
        if avg_hook is not None and avg_hook < 0.35:
            weights["hook"] += 0.2
        if avg_dur is not None and avg_dur > 8.0:
            weights["length"] += 0.12
    for key in weights:
        weights[key] = round(max(0.5, min(2.5, float(weights[key]))), 3)
    return weights


def feedback_summary() -> dict:
    items = load_feedback()
    up = sum(1 for x in items if int(x.get("rating") or 0) > 0)
    down = sum(1 for x in items if int(x.get("rating") or 0) < 0)
    reasons: Dict[str, int] = {}
    for x in items:
        for r in x.get("reasons") or []:
            reasons[str(r)] = reasons.get(str(r), 0) + 1
    return {
        "total": len(items),
        "up": up,
        "down": down,
        "weights": selection_weights(),
        "reasons": reasons,
        "by_record": feedback_map(),
    }
