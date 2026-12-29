# -*- coding: utf-8 -*-
"""Фильтр нецензурной лексики: поиск в тексте, маскировка, поиск в словах с таймкодами."""
from __future__ import annotations

import re
import unicodedata
from typing import Dict, Iterable, List, Sequence, Tuple

from .config import DATA_DIR

# Запасные паттерны на случай, если файлы данных отсутствуют
_FALLBACK_RU = [
    r"\bху[йяеиёу][а-яё]*",
    r"\bхули\b",
    r"\bпизд[а-яё]*",
    r"\bбля[а-яё]*",
    r"\bсук[аиуеой][а-яё]*",
    r"\bсуч[а-яё]*",
    r"\bмуда[кч][а-яё]*",
    r"\b(?:пид[оа]р|пидр)[а-яё]*",
    r"\bговн[а-яё]*",
    r"\b(?:е|ё)б(?:а|у|и|е|ё|л|н|уч|ан|ен|ищ|ал|ну|ыв|арь|аш|ов)[а-яё]*",
    r"\b(?:на|за|вы|от|у|по|до|ни|о|об|про|раз|рас|под|пере|недо|при|с|со|ис|из|воз|вз|вс|отъ|подъ|разъ|съ|объ|изъ|взъ|въ|надъ|предъ)?(?:ху[йяеёию]|пизд)[а-яё]*",
    r"\b(?:на|за|вы|от|у|по|про|раз|под|недо|пере|отъ|подъ|разъ|съ|объ|изъ|взъ|въ|надъ|предъ)(?:е|ё)б[а-яё]*",
    r"\b(?:долбо|мудо|мозго|дубо)(?:е|ё)б[а-яё]*",
    r"\bхер(?:ня|н[а-яё]+|ов[а-яё]*|у|а|ом|е|ы)\b",
    r"\bхер\b",
    r"\b(?:чмо|чмошн|мраз)[а-яё]*\b",
    r"\bпедик(?:а|у|ом|е|и|ов|ам|ами|ах)?\b",
    r"\bпедераст[а-яё]*\b",
]
_FALLBACK_EN = [
    r"\bf+u+c+k+[a-z]*",
    r"\bs+h+i+t+[a-z]*",
    r"\bb+i+t+c+h+[a-z]*",
    r"\ba+s+s+h+o+l+e+[a-z]*",
    r"\bc+u+n+t+[a-z]*",
    r"\bmotherfuck[a-z]*",
    r"\bn+i+g+[g+]*[eao]?[a-z]*",
    r"\bb+l+[yi]+a+t?[a-z]*",
    r"\bp+i+z+d+[a-z]*",
    r"\b(?:ebat|ebal|ebanut|zaebal|naebal|uebal|eblan)[a-z]*",
    r"\b(?:huy|hui|xuy|xyi|huylo|huila|huina)[a-z]*",
    r"\b(?:pidor|pidar|gandon|gondon|mudak|mudilo|dolboeb)[a-z]*",
]

_default_cache = None


def _read_patterns(filename: str, fallback: Sequence[str]) -> List[str]:
    path = DATA_DIR / filename
    try:
        if path.is_file():
            lines = []
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                lines.append(line)
            if lines:
                return lines
    except OSError:
        pass
    return list(fallback)


def _compile(patterns: Iterable[str]) -> List[re.Pattern]:
    compiled: List[re.Pattern] = []
    for pat in patterns:
        try:
            compiled.append(re.compile(pat, re.IGNORECASE | re.UNICODE))
        except re.error:
            continue
    return compiled


def _default_patterns() -> List[re.Pattern]:
    global _default_cache
    if _default_cache is None:
        patterns = _read_patterns("profanity_ru.txt", _FALLBACK_RU)
        patterns += _read_patterns("profanity_en.txt", _FALLBACK_EN)
        _default_cache = _compile(patterns)
    return _default_cache


_NOISE_CHUNK_RE = re.compile(r"(\[[^\[\]]{1,80}\]|\([^()]{1,80}\)|\*[^*]{1,80}\*|[♪♫♬]+)")


def strip_whisper_noise(text: str) -> str:
    """Убирает служебные пометки Whisper вроде *звук птиц*, [Музыка], ♪."""
    t = _NOISE_CHUNK_RE.sub(" ", str(text or ""))
    t = re.sub(r"\s+", " ", t).strip()
    return t.strip("* ")


def is_noise_word(word: str) -> bool:
    """Служебный шум Whisper: маркеры в скобках/звёздочках, ноты, пунктуация."""
    w = str(word or "").strip()
    if not w:
        return True
    if any(ch in w for ch in "*[]{}<>♪♫♬"):
        return True
    if not re.search(r"[0-9A-Za-zА-Яа-яЁё]", w):
        return True
    return False


_HOMOGLYPHS = str.maketrans({
    "a": "а", "b": "в", "c": "с", "e": "е", "h": "н", "k": "к", "m": "м",
    "o": "о", "p": "р", "t": "т", "x": "х", "y": "у", "u": "и",
    "@": "а", "0": "о", "3": "з", "4": "ч", "6": "б", "$": "с",
})
_INWORD_SEP_RE = re.compile(r"[\s_\-.,;:'`|/\\:+!?=()\[\]{}<>«»\"”]+")
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
# Алфавит для восстановления звездочек: частые русские буквы первыми, чтобы
# типичные «бл*ть», «бл**ть», «п*здец», «с*ка» находились без перебора всего алфавита.
_STAR_ALPHABET = "аеиоуяёьыбвгджзйклмнпрстфхцчшщъэюabcdefghijklmnopqrstuvwxyz"
_STAR_VARIANTS_HARD_LIMIT = 6000


def _star_variants(text: str, max_variants: int = _STAR_VARIANTS_HARD_LIMIT) -> List[str]:
    """Варианты слова, где серия «*» заменена 1–2 буквами.

    Примеры: «бл*ть» → «блять», «бл**ть» → «блять», «п**здец» → «пиздец»,
    «f*cking» → «fucking». Серия звёзд трактуется как пропуск, который может
    скрывать одну букву или две (реальная обфускация в чате и речи).
    """
    if "*" not in text:
        return [text]
    parts = re.split(r"(\*+)", text)
    variants = [""]
    for part in parts:
        if not part:
            continue
        if set(part) == {"*"}:
            max_len = min(2, len(part))
            replacements: List[str] = []
            for length in range(1, max_len + 1):
                if length == 1:
                    replacements.extend(_STAR_ALPHABET)
                else:
                    replacements.extend(a + b for a in _STAR_ALPHABET for b in _STAR_ALPHABET)
            next_variants: List[str] = []
            for v in variants:
                for repl in replacements:
                    next_variants.append(v + repl)
                    if len(next_variants) >= max_variants:
                        break
                if len(next_variants) >= max_variants:
                    break
            variants = next_variants
        else:
            variants = [v + part for v in variants]
        if not variants:
            break
    return [v for v in variants if "*" not in v]


def normalize(text: str) -> str:
    """Нижний регистр, NFKC, ё → е и удаление невидимых символов."""
    t = unicodedata.normalize("NFKC", str(text or ""))
    t = _ZERO_WIDTH_RE.sub("", t).lower().replace("ё", "е")
    return t


def normalize_obfuscated(text: str) -> str:
    """Нормализует обфускацию: латинские двойники, звёздочки, разделители, повторы."""
    t = normalize(text).translate(_HOMOGLYPHS)
    t = _INWORD_SEP_RE.sub("", t)
    t = re.sub(r"(.)\1{2,}", r"\1\1", t)
    return t


def merge_intervals(intervals: Iterable[Tuple[float, float]], gap: float = 0.0) -> List[Tuple[float, float]]:
    """Объединяет пересекающиеся/близкие интервалы."""
    items = sorted((float(a), float(b)) for a, b in intervals if b > a)
    merged: List[List[float]] = []
    for start, end in items:
        if merged and start <= merged[-1][1] + gap:
            if end > merged[-1][1]:
                merged[-1][1] = end
        else:
            merged.append([start, end])
    return [(a, b) for a, b in merged]


class ProfanityFilter:
    """Ищет мат в тексте (regex из data/profanity_*.txt) и в словах транскрипта."""

    def __init__(self, extra_text: str = ""):
        self._patterns: List[re.Pattern] = list(_default_patterns())
        self._extra_roots: List[str] = []
        self._extra_regexes: List[re.Pattern] = []
        self._word_cache: Dict[str, bool] = {}

        for chunk in re.split(r"[,;\n]+", extra_text or ""):
            chunk = chunk.strip()
            if not chunk:
                continue
            if chunk.lower().startswith("re:"):
                try:
                    self._extra_regexes.append(re.compile(chunk[3:], re.IGNORECASE | re.UNICODE))
                except re.error:
                    continue
            else:
                root = normalize(chunk)
                if root:
                    self._extra_roots.append(root)

    # ------------------------------------------------------------------
    def word_matches(self, word: str) -> bool:
        """Является ли слово (или его часть) матом, включая обфускацию."""
        raw = str(word or "")
        key = raw.lower()
        if not key:
            return False
        cached = self._word_cache.get(key)
        if cached is not None:
            return cached
        norm = normalize(raw)
        compact_en = re.sub(r"[^a-z0-9]+", "", norm)
        clean_obf = normalize_obfuscated(raw)
        if "*" in norm or "*" in clean_obf:
            star_src = list(dict.fromkeys([norm, clean_obf]))
            variants_list = [norm, compact_en, clean_obf]
            for src in star_src:
                if "*" in src:
                    variants_list.extend(_star_variants(src))
            variants = tuple(dict.fromkeys(variants_list))
        else:
            variants = (norm, compact_en, clean_obf)
        result = False
        for rx in self._patterns:
            if any(rx.search(v) for v in variants if v):
                result = True
                break
        if not result:
            for rx in self._extra_regexes:
                if rx.search(raw):
                    result = True
                    break
        if not result:
            for root in self._extra_roots:
                root_clean = normalize_obfuscated(root)
                if root in norm or any(root_clean in normalize_obfuscated(v) for v in variants if v):
                    result = True
                    break
        if len(self._word_cache) < 50000:
            self._word_cache[key] = result
        return result

    def contains(self, text: str) -> bool:
        return bool(self._spans(text))

    def _spans(self, text: str) -> List[Tuple[int, int]]:
        if not text:
            return []
        spans: List[Tuple[int, int]] = []
        for rx in self._patterns + self._extra_regexes:
            for m in rx.finditer(text):
                if m.end() > m.start():
                    spans.append((m.start(), m.end()))
        norm = normalize(text)
        for root in self._extra_roots:
            pos = 0
            while True:
                idx = norm.find(root, pos)
                if idx < 0:
                    break
                end = idx + len(root)
                while end < len(norm) and norm[end].isalnum():
                    end += 1
                spans.append((idx, end))
                pos = idx + len(root)
        # Уже замаскированные слова («б****», «д******») не считаем матом повторно:
        # иначе проверка текста после mask() всегда давала бы ложное срабатывание.
        masked_token_re = re.compile(
            r"^[^0-9A-Za-zА-Яа-яЁё]*[0-9A-Za-zА-Яа-яЁё]\*{2,}[^0-9A-Za-zА-Яа-яЁё]*$"
        )
        # Обфусцированные токены: бл*ть, бл**ть, с-у-к-а, хyй, пuздец, f*cking.
        tokens = list(re.finditer(r"\S+", text))
        for tok in tokens:
            token = tok.group(0)
            if masked_token_re.match(token):
                continue
            if any(s <= tok.start() and e >= tok.end() for s, e in spans):
                continue
            # Если слово в токене уже покрыто частично, не дублируем всё.
            if any(s < tok.end() and e > tok.start() for s, e in spans):
                continue
            if self.word_matches(token):
                # Маскируем только буквенно-цифровую часть, оставляя пунктуацию.
                m = re.search(r"[0-9A-Za-zА-Яа-яЁё@$].*[0-9A-Za-zА-Яа-яЁё@$]|[0-9A-Za-zА-Яа-яЁё@$]", token)
                if m:
                    spans.append((tok.start() + m.start(), tok.start() + m.end()))
        # Разнесённые по буквам слова: «б л я т ь», «с у к а», «x y й».
        run: List[re.Match] = []

        def flush_spaced() -> None:
            if len(run) >= 3:
                letters = [
                    re.sub(r"[^0-9A-Za-zА-Яа-яЁё@$]", "", item.group(0))
                    for item in run
                ]
                # В потоке односимвольных слов бывают предлоги/союзы («и», «а»,
                # «в»): проверяем все подряд идущие цепочки от 3 букв.
                for start_i in range(0, len(letters) - 2):
                    for end_i in range(start_i + 3, len(letters) + 1):
                        joined = "".join(letters[start_i:end_i])
                        if joined and self.word_matches(joined):
                            spans.append((run[start_i].start(), run[end_i - 1].end()))
            run.clear()

        for tok in tokens:
            if masked_token_re.match(tok.group(0)):
                flush_spaced()
                continue
            core = re.sub(r"[^0-9A-Za-zА-Яа-яЁё@$]", "", tok.group(0))
            if len(core) == 1:
                run.append(tok)
            else:
                flush_spaced()
        flush_spaced()
        return spans

    def find_matches(self, text: str) -> List[str]:
        """Список найденных матерных фрагментов (без пересечений)."""
        return [text[s:e] for s, e in self._spans(text) if text[s:e]]

    def mask(self, text: str) -> str:
        """Маскирует мат: первая буква остаётся, остальные заменяются на *."""
        if not text:
            return text
        spans = self._spans(text)
        if not spans:
            return text
        spans.sort()
        merged: List[List[int]] = []
        for s, e in spans:
            if merged and s <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        out: List[str] = []
        last = 0
        for s, e in merged:
            out.append(text[last:s])
            segment = text[s:e]
            out.append(segment[0] + "*" * max(0, len(segment) - 1))
            last = e
        out.append(text[last:])
        return "".join(out)


def profane_intervals(
    words: Sequence[dict],
    pf: ProfanityFilter,
    pad_before: float = 0.08,
    pad_after: float = 0.12,
) -> List[Tuple[float, float]]:
    """Интервалы (сек) в транскрипте, где звучит мат. Границы слегка расширены."""
    spans: List[Tuple[float, float]] = []
    for w in words or []:
        word = str(w.get("word", ""))
        if not pf.word_matches(word):
            continue
        try:
            start = float(w.get("start", 0.0))
            end = float(w.get("end", start))
        except (TypeError, ValueError):
            continue
        s = max(0.0, start - pad_before)
        e = max(s + 0.05, end + pad_after)
        spans.append((s, e))
    return merge_intervals(spans, gap=0.05)


def clean_text(text: str, pf: ProfanityFilter) -> str:
    """Текст без мата (маскировка)."""
    return pf.mask(text or "")
