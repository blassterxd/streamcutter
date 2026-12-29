# -*- coding: utf-8 -*-
"""Детектор приветствия/старта стрима: чтобы чат-всплеск «привет, чат!» не становился хайлайтом."""
from __future__ import annotations

import re
from typing import Iterable, List, Optional, Sequence, Tuple

CHAT_GREET_RE = re.compile(
    r"(?<![A-Za-zА-Яа-яЁё])(привет(?:ик|ствую)?|здарова|здорово|здравствуй(?:те)?|ку|хай|"
    r"hello|hi|йоу|с\s+возвращением|с\s+возвратом|доброе\s+утро|добрый\s+(?:день|вечер)|"
    r"начинаем|поехали|погнали|стартуем|тут|на\s+месте|тусим|погнали\s+уже)(?![A-Za-zА-Яа-яЁё])",
    re.IGNORECASE,
)
START_CHAT_HYPE_RE = re.compile(
    r"(?<![A-Za-zА-Яа-яЁё])(?:стрим\s+начался|начали|с\s+новым\s+стримом|сколько\s+можно|"
    r"наконец[-\s]?то|дождались|опять\s+тут|снова\s+в\s+эфире)(?![A-Za-zА-Яа-яЁё])",
    re.IGNORECASE,
)

SPEECH_GREET_RE = re.compile(
    r"(?<![A-Za-zА-Яа-яЁё])(привет(?:ик|ствую)?|здарова|здорово|здравствуй(?:те)?|"
    r"доброе\s+утро|добрый\s+(?:день|вечер)|с\s+возвращением|с\s+возвратом|"
    r"начинаем(?:\s+стрим)?|поехали|погнали|стартуем|рад\s+(?:вас|тебя)\s+видеть|"
    r"спасибо,?\s+что\s+зашли|спасибо,?\s+что\s+пришли|как\s+дела|как\s+настроение)(?![A-Za-zА-Яа-яЁё])",
    re.IGNORECASE,
)
FILLER_GREET_WORDS = {
    "привет", "приветик", "приветствую", "здравствуйте", "здравствуй", "здарова",
    "здорово", "ку", "хай", "hello", "hi", "йоу", "доброе", "утро", "добрый",
    "день", "вечер", "возвращением", "возвратом", "начинаем", "поехали",
    "погнали", "стартуем", "рад", "вас", "тебя", "видеть", "спасибо", "что",
    "зашли", "пришли", "как", "дела", "настроение", "чат", "ребята", "ребят",
    "всем", "привет-привет", "стрим", "сегодня", "будем", "смотреть", "играть",
    "играем", "снова", "опять", "тут", "наконец", "то", "дождались",
}
GREETING_CONTENT_STOPWORDS = {
    "и", "а", "но", "в", "во", "на", "с", "со", "к", "по", "у", "о", "об", "от", "до",
    "за", "из", "не", "ни", "же", "ли", "бы", "это", "вот", "так", "ну", "да", "нет",
    "мы", "вы", "я", "он", "она", "они", "оно", "все", "всё", "уже", "ещё", "еще",
    "то", "как", "что", "кто", "где", "когда", "почему", "зачем", "можно", "надо",
}


def _words(text: str) -> List[str]:
    return re.findall(r"[A-Za-zА-Яа-яЁё0-9-]+", str(text or "").lower())


def is_greeting_chat_text(text: str) -> bool:
    raw = str(text or "").strip()
    if not raw:
        return False
    if CHAT_GREET_RE.search(raw) or START_CHAT_HYPE_RE.search(raw):
        return True
    # Короткие приветствия без слов: «ку», «hi», «+».
    low = raw.lower().strip("!? .,")
    return low in {"ку", "хай", "привет", "здарова", "hello", "hi", "йоу", "с возвращением"}


def speech_greeting_score(words: Sequence[dict]) -> dict:
    """Оценка того, что фрагмент речи — приветствие/старт стрима.

    Возвращает {"is_greeting": bool, "greet_ratio": float, "content_words": int, "text": str}.
    """
    tokens: List[str] = []
    for w in words or []:
        txt = str(w.get("word") or "").strip()
        if not txt:
            continue
        tokens.extend(_words(txt))
    if not tokens:
        return {"is_greeting": False, "greet_ratio": 0.0, "content_words": 0, "text": ""}
    text = " ".join(str(w.get("word") or "") for w in words or []).strip()
    greet_matches = len(SPEECH_GREET_RE.findall(text))
    greet_tokens = sum(1 for t in tokens if t in FILLER_GREET_WORDS)
    # Содержательные слова: не приветствия, не служебные, длиннее 3 букв.
    content = [
        t for t in tokens
        if len(t) >= 4 and t not in FILLER_GREET_WORDS and t not in GREETING_CONTENT_STOPWORDS
    ]
    n = max(1, len(tokens))
    greet_ratio = max(greet_matches * 2.0 / n, greet_tokens / n)
    is_greeting = bool(
        greet_matches >= 1 and (greet_ratio >= 0.10 or len(content) <= 6)
        or (greet_tokens / n >= 0.35 and len(content) <= 5)
    )
    return {
        "is_greeting": is_greeting,
        "greet_ratio": round(min(1.0, greet_ratio), 3),
        "content_words": len(content),
        "text": text[:240],
    }


def intro_limit(duration: float, max_intro: float = 900.0) -> float:
    """Сколько секунд от начала VOD считаем зоной старта/приветствия."""
    dur = max(0.0, float(duration or 0.0))
    return min(max(180.0, dur * 0.03), float(max_intro))


def is_early_start(start: float, duration: float, end: Optional[float] = None,
                   max_intro: float = 900.0) -> bool:
    limit = intro_limit(duration, max_intro)
    s = float(start or 0.0)
    e = float(end if end is not None else s)
    # Окно, которое начинается в зоне старта или почти целиком лежит в ней.
    return s <= limit and (e <= limit + 30.0 or (e - s) > 0 and s < limit * 0.8)


def chat_greeting_signal(start: float, duration: float, greet_count: int,
                         text_count: int, end: Optional[float] = None) -> bool:
    """Достаточно ли приветственных сообщений в раннем окне чата."""
    if not is_early_start(start, duration, end):
        return False
    if text_count <= 0:
        return False
    if greet_count >= 5 and greet_count / float(text_count) >= 0.30:
        return True
    if greet_count >= 3 and greet_count / float(text_count) >= 0.50:
        return True
    # Очень маленький чат в самом начале: 2–3 сообщения, и оба приветствия.
    if start <= min(120.0, intro_limit(duration)) and greet_count >= 2 and greet_count == text_count:
        return True
    return False


def is_greeting_window(
    start: float,
    end: float,
    duration: float,
    *,
    chat_messages: Optional[Sequence[dict]] = None,
    words: Optional[Sequence[dict]] = None,
    max_intro: float = 900.0,
) -> Tuple[bool, dict]:
    """Проверяет окно по чату и/или речи. Возвращает (флаг, детали)."""
    s, e, dur = float(start or 0.0), float(end or 0.0), float(duration or 0.0)
    info: dict = {"is_greeting": False, "early": is_early_start(s, dur, e, max_intro)}
    if chat_messages:
        lo_msgs = [m for m in chat_messages if s - 1.0 <= float(m.get("t", 0.0) or 0.0) <= e + 1.0]
        text_msgs = [m for m in lo_msgs if str(m.get("text") or "").strip()]
        greet = [m for m in text_msgs if is_greeting_chat_text(str(m.get("text") or ""))]
        info["chat_total"] = len(text_msgs)
        info["chat_greetings"] = len(greet)
        if chat_greeting_signal(s, dur, len(greet), len(text_msgs), e):
            info["is_greeting"] = True
    if words:
        win_words = [w for w in words if float(w.get("end", w.get("start", 0.0)) or 0.0) > s
                     and float(w.get("start", 0.0) or 0.0) < e]
        sp = speech_greeting_score(win_words)
        info["speech"] = sp
        if info["early"] and sp["is_greeting"]:
            info["is_greeting"] = True
        # Даже не в начале стрима: окно, состоящее почти целиком из приветствия.
        if sp["is_greeting"] and sp["content_words"] <= 3 and len(win_words) <= 14:
            info["is_greeting"] = True
    return bool(info["is_greeting"]), info
