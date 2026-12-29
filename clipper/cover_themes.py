# -*- coding: utf-8 -*-
"""Безопасные тематические фоны для обложек.

Картинки ищутся через Openverse API только среди CC0 / Public Domain Mark,
скачиваются в локальный кэш и переиспользуются. При отсутствии сети или
результатов обложка просто собирается по-старому — без ошибок.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import threading
import time
from pathlib import Path
from typing import Callable, Iterable, List, Optional

import requests

from .config import DATA_DIR

THEMES_DIR = DATA_DIR / "cover_themes"
CACHE_DIR = THEMES_DIR / "cache"
LOCAL_DIR = THEMES_DIR / "local"
CREDITS_PATH = THEMES_DIR / "credits.json"
OPENVERSE_URL = "https://api.openverse.org/v1/images/"
USER_AGENT = "StreamCutter/1.0 (local video editor; cover-theme cache)"
_LOCK = threading.Lock()
_MAX_BYTES = 5 * 1024 * 1024
_MISS_TTL = 24 * 3600.0

_RULES = (
    (("дота", "dota", "кс", "cs2", "counter-strike", "valorant", "валорант", "лига", "league", "ранкед", "катка"),
     ("esports arena lights", "gaming setup neon", "cyberpunk city night")),
    (("хоррор", "ужас", "страш", "монстр", "зомби", "dead by daylight", "фнаф", "fnaf"),
     ("dark fog forest", "haunted castle night", "gothic cathedral fog")),
    (("миллион", "рубл", "деньг", "бизнес", "доход", "квартир", "цена", "донат", "$", "€"),
     ("luxury city night lights", "gold coins macro", "modern office skyline")),
    (("реакц", "смотр", "обзор", "фильм", "сериал", "кино", "видео"),
     ("cinema hall red seats", "film projector light", "theater stage spotlight")),
    (("гонк", "машин", "тачк", "racing", "forza", "need for speed", "кар"),
     ("sports car night road", "racing track speed", "neon garage car")),
    (("футбол", "спорт", "матч", "basketball", "cs", "football"),
     ("stadium floodlights", "sports arena crowd", "basketball court lights")),
    (("космос", "space", "звезд", "планет", "science", "наука"),
     ("space nebula stars", "galaxy planets", "futuristic laboratory")),
    (("природ", "путешеств", "гор", "лес", "море", "travel", "nature"),
     ("mountain landscape sunset", "misty forest road", "ocean coast cliffs")),
    (("just chatting", "чат", "подкаст", "podcast", "стрим", "общени", "разговор", "irl"),
     ("neon studio microphone", "podcast studio dark", "streaming setup lights")),
    (("minecraft", "террария", "sandbox", "блоки"),
     ("colorful blocky landscape", "pixel art sunset", "fantasy voxel cave")),
    (("fantasy", "фэнтези", "фентези", "rpg", "ведьмак", "witcher", "skyrim", "elden"),
     ("epic fantasy castle", "dragon mountain landscape", "magic forest night")),
    (("sci-fi", "фантастик", "киберпанк", "cyberpunk", "робот", "техно", "it", "программ"),
     ("cyberpunk city neon", "futuristic spaceship interior", "abstract technology lights")),
    (("мем", "смеш", "ржак", "прикол", "funny", "memes"),
     ("colorful pop art background", "abstract vibrant shapes", "neon abstract lights")),
)
_GENERIC_QUERIES = ("abstract vibrant lights", "colorful gradient background", "neon abstract")


def _clean(text: str, limit: int = 70) -> str:
    s = re.sub(r"[^0-9A-Za-zА-Яа-яЁё _-]+", " ", str(text or ""))
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s[:limit]


def _slug(text: str) -> str:
    s = re.sub(r"[^0-9A-Za-zА-Яа-яЁё_-]+", "-", _clean(text)).strip("-_")
    return s[:56] or "theme"


def _key(query: str) -> str:
    return hashlib.sha1(query.encode("utf-8")).hexdigest()[:16]


def theme_queries(game: str = "", title: str = "") -> List[str]:
    """Строит до 4 запросов под игру/тему ролика с общими fallback-вариантами."""
    g = _clean(game, 50)
    t = _clean(title, 60)
    blob = f"{g} {t}".strip()
    out: List[str] = []
    if g and g not in ("just chatting", "irl", "чат", "стрим"):
        out.append(f"{g} art")
        out.append(f"{g} landscape")
    for keys, queries in _RULES:
        if any(k in blob for k in keys):
            out.extend(queries)
            break
    out.extend(_GENERIC_QUERIES)
    seen = set()
    result = []
    for q in out:
        q = _clean(q)
        if q and q not in seen:
            seen.add(q)
            result.append(q)
    return result[:4]


def _local_asset(query: str) -> Optional[Path]:
    if not LOCAL_DIR.is_dir():
        return None
    stem = _slug(query)
    for folder in (LOCAL_DIR, LOCAL_DIR / "default"):
        for candidate in (folder / stem, folder / "theme"):
            for ext in (".jpg", ".jpeg", ".png", ".webp"):
                p = candidate.with_suffix(ext)
                if p.is_file():
                    return p
    return None


def _meta_path(query: str) -> Path:
    return CACHE_DIR / f"{_key(query)}.json"


def _miss_path(query: str) -> Path:
    return CACHE_DIR / f"{_key(query)}.miss"


def _remember_credit(entry: dict) -> None:
    try:
        CREDITS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK:
            items = []
            if CREDITS_PATH.is_file():
                try:
                    raw = json.loads(CREDITS_PATH.read_text(encoding="utf-8"))
                    items = raw if isinstance(raw, list) else []
                except Exception:
                    items = []
            if not any(isinstance(x, dict) and x.get("file") == entry.get("file") for x in items):
                items.append(entry)
                tmp = CREDITS_PATH.with_suffix(".tmp")
                tmp.write_text(json.dumps(items[-500:], ensure_ascii=False, indent=2), encoding="utf-8")
                tmp.replace(CREDITS_PATH)
    except OSError:
        pass


def _read_cached(query: str) -> Optional[Path]:
    mp = _meta_path(query)
    if not mp.is_file():
        return None
    try:
        info = json.loads(mp.read_text(encoding="utf-8"))
        filename = str(info.get("file") or "")
        if not filename:
            return None
        path = CACHE_DIR / filename
        if path.is_file() and path.stat().st_size > 1024:
            return path
    except Exception:
        pass
    return None


def _looks_missed(query: str) -> bool:
    mp = _miss_path(query)
    try:
        return mp.is_file() and (time.time() - mp.stat().st_mtime) < _MISS_TTL
    except OSError:
        return False


def _mark_missed(query: str) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _miss_path(query).write_text("1", encoding="utf-8")
    except OSError:
        pass


def _download(query: str, timeout: float, log: Callable[[str, str], None] | None = None) -> Optional[Path]:
    try:
        from PIL import Image
    except Exception:
        return None
    headers = {"User-Agent": USER_AGENT}
    try:
        resp = requests.get(
            OPENVERSE_URL,
            params={"q": query, "license": "cc0,pdm", "page_size": 6, "mature": "false"},
            headers=headers,
            timeout=max(2.0, float(timeout)),
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
    except Exception as exc:  # noqa: BLE001
        if log:
            log(f"Тематическая картинка: поиск не удался ({exc})", "debug")
        return None
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        return None
    for item in results[:6]:
        if not isinstance(item, dict):
            continue
        license_id = str(item.get("license") or "").lower()
        if license_id not in ("cc0", "pdm"):
            continue
        url = str(item.get("url") or item.get("thumbnail") or "")
        if not url.startswith(("http://", "https://")):
            continue
        try:
            with requests.get(url, headers=headers, timeout=max(3.0, float(timeout)), stream=True) as r:
                if r.status_code != 200:
                    continue
                ctype = str(r.headers.get("Content-Type") or "").lower()
                if "image" not in ctype:
                    continue
                chunks = []
                total = 0
                for chunk in r.iter_content(65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > _MAX_BYTES:
                        chunks = []
                        break
                    chunks.append(chunk)
                if not chunks:
                    continue
                raw = b"".join(chunks)
            img = Image.open(io.BytesIO(raw))
            img.load()
            w, h = img.size
            if w < 480 or h < 270:
                continue
            img = img.convert("RGB")
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            key = _key(query)
            dest = CACHE_DIR / f"{key}.jpg"
            img.save(dest, "JPEG", quality=88, optimize=True)
            meta = {
                "file": dest.name,
                "query": query,
                "source": url,
                "license": license_id,
                "title": str(item.get("title") or "")[:200],
                "creator": str(item.get("creator") or "")[:200],
                "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            tmp = _meta_path(query).with_suffix(".tmp")
            tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(_meta_path(query))
            _remember_credit({
                "file": dest.name,
                "query": query,
                "license": license_id,
                "title": meta["title"],
                "creator": meta["creator"],
                "source": url,
                "url": str(item.get("foreign_landing_url") or item.get("source") or ""),
            })
            return dest
        except Exception as exc:  # noqa: BLE001
            if log:
                log(f"Тематическая картинка: файл пропущен ({exc})", "debug")
            continue
    return None


def find_theme_image(
    game: str = "",
    title: str = "",
    log: Optional[Callable[[str, str], None]] = None,
    timeout: float = 5.0,
    allow_network: bool = True,
) -> Optional[Path]:
    """Возвращает путь к локальной тематической картинке или None (безопасно)."""
    queries = theme_queries(game, title)
    if not queries:
        return None
    for query in queries:
        local = _local_asset(query)
        if local is not None:
            if log:
                log(f"Тематический фон обложки: локальный ассет «{local.name}»")
            return local
        cached = _read_cached(query)
        if cached is not None:
            return cached
    if not allow_network:
        return None
    for query in queries:
        if _looks_missed(query):
            continue
        found = _download(query, timeout, log=log)
        if found is not None:
            if log:
                log(f"Тематический фон обложки: скачано из Openverse (CC0/PD) по запросу «{query}»")
            return found
        _mark_missed(query)
    return None
