# -*- coding: utf-8 -*-
"""Список отслеживаемых Twitch-каналов и проверка новых VOD."""
from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path
from typing import List

from .config import DATA_DIR
from .twitch_gql import TwitchGQL, normalize_login

WATCH_PATH = DATA_DIR / "watch.json"
_LOCK = threading.RLock()


def _load() -> List[dict]:
    if not WATCH_PATH.is_file():
        return []
    try:
        data = json.loads(WATCH_PATH.read_text(encoding="utf-8"))
        items = data.get("channels") if isinstance(data, dict) else data
        return [x for x in (items or []) if isinstance(x, dict) and x.get("channel")]
    except Exception:
        return []


def _save(items: List[dict]) -> None:
    WATCH_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = WATCH_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps({"channels": items}, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(WATCH_PATH)


def load_watch() -> List[dict]:
    with _LOCK:
        return _load()


def add_channel(value: str) -> List[dict]:
    login = normalize_login(value or "")
    if not login:
        raise ValueError("Укажите логин канала Twitch или ссылку на канал")
    with _LOCK:
        items = _load()
        if not any(str(x.get("channel") or "") == login for x in items):
            items.append({
                "channel": login,
                "known_ids": [],
                "last_checked": "",
                "new_vods": [],
            })
            _save(items)
        return items


def remove_channel(value: str) -> List[dict]:
    login = normalize_login(value or "") or str(value or "").strip().lower()
    with _LOCK:
        items = [x for x in _load() if str(x.get("channel") or "") != login]
        _save(items)
        return items


def check_channels(timeout: float = 15.0) -> List[dict]:
    """Проверяет последние VOD; при первом запуске просто запоминает текущие."""
    gql = TwitchGQL(timeout=timeout)
    with _LOCK:
        items = _load()
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        for item in items:
            login = str(item.get("channel") or "")
            try:
                videos = gql.get_videos(login, first=5)
            except Exception as exc:  # noqa: BLE001
                item["last_error"] = str(exc)[:200]
                item["last_checked"] = now
                continue
            known = [str(x) for x in (item.get("known_ids") or []) if x]
            known_set = set(known)
            first_check = not known and not item.get("last_checked")
            if first_check:
                new_items = []
            else:
                new_items = [v for v in videos if str(v.get("id") or "") not in known_set]
            current_ids = [str(v.get("id") or "") for v in videos if v.get("id")]
            item["known_ids"] = list(dict.fromkeys(current_ids + known))[:30]
            item["last_checked"] = now
            item["last_error"] = ""
            item["new_vods"] = [
                {
                    "id": str(v.get("id") or ""),
                    "title": str(v.get("title") or ""),
                    "created_at": str(v.get("created_at") or ""),
                    "game": str(v.get("game") or ""),
                    "url": f"https://www.twitch.tv/videos/{v.get('id')}",
                }
                for v in new_items[:5]
            ]
        _save(items)
        return items
