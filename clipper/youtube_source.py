# -*- coding: utf-8 -*-
"""Поиск оригинального YouTube-видео, которое стример смотрит в реакции.

Порядок действий:
1. Явные ссылки youtube.com / youtu.be из чата в окне ролика (самый надёжный источник).
2. Если ссылок нет, а фрагмент — реакция: составляем поисковый запрос из
   подсказки LLM, цитат в стенограмме, темы/заголовка ролика и сообщений чата.
3. Ищем на YouTube через публичную страницу результатов и yt-dlp (ytsearch).
   Метаданные уточняем через публичный oEmbed.

Любая ошибка сети или недоступность YouTube не ломает нарезку: функция просто
возвращает None и пишет отладочное сообщение в журнал.
"""
from __future__ import annotations

import json
import re
from typing import Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, urlparse

import requests

LogFn = Optional[Callable[[str, str], None]]

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YOUTUBE_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.|music\.)?(?:youtube\.com|youtu\.be)/[^\s<>\"'()\[\]{}]+",
    re.IGNORECASE,
)
_REACTION_TITLE_RE = re.compile(
    r"(?:^|\W)(?:реакц\w*|reaction|смотрит|отзыв|обзор\s+на)(?:\W|$)",
    re.IGNORECASE,
)
_VIEW_WORDS_RE = re.compile(
    r"(?:смотр\w*|включ\w*|покаж\w*|ставим|ставим\s+видео|видео|ролик|видос|реакц\w*|youtube|ютуб)",
    re.IGNORECASE,
)
_GENERIC_QUERIES = {
    "видео", "ролик", "видос", "смотрим", "смотрим видео", "смотрим ролик",
    "реакция", "реакция на видео", "смотрим видео со стрима",
    "реакция на видео со стрима", "новое со стрима", "видео со стрима",
}


def _log(log: LogFn, message: str, level: str = "debug") -> None:
    if log:
        try:
            log(message, level)
        except Exception:
            pass


def video_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def extract_video_ids(text: str) -> List[str]:
    """Достаёт 11-символьные ID видео из всех ссылок YouTube в тексте."""
    ids: List[str] = []
    for match in _YOUTUBE_URL_RE.finditer(text or ""):
        token = match.group(0)
        url = token if "://" in token else "https://" + token
        try:
            parsed = urlparse(url)
        except Exception:
            continue
        host = (parsed.netloc or "").lower()
        vid = ""
        if host.endswith("youtu.be"):
            vid = (parsed.path or "").strip("/").split("/")[0]
        elif "youtube.com" in host:
            path = parsed.path or ""
            if path.startswith("/watch"):
                vid = (parse_qs(parsed.query).get("v") or [""])[0]
            elif path.startswith(("/shorts/", "/live/", "/embed/", "/v/")):
                parts = [p for p in path.split("/") if p]
                if len(parts) >= 2:
                    vid = parts[1]
        vid = vid.strip(".,;:!?)")
        if YOUTUBE_ID_RE.match(vid) and vid not in ids:
            ids.append(vid)
    return ids


def scan_chat_youtube_links(
    messages: Sequence[dict],
    start: float,
    end: float,
    pad_before: float = 180.0,
    pad_after: float = 30.0,
) -> List[dict]:
    """Ссылки YouTube из чата рядом с окном ролика, отсортированные по частоте."""
    lo = float(start) - max(0.0, pad_before)
    hi = float(end) + max(0.0, pad_after)
    stats: Dict[str, dict] = {}
    for msg in messages or []:
        try:
            t = float(msg.get("t", 0.0))
        except (TypeError, ValueError):
            continue
        if t < lo or t > hi:
            continue
        for vid in extract_video_ids(str(msg.get("text") or "")):
            entry = stats.get(vid)
            if entry is None:
                entry = {
                    "video_id": vid, "url": video_url(vid), "count": 0,
                    "users": [], "first_t": t,
                }
                stats[vid] = entry
            entry["count"] += 1
            user = str(msg.get("user") or "").strip()
            if user and user not in entry["users"] and len(entry["users"]) < 20:
                entry["users"].append(user)
    ordered = sorted(
        stats.values(),
        key=lambda e: (-int(e["count"]), -len(e["users"]), float(e["first_t"])),
    )
    return ordered[:5]


def collect_chat_hints(
    messages: Sequence[dict],
    start: float,
    end: float,
    limit: int = 15,
) -> List[str]:
    """Короткие сообщения чата, где может упоминаться название просматриваемого видео."""
    lo = float(start) - 60.0
    hi = float(end) + 30.0
    keyword_re = re.compile(
        r"ютуб|youtube|видео|ролик|видос|канал|называется|название|ссылк|смотрим|включ|ставим",
        re.IGNORECASE,
    )
    hints: List[str] = []
    seen = set()
    for msg in messages or []:
        try:
            t = float(msg.get("t", 0.0))
        except (TypeError, ValueError):
            continue
        if t < lo or t > hi:
            continue
        text = re.sub(r"\s+", " ", str(msg.get("text") or "")).strip()
        if not (6 <= len(text) <= 160) or not keyword_re.search(text):
            continue
        low = text.lower()
        if low in seen:
            continue
        seen.add(low)
        hints.append(text)
        if len(hints) >= limit:
            break
    return hints


def fetch_oembed(url: str, timeout: float = 5.0) -> Optional[dict]:
    """Публичные метаданные ролика через YouTube oEmbed (без API-ключа)."""
    try:
        resp = requests.get(
            "https://www.youtube.com/oembed",
            params={"url": url, "format": "json"},
            headers={"User-Agent": _UA, "Accept-Language": "ru,en;q=0.8"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        title = re.sub(r"\s+", " ", str(data.get("title") or "")).strip()
        channel = re.sub(r"\s+", " ", str(data.get("author_name") or "")).strip()
        if not title and not channel:
            return None
        return {"title": title, "channel": channel}
    except Exception:
        return None


def _extract_json_object(text: str, marker: str) -> Optional[dict]:
    """Находит JSON-объект после marker, считая вложенные скобки."""
    pos = text.find(marker)
    if pos < 0:
        return None
    start = text.find("{", pos)
    if start < 0:
        return None
    depth = 0
    in_str = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    data = json.loads(text[start:i + 1])
                except Exception:
                    return None
                return data if isinstance(data, dict) else None
    return None


def _search_html(query: str, limit: int = 5, timeout: float = 6.0) -> List[dict]:
    """Поиск через публичную страницу youtube.com/results (без ключей API)."""
    try:
        resp = requests.get(
            "https://www.youtube.com/results",
            params={"search_query": query},
            headers={"User-Agent": _UA, "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return []
        html = resp.text or ""
    except Exception:
        return []
    data = _extract_json_object(html, "ytInitialData")
    results: List[dict] = []
    seen = set()

    def walk(node) -> None:
        if len(results) >= limit:
            return
        if isinstance(node, dict):
            renderer = node.get("videoRenderer")
            if isinstance(renderer, dict):
                vid = str(renderer.get("videoId") or "")
                if YOUTUBE_ID_RE.match(vid) and vid not in seen:
                    title = ""
                    title_obj = renderer.get("title") or {}
                    if isinstance(title_obj, dict):
                        runs = title_obj.get("runs") or []
                        if runs and isinstance(runs[0], dict):
                            title = str(runs[0].get("text") or "")
                        if not title:
                            title = str(title_obj.get("simpleText") or "")
                    channel = ""
                    owner = renderer.get("ownerText") or {}
                    if isinstance(owner, dict):
                        runs = owner.get("runs") or []
                        if runs and isinstance(runs[0], dict):
                            channel = str(runs[0].get("text") or "")
                    if not channel:
                        for key in ("longBylineText", "shortBylineText"):
                            byline = renderer.get(key) or {}
                            runs = byline.get("runs") if isinstance(byline, dict) else None
                            if runs and isinstance(runs[0], dict):
                                channel = str(runs[0].get("text") or "")
                                break
                    seen.add(vid)
                    results.append({
                        "video_id": vid, "title": title.strip(), "channel": channel.strip(),
                        "url": video_url(vid),
                    })
            for value in node.values():
                if len(results) >= limit:
                    return
                walk(value)
        elif isinstance(node, list):
            for item in node:
                if len(results) >= limit:
                    return
                walk(item)

    if data:
        walk(data)
    if not results:
        for vid in re.findall(r'"videoId":"([A-Za-z0-9_-]{11})"', html):
            if vid not in seen:
                seen.add(vid)
                results.append({"video_id": vid, "title": "", "channel": "", "url": video_url(vid)})
                if len(results) >= limit:
                    break
    return results


def _search_ytdlp(query: str, limit: int = 5, timeout: float = 6.0) -> List[dict]:
    """Запасной поиск через yt-dlp (ytsearch), если HTML-выдача не разобралась."""
    try:
        import yt_dlp
    except Exception:
        return []
    opts = {
        "quiet": True, "no_warnings": True, "skip_download": True,
        "extract_flat": True, "playlistend": limit, "noplaylist": True,
        "socket_timeout": timeout,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
    except Exception:
        return []
    results: List[dict] = []
    for entry in (info or {}).get("entries") or []:
        if not isinstance(entry, dict):
            continue
        vid = str(entry.get("id") or "")
        if not YOUTUBE_ID_RE.match(vid):
            continue
        results.append({
            "video_id": vid,
            "title": str(entry.get("title") or "").strip(),
            "channel": str(entry.get("channel") or entry.get("uploader") or "").strip(),
            "url": str(entry.get("webpage_url") or video_url(vid)),
        })
        if len(results) >= limit:
            break
    return results


def search_youtube(query: str, limit: int = 5) -> List[dict]:
    results = _search_html(query, limit=limit)
    if not results:
        results = _search_ytdlp(query, limit=limit)
    deduped: List[dict] = []
    seen = set()
    for item in results:
        vid = str(item.get("video_id") or "")
        if vid and vid not in seen:
            seen.add(vid)
            deduped.append(item)
    return deduped[:limit]


def _clean_query(raw: str) -> str:
    q = re.sub(r"\s+", " ", str(raw or "")).strip()
    q = q.strip(" .,;:—–-\"'«»“”„")
    if len(q) < 4 or len(q) > 110:
        return ""
    if q.casefold() in _GENERIC_QUERIES:
        return ""
    return q


def build_search_query(
    transcript: str,
    bundle: Optional[dict] = None,
    ctx: Optional[dict] = None,
    chat_hints: Optional[Sequence[str]] = None,
    pf=None,
) -> str:
    """Составляет запрос для поиска оригинала: LLM → цитаты → тема/заголовок → чат."""
    bundle = bundle or {}
    ctx = ctx or {}
    candidates: List[str] = []

    src_query = str(bundle.get("source_query") or "").strip()
    if src_query:
        candidates.append(src_query)

    text = re.sub(r"\[[^\]]{1,40}\]|\*[^*]{1,40}\*", " ", transcript or "")
    quote_re = re.compile(
        r"(?:смотр\w*|включ\w*|покаж\w*|ставим|называется|название|видео|ролик|видос|ютуб|youtube)"
        r"[^.!?]{0,80}?[«\"„“']([^«»\"“”„']{4,90})[»\"“”']",
        re.IGNORECASE,
    )
    for match in quote_re.finditer(text):
        candidates.append(match.group(1))

    for key in ("topic", "title"):
        raw = str(bundle.get(key) or "")
        raw = re.sub(
            r"^(?:реакция на видео|реакция|смотрим видео|смотрим ролик|видео)\s*[:\-—]\s*",
            "", raw, flags=re.IGNORECASE,
        )
        candidates.append(raw)

    original = str(ctx.get("source_title") or "")
    if original and _VIEW_WORDS_RE.search(original):
        original = re.sub(
            r"^(?:стрим|stream|vod)\s*[:\-—]\s*", "", original, flags=re.IGNORECASE,
        )
        candidates.append(original)

    for hint in list(ctx.get("chat_hints") or []) + list(chat_hints or []):
        for match in re.finditer(r"[«\"„“']([^«»\"“”„']{4,80})[»\"“”']", str(hint)):
            candidates.append(match.group(1))

    for raw in candidates:
        query = _clean_query(raw)
        if not query:
            continue
        if pf is not None:
            try:
                query = pf.mask(query)
            except Exception:
                pass
        return query
    return ""


def pick_best_result(query: str, results: Sequence[dict], streamer: str = "") -> Optional[dict]:
    """Выбирает лучший результат, отсеивая чужие реакции и ролики самого стримера."""
    items = [dict(r) for r in (results or []) if isinstance(r, dict) and (r.get("url") or r.get("video_id"))]
    if not items:
        return None
    streamer_low = (streamer or "").casefold()
    original_like = []
    for item in items:
        title = str(item.get("title") or "")
        channel = str(item.get("channel") or "")
        combined = (title + " " + channel).casefold()
        if _REACTION_TITLE_RE.search(title):
            continue
        if streamer_low and streamer_low in combined:
            continue
        original_like.append(item)
    pool = original_like or items
    qwords = [w.casefold() for w in re.findall(r"[A-Za-zА-Яа-яЁё0-9]{3,}", query or "")]
    best = None
    best_score = -10**9
    for idx, item in enumerate(pool):
        combined = (str(item.get("title") or "") + " " + str(item.get("channel") or "")).casefold()
        score = sum(1 for w in qwords if w in combined)
        if str(item.get("title") or "").strip():
            score += 0.2
        if score > best_score:
            best_score = score
            best = item
    return best


def find_source_video(
    transcript: str = "",
    bundle: Optional[dict] = None,
    ctx: Optional[dict] = None,
    pf=None,
    log: LogFn = None,
    search_fn: Optional[Callable[[str, int], List[dict]]] = None,
    oembed_fn: Optional[Callable[[str], Optional[dict]]] = None,
) -> Optional[dict]:
    """Ищет оригинальное YouTube-видео. Возвращает словарь или None.

    Сначала проверяются ссылки YouTube (из чата/стенограммы/названия), затем —
    если тип ролика «реакция» — выполняется поиск по составленному запросу.
    """
    bundle = bundle or {}
    ctx = ctx or {}

    # 1) Готовые ссылки из чата (наиболее точный вариант)
    links = [dict(x) for x in (ctx.get("youtube_links") or []) if isinstance(x, dict)]
    if not links:
        link_text = " ".join(
            [transcript or "", str(ctx.get("source_title") or "")]
            + [str(x) for x in (ctx.get("chat_hints") or [])]
            + [str(x) for x in (ctx.get("chat_samples") or [])]
        )
        links = [
            {"video_id": vid, "url": video_url(vid), "count": 1}
            for vid in extract_video_ids(link_text)
        ]
    if links:
        top = links[0]
        vid = str(top.get("video_id") or "").strip()
        url = str(top.get("url") or (video_url(vid) if vid else "")).strip()
        if not vid and url:
            found = extract_video_ids(url)
            vid = found[0] if found else ""
        if url:
            meta = {}
            try:
                meta = (oembed_fn or fetch_oembed)(url) or {}
            except Exception:
                meta = {}
            title = str(meta.get("title") or top.get("title") or "").strip()
            channel = str(meta.get("channel") or top.get("channel") or "").strip()
            return {
                "url": url, "video_id": vid, "title": title, "channel": channel,
                "found_by": "link", "query": "", "mentions": int(top.get("count") or 1),
            }

    # 2) Поиск по смыслу — только для реакций
    kind = str(bundle.get("long_kind") or "").strip().lower()
    if kind != "reaction":
        return None
    query = build_search_query(transcript, bundle, ctx, ctx.get("chat_hints") or [], pf=pf)
    if not query:
        _log(log, "Оригинальное видео: не удалось составить запрос для поиска", "debug")
        return None
    _log(log, f"Ищу оригинальное видео на YouTube: «{query}»", "debug")
    try:
        results = (search_fn or search_youtube)(query, 5) or []
    except Exception as e:  # noqa: BLE001
        _log(log, f"Поиск на YouTube недоступен: {e}", "debug")
        return None
    streamer = str(ctx.get("channel_display") or ctx.get("channel") or "")
    best = pick_best_result(query, results, streamer=streamer)
    if not best:
        _log(log, "Оригинальное видео не найдено — оставляю только описание фрагмента", "debug")
        return None
    vid = str(best.get("video_id") or "")
    url = str(best.get("url") or (video_url(vid) if vid else "")).strip()
    if not url:
        return None
    title = str(best.get("title") or "").strip()
    channel = str(best.get("channel") or "").strip()
    if not title or not channel:
        meta = {}
        try:
            meta = (oembed_fn or fetch_oembed)(url) or {}
        except Exception:
            meta = {}
        title = title or str(meta.get("title") or "")
        channel = channel or str(meta.get("channel") or "")
    return {
        "url": url, "video_id": vid, "title": title, "channel": channel,
        "found_by": "search", "query": query, "mentions": 0,
    }


def source_video_lines(source: Optional[dict]) -> List[str]:
    """Строки для текстового файла описания."""
    if not isinstance(source, dict):
        return []
    url = str(source.get("url") or "").strip()
    title = str(source.get("title") or "").strip()
    channel = str(source.get("channel") or "").strip()
    if not (url or title):
        return []
    lines = ["Оригинальное видео (YouTube):"]
    if title:
        lines.append("Название: " + title)
    if url:
        lines.append("Ссылка: " + url)
    if channel:
        lines.append("Канал: " + channel)
    return lines
