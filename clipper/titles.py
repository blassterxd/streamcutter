# -*- coding: utf-8 -*-
"""Генерация названий, описаний и хештегов: LLM (OpenAI-совместимый API) + офлайн-фолбэк."""
from __future__ import annotations

import hashlib
import json
import re
import threading
import zlib
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

import requests

from .chat_analyzer import STOPWORDS
from .config import DATA_DIR
from .local_llm import resolve_llm_config
from .profanity import ProfanityFilter, strip_whisper_noise

LogFn = Optional[Callable[[str, str], None]]

_LLM_CACHE_LOCK = threading.Lock()


def _llm_cache_path() -> Path:
    return DATA_DIR / "llm_cache.json"


def _llm_cache_get(key: str) -> Optional[dict]:
    try:
        path = _llm_cache_path()
        if not path.is_file():
            return None
        with _LLM_CACHE_LOCK:
            data = json.loads(path.read_text(encoding="utf-8"))
        val = data.get(key) if isinstance(data, dict) else None
        return dict(val) if isinstance(val, dict) else None
    except Exception:
        return None


def _llm_cache_put(key: str, value: dict) -> None:
    try:
        path = _llm_cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with _LLM_CACHE_LOCK:
            data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
            if not isinstance(data, dict):
                data = {}
            data[key] = dict(value)
            if len(data) > 300:
                for old in list(data.keys())[: len(data) - 300]:
                    data.pop(old, None)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(path)
    except Exception:
        pass

SYSTEM_PROMPT = """Ты — редактор вирусных коротких видео с Twitch (Shorts, Reels, TikTok, клипы).
Придумай для фрагмента один цепляющий, но честный заголовок на русском языке — как у популярных нарезок Twitch.
Правила:
- длина 25–68 символов;
- показывай суть момента: кто/что/неожиданный поворот/конкретная фраза; заголовок должен быть понятен без просмотра;
- используй конкретику из речи или чата (цитата в «…», вопрос, «и вот что произошло», «стример не ожидал»), но не выдумывай событий;
- запрещены пустые штампы без опоры на момент («этот момент взорвал чат», «жёсткий момент», «нельзя пропустить»), мат, оскорбления, эмодзи и кавычки вокруг всего заголовка;
- можно использовать КАПС для 1–2 ключевых слов.
Дополнительно придумай короткое описание (1 предложение), 3–5 хештегов и ещё 1–2 альтернативных заголовка в стиле популярных нарезок (поле titles, первый — основной).
Ответь строго JSON-объектом вида:
{"title": "...", "titles": ["...", "..."], "description": "...", "hashtags": ["#...", "#..."]}"""

KIND_RU = {
    "chat": "хайповый момент из стрима (пик активности чата)",
    "donation": "донат на стриме",
    "clip": "готовый клип Twitch",
}


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", strip_whisper_noise(text or "")).strip()


_GARBAGE_RE = re.compile(
    r"^(?:а?[хx]+[аеиоу]*|ха+х?а*|лол|кек|ржу|ору|лмао|lmfao|x+d+|н+|ага+|угу|ок|окей|эм+|мда|хм+|"
    r"да|нет|чё|что|как|почему|это|вот|ну)$",
    re.IGNORECASE,
)
_META_WORDS = {
    "сейчас", "смотрим", "смотрите", "смотреть", "смотрит", "включаю", "включаем", "включил",
    "ролик", "видео", "видос", "реакция", "реакции", "гляньте", "глянь", "вам", "вас",
    "будет", "этот", "этого", "этом", "такое", "такой", "такая", "просто", "вообще", "даже",
    "опять", "тут", "здесь", "какой", "какая", "какие", "про",
}


def _meaningful_phrase(text: str, pf: Optional[ProfanityFilter] = None, min_len: int = 8, max_len: int = 65) -> str:
    """Отбирает осмысленную русскую фразу и отсеивает шум вроде «агатак», «Aborto», «SpeedLaugh»."""
    raw = _clean(text or "").strip(" .,!?;:—-«»\"'`")
    if not (min_len <= len(raw) <= max_len):
        return ""
    words = re.findall(r"[A-Za-zА-Яа-яЁё0-9]+", raw)
    if len(words) < 2:
        return ""
    letters = [ch for ch in raw if ch.isalpha()]
    if not letters:
        return ""
    cyr = sum(1 for ch in letters if ("А" <= ch <= "я") or ch in "Ёё")
    if cyr / len(letters) < 0.6:
        return ""
    low_words = [w.lower() for w in words]
    garbage = sum(1 for w in low_words if w in STOPWORDS or _GARBAGE_RE.match(w))
    if garbage >= len(words):
        return ""
    content = [
        w for w in words
        if len(w) >= 3 and w.lower() not in STOPWORDS
        and w.lower() not in _META_WORDS and not _GARBAGE_RE.match(w.lower())
    ]
    if not content:
        return ""
    if len(content) == 1 and len(content[0]) < 4:
        return ""
    if pf is not None:
        raw = pf.mask(raw)
    return raw.strip(" .,!?;:—-")


def _best_sentence(transcript: str, pf: Optional[ProfanityFilter], min_len: int = 18, max_len: int = 68) -> str:
    text = _clean(transcript or "")
    if not text:
        return ""
    best, best_score = "", -1e9
    for raw in re.split(r"(?<=[.!?…])\s+", text):
        cand = _meaningful_phrase(raw, None, min_len=min_len, max_len=max_len)
        if not cand:
            continue
        score = len(cand) * 0.25
        if "?" in raw or "!" in raw:
            score += 2.0
        if re.search(r"\d", raw):
            score += 1.0
        if pf is not None and pf.contains(cand):
            score -= 4.0
        low = cand.lower()
        if low.startswith(("сейчас смотрим", "включаю", "смотрите", "гляньте", "давайте")):
            score -= 4.0
        if score > best_score:
            best, best_score = cand, score
    if best and pf is not None:
        best = pf.mask(best)
    return best


def sanitize_title(raw: str, pf: ProfanityFilter, max_len: int = 70) -> str:
    title = _clean(raw)
    title = re.sub(r"^(заголовок|название)\s*[:\-—]\s*", "", title, flags=re.IGNORECASE)
    # Снимаем кавычки, только если они обрамляют весь заголовок:
    # кавычки-ёлочки внутри цитаты («фраза» — канал) трогать нельзя.
    for left, right in (("«", "»"), ("“", "”"), ("„", "“"), ('"', '"'), ("'", "'"), ("`", "`")):
        if len(title) >= 2 and title.startswith(left) and title.endswith(right):
            inner = title[1:-1].strip()
            if inner:
                title = inner
            break
    title = title.strip().strip('"\'`').strip()
    title = title.rstrip(" .")
    if not title:
        return ""
    title = pf.mask(title)
    if len(title) > max_len:
        cut = title[:max_len].rsplit(" ", 1)[0].strip()
        title = (cut or title[:max_len]).rstrip(" ,;:—-»\"'")
    return title.strip()


def sanitize_description(raw: str, pf: ProfanityFilter, max_len: int = 300) -> str:
    text = _clean(raw)
    text = re.sub(r"\s+([.,!?;:])", r"\1", text)
    text = pf.mask(text)
    if len(text) > max_len:
        text = text[:max_len].rsplit(" ", 1)[0].rstrip(" ,;:—-") + "…"
    return text


def _hashtag(value: str) -> str:
    tag = re.sub(r"[^\wА-Яа-яЁё]", "", (value or "").strip().lstrip("#"), flags=re.UNICODE)
    return ("#" + tag.lower()) if tag else ""


def default_hashtags(context: dict, limit: int = 5) -> List[str]:
    candidates: List[str] = ["#twitch", "#стрим", "#нарезки", "#shorts"]
    channel = context.get("channel") or ""
    game = context.get("game") or ""
    if channel:
        candidates.insert(2, _hashtag(channel))
    if game:
        first_word = re.split(r"[\s:]+", game.strip())[0]
        candidates.append(_hashtag(first_word))
    if context.get("kind") == "donation":
        candidates.append("#донат")
    result: List[str] = []
    for tag in candidates:
        if tag and tag not in result:
            result.append(tag)
        if len(result) >= limit:
            break
    return result


def normalize_hashtags(raw: Sequence[str], context: dict, limit: int = 5) -> List[str]:
    result: List[str] = []
    for item in raw or []:
        tag = _hashtag(str(item))
        if tag and len(tag) > 1 and tag not in result:
            result.append(tag)
        if len(result) >= limit:
            break
    for tag in default_hashtags(context, limit):
        if len(result) >= limit:
            break
        if tag not in result:
            result.append(tag)
    return result


def build_user_prompt(context: dict) -> str:
    channel = context.get("channel_display") or context.get("channel") or "стример"
    game = context.get("game") or "не указана"
    kind = KIND_RU.get(context.get("kind") or "chat", "момент со стрима")
    reasons = "; ".join(context.get("reasons") or []) or "не указаны"
    phrase = context.get("top_phrase") or ""
    samples = [s for s in (context.get("chat_samples") or []) if s][:5]
    transcript = _clean(context.get("transcript") or "")[:1100]
    original = context.get("original_title") or ""
    lines = [
        f"Стример: {channel}",
        f"Игра/категория: {game}",
        f"Тип фрагмента: {kind}",
        f"Почему выбран момент: {reasons}",
    ]
    if original:
        lines.append(f"Исходное название: {original}")
    if phrase:
        lines.append(f"Фраза из чата: {phrase}")
    if samples:
        lines.append("Сообщения чата во время момента: " + " | ".join(samples))
    if transcript:
        lines.append("Стенограмма фрагмента (может содержать мат — не повторяй ругательства):")
        lines.append(transcript)
    lines.append("Верни только JSON-объект без пояснений.")
    return "\n".join(lines)


def _llm_request(settings: dict, system_prompt: str, user_prompt: str,
                 cancel_cb=None) -> dict:
    """Запрос к OpenAI-совместимому API; возвращает распарсенный JSON-объект."""
    if cancel_cb is not None and cancel_cb():
        raise RuntimeError("LLM-запрос отменён")
    cfg = resolve_llm_config(settings, auto=bool(settings.get("llm_autodetect", True)))
    base = cfg["base_url"]
    key = cfg["api_key"]
    model = cfg["model"]
    if not base or not model:
        raise RuntimeError("LLM не настроена (нет адреса API или модели)")
    if not key and "localhost" not in base and "127.0.0.1" not in base:
        raise RuntimeError("не указан API-ключ LLM")
    url = base + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.8,
        "max_tokens": 500,
    }
    timeout = max(5.0, float(settings.get("llm_timeout") or 30.0))
    cache_on = bool(settings.get("llm_cache", False))
    cache_key = hashlib.sha1(f"{model}|{base}|{system_prompt}|{user_prompt}".encode("utf-8")).hexdigest()
    if cache_on:
        cached = _llm_cache_get(cache_key)
        if cached is not None:
            return cached
    if cancel_cb is None:
        r = requests.post(url, headers=headers, json=payload, timeout=timeout)
    else:
        box = {}

        def _post() -> None:
            try:
                box["resp"] = requests.post(url, headers=headers, json=payload, timeout=timeout)
            except Exception as exc:  # noqa: BLE001
                box["err"] = exc

        t = threading.Thread(target=_post, daemon=True, name="llm-request")
        t.start()
        while t.is_alive():
            if cancel_cb():
                raise RuntimeError("LLM-запрос отменён")
            t.join(0.2)
        if "err" in box:
            raise box["err"]
        r = box.get("resp")
        if r is None:
            raise RuntimeError("пустой ответ LLM")
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
    data = r.json()
    content = (((data.get("choices") or [{}])[0]).get("message") or {}).get("content") or ""
    content = content.strip()
    # вытаскиваем JSON из ответа (иногда LLM оборачивает его в ```json ... ```)
    match = re.search(r"\{.*\}", content, re.DOTALL)
    if match:
        try:
            obj = json.loads(match.group(0))
            if isinstance(obj, dict):
                if cache_on:
                    _llm_cache_put(cache_key, obj)
                return obj
        except json.JSONDecodeError:
            pass
    # запасной разбор: первая непустая строка как заголовок
    first_line = next((ln.strip() for ln in content.splitlines() if ln.strip()), "")
    if first_line:
        result = {"title": first_line, "description": "", "hashtags": []}
        if cache_on:
            _llm_cache_put(cache_key, result)
        return result
    raise RuntimeError("пустой ответ LLM")


def _call_llm(context: dict, settings: dict, cancel_cb=None) -> dict:
    return _llm_request(settings, SYSTEM_PROMPT, build_user_prompt(context), cancel_cb=cancel_cb)


def _pick(options: List[str], context: dict) -> str:
    seed = "|".join(str(context.get(k) or "") for k in ("channel", "top_phrase", "original_title", "vod_time", "source_url"))
    return options[zlib.crc32(seed.encode("utf-8")) % len(options)]


def fallback_title(context: dict, pf: ProfanityFilter) -> str:
    channel = _clean(context.get("channel_display") or context.get("channel") or "Twitch")
    kind = context.get("kind") or "chat"
    phrase = _meaningful_phrase(context.get("top_phrase") or "", pf, 6, 44)
    original_raw = _clean(context.get("original_title") or "")
    original = pf.mask(original_raw) if original_raw else ""
    amount = _clean(context.get("amount") or "")
    sentence = _best_sentence(context.get("transcript") or "", pf, 18, 58)
    game = _clean(context.get("game") or "")

    def fit(text: str) -> str:
        return sanitize_title(text, pf, 70)

    if kind == "donation":
        if amount:
            options = [
                f"ДОНАТ {amount}: РЕАКЦИЯ СТРИМЕРА | {channel}",
                f"ДОНАТ {amount} — СТРИМЕР В ШОКЕ | {channel}",
            ]
        else:
            options = [
                f"СТРИМЕР НЕ ОЖИДАЛ ТАКОГО ДОНАТА | {channel}",
                f"ДОНАТ, КОТОРЫЙ ВСЁ ИЗМЕНИЛ | {channel}",
                f"ДОНАТ НА СТРИМЕ — РЕАКЦИЯ | {channel}",
            ]
        return fit(_pick(options, context))

    if kind == "clip" and original and 8 <= len(original) <= 58:
        return fit(original if len(original) <= 52 else original[:52].rsplit(" ", 1)[0] + "…")

    if phrase and 5 <= len(phrase) <= 44:
        return fit(f"«{phrase}» — {channel}")

    if sentence:
        return fit(f"«{sentence}» — {channel}")

    if original and kind == "clip":
        short = original[:55].rsplit(" ", 1)[0].strip(" ,.;:—-")
        if short:
            return fit(f"«{short}…» — {channel}")

    if game and kind == "chat":
        return fit(_pick([
            f"СТРИМЕР В ШОКЕ: {game} | {channel}",
            f"ТАКОЕ БЫВАЕТ ТОЛЬКО В {game} | {channel}",
        ], context))
    return fit(_pick([
        f"ЛУЧШИЙ МОМЕНТ СТРИМА | {channel}",
        f"СТРИМЕР НЕ ОЖИДАЛ ТАКОГО ПОВОРОТА | {channel}",
    ], context))


def _fallback_description(context: dict) -> str:
    channel = context.get("channel_display") or context.get("channel") or "Twitch"
    game = context.get("game") or ""
    reasons = context.get("reasons") or []
    tail = (" " + "; ".join(reasons[:2]) + ".") if reasons else ""
    base = f"Яркий момент со стрима {channel}"
    if game:
        base += f" — {game}"
    return (base + "." + tail + " Смотри до конца!").strip()


def generate_bundle(
    context: dict,
    settings: dict,
    pf: ProfanityFilter,
    log: LogFn = None,
    cancel_cb=None,
) -> dict:
    """Возвращает {"title", "description", "hashtags", "source"}."""
    def logmsg(msg: str, level: str = "info") -> None:
        if log:
            try:
                log(msg, level)
            except Exception:
                pass

    if settings.get("llm_enabled"):
        try:
            raw = _call_llm(context, settings, cancel_cb=cancel_cb)
            title = sanitize_title(str(raw.get("title") or ""), pf, 70)
            if title:
                description = sanitize_description(str(raw.get("description") or ""), pf) or _fallback_description(context)
                tags_raw = raw.get("hashtags") or []
                if isinstance(tags_raw, str):
                    tags_raw = tags_raw.split()
                hashtags = normalize_hashtags([str(t) for t in tags_raw], context)
                variants = _variants_from_raw(raw, title, pf, 70, [fallback_title(context, pf)])
                return {
                    "title": title, "title_variants": variants,
                    "description": description, "hashtags": hashtags, "source": "llm",
                }
            logmsg("LLM вернула пустой заголовок — использую офлайн-шаблон", "warn")
        except Exception as e:  # noqa: BLE001
            logmsg(f"LLM недоступна ({e}) — использую офлайн-заголовок", "warn")

    title = fallback_title(context, pf)
    description = _fallback_description(context)
    return {
        "title": title,
        "title_variants": [title],
        "description": description,
        "hashtags": default_hashtags(context),
        "source": "fallback",
    }


# ---------------------------------------------------------------------------
# Длинные видео: тема + заголовок (истории, реакции на видео, обсуждения)
# ---------------------------------------------------------------------------
LONG_SYSTEM_PROMPT = """Ты — редактор длинных видео с Twitch (нарезки на YouTube: истории, реакции, обсуждения).
Тебе дают стенограмму длинного фрагмента стрима и статистику. Придумай заголовок как у популярных нарезок стримеров: конкретный, короткий и цепляющий, как у звёзд YouTube (без обмана и без пустых штампов).
Определи:
- kind: "story" — стример рассказывает историю или что-то объясняет; "reaction" — смотрит видео/ролик и реагирует; "topic" — обсуждение, разговор, другой формат;
- topic: главную тему фрагмента коротко (3–7 слов), по сути, без мусорных фраз и междометий;
- title (на русском до 75 символов, без мата, оскорблений, эмодзи и обмана):
  * reaction — формат «{СТРИМЕР} СМОТРИТ: <что именно смотрит / название ролика или его суть>». Если известно название оригинала — используй его, а не общие слова «видео»/«ролик»; можно и вопрос/цитату в начале, если это сильнее;
  * story — НЕ ограничивайся шаблоном: ставь вперёд конфликт, вопрос или яркую цитату («…» — {СТРИМЕР}), имя можно добавить в конец; шаблон «{СТРИМЕР} РАССКАЗАЛ: …» оставь только как запасной;
  * topic — тоже начинай с сути, вопроса или интриги, имя — в конец или после «|»; «{СТРИМЕР} ОБСУЖДАЕТ: …» — лишь запасной вариант;
  * хорошие приёмы: цифра/сумма/факт, вопрос, цитата, «впервые», «никогда», «как …»; запрещены общие фразы вроде «история со стрима», «жёсткий момент», «смотрим видео» без конкретики и обрубки слов;
  * ВСЕ цифры и суммы в заголовке и cover_title должны быть в стенограмме; не выдумывай факты и не меняй сумму;
  * не начинай с «Короче», «Ну», «Вот», «Слушай», «Сегодня»;
- cover_title: очень короткий заголовок для обложки — 2–4 слова, до 28 символов, самое цепкое и понятное: цифра, сумма, вопрос или суть истории; без кавычек, эмодзи и мата; НЕ отрывай предлог от следующего слова;
- description: 1–2 предложения описания;
- hashtags: 3–5 хештегов;
- source_query: если стример смотрит видео с YouTube и из стенограммы понятно, какое именно — название этого ролика или короткий поисковый запрос для YouTube (до 100 символов); иначе пустая строка;
- titles: 2–3 разных варианта заголовка (первый — основной), чтобы можно было выбрать лучший;
Ответь строго JSON-объектом вида:
{"kind": "story", "topic": "...", "title": "...", "titles": ["...", "..."], "cover_title": "...", "description": "...", "hashtags": ["#...", "#..."], "source_query": ""}"""

_REACTION_WORDS = (
    "видео", "ролик", "видос", "смотрим", "смотрите", "смотри", "глянь", "гляньте",
    "ютуб", "youtube", "тикток", "tiktok", "включаю", "включил", "покажу", "показываю",
    "запись", "нарезк",
)
_STORY_WORDS = (
    "короче", "значит", "история", "был случай", "однажды", "расскажу", "рассказываю",
    "помню", "представьте", "в общем", "случилось", "произошло", "жил был", "жил-был",
)


_CLAUSE_SPLIT_RE = re.compile(r"(?<=[.!?…])\s+")
_STORY_SIGNAL_RE = re.compile(
    r"(?i)(\d|миллион|тысяч|рубл|долл|секрет|шок|впервые|никогда|оказывается|"
    r"внезапно|на самом деле|представь|что если|почему|зачем|как\s+так|жесть|правда)"
)


def _sample_transcript(text: str, limit: int = 5200) -> str:
    """Блочная выжимка стенограммы: покрывает весь ролик, а не только края.

    Делит текст на блоки и берёт из каждого начало/конец и самые сильные
    предложения (цифры, вопросы, повороты), чтобы кульминация в середине
    не терялась при длинной стенограмме.
    """
    text = _clean(text)
    if len(text) <= limit:
        return text
    sentences = [s.strip() for s in _CLAUSE_SPLIT_RE.split(text) if s.strip()]
    if len(sentences) <= 4:
        return text[: max(0, limit - 1)].rstrip() + "…"
    n_blocks = max(4, min(8, limit // 650))
    n_blocks = min(n_blocks, len(sentences))
    per_block = max(120, (limit - 40) // n_blocks)
    parts: List[str] = []
    for bi in range(n_blocks):
        lo = bi * len(sentences) // n_blocks
        hi = max(lo + 1, (bi + 1) * len(sentences) // n_blocks)
        block = sentences[lo:hi]
        if len(block) <= 2:
            picked = block
        else:
            ranked = sorted(
                range(len(block)),
                key=lambda i: (
                    -(
                        (2.0 if _STORY_SIGNAL_RE.search(block[i]) else 0.0)
                        + (1.6 if block[i].rstrip().endswith(("?", "!")) else 0.0)
                        + min(1.0, len(block[i]) / 140.0)
                    ),
                    i,
                ),
            )
            keep_idx = {0, len(block) - 1}
            keep_idx.update(ranked[:2])
            picked = [block[i] for i in sorted(keep_idx)]
        chunk = " ".join(picked)
        if len(chunk) > per_block:
            chunk = chunk[: per_block - 1].rsplit(" ", 1)[0].rstrip(" ,;:—-") + "…"
        if chunk:
            parts.append(chunk)
    out = " … ".join(parts)
    if len(out) > limit:
        out = out[: limit - 1].rsplit(" ", 1)[0].rstrip() + "…"
    return out


_SMALL_NUM_WORDS = {
    "ноль": "0", "один": "1", "одна": "1", "два": "2", "две": "2", "три": "3",
    "четыре": "4", "пять": "5", "шесть": "6", "семь": "7", "восемь": "8",
    "девять": "9", "десять": "10", "одиннадцать": "11", "двенадцать": "12",
    "двадцать": "20", "тридцать": "30", "сорок": "40", "пятьдесят": "50",
    "сто": "100", "тысяча": "1000", "миллион": "миллион", "миллиард": "миллиард",
}


def _numeric_tokens(text: str) -> set:
    low = (text or "").lower().replace("ё", "е")
    out = set()
    for m in re.finditer(r"\d+(?:[.,]\d+)?", low):
        out.add(m.group(0).replace(",", "."))
    for word in re.findall(r"[а-яa-z]+", low):
        if word in _SMALL_NUM_WORDS:
            out.add(_SMALL_NUM_WORDS[word])
    return out


def _title_facts_supported(title: str, transcript: str, channel: str = "") -> bool:
    """Заголовок не должен обещать цифру/сумму, которой нет в стенограмме."""
    check = title or ""
    if channel:
        check = re.sub(re.escape(channel), " ", check, flags=re.IGNORECASE)
    title_nums = _numeric_tokens(check)
    if not title_nums:
        return True
    source = _numeric_tokens(transcript)
    if not source:
        return False
    # Цифра должна встретиться в исходнике целиком (10 = 10; 20 ≠ 2).
    return all(num in source for num in title_nums)


def build_long_user_prompt(context: dict) -> str:
    channel = context.get("channel_display") or context.get("channel") or "стример"
    game = context.get("game") or "не указана"
    minutes = float(context.get("duration_minutes") or 0)
    wpm = float(context.get("wpm") or 0)
    words_n = int(context.get("words_count") or 0)
    lines = [
        f"Стример: {channel}",
        f"Игра/категория: {game}",
        f"Длительность фрагмента: ~{minutes:g} мин",
        f"Речь: {words_n} слов, ~{wpm:.0f} слов/мин",
        f"Чат: {context.get('chat_msgs') or 0} сообщений, {context.get('chat_users') or 0} зрителей",
    ]
    phrase = context.get("top_phrase") or ""
    if phrase:
        lines.append(f"Самая частая фраза чата: {phrase}")
    reasons = "; ".join(context.get("reasons") or [])
    if reasons:
        lines.append(f"Почему выбран фрагмент: {reasons}")
    transcript = _sample_transcript(context.get("transcript") or "", 5200)
    if transcript:
        lines.append("Стенограмма фрагмента (может содержать мат — не повторяй ругательства):")
        lines.append(transcript)
    lines.append("Верни только JSON-объект без пояснений.")
    return "\n".join(lines)


def classify_long_kind(context: dict) -> str:
    """Эвристика типа длинного фрагмента: story / reaction / topic."""
    text = (context.get("transcript") or "").lower()
    wpm = float(context.get("wpm") or 0)
    reaction = sum(1 for kw in _REACTION_WORDS if kw in text)
    story = sum(1 for kw in _STORY_WORDS if kw in text)
    if reaction >= 2 and reaction > story:
        return "reaction"
    if story >= 2 or wpm >= 105:
        return "story"
    return "topic"


_GLUED_WORD_RE = re.compile(r"[А-Яа-яЁё]{18,}")
_ADJ_ENDINGS = (
    "ические", "тические", "льные", "нные", "жные", "чные", "цкие", "ские",
    "ющие", "ающие", "яющие", "ующие", "вшие", "шие", "щие", "ого", "его",
    "ыми", "ими", "ые", "ие", "ая", "яя", "ой", "ый", "ое", "ее",
)
_PROPER_NAMES = {
    "куба": "Куба", "кубу": "Кубу", "кубы": "Кубы", "кубе": "Кубе", "кубой": "Кубой",
    "сша": "США", "россия": "Россия", "россии": "России", "россию": "Россию", "россией": "Россией",
    "трамп": "Трамп", "трампа": "Трампа", "трампу": "Трампу", "трампом": "Трампом",
    "рубио": "Рубио", "пентагон": "Пентагон", "пентагона": "Пентагона",
    "макрон": "Макрон", "китай": "Китай", "китае": "Китае", "китая": "Китая", "китаю": "Китаю",
    "мексика": "Мексика", "гавана": "Гавана",
    "гавану": "Гавану", "украина": "Украина", "украине": "Украине", "украины": "Украины",
    "теодор": "Теодор", "рузвельт": "Рузвельт", "рузвельта": "Рузвельта", "резвельт": "Рузвельт", "резвельта": "Рузвельта",
    "москва": "Москва", "москве": "Москве", "москвы": "Москвы", "днр": "ДНР", "рф": "РФ",
    "тинькофф": "Тинькофф", "тинькове": "Тинькове", "мизулина": "Мизулина", "мизулиной": "Мизулиной",
    "лебедев": "Лебедев", "лебедева": "Лебедева", "fox news": "Fox News",
}
_DANGLING_TAIL = {
    "в", "во", "на", "с", "со", "к", "ко", "о", "об", "обо", "от", "ото", "до", "по",
    "за", "из", "изо", "у", "без", "для", "при", "про", "над", "под", "перед", "через",
    "между", "и", "а", "но", "или", "да", "что", "чтобы", "как", "когда", "где", "который",
    "которая", "которое", "которые", "чем", "тем", "то", "это", "этот", "эта", "эти",
    "того", "так", "потому", "если", "раз", "ну", "вот", "же", "ли", "бы",
}
_SPEECH_MARKER_RE = re.compile(
    r"(?i)\s+(?=(?:я\s+говорю|я\s+такой|я\s+такая|они\s+такие|они\s+говорят|он\s+говорит|она\s+говорит|"
    r"ну\s+ладно|в\s+общем|так\s+вот|и\s+вот|в\s+итоге|в\s+результате|после\s+этого)\b)"
)
_FILLER_START_RE = re.compile(
    r"^(?:а|и|ну|вот|так|тогда|там\s+же|там|теперь|просто|короче|ладно|итак|ой|ох|да|нет|"
    r"слушай|смотри|знаешь|понимаешь|кстати|в\s+общем|по\s+итогу|после\s+этого|сегодня\s+уже|уже|это)"
    r"\b[\s,:;—–-]*",
    re.IGNORECASE,
)


def _split_glued_words(text: str) -> str:
    """Разлепляет редкие склейки ASR вида «американскиестребители» (только очень длинные слова)."""
    def repl(match):
        word = match.group(0)
        for pos in range(len(word) - 5, 5, -1):
            left, right = word[:pos], word[pos:]
            low = left.lower()
            if len(left) >= 7 and any(low.endswith(end) and len(left) >= len(end) + 3 for end in _ADJ_ENDINGS):
                return left + " " + right
        return word
    return _GLUED_WORD_RE.sub(repl, text)


def _apply_proper_names(text: str) -> str:
    def repl(match):
        word = match.group(0)
        mapped = _PROPER_NAMES.get(word.lower())
        return mapped if mapped else word
    return re.sub(r"[А-Яа-яЁёA-Za-z]+(?:\s+[A-Za-z]+)?", repl, text)


def _prepare_headline(raw: str, pf: Optional[ProfanityFilter], max_len: int = 82) -> str:
    text = _clean(raw or "")
    if not text:
        return ""
    text = _split_glued_words(text)
    text = re.sub(r"\bстребители\b", "истребители", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip()
    text = text.strip(" .,;:—-«»\"'`")
    for _ in range(5):
        new = _FILLER_START_RE.sub("", text).strip()
        if new == text:
            break
        text = new
    # запятая перед косвенным вопросом после «расскажи(-ка)»
    text = re.sub(
        r"(?i)\b(расскажи(?:-ка)?|скажи(?:-ка)?|объясни(?:-ка)?|подумай)\s+"
        r"(откуда|почему|зачем|как|что|где|куда|когда|кто)\b",
        r"\1, \2", text,
    )
    words = text.split()
    while words and words[-1].lower().strip(".,!?;:—-\"'»") in _DANGLING_TAIL:
        words.pop()
    text = " ".join(words).strip(" ,;:—-")
    if not text:
        return ""
    text = _apply_proper_names(text)
    text = text[0].upper() + text[1:]
    if not (18 <= len(text) <= max_len):
        return ""
    if not _meaningful_phrase(text, None, min_len=18, max_len=max_len):
        return ""
    low_words = re.findall(r"[А-Яа-яЁёA-Za-z]{3,}", text.lower())
    if low_words:
        counts = {}
        for w in low_words:
            counts[w] = counts.get(w, 0) + 1
        if max(counts.values()) >= 3 and max(counts.values()) / len(low_words) > 0.25:
            return ""
    return text


def _iter_headline_chunks(transcript: str, max_len: int = 82):
    text = _clean(transcript or "")
    if not text:
        return
    text = _split_glued_words(text)
    text = _SPEECH_MARKER_RE.sub(". ", text)
    for sentence in re.split(r"(?<=[.!?…])\s+", text):
        sentence = sentence.strip()
        if not sentence:
            continue
        # Только законченные предложения/реплики: обрывки фраз и скользящие окна
        # дают заголовки вроде «Заявил, что им не нужно будет…» — их не берём.
        if len(sentence) <= max_len:
            yield sentence


def _salient_words(transcript: str, limit: int = 16) -> List[str]:
    counts: Dict[str, int] = {}
    for w in re.findall(r"[А-Яа-яЁёA-Za-z]{5,}", (transcript or "").lower().replace("ё", "е")):
        if w in STOPWORDS or w in _META_WORDS:
            continue
        counts[w] = counts.get(w, 0) + 1
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [w for w, _ in ordered[:limit]]


def _score_headline(cand: str, salient: Sequence[str], pf: Optional[ProfanityFilter]) -> float:
    low = cand.lower()
    length = len(cand)
    score = 12.0 - abs(length - 44) * 0.16
    if 26 <= length <= 68:
        score += 2.0
    if length > 76:
        score -= 2.5
    if "?" in cand or "!" in cand:
        score += 0.7
    if re.search(r"\d", cand):
        score += 1.2
    if pf is not None and pf.contains(cand):
        score -= 12.0
    for bad in (
        "я говорю", "они такие", "он говорит", "она говорит", "давай", "короче", "типа", "блин",
        "чё", "чо", "секундочку", "секунду", "ой", "лол", "и так далее", "и тому подобное",
        "там подобное", "как бы", "так сказать", "понимаешь", "знаешь", "в общем",
        "потому или иному", "или иному пункту",
    ):
        if re.search(r"\b" + re.escape(bad) + r"\b", low):
            score -= 2.5
    if re.match(r"^(?:я|ты|мы|вы|он|она|они|это|оно)\b", low):
        score -= 2.2
    hits = sum(1 for kw in salient if re.search(r"\b" + re.escape(kw) + r"\b", low))
    score += min(3.2, hits * 0.8)
    return score


def _best_headlines(
    transcript: str,
    pf: Optional[ProfanityFilter],
    max_len: int = 86,
    limit: int = 3,
) -> List[str]:
    """Несколько лучших законченных фраз из расшифровки (для выбора названия)."""
    text = _clean(transcript or "")
    if not text:
        return []
    salient = _salient_words(text)
    scored: List[tuple] = []
    seen = set()
    for raw in _iter_headline_chunks(text, max_len=max_len):
        cand = _prepare_headline(raw, pf, max_len=max_len)
        if not cand:
            continue
        key = cand.casefold()
        if key in seen:
            continue
        seen.add(key)
        scored.append((_score_headline(cand, salient, pf), cand))
    scored.sort(key=lambda item: (-item[0], len(item[1])))
    out: List[str] = []
    for _, cand in scored:
        if pf is not None:
            cand = pf.mask(cand)
        if cand.casefold() not in {x.casefold() for x in out}:
            out.append(cand)
        if len(out) >= max(1, int(limit)):
            break
    return out


def _best_headline(transcript: str, pf: Optional[ProfanityFilter], max_len: int = 86) -> str:
    items = _best_headlines(transcript, pf, max_len=max_len, limit=1)
    return items[0] if items else ""


def _topic_from_transcript(transcript: str, pf: ProfanityFilter) -> str:
    text = _clean(transcript)
    if not text:
        return ""
    best = _best_headline(text, pf, max_len=86)
    return best or ""


def _variants_from_raw(
    raw: dict,
    main_title: str,
    pf: ProfanityFilter,
    max_len: int,
    fallback: Sequence[str] = (),
) -> List[str]:
    """Собирает 1–3 уникальных варианта заголовка из ответа LLM и офлайн-запаса."""
    values: List[str] = []
    if main_title:
        values.append(main_title)
    raw_items = []
    if isinstance(raw, dict):
        for key in ("titles", "title_variants", "variants"):
            val = raw.get(key)
            if isinstance(val, str):
                val = [val]
            if isinstance(val, (list, tuple)):
                raw_items.extend(str(x) for x in val if str(x).strip())
    for item in list(raw_items) + list(fallback or []):
        title = sanitize_title(str(item or ""), pf, max_len)
        if not title:
            continue
        if title.casefold() in {x.casefold() for x in values}:
            continue
        values.append(title)
        if len(values) >= 3:
            break
    return values[:3]


def _looks_like_quote(text: str) -> bool:
    low = (text or "").lower().strip()
    return bool(
        low.endswith("?")
        or re.match(r"^(?:расскажи|скажи|объясни|покажи|послушай|смотри|представь|давай|вспомни|подумай|знаешь|понимаешь)\b", low)
    )


def _compose_headline_title(headline: str, channel: str, max_len: int = 88) -> str:
    headline = headline.strip()
    channel = channel.strip()
    if not headline:
        return ""
    if _looks_like_quote(headline):
        quoted = f"«{headline}»"
        with_channel = f"{quoted} — {channel}" if channel else quoted
        return with_channel if len(with_channel) <= max_len else quoted
    if channel:
        with_channel = f"{headline} | {channel}"
        if len(with_channel) <= max_len:
            return with_channel
    return headline


def make_cover_title(raw: str, pf: Optional[ProfanityFilter] = None, max_chars: int = 30) -> str:
    """Короткая фраза для обложки: 2–4 слова, без мата и лишних вводных."""
    text = _clean(raw or "")
    if not text:
        return ""
    if pf is not None:
        text = pf.mask(text)
    try:
        from . import thumbnails
        short = thumbnails._short_cover_title(text, "", max_words=4, max_chars=max_chars)
    except Exception:
        short = text[:max_chars].strip()
    if short == "Название" and text.casefold() != "название":
        return text[:max_chars].strip()
    return short if short != "Название" else ""


_GENERIC_TOPIC_RE = re.compile(
    r"^(?:сейчас\s+)?(?:смотрим|включаю|включил|показываю|покажу|обсуждаем|реакция)\b|"
    r"^(?:история\s+со\s+стрима|обсуждение\s+на\s+стриме|нарезка\s+со\s+стрима)\b",
    re.IGNORECASE,
)


def _extract_source_title(transcript: str) -> str:
    """Пытается найти в стенограмме название ролика/фильма, который смотрит стример."""
    text = _clean(transcript or "")
    if not text:
        return ""
    patterns = (
        r"(?:видео|ролик|фильм|клип|выпуск|мультфильм)\s+(?:называется|под\s+названием|—|–|-|:)\s*[«\"']([^»\"']{4,55})[»\"']",
        r"(?:смотрим|смотрите|включаю|включил|включаем|показываю|покажу)\s+(?:видео|ролик|фильм|клип|выпуск)?\s*[«\"']([^»\"']{4,55})[»\"']",
        r"[«\"]([^»\"]{6,48})[»\"]",
    )
    for pat in patterns:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            val = _clean(m.group(1)).strip(" .,;:—-")
            if val:
                return val[:60]
    return ""


def fallback_long_bundle(context: dict, pf: ProfanityFilter) -> dict:
    channel = _clean(context.get("channel_display") or context.get("channel") or "Twitch")
    ch_up = channel.upper()
    kind = classify_long_kind(context)
    transcript = context.get("transcript") or ""
    top_headlines = _best_headlines(transcript, pf, max_len=86, limit=5)
    topic = top_headlines[0] if top_headlines else ""
    phrase = _meaningful_phrase(context.get("top_phrase") or "", pf, 6, 44)
    source_title = _extract_source_title(transcript) if kind == "reaction" else ""
    if kind == "reaction":
        if not topic or _GENERIC_TOPIC_RE.search(topic):
            topic = source_title or phrase or topic
    if not topic:
        topic = phrase
    minutes = float(context.get("duration_minutes") or 0)

    def fit(text: str, max_len: int = 88) -> str:
        return sanitize_title(text, pf, max_len)

    def add_variant(items: List[str], text: str) -> None:
        t = fit(text)
        if t and t.casefold() not in {x.casefold() for x in items}:
            items.append(t)

    short_cover = make_cover_title(source_title or phrase or topic, pf, max_chars=30)
    variants: List[str] = []
    if kind == "reaction":
        subject = source_title or phrase or topic
        if subject:
            title = fit(f"{ch_up} СМОТРИТ: {subject}")
        else:
            title = fit(f"{ch_up} РЕАГИРУЕТ: реакция на видео")
        add_variant(variants, title)
        if topic and topic.casefold() != (subject or "").casefold():
            add_variant(variants, f"{ch_up} СМОТРИТ: {topic}")
        for alt in top_headlines[1:]:
            if len(variants) >= 3:
                break
            if not _GENERIC_TOPIC_RE.search(alt):
                add_variant(variants, f"{ch_up} СМОТРИТ: {alt}")
        if len(variants) < 3 and phrase:
            add_variant(variants, f"{ch_up} СМОТРИТ: {phrase}")
        if len(variants) < 3 and subject:
            add_variant(variants, f"«{subject[:52]}» — реакция {channel}")
    else:
        subject = topic or phrase
        verb = "РАССКАЗАЛ" if kind == "story" else "ОБСУЖДАЕТ"
        quote_first = ""
        if subject:
            quote_first = fit(f"«{subject}» — {channel}") if channel else fit(f"«{subject}»")
            if not quote_first:
                quote_first = fit(f"«{subject}»")
        # Если впереди есть цифра/вопрос/яркая реплика — ставим её в начало,
        # как у популярных нарезок; шаблон «СТРИМЕР РАССКАЗАЛ» остаётся запасным.
        prefer_quote = bool(
            subject and (
                _looks_like_quote(subject)
                or subject.rstrip().endswith(("!", "?"))
                or re.search(r"\d", subject)
                or subject.startswith("«")
            )
        )
        template_title = ""
        if subject:
            core = subject
            if short_cover and (len(subject) > 38 or len(subject.split()) > 6):
                core = short_cover
            template_title = fit(f"{ch_up} {verb}: {core}")
        if prefer_quote and quote_first:
            title = quote_first
            add_variant(variants, title)
            add_variant(variants, template_title)
        else:
            title = template_title or (quote_first if quote_first else "")
            add_variant(variants, title)
            add_variant(variants, quote_first)
        if not title:
            title = fit(f"{ch_up}: нарезка со стрима")
            add_variant(variants, title)
        if subject and title and subject.casefold() not in title.casefold():
            add_variant(variants, f"{ch_up} {verb}: {subject}")
        for alt in top_headlines[1:]:
            if len(variants) >= 3:
                break
            if _looks_like_quote(alt):
                add_variant(variants, f"«{alt}» — {channel}")
            else:
                add_variant(variants, f"«{alt}» — {channel}")
        if len(variants) < 3 and phrase:
            add_variant(variants, f"{ch_up}: {phrase}")
        if len(variants) < 3 and subject:
            add_variant(variants, f"«{subject[:52]}» — {channel}")
    if not title:
        title = fit(f"{ch_up}: нарезка со стрима")
    if not variants:
        variants = [title]

    kind_ru = {"story": "История", "reaction": "Реакция на видео", "topic": "Обсуждение"}[kind]
    base = f"{kind_ru} со стрима {channel}".strip()
    if context.get("game"):
        base += f" — {context['game']}"
    if minutes:
        base += f". Фрагмент ~{int(round(minutes))} мин"
    base += "."
    if topic:
        base += f" Тема: {topic}."
    base += " Смотрите до конца!"
    description = sanitize_description(base, pf, 350) or base
    hashtags = default_hashtags(context, 5)
    extra = {"story": "#истории", "reaction": "#реакция", "topic": "#обсуждение"}[kind]
    if extra not in hashtags:
        hashtags = (hashtags[:4] + [extra])
    cover_src = source_title or phrase or topic or title
    cover_title = short_cover or make_cover_title(cover_src, pf, max_chars=30) or make_cover_title(title, pf, max_chars=30)
    return {
        "title": title, "title_variants": variants[:3],
        "cover_title": cover_title,
        "description": description, "hashtags": hashtags,
        "source": "fallback", "topic": topic, "long_kind": kind,
        "source_query": source_title if kind == "reaction" and source_title else "",
    }


def generate_long_bundle(
    context: dict,
    settings: dict,
    pf: ProfanityFilter,
    log: LogFn = None,
    cancel_cb=None,
) -> dict:
    """Заголовок/описание/тема для длинного ролика: LLM + офлайн-фолбэк."""
    def logmsg(msg: str, level: str = "info") -> None:
        if log:
            try:
                log(msg, level)
            except Exception:
                pass

    fb = fallback_long_bundle(context, pf)
    if settings.get("llm_enabled"):
        try:
            raw = _llm_request(settings, LONG_SYSTEM_PROMPT, build_long_user_prompt(context), cancel_cb=cancel_cb)
            title = sanitize_title(str(raw.get("title") or ""), pf, 70)
            channel_name = str(context.get("channel_display") or context.get("channel") or "")
            if title and not _title_facts_supported(title, str(context.get("transcript") or ""), channel_name):
                logmsg("LLM придумала цифру/сумму, которой нет в стенограмме — беру проверенный офлайн-вариант", "warn")
                return fb
            if title:
                kind = str(raw.get("kind") or "").strip().lower()
                if kind not in ("story", "reaction", "topic"):
                    kind = fb["long_kind"]
                topic = sanitize_description(str(raw.get("topic") or ""), pf, 90) or fb["topic"]
                description = sanitize_description(str(raw.get("description") or ""), pf, 350) or fb["description"]
                tags_raw = raw.get("hashtags") or []
                if isinstance(tags_raw, str):
                    tags_raw = tags_raw.split()
                hashtags = normalize_hashtags([str(t) for t in tags_raw], context)
                source_query = sanitize_description(str(raw.get("source_query") or ""), pf, 120)
                raw_cover = str(raw.get("cover_title") or "").strip()
                cover_title = make_cover_title(raw_cover, pf, 30) if raw_cover else ""
                if cover_title and not _title_facts_supported(cover_title, str(context.get("transcript") or ""), channel_name):
                    cover_title = ""
                if not cover_title:
                    cover_title = fb.get("cover_title") or make_cover_title(topic or title, pf, 30)
                variants = _variants_from_raw(
                    raw, title, pf, 88, fb.get("title_variants") or [fb.get("title") or ""],
                )
                return {
                    "title": title, "title_variants": variants,
                    "cover_title": cover_title,
                    "description": description, "hashtags": hashtags,
                    "source": "llm", "topic": topic, "long_kind": kind,
                    "source_query": source_query,
                }
            logmsg("LLM вернула пустой заголовок — использую офлайн-шаблон", "warn")
        except Exception as e:  # noqa: BLE001
            logmsg(f"LLM недоступна ({e}) — использую офлайн-заголовок", "warn")
    return fb


def refine_reaction_title(current_title: str, source_video: Optional[dict], channel: str, pf: ProfanityFilter) -> str:
    """Если для реакции найден оригинал на YouTube — делает заголовок конкретным."""
    if not isinstance(source_video, dict):
        return current_title
    src_title = _clean(source_video.get("title") or "")
    if len(src_title) < 5:
        return current_title
    low_cur = (current_title or "").casefold()
    if src_title.casefold()[:20] in low_cur:
        return current_title
    channel_name = _clean(channel or "Стример").upper()
    candidate = sanitize_title(f"{channel_name} СМОТРИТ: {src_title}", pf, 70)
    return candidate or current_title


def ensure_unique_title(title: str, used: set) -> str:
    """Гарантирует уникальность заголовка в рамках задачи (добавляет #2, #3…)."""
    candidate = title
    n = 2
    while candidate.lower() in used:
        suffix = f" #{n}"
        candidate = title[: max(1, 90 - len(suffix))].rstrip() + suffix
        n += 1
    used.add(candidate.lower())
    return candidate
