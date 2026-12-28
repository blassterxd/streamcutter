# -*- coding: utf-8 -*-
"""Клиент публичного GraphQL Twitch (без API-ключей).

Используются те же запросы, что отправляет веб-плеер Twitch: информация о
канале, VOD, клипы, чат-реплей VOD. API-ключи не требуются.
"""
from __future__ import annotations

import json
import re
import time
from typing import Callable, Dict, Iterable, List, Optional

import requests

GQL_URL = "https://gql.twitch.tv/gql"
WEB_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

PERIOD_MAP = {
    "day": "LAST_DAY",
    "week": "LAST_WEEK",
    "month": "LAST_MONTH",
    "all": "ALL_TIME",
}

_NON_CHANNEL_PATHS = {
    "videos", "directory", "search", "settings", "inventory", "drops",
    "subscriptions", "wallet", "turbo", "popout", "embed", "moderator", "p",
    "downloads", "jobs", "store", "prime", "bits", "payments", "messages",
    "friends", "u", "products", "following", "channel", "login", "signup",
}


class TwitchError(RuntimeError):
    """Ошибка обращения к Twitch."""


def normalize_login(value: str) -> str:
    """Достаёт логин канала из ника или ссылки twitch.tv/..."""
    text = (value or "").strip()
    if not text:
        return ""
    m = re.search(r"twitch\.tv/([A-Za-z0-9_]{2,25})", text, re.IGNORECASE)
    if m:
        login = m.group(1).lower()
        if login in _NON_CHANNEL_PATHS:
            return ""
        return login
    m = re.fullmatch(r"@?([A-Za-z0-9_]{2,25})", text)
    if m:
        return m.group(1).lower()
    return ""


def parse_vod_id(text: str) -> Optional[str]:
    """ID VOD из ссылки twitch.tv/videos/123456 или из числа."""
    text = (text or "").strip()
    m = re.search(r"videos/(\d{5,})", text)
    if m:
        return m.group(1)
    m = re.fullmatch(r"v?(\d{6,})", text)
    if m:
        return m.group(1)
    return None


def parse_clip_slug(text: str) -> Optional[str]:
    """Slug клипа из ссылки clips.twitch.tv/... или twitch.tv/<канал>/clip/..."""
    text = (text or "").strip()
    m = re.search(r"clips\.twitch\.tv/([A-Za-z0-9_-]{5,})", text)
    if m:
        return m.group(1)
    m = re.search(r"twitch\.tv/[^/\s]+/clip/([A-Za-z0-9_-]{5,})", text)
    if m:
        return m.group(1)
    return None


def detect_input(text: str) -> Dict[str, str]:
    """Определяет, что ввёл пользователь: ссылку на клип, VOD или канал."""
    text = (text or "").strip()
    slug = parse_clip_slug(text)
    if slug:
        return {"type": "clip", "slug": slug}
    vod_id = parse_vod_id(text)
    if vod_id and ("videos/" in text or text.isdigit()):
        return {"type": "vod", "video_id": vod_id}
    if "twitch.tv/" in text.lower() and not slug and not vod_id:
        login = normalize_login(text)
        if login:
            return {"type": "channel", "login": login}
    login = normalize_login(text)
    if login and not vod_id:
        return {"type": "channel", "login": login}
    return {"type": "unknown"}


class TwitchGQL:
    """Тонкая обёртка над публичным GraphQL Twitch."""

    def __init__(self, timeout: float = 25.0):
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({
            "Client-ID": WEB_CLIENT_ID,
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "Origin": "https://www.twitch.tv",
            "Referer": "https://www.twitch.tv/",
        })

    # ------------------------------------------------------------------
    def _post(self, payload: dict, retries: int = 3) -> dict:
        last_error: Optional[Exception] = None
        for attempt in range(retries):
            try:
                r = self.session.post(GQL_URL, json=payload, timeout=self.timeout)
                if r.status_code == 429:
                    time.sleep(1.5 + attempt * 2)
                    last_error = TwitchError("Twitch ограничил частоту запросов (429)")
                    continue
                if r.status_code >= 500:
                    time.sleep(1.0 * (attempt + 1))
                    last_error = TwitchError(f"Twitch временно недоступен (HTTP {r.status_code})")
                    continue
                r.raise_for_status()
                data = r.json()
                errors = data.get("errors")
                if errors:
                    message = errors[0].get("message", "Ошибка GraphQL Twitch")
                    raise TwitchError(message)
                return data.get("data") or {}
            except requests.RequestException as e:
                last_error = e
                time.sleep(1.2 * (attempt + 1))
        raise TwitchError(f"Twitch недоступен: {last_error}")

    def query(self, query: str, variables: Optional[dict] = None) -> dict:
        payload: dict = {"query": query}
        if variables:
            payload["variables"] = variables
        return self._post(payload)

    # ------------------------------------------------------------------
    def get_user(self, login: str, with_stream: bool = False) -> dict:
        login = normalize_login(login) or login.strip().lower()
        if not login:
            raise TwitchError("Пустой логин канала")
        stream_block = "stream { id title viewersCount game { name } }" if with_stream else ""
        data = self.query(
            """
            query($login: String!) {
              user(login: $login) {
                id login displayName
                %s
              }
            }
            """ % stream_block,
            {"login": login},
        )
        user = data.get("user")
        if not user:
            raise TwitchError(f"Канал «{login}» не найден на Twitch")
        return user

    def get_stream(self, login: str) -> Optional[dict]:
        user = self.get_user(login, with_stream=True)
        stream = user.get("stream")
        if not stream:
            return None
        return {
            "title": stream.get("title") or "",
            "viewers": stream.get("viewersCount") or 0,
            "game": ((stream.get("game") or {}).get("name")) or "",
        }

    def get_videos(self, login: str, first: int = 10) -> List[dict]:
        """Последние сохранённые VOD канала (новые сверху)."""
        login = normalize_login(login) or login.strip().lower()
        first = max(1, min(50, int(first)))
        data = self.query(
            """
            query($login: String!, $first: Int!) {
              user(login: $login) {
                id login displayName
                videos(first: $first, type: ARCHIVE) {
                  edges { node { id title lengthSeconds createdAt game { name } } }
                }
              }
            }
            """,
            {"login": login, "first": first},
        )
        user = data.get("user")
        if not user:
            raise TwitchError(f"Канал «{login}» не найден на Twitch")
        result = []
        for edge in ((user.get("videos") or {}).get("edges") or []):
            node = edge.get("node") or {}
            if not node.get("id"):
                continue
            result.append({
                "id": str(node["id"]),
                "title": node.get("title") or "",
                "length_seconds": int(node.get("lengthSeconds") or 0),
                "created_at": node.get("createdAt") or "",
                "game": ((node.get("game") or {}).get("name")) or "",
            })
        return result

    def get_video(self, video_id: str) -> dict:
        """Метаданные VOD по ID."""
        video_id = str(video_id).strip()
        data = self.query(
            """
            query($id: ID!) {
              video(id: $id) {
                id title lengthSeconds createdAt
                creator { login displayName }
                game { name }
              }
            }
            """,
            {"id": video_id},
        )
        video = data.get("video")
        if not video:
            raise TwitchError("VOD не найден или уже удалён")
        creator = video.get("creator") or {}
        return {
            "id": str(video.get("id") or video_id),
            "title": video.get("title") or "",
            "length_seconds": int(video.get("lengthSeconds") or 0),
            "created_at": video.get("createdAt") or "",
            "creator_login": (creator.get("login") or "").lower(),
            "creator_name": creator.get("displayName") or "",
            "game": ((video.get("game") or {}).get("name")) or "",
        }

    def get_clips(self, login: str, period: str = "week", first: int = 20) -> List[dict]:
        """Клипы канала за период, отсортированные по просмотрам."""
        login = normalize_login(login) or login.strip().lower()
        if not login or not re.fullmatch(r"[a-z0-9_]{2,25}", login):
            raise TwitchError("Некорректный логин канала")
        period_enum = PERIOD_MAP.get((period or "week").lower(), "LAST_WEEK")
        first = max(1, min(100, int(first)))
        query = """
        query {
          user(login: %s) {
            id login displayName
            clips(first: %d, criteria: { period: %s, sort: VIEWS_DESC }) {
              edges { node { id slug title viewCount durationSeconds createdAt thumbnailURL } }
            }
          }
        }
        """ % (json.dumps(login), first, period_enum)
        data = self.query(query)
        user = data.get("user")
        if not user:
            raise TwitchError(f"Канал «{login}» не найден на Twitch")
        result = []
        for edge in ((user.get("clips") or {}).get("edges") or []):
            node = edge.get("node") or {}
            slug = node.get("slug")
            if not slug:
                continue
            result.append({
                "id": str(node.get("id") or ""),
                "slug": slug,
                "url": f"https://clips.twitch.tv/{slug}",
                "title": node.get("title") or "",
                "view_count": int(node.get("viewCount") or 0),
                "duration": float(node.get("durationSeconds") or 0),
                "created_at": node.get("createdAt") or "",
                "thumbnail_url": node.get("thumbnailURL") or "",
            })
        return result

    def get_clip_meta(self, slug: str) -> Optional[dict]:
        """Метаданные одного клипа по slug (если доступны)."""
        try:
            data = self.query(
                """
                query($slug: ID!) {
                  clip(slug: $slug) {
                    id slug title viewCount durationSeconds createdAt thumbnailURL
                    broadcaster { login displayName }
                    game { name }
                  }
                }
                """,
                {"slug": slug},
            )
            node = data.get("clip")
            if not node:
                return None
            broadcaster = node.get("broadcaster") or {}
            return {
                "id": str(node.get("id") or ""),
                "slug": node.get("slug") or slug,
                "url": f"https://clips.twitch.tv/{node.get('slug') or slug}",
                "title": node.get("title") or "",
                "view_count": int(node.get("viewCount") or 0),
                "duration": float(node.get("durationSeconds") or 0),
                "created_at": node.get("createdAt") or "",
                "thumbnail_url": node.get("thumbnailURL") or "",
                "broadcaster_login": (broadcaster.get("login") or "").lower(),
                "broadcaster_name": broadcaster.get("displayName") or "",
                "game": ((node.get("game") or {}).get("name")) or "",
            }
        except TwitchError:
            return None

    # ------------------------------------------------------------------
    def get_chat_messages(
        self,
        video_id: str,
        duration: float,
        start_offset: float = 0.0,
        max_messages: int = 60000,
        progress_cb: Optional[Callable[[int, int], None]] = None,
        cancel_cb: Optional[Callable[[], bool]] = None,
    ) -> List[dict]:
        """Чат-реплей VOD (сообщения: t — секунда от начала VOD, user, text, emotes)."""
        video_id = str(video_id)
        duration = float(duration or 0)
        max_messages = int(max_messages)
        query = """
        query($id: ID!, $offset: Int!) {
          video(id: $id) {
            comments(contentOffsetSeconds: $offset, first: 100) {
              edges {
                node {
                  id
                  contentOffsetSeconds
                  commenter { login }
                  message { fragments { text emote { id } } }
                }
              }
            }
          }
        }
        """
        messages: List[dict] = []
        seen = set()
        offset = max(0, int(start_offset))
        last_max = -1
        requests_made = 0

        while len(messages) < max_messages:
            if cancel_cb and cancel_cb():
                break
            data = self.query(query, {"id": video_id, "offset": offset})
            requests_made += 1
            video = data.get("video")
            if not video:
                break
            edges = ((video.get("comments") or {}).get("edges")) or []
            if not edges:
                break

            page_max = -1
            new_count = 0
            for edge in edges:
                node = edge.get("node") or {}
                mid = node.get("id")
                if not mid or mid in seen:
                    continue
                seen.add(mid)
                t = node.get("contentOffsetSeconds")
                if t is None:
                    continue
                t = float(t)
                if t > page_max:
                    page_max = t
                fragments = ((node.get("message") or {}).get("fragments")) or []
                parts: List[str] = []
                emotes = 0
                for fr in fragments:
                    if fr.get("emote"):
                        emotes += 1
                    text = fr.get("text") or ""
                    if text:
                        parts.append(text)
                text = "".join(parts).strip()
                login = ((node.get("commenter") or {}).get("login")) or "unknown"
                messages.append({"t": t, "user": login.lower(), "text": text, "emotes": emotes})
                new_count += 1

            if progress_cb and (requests_made % 5 == 0 or new_count == 0):
                try:
                    progress_cb(len(messages), int(page_max if page_max >= 0 else offset))
                except Exception:
                    pass

            if page_max < 0:
                break
            next_offset = int(page_max) + 1
            if next_offset <= offset:
                if new_count == 0:
                    break
                next_offset = offset + 1
            if duration and next_offset >= duration:
                break
            if next_offset <= last_max:
                next_offset = last_max + 1
            last_max = max(last_max, int(page_max))
            offset = next_offset

            time.sleep(0.08)

        messages.sort(key=lambda m: m["t"])
        return messages

    def check_connection(self) -> dict:
        """Быстрая проверка доступности Twitch GQL (один запрос, без повторов)."""
        started = time.time()
        try:
            r = self.session.post(
                GQL_URL,
                json={"query": '{ user(login: "twitch") { id } }'},
                timeout=min(self.timeout, 8),
            )
            if r.status_code == 200 and '"data"' in r.text:
                return {"ok": True, "latency_ms": int((time.time() - started) * 1000)}
            return {"ok": False, "error": f"HTTP {r.status_code}"}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)[:200]}
