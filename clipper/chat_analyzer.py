# -*- coding: utf-8 -*-
"""Анализ чат-реплея VOD: поиск хайповых моментов и донатов.

Основной сигнал — всплески активности чата: количество сообщений, уникальные
авторы, эмоции/эмодзи, капс и «хайповые» слова. Дополнительно распознаются
сообщения о донатах (боты DonationAlerts/StreamElements, суммы и т.п.).
"""
from __future__ import annotations

import bisect
import math
import re
from collections import Counter
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from . import stream_start

BIN_SEC = 5.0
MIN_LONG_SECONDS = 480.0  # минимальная длина длинного ролика — 8 минут

# ---------------------------------------------------------------------------
# Донаты
# ---------------------------------------------------------------------------
DONATE_STRONG_RE = re.compile(
    r"(донат|донатнул|задонат|donationalerts|donatepay|donat|donated|donation|"
    r"just tipped|tipped|поддержал[аи]?|поддержали|поддержк|пополнил[аи]?|пополнение)",
    re.IGNORECASE,
)
THANKS_RE = re.compile(r"(спасибо|благодарю)\s+за\s+(поддержку|донат)", re.IGNORECASE)
SUPPORT_VERB_RE = re.compile(
    r"\b(закинул[аи]?|скинул[аи]?|перев[её]л[аи]?|отправил[аи]?|залетел[аи]?|пополнил[аи]?|кинул[аи]?)\b",
    re.IGNORECASE,
)
MONEY_RE = re.compile(
    r"(?:\b\d[\d\s.,]*\s*(?:₽|руб(?:\.|лей|ля|ль)?\b|rub\b|р\.|грн|uah|byn|usd|"
    r"долл(?:ар\w*)?|евро|бакс\w*|\$|€)|"
    r"[$€]\s*\d[\d\s.,]*)",
    re.IGNORECASE,
)
BOT_USER_RE = re.compile(
    r"^(?:streamlabs|streamelements|donationalerts|donatepay|donatex|donat|dono|"
    r"donate|donation|tipping|tip|tips|alerts?|moobot|nightbot|fossabot|wizebot)[\w-]*$",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Хайп
# ---------------------------------------------------------------------------
HYPE_RE = re.compile(
    r"(ахах|хаха|ахха|ору\b|ржу|лол\b|кек\b|жесть|имба|красав|гениальн|шедевр|"
    r"заклипай|клип\b|клипани|hype|хайп|вау\b|офигеть|охуеть|нихуя|ебать|блять|"
    r"пиздец|wtf|omg|браво|аплод|легенд|эпик|шикарн|огонь|жёстк|жестк|кринж|кайф|"
    r"топ\b|база\b|срочно\b|лучший|пушка|флекс|ор\b|w\b|хд\b|xd\b|"
    r"ржач|смешн|угар|в\s+голос|бомба|разрыв|агонь|нереальн|безумн|офиген|"
    r"реально\s+сделал|что\s+это\s+было|капец|треш\b|трешь\b|жиза|пуля|"
    r"гg\b|гг\b|gg\b|изи\b|клатч|клатч\b)",
    re.IGNORECASE,
)
LAUGH_RE = re.compile(
    r"(а?хах|хаха|ахха|хех|кек\b|лол\b|ору\b|ржу|ржач|смешн|угар|хихик|в\s+голос)",
    re.IGNORECASE,
)

STOPWORDS = {
    "это", "этот", "эта", "эти", "как", "что", "чтобы", "там", "тут", "уже", "вот",
    "она", "они", "оно", "его", "ему", "её", "ее", "их", "них", "него", "ней",
    "так", "же", "ли", "бы", "все", "всё", "ещё", "еще", "если", "или", "для",
    "при", "про", "без", "над", "под", "через", "после", "перед", "между", "когда",
    "где", "куда", "откуда", "почему", "зачем", "кто", "кого", "кому", "чем",
    "сам", "сама", "сами", "самый", "такой", "такая", "такое", "такие", "только",
    "даже", "нет", "да", "ну", "не", "ни", "на", "по", "из", "за", "от", "до",
    "вы", "ты", "мы", "я", "он", "а", "и", "в", "с", "к", "у", "о", "об", "во",
    "the", "and", "you", "that", "this", "with", "for", "are", "was", "not", "but",
    "lol", "lul", "ahah", "haha", "ахах", "хаха", "ахаха", "ахахах", "хех", "кек",
    "лол", "ору", "ржу", "вау", "топ", "база", "жесть", "имба", "клип", "кто",
    "это", "просто", "очень", "можно", "надо", "будет", "было", "была", "были",
    "сейчас", "тут", "здесь", "всем", "привет", "пока", "спасибо", "пожалуйста",
}
URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
TOKEN_RE = re.compile(r"[a-zA-Zа-яА-ЯёЁ0-9]{3,}")


def extract_amount(text: str) -> str:
    m = MONEY_RE.search(text or "")
    if not m:
        return ""
    return re.sub(r"\s+", " ", m.group(0)).strip()


def is_donation(user: str, text: str) -> Tuple[bool, str]:
    """Является ли сообщение признаком доната. Возвращает (флаг, сумма)."""
    user = user or ""
    text = text or ""
    amount = extract_amount(text)
    if DONATE_STRONG_RE.search(text) or THANKS_RE.search(text):
        return True, amount
    if BOT_USER_RE.match(user) and (amount or re.search(r"\d", text)):
        return True, amount
    if SUPPORT_VERB_RE.search(text) and amount:
        return True, amount
    return False, amount


def detect_donations(messages: Sequence[dict]) -> List[dict]:
    """Находит донат-события в чате и склеивает соседние сообщения об одном донате."""
    events: List[dict] = []
    for m in messages:
        text = (m.get("text") or "").strip()
        if not text:
            continue
        ok, amount = is_donation(m.get("user", ""), text)
        if not ok:
            continue
        t = float(m.get("t") or 0.0)
        if events and t - events[-1]["t"] <= 6.0:
            ev = events[-1]
            ev["text"] = (ev["text"] + " | " + text)[:300]
            if amount and not ev.get("amount"):
                ev["amount"] = amount
            ev["t_last"] = t
            continue
        events.append({
            "t": t,
            "t_last": t,
            "user": m.get("user", ""),
            "text": text[:300],
            "amount": amount,
        })
    return events


def _amount_value(text: str) -> float:
    """Число из строки суммы («500 ₽», «1 000 руб.», «$5.00»)."""
    m = re.search(r"(\d[\d\s]*(?:[.,]\d+)?)", text or "")
    if not m:
        return 0.0
    raw = m.group(1).replace(" ", "").replace("\u00a0", "")
    if "," in raw and "." not in raw:
        if re.search(r",\d{1,2}$", raw):
            raw = raw.replace(",", ".")
        else:
            raw = raw.replace(",", "")
    try:
        return float(raw)
    except ValueError:
        return 0.0


def classify_donations(donations: Sequence[dict], messages: Sequence[dict]) -> List[dict]:
    """Оценивает «интересность» донатов по реакции чата (для умного вырезания).

    Смотрит на активность и хайп в следующие 60 секунд после доната, размер
    суммы и длину сообщения. Добавляет поля: interesting (bool),
    interest_score (int), reaction_ratio (float), amount_value (float).
    """
    events = [dict(d) for d in (donations or [])]
    if not events:
        return []
    msgs = list(messages or [])
    times = [float(m.get("t") or 0.0) for m in msgs]
    last_t = max(times) if times else 0.0
    duration = max(60.0, last_t + 1.0)
    clean_flags: List[bool] = []
    for m in msgs:
        ok, _ = is_donation(m.get("user", ""), m.get("text", ""))
        clean_flags.append(not ok)
    total_clean = sum(1 for flag in clean_flags if flag)
    baseline = max(6.0, total_clean * 60.0 / duration)
    max_amount = max(
        [_amount_value(str(d.get("amount") or d.get("text") or "")) for d in events] or [0.0]
    )

    for d in events:
        t = float(d.get("t") or 0.0)
        lo = bisect.bisect_left(times, t)
        hi = bisect.bisect_right(times, t + 60.0)
        react = [msgs[i] for i in range(lo, hi) if clean_flags[i]]
        n = len(react)
        ratio = n / baseline
        hype = sum(1 for m in react if HYPE_RE.search(m.get("text") or ""))
        emote_only = sum(
            1 for m in react
            if int(m.get("emotes") or 0) > 0
            and not re.search(r"[0-9A-Za-zА-Яа-яЁё]", m.get("text") or "")
        )
        amt = _amount_value(str(d.get("amount") or d.get("text") or ""))
        score = 0
        if ratio >= 2.5:
            score += 2
        elif ratio >= 1.6:
            score += 1
        if hype >= 4:
            score += 1
        if emote_only >= 3:
            score += 1
        if amt > 0 and max_amount > 0 and amt >= max_amount * 0.8 and amt >= 300:
            score += 1
        if len(str(d.get("text") or "")) >= 80:
            score += 1
        d["interesting"] = score >= 4
        d["interest_score"] = score
        d["reaction_ratio"] = round(ratio, 2)
        d["amount_value"] = amt
        d["reaction_msgs"] = n
    return events


# ---------------------------------------------------------------------------
# Скоринг
# ---------------------------------------------------------------------------
def top_words(messages: Sequence[dict], limit: int = 6) -> List[str]:
    """Самые частые осмысленные слова в сообщениях (для заголовков-фолбэков)."""
    counter: Counter = Counter()
    for m in messages:
        text = URL_RE.sub(" ", m.get("text") or "")
        if text.strip().startswith("!"):
            continue
        for token in TOKEN_RE.findall(text):
            low = token.lower().replace("ё", "е")
            if low in STOPWORDS or len(low) < 4:
                continue
            if HYPE_RE.search(low):
                continue
            if low.isdigit():
                continue
            counter[low] += 1
    return [w for w, _ in counter.most_common(limit)]


def top_phrase(messages: Sequence[dict], limit: int = 6) -> str:
    """Самая частая осмысленная фраза из чата (для фолбэка заголовка)."""
    counter: Counter = Counter()
    originals: Dict[str, str] = {}
    for m in messages:
        text = re.sub(r"\s+", " ", (m.get("text") or "").strip())
        if not text or len(text) < 6 or len(text) > 60:
            continue
        if text.startswith(("!", "@", "/", "http")):
            continue
        if not re.search(r"[а-яёa-z]{3}", text, re.IGNORECASE):
            continue
        if re.fullmatch(r"([а-яёa-z0-9])\1{5,}", text, re.IGNORECASE):
            continue
        low = text.lower().replace("ё", "е")
        words = TOKEN_RE.findall(low)
        if not any(w not in STOPWORDS for w in words):
            continue
        counter[low] += 1
        originals.setdefault(low, text)
    best = ""
    best_score = -1
    for low, count in counter.most_common(40):
        orig = originals[low]
        score = count * 2 + (2 if re.search(r"[A-ZА-Я]{4}", orig) else 0) + min(len(orig), 45) / 20.0
        if score > best_score:
            best_score = score
            best = orig
    return best


def analyze_chat(
    messages: Sequence[dict],
    duration: float,
    options: Optional[dict] = None,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """Ищет лучшие моменты VOD по чату.

    options: clip_count, clip_min_sec, clip_max_sec, donation_mode,
             donation_window_before, donation_window_after.
    Возвращает {"moments": [...], "donations": [...], "stats": {...}, "warnings": [...]}.
    """
    opts = options or {}
    warnings: List[str] = []
    duration = float(duration or 0.0)
    msgs = []
    for m in messages or []:
        try:
            t = float(m.get("t", 0.0))
        except (TypeError, ValueError):
            continue
        if t < 0:
            continue
        msgs.append({
            "t": t,
            "user": m.get("user", ""),
            "text": m.get("text", "") or "",
            "emotes": int(m.get("emotes", 0) or 0),
        })
    msgs.sort(key=lambda m: m["t"])

    if not msgs:
        warnings.append("Чат-реплей пуст или недоступен — моменты по чату не найдены.")
        return {"moments": [], "donations": [], "stats": {"messages": 0, "donations": 0}, "warnings": warnings}

    if duration <= 0:
        duration = msgs[-1]["t"] + 30.0
    # отбрасываем сообщения далеко за пределами VOD
    msgs = [m for m in msgs if m["t"] <= duration + 10.0]

    clip_count = max(1, int(opts.get("clip_count", 5) or 5))
    clip_min = float(opts.get("clip_min_sec", 25) or 25)
    clip_max = float(opts.get("clip_max_sec", 55) or 55)
    if clip_max < clip_min:
        clip_max = clip_min + 5
    target = clip_max
    donation_mode = str(opts.get("donation_mode", "cut") or "cut").lower()
    don_before = float(opts.get("donation_window_before", 4.0) or 4.0)
    don_after = float(opts.get("donation_window_after", 14.0) or 14.0)

    keep_interesting = bool(opts.get("keep_interesting", True))
    donations = classify_donations(detect_donations(msgs), msgs)
    if progress_cb:
        progress_cb(f"Найдено донат-событий: {len(donations)}")

    # --- бины по 5 секунд ---
    nbins = max(1, int(math.ceil(duration / BIN_SEC)))
    bins_msgs = [0] * nbins
    bins_users: List[set] = [set() for _ in range(nbins)]
    bins_emote_only = [0] * nbins
    bins_emotes = [0] * nbins
    bins_caps = [0] * nbins
    bins_hype = [0] * nbins
    bins_don = [0] * nbins
    bins_greet = [0] * nbins
    bins_text = [0] * nbins
    bins_audio = [0.0] * nbins
    bins_laugh = [0] * nbins
    bin_text_users: List[Dict[str, set]] = [{} for _ in range(nbins)]
    audio_peaks = list(opts.get("audio_peaks") or [])
    for pk in audio_peaks:
        try:
            ps = float(pk.get("start", pk.get("time", 0.0)) or 0.0)
            pe = float(pk.get("end", ps) or ps)
            if pe <= ps:
                pe = ps + 2.5
            sc = max(0.0, min(1.0, float(pk.get("score") or 0.0)))
        except (TypeError, ValueError):
            continue
        i0 = max(0, int(ps // BIN_SEC))
        i1 = min(nbins - 1, int(pe // BIN_SEC))
        for bi in range(i0, i1 + 1):
            bins_audio[bi] = max(bins_audio[bi], sc)

    for m in msgs:
        idx = min(nbins - 1, max(0, int(m["t"] / BIN_SEC)))
        bins_msgs[idx] += 1
        bins_users[idx].add(m["user"])
        text = m["text"]
        if text.strip():
            bins_text[idx] += 1
            if stream_start.is_greeting_chat_text(text):
                bins_greet[idx] += 1
        has_letters = bool(re.search(r"[a-zA-Zа-яА-ЯёЁ0-9]", text))
        if m["emotes"] > 0:
            bins_emotes[idx] += 1
            if not has_letters:
                bins_emote_only[idx] += 1
        stripped = re.sub(r"[^A-Za-zА-Яа-яЁё]", "", text)
        if len(stripped) >= 4 and stripped.isupper():
            bins_caps[idx] += 1
        if HYPE_RE.search(text):
            bins_hype[idx] += 1
        if LAUGH_RE.search(text):
            bins_laugh[idx] += 1
        # Повторы одинаковых коротких сообщений от разных зрителей — сильный
        # признак реакции (F, +1, KEKW-волна, копипаста). Спам одного автора не считаем.
        low_text = re.sub(r"\s+", " ", text.strip().lower())[:60]
        if 2 <= len(low_text) <= 40 and not low_text.startswith(("!", "/", "http")):
            users = bin_text_users[idx].setdefault(low_text, set())
            if m["user"]:
                users.add(m["user"])

    bin_dup_users = [0] * nbins
    for i in range(nbins):
        total = 0
        for users in bin_text_users[i].values():
            if len(users) >= 3:
                total += len(users)
        bin_dup_users[i] = min(12, total)

    bin_score = [0.0] * nbins
    for i in range(nbins):
        score = (
            bins_msgs[i] * 1.0
            + len(bins_users[i]) * 1.6
            + bins_emote_only[i] * 2.2
            + bins_emotes[i] * 0.6
            + bins_hype[i] * 0.9
            + bins_caps[i] * 0.8
            + bins_audio[i] * 12.0
            + bins_laugh[i] * 1.8
            + bin_dup_users[i] * 1.2
        )
        bin_score[i] = score

    interesting_donations = [d for d in donations if d.get("interesting")]
    boost_donations: List[dict] = []
    boost_bonus = 0.0
    if donation_mode == "keep":
        boost_donations = list(donations)
        boost_bonus = 120.0
    elif donation_mode == "cut" and keep_interesting:
        # супер-интересный донат с бурной реакцией чата — тоже повод для клипа
        boost_donations = interesting_donations
        boost_bonus = 70.0
    for d in boost_donations:
        idx = min(nbins - 1, max(0, int(d["t"] / BIN_SEC)))
        bins_don[idx] += 1
        # донат — сильный самостоятельный повод для клипа: бонус должен
        # перебивать адаптивный порог даже на фоне крупных пиков чата
        bin_score[idx] += boost_bonus

    greet_prefix = [0]
    text_prefix = [0]
    for i in range(nbins):
        greet_prefix.append(greet_prefix[-1] + bins_greet[i])
        text_prefix.append(text_prefix[-1] + bins_text[i])

    # --- скользящее окно длиной target ---
    width_bins = max(1, int(round(target / BIN_SEC)))
    if duration <= target:
        candidate_starts = [0.0]
    else:
        max_start = max(0.0, duration - target)
        step = BIN_SEC
        candidate_starts = []
        s = 0.0
        while s <= max_start + 1e-9:
            candidate_starts.append(s)
            s += step
        candidate_starts.append(max_start)

    def window_stats(start: float, end: float) -> dict:
        stat = {"score": 0.0, "msgs": 0, "unique": set(), "emote_only": 0, "hype": 0, "caps": 0,
                "laugh": 0, "dup": 0, "burst": 0.0, "peak_bin": 0.0,
                "audio_hits": 0, "audio_peak": 0.0, "donations": []}
        i0 = max(0, int(start // BIN_SEC))
        i1 = min(nbins - 1, int((end - 1e-6) // BIN_SEC))
        for i in range(i0, i1 + 1):
            stat["score"] += bin_score[i]
            stat["msgs"] += bins_msgs[i]
            stat["unique"].update(bins_users[i])
            stat["emote_only"] += bins_emote_only[i]
            stat["hype"] += bins_hype[i]
            stat["caps"] += bins_caps[i]
            stat["laugh"] += bins_laugh[i]
            stat["dup"] += bin_dup_users[i]
            stat["peak_bin"] = max(stat["peak_bin"], bin_score[i])
            if bins_audio[i] > 0.05:
                stat["audio_hits"] += 1
            stat["audio_peak"] = max(stat["audio_peak"], bins_audio[i])
        ibins = max(1, i1 - i0 + 1)
        if ibins > 1 and stat["score"] > 0:
            avg_bin = stat["score"] / ibins
            burst = stat["peak_bin"] / max(avg_bin, 0.01)
            if burst >= 1.8:
                stat["burst"] = round(burst, 2)
                # Умеренный бонус за острый пик, а не за ровный шум.
                stat["score"] *= 1.0 + min(0.20, (burst - 1.5) * 0.06)
        stat["donations"] = [d for d in donations if start - 1.0 <= d["t"] <= end]
        return stat

    # штраф за пересечение с донатами в режиме «вырезать»
    # (интересные донаты при keep_interesting не штрафуем — их можно оставить)
    pen_donations = donations
    if donation_mode == "cut" and keep_interesting:
        pen_donations = [d for d in donations if not d.get("interesting")]
    don_cut_ranges = (
        [(max(0.0, d["t"] - 2.0), min(duration, d["t"] + 16.0)) for d in pen_donations]
        if donation_mode == "cut" else []
    )

    def overlap_len(a: float, b: float, c: float, d: float) -> float:
        return max(0.0, min(b, d) - max(a, c))

    candidates = []
    greeting_skipped = 0
    intro_skipped = 0
    intro_limit_sec = stream_start.intro_limit(duration)
    for s in candidate_starts:
        e = min(duration, s + target)
        stat = window_stats(s, e)
        score = stat["score"]
        donation_blocked = False
        if donation_mode == "cut" and don_cut_ranges:
            pen = 0.0
            for a, b in don_cut_ranges:
                pen += overlap_len(s, e, a, b)
            if pen > 0:
                score -= pen * 60.0
                donation_blocked = True
        i0 = max(0, int(s // BIN_SEC))
        i1 = min(nbins - 1, int((e - 1e-6) // BIN_SEC)) if e > s else i0
        w_greet = greet_prefix[i1 + 1] - greet_prefix[i0] if i1 >= i0 else 0
        w_text = text_prefix[i1 + 1] - text_prefix[i0] if i1 >= i0 else 0
        greeting = (
            not stat["donations"]
            and stream_start.chat_greeting_signal(s, duration, w_greet, w_text, e)
        )
        if greeting:
            greeting_skipped += 1
            score -= max(500.0, abs(score) * 1.5 + 100.0)
        # Вся стартовая зона стрима (приветствие, музыкальная заставка) — не хайлайт,
        # даже если чат там активен и формально не пишет только «привет».
        early_intro = s < intro_limit_sec - 1e-6
        if early_intro and not stat["donations"]:
            intro_skipped += 1
        candidates.append({
            "start": s, "end": e, "score": score, "stat": stat,
            "greeting": greeting, "early_intro": early_intro,
            "donation_blocked": donation_blocked,
        })

    # адаптивный порог
    scores = [c["score"] for c in candidates] or [0.0]
    mean_score = sum(scores) / len(scores)
    var = sum((x - mean_score) ** 2 for x in scores) / len(scores)
    std = math.sqrt(var)
    threshold = max(18.0, mean_score + 0.75 * std)
    if boost_donations:
        threshold = max(12.0, mean_score + 0.5 * std)

    selected: List[dict] = []
    min_distance = target * 0.8

    def _can_add(cand: dict, gap: Optional[float] = None) -> bool:
        center = (cand["start"] + cand["end"]) / 2.0
        need = float(min_distance if gap is None else gap)
        return not any(
            abs(center - ((x["start"] + x["end"]) / 2.0)) < need
            for x in selected
        )

    for cand in sorted(candidates, key=lambda c: (-c["score"], c["start"])):
        if cand.get("greeting") or cand.get("early_intro"):
            continue
        if donation_mode == "cut" and cand.get("donation_blocked"):
            continue
        if cand["score"] < threshold:
            break
        if not _can_add(cand):
            continue
        selected.append(cand)
        if len(selected) >= clip_count and donation_mode != "separate":
            break

    # Если сильных пиков меньше, чем просил пользователь, добираем спокойные окна
    # вне стартовой зоны, чтобы не отдавать один клип вместо десяти. Сначала
    # держим комфортный разнос, затем при нехватке чуть ослабляем его.
    if len(selected) < clip_count and donation_mode != "separate":
        for factor in (0.8, 0.65, 0.5):
            if len(selected) >= clip_count:
                break
            gap = max(1.0, target * factor)
            for cand in sorted(candidates, key=lambda c: (-c["score"], c["start"])):
                if len(selected) >= clip_count:
                    break
                if cand.get("greeting") or cand.get("early_intro") or cand.get("donation_blocked"):
                    continue
                if cand in selected or cand["score"] <= 0:
                    continue
                if not _can_add(cand, gap):
                    continue
                cand["fallback"] = True
                selected.append(cand)

    # --- режим «донаты отдельными клипами» ---
    if donation_mode == "separate" and donations:
        for d in donations:
            s = max(0.0, d["t"] - don_before)
            e = min(duration, d["t"] + don_after)
            if e - s < clip_min:
                e = min(duration, s + clip_min)
            if e - s < clip_min:
                s = max(0.0, e - clip_min)
            stat = window_stats(s, e)
            selected.append({
                "start": s,
                "end": e,
                "score": 50.0 + stat["score"] * 0.2,
                "stat": stat,
                "kind": "donation",
                "donation": d,
            })
        selected.sort(key=lambda c: (-c["score"], c["start"]))
        selected = selected[:clip_count]

    # --- оформляем моменты ---
    moments: List[dict] = []
    times = [m["t"] for m in msgs]

    def slice_msgs(start: float, end: float) -> List[dict]:
        lo = bisect.bisect_left(times, start)
        hi = bisect.bisect_right(times, end)
        return msgs[lo:hi]

    avg_msgs_per_window = len(msgs) * (target / max(duration, 1.0))

    def _refine_bounds(cand: dict) -> Tuple[float, float]:
        orig_s = round(max(0.0, min(float(cand["start"]), max(0.0, duration - target))), 2)
        orig_e = round(min(duration, orig_s + target), 2)
        if cand.get("kind") == "donation":
            return orig_s, orig_e
        s, e = orig_s, orig_e
        length = max(clip_min, min(clip_max, e - s))
        event_t = None
        best_sc = 0.0
        for pk in audio_peaks:
            try:
                ps = float(pk.get("start", pk.get("time", 0.0)) or 0.0)
                pe = float(pk.get("end", ps) or ps)
                if pe <= ps:
                    pe = ps + 2.5
                if pe < s or ps > e:
                    continue
                sc = float(pk.get("score") or 0.0)
            except (TypeError, ValueError):
                continue
            if sc > best_sc:
                best_sc = sc
                event_t = max(s, min(e, (ps + pe) / 2.0))
        if event_t is None:
            i0 = max(0, int(s // BIN_SEC))
            i1 = min(nbins - 1, int((e - 1e-6) // BIN_SEC))
            if i1 >= i0:
                idx = max(range(i0, i1 + 1), key=lambda i: bin_score[i])
                event_t = min(e, max(s, (idx + 0.5) * BIN_SEC))
        if event_t is not None:
            ns = event_t - length * 0.35
            low = 0.0 if cand.get("donations") else intro_limit_sec
            ns = max(low, min(max(0.0, duration - length), ns))
            new_s, new_e = ns, min(duration, ns + length)
            # Слегка подрезаем пустые края (до 15% с каждой стороны), сохраняя событие и clip_min.
            act = [m["t"] for m in msgs if new_s - 1.0 <= m["t"] <= new_e + 1.0]
            for pk in audio_peaks:
                try:
                    ps = float(pk.get("start", pk.get("time", 0.0)) or 0.0)
                    pe = float(pk.get("end", ps) or ps)
                    pt = float(pk.get("time", (ps + pe) / 2.0) or 0.0)
                except (TypeError, ValueError):
                    continue
                if new_s <= pt <= new_e:
                    act.append(pt)
            if act:
                first, last = min(act), max(act)
                if first > new_s + 2.5:
                    new_s = min(new_s + length * 0.15, first - 1.0)
                if last < new_e - 2.5:
                    new_e = max(new_e - length * 0.15, last + 1.5)
                if new_e - new_s < clip_min:
                    new_e = min(duration, new_s + clip_min)
                if new_e - new_s > clip_max:
                    new_e = new_s + clip_max
            s, e = new_s, new_e
        if donation_mode == "cut" and don_cut_ranges:
            for a, b in don_cut_ranges:
                if overlap_len(s, e, a, b) > 0.05:
                    return orig_s, orig_e
        return s, e

    for cand in sorted(selected, key=lambda c: c["start"]):
        start, end = _refine_bounds(cand)
        start = round(max(0.0, min(start, max(0.0, duration - 5.0))), 2)
        end = round(min(duration, end), 2)
        if end - start < 5.0:
            continue
        changed = abs(start - float(cand["start"])) > 0.05 or abs(end - float(cand["end"])) > 0.05
        stat = window_stats(start, end) if changed else cand["stat"]
        wmsgs = slice_msgs(start, end)
        reasons: List[str] = []
        if wmsgs:
            ratio = len(wmsgs) / max(avg_msgs_per_window, 1.0)
            if ratio >= 1.2:
                reasons.append(f"всплеск чата ×{ratio:.1f} к среднему")
            reasons.append(f"{len(wmsgs)} сообщений, {len(stat['unique'])} зрителей")
        if stat.get("laugh", 0) >= 2:
            reasons.append(f"смех в чате: {stat['laugh']} сообщ.")
        if stat.get("dup", 0) >= 4:
            reasons.append("массовый повтор сообщений (реакция зала)")
        if float(stat.get("burst") or 0.0) >= 1.9:
            reasons.append(f"острый пик активности ×{float(stat['burst']):.1f}")
        if stat.get("audio_hits"):
            reasons.append(f"громкие реакции/смех: {stat['audio_hits']} участк.")
        if stat["emote_only"] >= 3 or stat["hype"] >= 5:
            reasons.append("шквал эмоций в чате")
        if stat["caps"] >= 4:
            reasons.append("много капса")
        if stat["donations"]:
            if donation_mode == "keep":
                reasons.append("★ донат")
            elif donation_mode == "cut" and any(d.get("interesting") for d in stat["donations"]):
                reasons.append("★ интересный донат")
            else:
                reasons.append("рядом донат")
        if cand.get("fallback"):
            reasons.append("дополнительное окно: сильных пиков чата не хватило")
        if changed:
            reasons.append("окно выровнено вокруг события (завязка → кульминация → развязка)")
        kind = cand.get("kind") or "chat"
        if kind == "donation":
            d = cand.get("donation") or {}
            amt = d.get("amount") or ""
            reasons.insert(0, "донат" + (f" {amt}" if amt else ""))
        phrase = top_phrase(wmsgs)
        moment = {
            "start": start,
            "end": end,
            "center": round((start + end) / 2.0, 2),
            "score": round(float(cand["score"]), 1),
            "kind": kind,
            "reasons": reasons,
            "top_words": top_words(wmsgs),
            "top_phrase": phrase,
            "donations": [dict(d) for d in stat["donations"]],
            "msgs": len(wmsgs),
            "unique_users": len(stat["unique"]),
        }
        moments.append(moment)

    stats = {
        "messages": len(msgs),
        "donations": len(donations),
        "duration": round(duration, 1),
        "bins": nbins,
        "threshold": round(threshold, 1),
        "peak_score": round(max(scores), 1),
        "moments": len(moments),
        "greeting_skipped": greeting_skipped,
        "intro_skipped": intro_skipped,
        "intro_limit_sec": round(intro_limit_sec, 1),
        "fallback_count": sum(1 for c in selected if c.get("fallback")),
    }
    if greeting_skipped:
        warnings.append(
            f"Исключено окон в начале стрима с приветствиями чата: {greeting_skipped}."
        )
    if intro_skipped:
        warnings.append(
            f"Исключена стартовая зона стрима (первые {intro_limit_sec:.0f} с): "
            f"окон — {intro_skipped}; музыкальная заставка/приветствие не станут клипом."
        )
    if len(moments) < clip_count and moments:
        warnings.append(
            f"Найдено клипов: {len(moments)} из {clip_count} запрошенных — "
            "в VOD не хватило непересекающихся окон вне стартовой зоны."
        )
    if not moments:
        if greeting_skipped or intro_skipped:
            warnings.append(
                "В начале стрима только приветствие/заставка, а позже не нашлось подходящих окон. "
                "Попробуйте другой VOD или уменьшите длину клипа."
            )
        else:
            warnings.append(
                "Не найдено достаточно выраженных пиков активности чата. "
                "Попробуйте увеличить количество клипов или взять другой VOD."
            )
    return {"moments": moments, "donations": donations, "stats": stats, "warnings": warnings}


# ---------------------------------------------------------------------------
# Поиск упоминаний донатов в речи (для вырезания донатов)
# ---------------------------------------------------------------------------
SPEECH_DONATION_RE = re.compile(
    r"(донат\w*|задонат\w*|donat\w*|поддержк\w*|поддержал\w*|пополн\w*|"
    r"перев[её]л\w*|перевел\w*|закинул\w*)",
    re.IGNORECASE,
)


def find_long_windows(
    messages: Sequence[dict],
    duration: float,
    options: Optional[dict] = None,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """Ищет длинные связные окна (обычно 3–20 минут) с устойчивой активностью чата.

    В отличие от коротких хайлайтов, здесь ценится не пик, а ровный интерес
    на протяжении всего окна (история, реакция на видео, обсуждение).
    options: long_minutes (0 = авто), long_count (0 = авто; до 5 сильных
    непересекающихся окон), clip_count (устаревшее имя для long_count),
    donation_mode, keep_interesting.
    """
    opts = options or {}
    warnings: List[str] = []
    duration = float(duration or 0.0)
    msgs = []
    for m in messages or []:
        try:
            t = float(m.get("t", 0.0))
        except (TypeError, ValueError):
            continue
        if t < 0:
            continue
        msgs.append({
            "t": t, "user": m.get("user", ""),
            "text": m.get("text", "") or "", "emotes": int(m.get("emotes", 0) or 0),
        })
    msgs.sort(key=lambda m: m["t"])
    if not msgs:
        warnings.append("Чат-реплей пуст или недоступен — не могу подобрать длинные окна.")
        return {"moments": [], "donations": [], "stats": {"messages": 0}, "warnings": warnings}
    if duration <= 0:
        duration = msgs[-1]["t"] + 60.0
    msgs = [m for m in msgs if m["t"] <= duration + 10.0]

    try:
        requested_minutes = float(opts.get("long_minutes") or 0.0)
    except (TypeError, ValueError):
        requested_minutes = 0.0
    auto_length = requested_minutes <= 0.0
    target = 0.0 if auto_length else max(MIN_LONG_SECONDS, requested_minutes * 60.0)
    if not auto_length and target > duration:
        target = duration
    raw_count = opts.get("long_count")
    if raw_count is None:
        raw_count = opts.get("clip_count")
    try:
        requested_count = int(raw_count) if raw_count is not None and raw_count != "" else 1
    except (TypeError, ValueError):
        requested_count = 1
    auto_count = requested_count <= 0
    count = 5 if auto_count else max(1, min(12, requested_count))
    donation_mode = str(opts.get("donation_mode") or "cut").lower()
    keep_interesting = bool(opts.get("keep_interesting", True))
    donations = classify_donations(detect_donations(msgs), msgs)

    nbins = max(1, int(math.ceil(duration / BIN_SEC)))
    bins_msgs = [0] * nbins
    bins_users: List[set] = [set() for _ in range(nbins)]
    bins_bonus = [0.0] * nbins
    bins_score = [0.0] * nbins
    bins_greet = [0] * nbins
    bins_text = [0] * nbins
    bins_laugh = [0] * nbins
    for m in msgs:
        idx = min(nbins - 1, max(0, int(m["t"] / BIN_SEC)))
        bins_msgs[idx] += 1
        bins_users[idx].add(m["user"])
        text = str(m.get("text") or "")
        if text.strip():
            bins_text[idx] += 1
            if stream_start.is_greeting_chat_text(text):
                bins_greet[idx] += 1
        bonus = 0.35 * min(int(m.get("emotes") or 0), 4)
        if len(text) >= 6 and text.isupper():
            bonus += 0.6
        if "!" in text or "?" in text:
            bonus += 0.2
        if HYPE_RE.search(text):
            bonus += 1.1
            bins_laugh[idx] += 1
        bins_bonus[idx] += bonus
    audio_peaks = list(opts.get("audio_peaks") or [])
    bins_audio = [0.0] * nbins
    for pk in audio_peaks:
        try:
            ps = float(pk.get("start", pk.get("time", 0.0)) or 0.0)
            pe = float(pk.get("end", ps) or ps)
            if pe <= ps:
                pe = ps + 2.5
            sc = max(0.0, min(1.0, float(pk.get("score") or 0.0)))
        except (TypeError, ValueError):
            continue
        i0 = max(0, int(ps // BIN_SEC))
        i1 = min(nbins - 1, int(pe // BIN_SEC))
        for bi in range(i0, i1 + 1):
            bins_audio[bi] = max(bins_audio[bi], sc)
    for i in range(nbins):
        bins_score[i] = (
            bins_msgs[i] * 1.0 + len(bins_users[i]) * 1.5 + bins_bonus[i]
            + 12.0 * bins_audio[i]
        )

    pen_donations = donations
    if donation_mode == "cut" and keep_interesting:
        pen_donations = [d for d in donations if not d.get("interesting")]
    don_ranges = (
        [(max(0.0, d["t"] - 2.0), min(duration, d["t"] + 16.0)) for d in pen_donations]
        if donation_mode == "cut" else []
    )

    prefix = [0.0]
    for v in bins_score:
        prefix.append(prefix[-1] + v)
    active_prefix = [0]
    greet_prefix = [0]
    text_prefix = [0]
    laugh_prefix = [0]
    for i in range(nbins):
        active_prefix.append(active_prefix[-1] + (1 if bins_msgs[i] > 0 else 0))
        greet_prefix.append(greet_prefix[-1] + bins_greet[i])
        text_prefix.append(text_prefix[-1] + bins_text[i])
        laugh_prefix.append(laugh_prefix[-1] + bins_laugh[i])

    def score_slice(a: float, b: float) -> float:
        i0 = max(0, int(a // BIN_SEC))
        i1 = min(nbins, int(b // BIN_SEC))
        return prefix[i1] - prefix[i0]

    def overlap_len(a: float, b: float, c: float, d: float) -> float:
        return max(0.0, min(b, d) - max(a, c))

    def build_candidates(tlen: float) -> List[dict]:
        tlen = min(duration, max(60.0, float(tlen)))
        if duration <= tlen + 1e-6:
            starts = [0.0]
        else:
            max_start = duration - tlen
            starts = []
            s = 0.0
            while s < max_start - 1e-6:
                starts.append(s)
                s += 15.0
            starts.append(max_start)
        out: List[dict] = []
        for s in starts:
            e = min(duration, s + tlen)
            total = score_slice(s, e)
            i0 = max(0, int(s // BIN_SEC))
            i1 = min(nbins, int(e // BIN_SEC))
            active = (active_prefix[i1] - active_prefix[i0]) if i1 > i0 else 0
            total_bins = max(1, i1 - i0)
            coverage = active / float(total_bins)
            score = total * (0.55 + 0.45 * coverage)
            if donation_mode == "cut" and don_ranges:
                penalty = sum(overlap_len(s, e, c, d) for c, d in don_ranges) * 80.0
                score -= penalty
            w_greet = greet_prefix[i1] - greet_prefix[i0] if i1 > i0 else 0
            w_text = text_prefix[i1] - text_prefix[i0] if i1 > i0 else 0
            has_donation = any(s - 1.0 <= d["t"] <= e for d in donations)
            greeting = (
                not has_donation
                and stream_start.chat_greeting_signal(s, duration, w_greet, w_text, e)
            )
            if greeting:
                score -= max(500.0, abs(total) * 1.5 + 100.0)
            audio_slice = bins_audio[i0:i1]
            audio_hits = sum(1 for x in audio_slice if x > 0.05)
            audio_peak = max(audio_slice, default=0.0)
            laugh_count = (laugh_prefix[i1] - laugh_prefix[i0]) if i1 > i0 else 0
            # Событие важнее ровного окна: если внутри есть выраженный пик,
            # слегка предпочитаем окна, где пик стоит на 25–58% длины
            # (успевает завязка до реакции и развязка после).
            peak_pos = 0.5
            if i1 > i0 and total_bins > 0:
                peak_idx = max(range(i0, i1), key=lambda bi: bins_score[bi])
                peak_pos = ((peak_idx + 0.5) * BIN_SEC - s) / max(1.0, e - s)
                peak_val = bins_score[peak_idx]
                avg_val = total / float(total_bins)
                if peak_val > avg_val * 1.15 and not greeting:
                    if peak_pos < 0.15 or peak_pos > 0.85:
                        score *= 0.90
                    elif 0.25 <= peak_pos <= 0.58:
                        score *= 1.04
            out.append({
                "start": s, "end": e, "score": score, "raw_score": total,
                "coverage": coverage, "greeting": greeting,
                "audio_hits": audio_hits, "audio_peak": round(float(audio_peak), 3),
                "laugh_count": laugh_count, "peak_pos": round(float(peak_pos), 3),
            })
        return out

    auto_info = None
    if auto_length:
        # Авто-длительность: пробуем окна от 3 до 60 минут и берём максимально
        # длинное, где интерес чата на минуту не падает ниже 78% от лучшего.
        # Так спокойный 30–60-минутный разговор остаётся целиком, а короткий
        # всплеск активности не растягивается на пустоту.
        trial_minutes = (8, 12, 16, 20, 25, 30, 40, 50, 60)
        trials = []
        seen = set()
        for mnt in trial_minutes:
            tlen = float(mnt) * 60.0
            if tlen > duration + 1.0:
                continue
            key = round(tlen, 1)
            if key in seen:
                continue
            seen.add(key)
            cands = build_candidates(tlen)
            if not cands:
                continue
            best = max(cands, key=lambda c: c["score"])
            density = max(0.0, best["score"]) / max(0.1, tlen / 60.0)
            trials.append((tlen, {"best": best, "density": density}))
        if not trials:
            target = duration
        else:
            best_density = max(t[1]["density"] for t in trials)
            threshold = best_density * 0.78
            chosen = trials[0][0]
            for tlen, info in trials:
                if info["density"] >= threshold:
                    chosen = tlen
            target = min(duration, chosen)
        auto_info = {
            "enabled": True,
            "chosen_minutes": round(target / 60.0, 1),
            "trials": [
                {"minutes": round(tlen / 60.0, 1), "density": round(info["density"], 2)}
                for tlen, info in trials
            ],
        }
    target = min(duration, max(MIN_LONG_SECONDS, target))
    candidates = build_candidates(target)

    auto_count_info = None
    if auto_count:
        # Авто-количество: берём не фиксированное число клипов, а столько
        # сильных и независимых длинных окон, сколько реально есть в VOD.
        # Порог — не ниже 60% от лучшего окна, чат активен минимум в половине
        # окна; максимум 5 роликов, чтобы не перегружать обработку.
        usable = [c for c in candidates if not c.get("greeting")]
        best_cand_score = max((c["score"] for c in usable), default=0.0)
        if best_cand_score > 0:
            score_threshold = best_cand_score * 0.60
            pool = [
                c for c in usable
                if c["score"] >= score_threshold and c["coverage"] >= 0.5
            ]
        else:
            pool = []
        if not pool and usable:
            pool = [max(usable, key=lambda c: (c["score"], -c["start"]))]
        pool.sort(key=lambda c: (-c["score"], c["start"]))
        max_select = 5
        auto_count_info = {
            "enabled": True,
            "threshold_ratio": 0.60,
            "min_coverage": 0.5,
            "max": max_select,
            "pool": len(pool),
        }
    else:
        pool = sorted(
            [c for c in candidates if not c.get("greeting")],
            key=lambda c: (-c["score"], c["start"]),
        )
        max_select = count

    selected: List[dict] = []
    for cand in pool:
        too_much_overlap = False
        for sel in selected:
            ov = overlap_len(cand["start"], cand["end"], sel["start"], sel["end"])
            if ov / max(1.0, target) > 0.25:
                too_much_overlap = True
                break
        if too_much_overlap:
            continue
        selected.append(cand)
        if len(selected) >= max_select:
            break

    times = [m["t"] for m in msgs]

    def slice_msgs(start: float, end: float) -> List[dict]:
        lo = bisect.bisect_left(times, start)
        hi = bisect.bisect_right(times, end)
        return msgs[lo:hi]

    moments: List[dict] = []
    for cand in sorted(selected, key=lambda c: c["start"]):
        start = round(max(0.0, cand["start"]), 2)
        end = round(min(duration, cand["end"]), 2)
        wmsgs = slice_msgs(start, end)
        uniq = len({m["user"] for m in wmsgs})
        reasons = [
            f"устойчивая активность чата: {len(wmsgs)} сообщений, {uniq} зрителей",
            f"чат активен в {cand['coverage'] * 100:.0f}% окна",
        ]
        if auto_length:
            reasons.append(f"авто-длина окна: ~{target / 60.0:.0f} мин")
        if cand.get("audio_hits"):
            reasons.append(f"звуковые реакции/смех: {cand['audio_hits']} участк.")
        if cand.get("laugh_count", 0) >= 3:
            reasons.append(f"смех в чате: {cand['laugh_count']} сообщ.")
        dons = [dict(d) for d in donations if start - 1.0 <= d["t"] <= end]
        if dons:
            if donation_mode == "cut":
                if all(d.get("interesting") for d in dons):
                    reasons.append("интересный донат — оставим в ролике")
                else:
                    reasons.append("внутри есть донат — будет вырезан")
            else:
                reasons.append("внутри есть донат")
        moments.append({
            "start": start,
            "end": end,
            "center": round((start + end) / 2.0, 2),
            "score": round(float(cand["score"]), 1),
            "kind": "long",
            "reasons": reasons,
            "top_words": top_words(wmsgs),
            "top_phrase": top_phrase(wmsgs),
            "donations": dons,
            "msgs": len(wmsgs),
            "unique_users": uniq,
            "length_minutes": round((end - start) / 60.0, 1),
        })

    greeting_skipped = sum(1 for c in candidates if c.get("greeting"))
    stats = {
        "messages": len(msgs),
        "donations": len(donations),
        "duration": round(duration, 1),
        "target_seconds": round(target, 1),
        "target_minutes": round(target / 60.0, 1),
        "auto": bool(auto_length),
        "auto_trials": auto_info["trials"] if auto_info else [],
        "requested_count": requested_count,
        "auto_count": bool(auto_count),
        "auto_count_info": auto_count_info,
        "moments": len(moments),
        "greeting_skipped": greeting_skipped,
    }
    if greeting_skipped:
        warnings.append(
            f"Исключено длинных окон в начале стрима с приветствиями чата: {greeting_skipped}."
        )
    if not auto_count and len(moments) < count:
        warnings.append(f"Найдено подходящих длинных окон: {len(moments)} из {count} запрошенных.")
    if not moments:
        if greeting_skipped:
            warnings.append(
                "В начале стрима чат в основном приветствует стримера — эти окна исключены. "
                "Попробуйте другой VOD или уменьшите длину окна."
            )
        else:
            warnings.append("Не удалось подобрать длинные окна по чату.")
    if progress_cb:
        try:
            progress_cb(f"Длинных окон найдено: {len(moments)}")
        except Exception:
            pass
    return {"moments": moments, "donations": donations, "stats": stats, "warnings": warnings}


def speech_donation_ranges(
    words: Sequence[dict],
    pad_before: float = 2.0,
    window_after: float = 11.0,
    gap: float = 4.0,
) -> List[Tuple[float, float]]:
    """Интервалы речи, где стример читает/обсуждает донат (по словам транскрипта)."""
    spans: List[Tuple[float, float]] = []
    for w in words or []:
        word = str(w.get("word", ""))
        if not SPEECH_DONATION_RE.search(word):
            continue
        try:
            s = max(0.0, float(w.get("start", 0.0)) - pad_before)
            e = float(w.get("end", s)) + window_after
        except (TypeError, ValueError):
            continue
        spans.append((s, e))
    if not spans:
        return []
    spans.sort()
    merged: List[List[float]] = []
    for s, e in spans:
        if merged and s <= merged[-1][1] + gap:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return [(a, b) for a, b in merged]
