# -*- coding: utf-8 -*-
"""Генерация ярких обложек (превью) 1280×720 в стиле современных YouTube-нарезок.

Берём плотную сетку кадров, отдельно выбираем выразительного стримера и
чистый насыщенный фон, вырезаем крупного стримера без «стикерной» рамки,
собираем диагональную цветную панель справа и крупный белый/жёлтый заголовок
слева. Боковой чат и верхняя панель браузера обрезаются автоматически.
"""
from __future__ import annotations

import math
import random
import re
import subprocess
import threading
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

from .config import ffmpeg_exe

W, H = 1280, 720
LogFn = Optional[Callable[[str, str], None]]

_TITLE_FONT_FILES = ("seguibl.ttf", "impact.ttf", "seguisb.ttf", "arialbd.ttf", "arial.ttf")
_UI_FONT_FILES = ("seguisb.ttf", "arialbd.ttf", "segoeui.ttf", "arial.ttf")

_WHITE = (255, 255, 255, 255)
_AMBER = (255, 211, 63, 255)
_ORANGE = (255, 106, 0)
_MAGENTA = (255, 46, 99)
_PURPLE = (122, 59, 255)
_CYAN = (48, 214, 255)
_DARK = (10, 8, 16)
_EXTRUDE = (54, 16, 42, 255)
_BLACK = (12, 8, 18, 255)

# Детерминированные позиции звёздочек-бликов (не зависят от кадра)
_SPARKLES = (
    (W - 96, 152, 24, _AMBER),
    (W - 186, 104, 11, _WHITE),
    (W - 62, 248, 13, _CYAN),
    (62, 470, 17, _AMBER),
    (W - 74, 430, 15, _WHITE),
)


def _rgba(color, alpha: int) -> Tuple[int, int, int, int]:
    """Собирает RGBA из RGB/RGBA-константы и прозрачности."""
    return (int(color[0]), int(color[1]), int(color[2]), int(alpha))


def _log(log: LogFn, message: str, level: str = "debug") -> None:
    if log:
        try:
            log(message, level)
        except Exception:
            pass


def _find_font(names: Sequence[str]) -> str:
    fonts_dir = Path(r"C:\Windows\Fonts")
    for name in names:
        p = fonts_dir / name
        if p.is_file():
            return str(p)
    return "arial.ttf"


_LINE_TAIL_STOPWORDS = {
    "в", "во", "на", "с", "со", "к", "ко", "о", "об", "от", "до", "по", "за", "из",
    "у", "без", "для", "при", "про", "над", "под", "перед", "через", "между", "и", "а",
    "но", "или", "что", "чтобы", "как", "не", "ни", "же", "ли", "бы", "—", "–", "-",
}


def _wrap_text(draw, text: str, font, max_width: float) -> List[str]:
    words = (text or "").split()
    lines: List[str] = []
    cur: List[str] = []
    for word in words:
        cand = " ".join(cur + [word]).strip()
        if not cur or draw.textlength(cand, font=font) <= max_width:
            cur.append(word)
        else:
            carry: List[str] = []
            # Не оставляем предлог/союз висеть в конце строки: переносим его
            # вместе со следующим словом («ЗАЙДИ» / «В ДОМ», а не «ЗАЙДИ В» / «ДОМ»).
            while len(cur) > 1 and cur[-1].lower().strip(".,!?;:—-\"'«»") in _LINE_TAIL_STOPWORDS:
                carry.insert(0, cur.pop())
            lines.append(" ".join(cur))
            cur = carry + [word]
    if cur:
        lines.append(" ".join(cur))
    return lines or [""]


def _clean_thumb_title(title: str, channel: str = "") -> str:
    """Убирает хвост «— Канал», внешние кавычки и лишние знаки на конце."""
    text = (title or "").strip()
    if not text:
        return "Название"
    ch = (channel or "").strip()
    if ch:
        low_ch = ch.casefold()
        for sep in (" — ", " – ", " - ", " —", " –", " -"):
            if sep in text:
                head, tail = text.rsplit(sep, 1)
                if tail.strip().casefold() == low_ch and head.strip():
                    text = head.strip()
                    break
    # внешние кавычки-ёлочки/лапки убираем только по краям
    while len(text) >= 2 and text[0] in "«\"'„“”" and text[-1] in "»\"'“”":
        text = text[1:-1].strip()
    text = text.strip(" .,;:—-")
    return text or "Название"


def _cover_headline(title: str, channel: str = "", max_chars: int = 62) -> str:
    """Короткий и цельный заголовок для обложки: без хвоста канала, кавычек и обрывов слов."""
    import re

    text = _clean_thumb_title(title, channel)
    text = re.sub(
        r"^(?:История со стрима|Обсуждение на стриме|Реакция на видео|Новость со стрима)\s*[:—-]\s*",
        "", text, flags=re.IGNORECASE,
    ).strip()
    if len(text) >= 2 and text[0] == "«" and "»" in text:
        end = text.find("»")
        inner = text[1:end].strip()
        if end == len(text) - 1 or re.match(r"^\s*(?:—|–|-)\s*", text[end + 1:]):
            text = inner
    ch = (channel or "").strip()
    if ch:
        for sep in (" | ", " — ", " – ", " - "):
            tail = sep + ch
            if text.casefold().endswith(tail.casefold()):
                text = text[: -len(tail)].strip()
    text = text.strip(" .,;:—-")
    if len(text) <= max_chars:
        return text or "Название"
    # режем по границе слова/клаузы, без многоточия посреди слова
    cut = text[:max_chars]
    for sep in (", ", " — ", " – ", " - ", ": "):
        pos = cut.rfind(sep)
        if pos >= int(max_chars * 0.55):
            return cut[:pos].rstrip(" ,;:—-") or "Название"
    pos = cut.rfind(" ")
    return (cut[:pos].rstrip(" ,;:—-") if pos > 10 else cut) or "Название"


_COVER_STOPWORDS = {
    "и", "а", "но", "в", "во", "на", "с", "со", "к", "по", "у", "о", "об", "от", "до",
    "за", "из", "что", "как", "это", "так", "вот", "ну", "же", "ли", "бы", "то", "я",
    "ты", "он", "она", "мы", "вы", "они", "мне", "меня", "тебя", "его", "ее", "им", "их",
    "уже", "еще", "ещё", "просто", "даже", "там", "тут", "когда", "если", "чтобы",
    "потому", "который", "которая", "которые", "был", "была", "были", "было", "будет",
    "быть", "есть", "нет", "да", "не", "ни", "при", "для", "под", "над", "без", "через",
    "после", "перед", "между", "очень", "самый", "самая", "самое", "такой", "такая",
    "такое", "такие", "этот", "эта", "эти", "того", "этом", "этим", "свой", "своя",
    "все", "всё", "вдруг", "опять", "снова", "только", "можно", "нужно", "надо", "будем",
    "буду", "вообще", "короче", "слушай", "слушайте", "значит", "типа", "таки", "ведь",
}
_COVER_STRONG_RE = re.compile(
    r"(деньг|миллион|тысяч|руб|доллар|студи|квартир|дом|семь|семь[яи]|жен[аы]|муж|"
    r"убийц|смерт|шок|секрет|правд|обман|провал|побед|рекорд|суд|тюрьм|арми|войн|"
    r"политик|президент|войн|срочно|впервые|никогда|навсегда|невозможно|жесть)",
    re.IGNORECASE,
)


def _short_cover_title(title: str, channel: str = "", max_words: int = 4, max_chars: int = 30) -> str:
    """Короткий заголовок обложки: 2–4 значимых слова, не целое предложение."""
    text = _cover_headline(title, channel, max_chars=90)
    # Убираем вводные конструкции, которые только съедают место на обложке.
    text = re.sub(
        r"^(?:вот|ну|так|слушай(?:те)?|короче|значит|и\s+вот|а\s+вот|просто|реально)\s+",
        "", text.strip(), flags=re.IGNORECASE,
    )
    clauses = [c.strip(" .,;:—-") for c in re.split(r"[.!?…]+|[,;]\s+|\s[—–]\s+", text) if c.strip(" .,;:—-")]
    if not clauses:
        clauses = [text]
    best = None
    for idx, clause in enumerate(clauses):
        words = clause.split()
        if len(words) < 1:
            continue
        score = 0.0
        low = clause.lower()
        if re.search(r"\d", low):
            score += 4.0
        if re.search(r"(миллион|тысяч|руб|доллар|деньг|студи|квартир|убийц|секрет|шок|правд|впервые)", low):
            score += 2.2
        if 2 <= len(words) <= 5:
            score += 2.0
        elif len(words) > 6:
            score -= 1.5
        if len(clause) <= max_chars:
            score += 1.2
        if len(clause) > max_chars * 2:
            score -= 2.5
        if re.match(r"^(?:и|а|но|вот|ну|так|это)\b", low):
            score -= 1.0
        if idx == 0:
            score += 0.25
        if best is None or score > best[0]:
            best = (score, clause)
    source = best[1] if best else text
    words = [re.sub(r"^[^\wА-Яа-яЁё0-9]+|[^\wА-Яа-яЁё0-9]+$", "", w) for w in source.split()]
    words = [w for w in words if w]
    if not words:
        return "Название"
    if len(words) <= max_words and len(" ".join(words)) <= max_chars:
        result = " ".join(words)
    else:
        # Выбираем непрерывное окно из 2–4 слов с максимумом смысловых слов.
        weights = []
        for w in words:
            lw = w.lower()
            if lw in _COVER_STOPWORDS:
                weights.append(0.0)
            elif re.search(r"\d", lw) or _COVER_STRONG_RE.search(lw):
                weights.append(2.0)
            elif len(w) >= 4:
                weights.append(1.0)
            else:
                weights.append(0.2)
        win = min(max_words, len(words))
        best_win = None
        for start in range(0, max(1, len(words) - win + 1)):
            chunk = words[start:start + win]
            chunk_len = len(" ".join(chunk))
            if chunk_len > max_chars:
                # пробуем окно поменьше
                for wlen in range(win - 1, 1, -1):
                    sub = words[start:start + wlen]
                    if len(" ".join(sub)) <= max_chars:
                        chunk = sub
                        break
            if len(" ".join(chunk)) > max_chars and win > 2:
                continue
            weight = sum(weights[start:start + len(chunk)])
            # слегка предпочитаем окна с цифрой/сильным словом и без служебных на краях.
            if chunk and chunk[0].lower() in _COVER_STOPWORDS:
                weight -= 0.6
            if chunk and chunk[-1].lower() in _COVER_STOPWORDS:
                weight -= 0.6
            if best_win is None or weight > best_win[0]:
                best_win = (weight, chunk)
        if best_win:
            result = " ".join(best_win[1])
        else:
            result = " ".join(words[:max_words])
        # Обрезаем по словам до max_chars.
        while len(result) > max_chars and " " in result:
            result = result.rsplit(" ", 1)[0]
    result = result.strip(" .,;:—-")
    return result or "Название"


def _is_plain_frame(img) -> bool:
    """Почти пустой однотонный фон (тёмный браузер/рабочий стол) — нужен дизайн-фон."""
    try:
        import numpy as np
        from PIL import ImageFilter

        inner = img.crop((int(W * 0.06), int(H * 0.08), int(W * 0.72), int(H * 0.92)))
        edge = np.asarray(inner.convert("L").filter(ImageFilter.FIND_EDGES), dtype=np.float32)
        lum = np.asarray(inner.convert("L"), dtype=np.float32)
        return float(edge.mean()) < 6.5 and float(lum.std()) < 24.0
    except Exception:
        return False


def _brand_backdrop():
    """Аккуратный тёмный градиент с мягкими акцентами для пустых экранов стрима."""
    from PIL import Image, ImageDraw, ImageFilter

    grad = Image.new("RGB", (1, H))
    gd = ImageDraw.Draw(grad)
    top = (24, 31, 64)
    bottom = (11, 12, 26)
    for y in range(H):
        t = y / max(1, H - 1)
        gd.point(
            (0, y),
            fill=(
                int(top[0] + (bottom[0] - top[0]) * t),
                int(top[1] + (bottom[1] - top[1]) * t),
                int(top[2] + (bottom[2] - top[2]) * t),
            ),
        )
    base = grad.resize((W, H)).convert("RGBA")
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(glow)
    d.ellipse([W - 560, -230, W + 190, 520], fill=_rgba(_ORANGE, 85))
    d.ellipse([-260, H - 520, 420, H + 180], fill=_rgba(_PURPLE, 95))
    d.ellipse([W * 0.34, -320, W * 0.72, 260], fill=_rgba(_CYAN, 45))
    glow = glow.filter(ImageFilter.GaussianBlur(95))
    base.alpha_composite(glow)
    return base.convert("RGB")


def _format_duration(duration_sec: float, minutes: float = 0.0) -> str:
    dur = float(duration_sec or 0.0)
    if dur >= 60.0:
        total = int(round(dur))
        h, rem = divmod(total, 3600)
        m, s = divmod(rem, 60)
        if h:
            return f"{h}:{m:02d}:{s:02d}"
        return f"{m}:{s:02d}"
    if dur > 0.0:
        return f"{int(round(dur))} сек"
    if minutes and minutes >= 1:
        return f"{int(round(minutes))} мин"
    return ""


def _fit_title(
    draw,
    title: str,
    font_path: str,
    max_width: float,
    max_height: float,
    max_lines: int = 3,
    max_size: int = 200,
):
    """Подбирает максимальный кегль, чтобы заголовок занял не больше max_lines строк."""
    from PIL import ImageFont

    max_lines = max(1, int(max_lines))
    best = None
    for size in range(int(max_size), 46, -4):
        font = ImageFont.truetype(font_path, size)
        lines = _wrap_text(draw, title, font, max_width)
        if len(lines) > max_lines:
            continue
        line_step = int(round(size * 1.04))
        if line_step * len(lines) > max_height:
            continue
        if any(draw.textlength(line, font=font) > max_width for line in lines):
            continue
        best = (font, lines, line_step, size)
        break
    if best is not None:
        return best

    font = ImageFont.truetype(font_path, 56)
    lines = _wrap_text(draw, title, font, max_width)[:max_lines]
    if len(lines) == max_lines:
        last = lines[-1]
        while draw.textlength(last + "…", font=font) > max_width and len(last) > 1:
            last = last[:-1]
        lines[-1] = last.rstrip(" .,;:—-") + "…"
    return font, lines, 60, 56


def _extract_frame(video_path, out_frame: Path, at_sec: float) -> bool:
    ffmpeg = ffmpeg_exe()
    if not ffmpeg:
        return False
    try:
        proc = subprocess.run(
            [
                ffmpeg, "-y", "-v", "error", "-ss", f"{max(0.0, float(at_sec)):.2f}",
                "-i", str(video_path), "-frames:v", "1",
                "-vf", f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}",
                "-q:v", "2", str(out_frame),
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:  # noqa: BLE001
        return False
    return proc.returncode == 0 and out_frame.is_file()


def _detect_chat_region(img) -> Optional[Tuple[str, float]]:
    """Ищет плотную боковую панель чата у левого/правого края.

    Возвращает (сторона, доля ширины) — например («left», 0.35), если у стрима
    широкая панель чата/Telegram. Простое сравнение полос 16% не срабатывает,
    когда панель шире 20% или внутри неё несколько колонок.
    """
    try:
        import numpy as np
        from PIL import ImageFilter

        gray = img.convert("L").filter(ImageFilter.FIND_EDGES)
        prof = np.asarray(gray, dtype=np.float32).mean(axis=0)
        lum_img = np.asarray(img.convert("L"), dtype=np.float32)
        rgb = np.asarray(img.convert("RGB"), dtype=np.float32)
        lum_prof = lum_img.mean(axis=0)
        dark_prof = (lum_img < 85).mean(axis=0)
        white_prof = ((lum_img > 175) & ((rgb.max(axis=2) - rgb.min(axis=2)) < 55)).mean(axis=0)

        win = max(5, int(W * 0.012))
        kernel = np.ones(win, dtype=np.float32) / win
        prof = np.convolve(prof, kernel, mode="same")
        lum_s = np.convolve(lum_prof, kernel, mode="same")
        dark_s = np.convolve(dark_prof, kernel, mode="same")
        white_s = np.convolve(white_prof, kernel, mode="same")

        def scan_wide(profile) -> Optional[float]:
            head = float(profile[: int(W * 0.08)].mean())
            if head < 10.0:
                return None
            seg_w = int(W * 0.055)
            start = int(W * 0.085)
            end = int(W * 0.40)
            for x in range(start, end):
                seg = profile[x:x + seg_w]
                if len(seg) < seg_w:
                    break
                seg_mean = float(seg.mean())
                prev = float(profile[max(0, x - int(W * 0.085)):x].mean())
                if prev >= 10.0 and seg_mean <= max(2.6, prev * 0.48):
                    nxt = profile[x + seg_w:x + 2 * seg_w]
                    if len(nxt) == seg_w and float(nxt.mean()) > seg_mean * 1.7 + 2.0:
                        continue
                    frac = x / float(W)
                    if 0.085 <= frac <= 0.42:
                        return frac
                    break
            return None

        def scan_dark_strip(p_lum, p_dark, p_edge, p_white) -> Optional[float]:
            """Узкая тёмная колонка чата поверх яркой страницы/картинки."""
            outer = slice(0, int(W * 0.08))
            outer_lum = float(p_lum[outer].mean())
            outer_dark = float(p_dark[outer].mean())
            outer_edge = float(p_edge[outer].mean())
            outer_white = float(p_white[outer].mean())
            if outer_lum > 98.0 or outer_dark < 0.74 or outer_edge < 13.0 or outer_white < 0.012:
                return None
            seg_w = int(W * 0.025)
            start = int(W * 0.055)
            end = int(W * 0.21)
            for x in range(start, end, max(1, int(W * 0.004))):
                sd = float(p_dark[x:x + seg_w].mean())
                sl = float(p_lum[x:x + seg_w].mean())
                if sd < outer_dark - 0.12 and sl > outer_lum * 1.22:
                    frac = x / float(W)
                    if 0.055 <= frac <= 0.22:
                        return frac
                    break
            return None

        candidates = []
        for side, rev in (("left", False), ("right", True)):
            edge_prof = prof[::-1] if rev else prof
            lprof = lum_s[::-1] if rev else lum_s
            dprof = dark_s[::-1] if rev else dark_s
            wprof = white_s[::-1] if rev else white_s
            wide = scan_wide(edge_prof)
            if wide is not None:
                candidates.append((wide, side))
            dark = scan_dark_strip(lprof, dprof, edge_prof, wprof)
            if dark is not None:
                candidates.append((dark, side))
        if not candidates:
            return None
        # приоритет — более широкая найденная панель (например, чат + Telegram 35%)
        candidates.sort(key=lambda item: -item[0])
        frac, side = candidates[0]
        return side, float(frac)
    except Exception:
        return None


def _detect_chat_side(img) -> Optional[str]:
    region = _detect_chat_region(img)
    return region[0] if region else None


def _strip_browser_chrome(img):
    """Срезает верхнюю панель браузера, если видео — запись окна браузера."""
    try:
        import numpy as np
        from PIL import Image

        arr = np.asarray(img.convert("RGB"), dtype=np.float32)
        h, w = arr.shape[:2]
        limit = max(2, int(h * 0.16))
        top = arr[:limit]
        lum = top.mean(axis=2)
        mx, mn = top.max(axis=2), top.min(axis=2)
        sat = (mx - mn) / np.maximum(1.0, mx)
        row_l, row_s, row_std = lum.mean(axis=1), sat.mean(axis=1), lum.std(axis=1)
        bar_end = 0
        for y in range(top.shape[0]):
            bright_bar = row_l[y] >= 155.0 and row_s[y] <= 0.14
            dark_bar = row_l[y] <= 78.0 and row_s[y] <= 0.55 and row_std[y] <= 22.0
            if bright_bar or dark_bar:
                bar_end = y + 1
            elif bar_end > 0 and y > bar_end + 4:
                break
        # Панель браузера — узкая полоса сверху (обычно 2–8% высоты).
        # Яркое небо в игре не должно приниматься за браузер.
        if max(8, int(h * 0.012)) <= bar_end <= int(h * 0.085):
            crop = img.crop((0, bar_end, w, h))
            cw, ch = crop.size
            scale = max(W / float(cw), H / float(ch))
            nw, nh = max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))
            crop = crop.resize((nw, nh), Image.LANCZOS)
            x0 = max(0, (nw - W) // 2)
            y0 = max(0, (nh - H) // 2)
            return crop.crop((x0, y0, x0 + W, y0 + H))
    except Exception:
        pass
    return img


def _prepare_frame(img, chat_side):
    """Обрезает колонку чата (если найдена), слегка зумит и приводит к 16:9."""
    from PIL import Image

    side = None
    frac = 0.0
    if isinstance(chat_side, (tuple, list)) and len(chat_side) == 2:
        side, frac = chat_side[0], float(chat_side[1] or 0.0)
    elif chat_side in ("left", "right"):
        side, frac = chat_side, 0.16

    frac = max(0.08, min(0.42, frac + 0.035))
    if side == "right":
        box = (0, 0, max(1, W - int(round(W * frac))), H)
    elif side == "left":
        box = (min(W - 1, int(round(W * frac))), 0, W, H)
    else:
        # лёгкий центральный зум, чтобы в кадре не было пустых полей
        box = (int(W * 0.03), int(H * 0.03), W - int(W * 0.03), H - int(H * 0.03))
    crop = img.crop(box)
    cw, ch = crop.size
    if cw <= 0 or ch <= 0:
        return img.resize((W, H))
    scale = max(W / cw, H / ch)
    nw, nh = int(round(cw * scale)), int(round(ch * scale))
    crop = crop.resize((nw, nh), Image.LANCZOS)
    x0 = max(0, (nw - W) // 2)
    y0 = max(0, (nh - H) // 2)
    return crop.crop((x0, y0, x0 + W, y0 + H))


def _interest_score(img) -> float:
    """Оценка выразительности кадра: насыщенность, контраст, детализация."""
    from PIL import ImageFilter, ImageStat

    sat = float(ImageStat.Stat(img.convert("HSV")).mean[1])
    lum = img.convert("L")
    st = ImageStat.Stat(lum)
    mean_l, contrast = float(st.mean[0]), float(st.stddev[0])
    edges = float(ImageStat.Stat(lum.filter(ImageFilter.FIND_EDGES)).mean[0])
    score = sat * 0.42 + contrast * 0.9 + min(edges, 40.0) * 1.1
    if mean_l < 24:
        score *= 0.50
    elif mean_l < 45:
        score *= 0.68
    elif mean_l < 68:
        score *= 0.84
    elif mean_l > 238:
        score *= 0.65
    if sat > 65.0:
        score += 6.0
    return score


def _expression_score(img, face=None) -> dict:
    """Бонус за крупное лицо и открытый рот/эмоцию (эвристика без новых зависимостей)."""
    out = {"score": 0.0, "face_area": 0.0, "mouth": 0.0, "faces": 0}
    cascade = _get_face_cascade()
    if cascade is None and face is None:
        return out
    try:
        import cv2
        import numpy as np

        arr = np.asarray(img.convert("RGB"))[:, :, ::-1]
        gray = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)
        if face is not None:
            x, y, w, h = [int(v) for v in face]
            out["faces"] = 1
        else:
            faces = cascade.detectMultiScale(
                gray, scaleFactor=1.1, minNeighbors=4,
                minSize=(36, 36), maxSize=(440, 440),
            )
            if faces is None or len(faces) == 0:
                return out
            x, y, w, h = max((list(f) for f in faces), key=lambda f: f[2] * f[3])
            out["faces"] = int(len(faces))
        face_area = float(w * h) / float(max(1, W * H))
        out["face_area"] = round(face_area, 4)
        mouth = gray[int(y + h * 0.62):int(y + h * 0.96), int(x + w * 0.22):int(x + w * 0.78)]
        face = gray[int(y):int(y + h), int(x):int(x + w)]
        mouth_score = 0.0
        if mouth.size and face.size:
            med = float(np.median(face))
            std = max(1.0, float(np.std(face)))
            dark_ratio = float(np.mean(mouth < (med - 0.55 * std)))
            mouth_std = float(np.std(mouth))
            mouth_score = max(0.0, min(1.0, dark_ratio * 2.4 + (mouth_std / std) * 0.25))
        out["mouth"] = round(mouth_score, 3)
        out["score"] = round(
            min(1.0, min(1.0, face_area * 5.0) * 0.45 + mouth_score * 0.55),
            3,
        )
    except Exception:
        return out
    return out


def _chrome_penalty(img) -> float:
    """Мягкий штраф, если вверху кадра похоже на панель браузера/окно."""
    try:
        from PIL import ImageFilter, ImageStat

        gray = img.convert("L")
        top = gray.crop((0, 0, W, max(8, int(H * 0.10))))
        top_rgb = img.crop((0, 0, W, max(8, int(H * 0.10))))
        sat_mean = float(ImageStat.Stat(top_rgb.convert("HSV")).mean[1])
        edge_mean = float(ImageStat.Stat(top.filter(ImageFilter.FIND_EDGES)).mean[0])
        hist = top.histogram()
        total = sum(hist) or 1
        bright = sum(hist[175:]) / float(total)
        # Только светлая нейтральная полоса (панель браузера), а не яркое небо игры.
        if edge_mean > 8.0 and bright > 0.05 and sat_mean < 55.0:
            return 0.66
    except Exception:
        pass
    return 1.0


_CASCADE = None
_CASCADE_FAILED = False
_REMBG_SESSION = None
_REMBG_FAILED = False
_REMBG_LOCK = threading.Lock()


def _get_face_cascade():
    global _CASCADE, _CASCADE_FAILED
    if _CASCADE is not None:
        return _CASCADE
    if _CASCADE_FAILED:
        return None
    try:
        import cv2
        path = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
        cascade = cv2.CascadeClassifier(path)
        if cascade is None or cascade.empty():
            _CASCADE_FAILED = True
            return None
        _CASCADE = cascade
        return cascade
    except Exception:
        _CASCADE_FAILED = True
        return None


def _get_rembg_session():
    global _REMBG_SESSION, _REMBG_FAILED
    if _REMBG_SESSION is not None:
        return _REMBG_SESSION
    if _REMBG_FAILED:
        return None
    with _REMBG_LOCK:
        if _REMBG_SESSION is not None:
            return _REMBG_SESSION
        if _REMBG_FAILED:
            return None
        try:
            from rembg import new_session
            # Если модель для сегментации человека уже скачана — она даёт более
            # чистую вырезку; иначе используем лёгкую u2netp (без докачки 168 МБ).
            candidates = []
            try:
                model_file = Path.home() / ".rembg" / "models" / "u2net_human_seg" / "u2net_human_seg.onnx"
                if model_file.is_file():
                    candidates.append("u2net_human_seg")
            except Exception:
                pass
            candidates.append("u2netp")
            last_exc = None
            for name in candidates:
                try:
                    _REMBG_SESSION = new_session(name)
                    return _REMBG_SESSION
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
            raise last_exc or RuntimeError("rembg session unavailable")
        except Exception:
            _REMBG_FAILED = True
            return None


def _pick_corner_face(img):
    """Ищет лицо стримера у бокового края; мелкие лица ищет по углам в 2× увеличении."""
    cascade = _get_face_cascade()
    if cascade is None:
        return None
    try:
        import cv2
        import numpy as np
        arr = np.asarray(img.convert("RGB"))[:, :, ::-1]
        gray = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)
        h_img, w_img = gray.shape[:2]
        detected = cascade.detectMultiScale(
            gray, scaleFactor=1.1, minNeighbors=4,
            minSize=(28, 28), maxSize=(230, 230),
        )
        faces = list(detected) if detected is not None else []
        if not faces:
            regions = [
                (0, 0, int(w_img * 0.42), int(h_img * 0.58)),
                (int(w_img * 0.58), 0, w_img, int(h_img * 0.58)),
                (0, int(h_img * 0.42), int(w_img * 0.42), h_img),
                (int(w_img * 0.58), int(h_img * 0.42), w_img, h_img),
            ]
            for rx0, ry0, rx1, ry1 in regions:
                if rx1 - rx0 < 40 or ry1 - ry0 < 40:
                    continue
                crop = gray[ry0:ry1, rx0:rx1]
                up = cv2.resize(crop, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC)
                sub = cascade.detectMultiScale(
                    up, scaleFactor=1.1, minNeighbors=3,
                    minSize=(42, 42), maxSize=(420, 420),
                )
                for fx, fy, fw, fh in (list(sub) if sub is not None else []):
                    faces.append((rx0 + fx / 2.0, ry0 + fy / 2.0, fw / 2.0, fh / 2.0))
    except Exception:
        return None
    best = None
    for face in faces:
        x, y, w, h = [int(v) for v in face]
        if w < 22 or h < 22:
            continue
        cx, cy = x + w / 2.0, y + h / 2.0
        side_dist = min(cx, w_img - cx) / float(w_img)
        vert_dist = min(cy, h_img - cy) / float(h_img)
        # Вебкамера обычно у бокового края: не берём лица из центра игры.
        if side_dist > 0.33 or vert_dist > 0.55:
            continue
        score = side_dist * 1.4 + vert_dist - 0.03 * w
        if best is None or score < best[0]:
            best = (score, x, y, w, h)
    return None if best is None else best[1:]


def _detect_alert_overlay(img) -> dict:
    """Ищет яркую цветную плашку донат-алерта в верхней части кадра.

    Возвращает {"score": 0..1, "boxes": [...]}; эвристика намеренно мягкая:
    окончательное решение принимает скоринг кадров (штраф, а не жёсткий бан).
    """
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except Exception:  # noqa: BLE001
        return {"score": 0.0, "boxes": []}
    try:
        arr = np.asarray(img.convert("RGB"))
        h0, w0 = arr.shape[:2]
        if w0 <= 0 or h0 <= 0:
            return {"score": 0.0, "boxes": []}
        max_w = 360
        if w0 > max_w:
            nh = max(1, int(round(h0 * max_w / float(w0))))
            arr = cv2.resize(arr, (max_w, nh), interpolation=cv2.INTER_AREA)
        h, w = arr.shape[:2]
        hsv = cv2.cvtColor(arr, cv2.COLOR_RGB2HSV)
        mask = ((hsv[:, :, 1] >= 105) & (hsv[:, :, 2] >= 185)).astype("uint8") * 255
        # Верхние 78% кадра: там обычно живут алерты; нижнюю треть не трогаем.
        mask[int(h * 0.78):, :] = 0
        kernel = np.ones((3, 3), np.uint8)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 3), np.uint8))
        n, _labels, stats, _centroids = cv2.connectedComponentsWithStats(mask, 8)
        region_area = float(w * h * 0.78)
        boxes: List[dict] = []
        score = 0.0
        for x, y, bw, bh, area in stats[1:]:
            if area < region_area * 0.0035 or area > region_area * 0.30:
                continue
            fill = float(area) / float(max(1, bw * bh))
            if fill < 0.45:
                continue
            if bw < w * 0.035 or bh < h * 0.02:
                continue
            if bh > h * 0.55:
                continue
            aspect = float(bw) / float(max(1, bh))
            if aspect < 0.7 or aspect > 14.0:
                continue
            # Плашка донат-алерта обычно вытянута по горизонтали и лежит в верхней половине.
            y_bonus = 0.08 if y <= h * 0.45 else 0.0
            part = 0.18 + fill * 0.32 + min(0.30, (float(area) / region_area) * 4.0) + y_bonus
            score = min(1.0, score + part)
            boxes.append({
                "x": int(x), "y": int(y), "w": int(bw), "h": int(bh),
                "nx": round(float(x) / max(1, w), 4),
                "ny": round(float(y) / max(1, h), 4),
                "nw": round(float(bw) / max(1, w), 4),
                "nh": round(float(bh) / max(1, h), 4),
                "score": round(float(part), 3),
            })
        return {"score": round(float(score), 3), "boxes": boxes}
    except Exception:  # noqa: BLE001
        return {"score": 0.0, "boxes": []}


def _remove_alert_overlay(img, detection: dict):
    """Закрашивает/восстанавливает найденные плашки донат-алертов (inpaint)."""
    if not detection or not detection.get("boxes"):
        return img
    try:
        from PIL import Image, ImageFilter
        w, h = img.size
        boxes = []
        for b in detection.get("boxes") or []:
            if "nx" in b:
                x = int(round(float(b["nx"]) * w))
                y = int(round(float(b["ny"]) * h))
                bw = int(round(float(b["nw"]) * w))
                bh = int(round(float(b["nh"]) * h))
            else:
                # Старый формат: координаты в уменьшенном кадре шириной 360.
                scale = w / 360.0
                x, y = int(float(b["x"]) * scale), int(float(b["y"]) * scale)
                bw, bh = int(float(b["w"]) * scale), int(float(b["h"]) * scale)
            pad_x = max(4, w // 160)
            pad_y = max(4, h // 120)
            boxes.append((max(0, x - pad_x), max(0, y - pad_y),
                          min(w, x + bw + pad_x), min(h, y + bh + pad_y)))
        if not boxes:
            return img
        try:
            import cv2  # type: ignore
            import numpy as np  # type: ignore
            arr = np.asarray(img.convert("RGB")).copy()
            mask = np.zeros((h, w), dtype="uint8")
            for x1, y1, x2, y2 in boxes:
                mask[y1:y2, x1:x2] = 255
            # Расширяем маску, чтобы захватить обводку/тень плашки.
            mask = cv2.dilate(mask, np.ones((7, 7), np.uint8), iterations=1)
            bgr = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
            fixed = cv2.inpaint(bgr, mask, 7, cv2.INPAINT_TELEA)
            return Image.fromarray(cv2.cvtColor(fixed, cv2.COLOR_BGR2RGB))
        except Exception:  # noqa: BLE001
            # Запасной вариант без OpenCV: размытие области плашки.
            out = img.convert("RGB").copy()
            for x1, y1, x2, y2 in boxes:
                region = out.crop((x1, y1, x2, y2)).filter(ImageFilter.GaussianBlur(12))
                out.paste(region, (x1, y1))
            return out
    except Exception:  # noqa: BLE001
        return img


def _trim_alert_banners(crop):
    """Срезает сверху/снизу плашки донатов с белым текстом на тёмной полосе.

    Возвращает (новый_кроп, dx0, dy0, dx1, dy1). Нужно до rembg, иначе модель
    иногда включает тёмную полосу с надписью в маску человека.
    """
    try:
        import numpy as np

        arr = np.asarray(crop.convert("RGB"), dtype=np.float32)
        lum = arr.mean(axis=2)
        mx, mn = arr.max(axis=2), arr.min(axis=2)
        white = ((lum > 185) & ((mx - mn) < 55)).sum(axis=1)
        dark = (lum < 75).mean(axis=1)
        h, w = lum.shape
        if h < 70 or w < 70:
            return crop, 0, 0, 0, 0

        def bands(a, b):
            hits = [y for y in range(a, b) if white[y] >= max(3, int(w * 0.012)) and dark[y] >= 0.35]
            result = []
            cur = []
            for y in hits:
                if cur and y - cur[-1] > 4:
                    result.append(cur)
                    cur = []
                cur.append(y)
            if cur:
                result.append(cur)
            return [group for group in result if len(group) >= 4 and max(white[y] for y in group) >= 6]

        trim_top = 0
        top_groups = bands(0, max(1, int(h * 0.12)))
        if top_groups:
            trim_top = min(int(h * 0.18), top_groups[0][-1] + 5)
        trim_bottom = 0
        bottom_groups = bands(int(h * 0.74), h)
        if bottom_groups:
            trim_bottom = min(int(h * 0.26), h - (bottom_groups[-1][0] - 5))
        if trim_top + trim_bottom > int(h * 0.55):
            return crop, 0, 0, 0, 0
        if trim_top <= 0 and trim_bottom <= 0:
            return crop, 0, 0, 0, 0
        new_crop = crop.crop((0, trim_top, w, h - trim_bottom))
        if new_crop.height < int(h * 0.4):
            return crop, 0, 0, 0, 0
        return new_crop, 0, trim_top, 0, trim_bottom
    except Exception:
        return crop, 0, 0, 0, 0


def _extract_streamer_cutout(img, log: LogFn = None, face=None):
    """Вырезает стримера из веб-камеры (rembg u2netp). None — если не получилось."""
    try:
        import cv2
        import numpy as np
        from PIL import Image
    except Exception:
        return None
    face = face or _pick_corner_face(img)
    if not face:
        _log(log, "Превью: лицо стримера для вырезки не найдено", "debug")
        return None
    session = _get_rembg_session()
    if session is None:
        _log(log, "Превью: rembg недоступен — вырезка невозможна", "debug")
        return None
    x, y, w, h = [int(v) for v in face]
    # Голова + плечи + немного фона вокруг: rembg лучше отделяет человека,
    # когда видит не только лицо в упор, а весь силуэт веб-камеры.
    x0 = max(0, int(x - w * 2.1))
    x1 = min(W, int(x + w + w * 2.5))
    y0 = max(0, int(y - h * 1.9))
    y1 = min(H, int(y + h + h * 3.1))
    crop = img.convert("RGB").crop((x0, y0, x1, y1))
    # Апскейл перед rembg заметно улучшает маску на маленькой веб-камере.
    scale = 2.0 if crop.width < 420 and max(crop.size) < 950 else 1.0
    if scale > 1.0:
        crop = crop.resize((int(crop.width * scale), int(crop.height * scale)), Image.LANCZOS)
    try:
        from rembg import remove
        with _REMBG_LOCK:
            cut = remove(crop, session=session, post_process_mask=True)
    except Exception as e:  # noqa: BLE001
        _log(log, f"Превью: не удалось вырезать стримера ({e})", "debug")
        return None
    if cut is None:
        return None
    try:
        rgba = np.array(cut.convert("RGBA"))
        alpha = rgba[:, :, 3]
        mask = (alpha > 25).astype(np.uint8)
        n, labels, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
        if n > 2:
            # Оставляем ТОЛЬКО компоненту с лицом стримера: отключаем отдельные
            # плашки донатов/алертов, которые иначе приклеивались к стикеру.
            fcx = int(round(((x + w / 2.0) - x0) * scale))
            fcy = int(round(((y + h / 2.0) - y0) * scale))
            fcx = max(0, min(labels.shape[1] - 1, fcx))
            fcy = max(0, min(labels.shape[0] - 1, fcy))
            main = int(labels[fcy, fcx])
            if main <= 0 or int(stats[main, cv2.CC_STAT_AREA]) < 60:
                areas = stats[1:, cv2.CC_STAT_AREA]
                main = 1 + int(np.argmax(areas))
            keep = labels == main
            cleaned_alpha = np.where(keep, alpha, 0).astype(np.uint8)
            cleaned_alpha[cleaned_alpha < 18] = 0
            rgba[:, :, 3] = cleaned_alpha
            cut = Image.fromarray(rgba, "RGBA")
            from PIL import ImageFilter
            sm = cut.getchannel("A").filter(ImageFilter.GaussianBlur(0.85))
            cut.putalpha(sm)
    except Exception:
        pass
    bbox = cut.getbbox()
    if not bbox:
        _log(log, "Превью: rembg вернул пустую маску", "debug")
        return None
    cut = cut.crop(bbox)
    if cut.width < 24 or cut.height < 24:
        _log(log, f"Превью: вырезка слишком маленькая ({cut.width}×{cut.height})", "debug")
        return None
    # Если маска почти целиком заполняет прямоугольник (фон не удалён),
    # такой стикер только испортит обложку — лучше оставить кадр без вырезки.
    try:
        import numpy as np
        al = np.asarray(cut.getchannel("A"))
        if al.size:
            opaque_ratio = float(np.mean(al > 40))
            border = np.concatenate([al[0, :], al[-1, :], al[:, 0], al[:, -1]])
            border_ratio = float(np.mean(border > 40))
            if opaque_ratio > 0.78 or (opaque_ratio > 0.72 and border_ratio > 0.45):
                _log(log, f"Превью: маска почти заполнена (opaque={opaque_ratio:.2f}, border={border_ratio:.2f}) — отклоняю", "debug")
                return None
            # Маска должна реально захватывать лицо, а не только фон веб-камеры.
            fx0 = int(((x - x0) * scale) - bbox[0] + (w * scale) * 0.15)
            fx1 = int(((x - x0) * scale) - bbox[0] + (w * scale) * 0.85)
            fy0 = int(((y - y0) * scale) - bbox[1] + (h * scale) * 0.12)
            fy1 = int(((y - y0) * scale) - bbox[1] + (h * scale) * 0.88)
            fx0, fx1 = max(0, fx0), min(al.shape[1], fx1)
            fy0, fy1 = max(0, fy0), min(al.shape[0], fy1)
            if fx1 > fx0 and fy1 > fy0:
                face_cov = float(np.mean(al[fy0:fy1, fx0:fx1] > 40))
                if face_cov < 0.45:
                    _log(log, f"Превью: маска не покрывает лицо (face_cov={face_cov:.2f}) — отклоняю", "debug")
                    return None
            # Оставляем голову и плечи в пределах портретной зоны вокруг лица:
            # так отрезаются донат-алерты, стол и лишние предметы снизу.
            fl = ((x - x0) * scale) - bbox[0]
            ft = ((y - y0) * scale) - bbox[1]
            fw, fh = w * scale, h * scale
            rx0 = max(0, int(fl - fw * 1.35))
            rx1 = min(cut.width, int(fl + fw * 2.35))
            ry0 = max(0, int(ft - fh * 0.8))
            ry1 = min(cut.height, int(ft + fh * 2.35))
            if rx1 > rx0 and ry1 > ry0:
                arr = np.array(cut)
                rect_mask = np.zeros_like(al)
                rect_mask[ry0:ry1, rx0:rx1] = 255
                arr[:, :, 3] = np.minimum(al, rect_mask)
                cut = Image.fromarray(arr, "RGBA")
                nb = cut.getbbox()
                if not nb:
                    return None
                cut = cut.crop(nb)
            # В финальной вырезке должно детектироваться лицо — маски-пустышки отсекаем.
            cascade = _get_face_cascade()
            if cascade is not None:
                bg = Image.new("RGB", cut.size, (30, 30, 34))
                bg.paste(cut, mask=cut.getchannel("A"))
                cut_arr = np.asarray(bg)[:, :, ::-1]
                cut_gray = cv2.cvtColor(cut_arr, cv2.COLOR_BGR2GRAY)
                found = cascade.detectMultiScale(
                    cut_gray, scaleFactor=1.05, minNeighbors=3,
                    minSize=(18, 18), maxSize=(520, 520),
                )
                if found is None or len(found) == 0:
                    _log(log, "Превью: в финальной вырезке лицо не распознано — отклоняю", "debug")
                    return None
    except Exception:
        pass
    try:
        # Нижний край стикера: убираем остатки донат-баннеров и стола.
        keep_h = max(48, int(cut.height * 0.84))
        if keep_h < cut.height:
            cut = cut.crop((0, 0, cut.width, keep_h))
    except Exception:
        pass
    return cut, (x0, y0, x1, y1)


def _cover_webcam(img, rect):
    """Закрывает исходную веб-камеру аккуратной стильной панелью вместо чёрного пятна."""
    from PIL import Image, ImageDraw, ImageFilter

    rx0, ry0, rx1, ry1 = [int(v) for v in rect]
    cx, cy = (rx0 + rx1) / 2.0, (ry0 + ry1) / 2.0
    if cx < W / 2.0:
        x0, x1 = 0, min(W, min(max(rx1 + 45, 300), 370))
    else:
        x1 = W
        x0 = max(0, max(W - min(max((W - rx0) + 45, 300), 370), rx0 - 45))
    if cy < H / 2.0:
        y0, y1 = 0, min(H, min(max(ry1 + 30, 235), 290))
    else:
        y1 = H
        y0 = max(0, max(H - min(max((H - ry0) + 30, 235), 290), ry0 - 30))
    w, h = x1 - x0, y1 - y0
    if w < 60 or h < 60:
        return img

    grad = Image.new("RGB", (1, h))
    gd = ImageDraw.Draw(grad)
    top, bottom = (32, 22, 62), (11, 10, 24)
    for yy in range(h):
        t = yy / max(1, h - 1)
        gd.point((0, yy), fill=tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3)))
    panel = grad.resize((w, h)).convert("RGBA")
    glow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse([int(-w * 0.25), int(-h * 0.25), int(w * 0.78), int(h * 0.68)], fill=_rgba(_PURPLE, 110))
    gd.ellipse([int(w * 0.45), int(h * 0.35), int(w * 1.2), int(h * 1.05)], fill=_rgba(_MAGENTA, 85))
    glow = glow.filter(ImageFilter.GaussianBlur(max(24, int(min(w, h) * 0.16))))
    panel.alpha_composite(glow)
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1], radius=32, fill=255)
    panel.putalpha(mask)

    base = img.convert("RGBA").copy()
    base.alpha_composite(panel, (x0, y0))
    border = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    bd = ImageDraw.Draw(border)
    bd.rounded_rectangle([1, 1, w - 2, h - 2], radius=32, outline=_rgba(_AMBER, 160), width=3)
    base.alpha_composite(border, (x0, y0))
    return base.convert("RGB")


def _reframe_avoiding_webcam(img, face):
    """Убирает веб-камеру из фона: обрезает кадр со стороны лица и снова приводит к 16:9."""
    from PIL import Image

    if not face:
        return img
    try:
        x, y, w, h = [float(v) for v in face]
    except (TypeError, ValueError):
        return img
    cx = x + w / 2.0
    if cx < W * 0.5:
        cut_x = int(min(W * 0.46, max(W * 0.30, x + w * 3.8 + 20)))
        box = (cut_x, 0, W, H)
    else:
        cut_x = int(max(W * 0.54, min(W * 0.86, x - w * 2.0 - 20)))
        box = (0, 0, cut_x, H)
    crop = img.crop(box)
    cw, ch = crop.size
    if cw < 60 or ch < 60:
        return img
    scale = max(W / float(cw), H / float(ch))
    crop = crop.resize((max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))), Image.LANCZOS)
    x0 = max(0, (crop.width - W) // 2)
    y0 = max(0, (crop.height - H) // 2)
    return crop.crop((x0, y0, x0 + W, y0 + H))


def _make_portrait_card(img, face):
    """Запасной вариант, если вырезка не удалась: крупная портретная карточка стримера."""
    from PIL import Image, ImageDraw, ImageFilter, ImageEnhance

    if not face:
        return None
    try:
        x, y, w, h = [float(v) for v in face]
    except (TypeError, ValueError):
        return None
    cx, cy = x + w / 2.0, y + h / 2.0
    half_w = max(w * 1.9, h * 1.35)
    left = max(0, int(cx - half_w))
    right = min(W, int(cx + half_w))
    top = max(0, int(y - h * 0.7))
    bottom = min(H, int(y + h + h * 2.0))
    if right - left < 40 or bottom - top < 40:
        return None
    crop = img.crop((left, top, right, bottom))
    target_w, target_h = 380, 500
    cw, ch = crop.size
    scale = max(target_w / float(cw), target_h / float(ch))
    crop = crop.resize((max(1, int(cw * scale)), max(1, int(ch * scale))), Image.LANCZOS)
    x0 = max(0, (crop.width - target_w) // 2)
    y0 = max(0, (crop.height - target_h) // 2)
    crop = crop.crop((x0, y0, x0 + target_w, y0 + target_h))
    try:
        crop = ImageEnhance.Color(crop).enhance(1.12)
        crop = ImageEnhance.Contrast(crop).enhance(1.08)
        crop = ImageEnhance.Sharpness(crop).enhance(1.55)
    except Exception:
        pass

    pad = 30
    cw, ch = target_w + pad * 2, target_h + pad * 2
    mask = Image.new("L", (target_w, target_h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, target_w - 1, target_h - 1], radius=26, fill=255)
    shadow_mask = Image.new("L", (cw, ch), 0)
    shadow_mask.paste(mask, (pad + 10, pad + 14))
    shadow_mask = shadow_mask.filter(ImageFilter.GaussianBlur(14))
    canvas = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    shadow = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    shadow.putalpha(shadow_mask.point(lambda p: int(p * 0.68)))
    canvas.alpha_composite(shadow)
    portrait = crop.convert("RGBA")
    portrait.putalpha(mask)
    canvas.alpha_composite(portrait, (pad, pad))
    # Тонкая тёмно-янтарная подсветка вместо белой рамки-«стикера».
    border = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    bd = ImageDraw.Draw(border)
    bd.rounded_rectangle(
        [pad, pad, pad + target_w - 1, pad + target_h - 1],
        radius=26, outline=_rgba(_AMBER, 165), width=3,
    )
    canvas.alpha_composite(border)
    return canvas


def _make_streamer_sticker(cutout, accent=_AMBER, max_height: float = 400.0, max_width: float = 360.0):
    """Крупный стример как на современных YouTube-превью: без белой обводки и наклона.

    Лёгкая цветная подсветка по контуру + мягкая тень; резкость и контраст
    подтягиваются, чтобы апскейл вебкамеры не выглядел мыльным.
    """
    from PIL import Image, ImageEnhance, ImageFilter

    w, h = cutout.size
    scale = min(float(max_height) / max(1, h), float(max_width) / max(1, w))
    scale = max(0.30, scale)
    nw, nh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
    cut = cutout.resize((nw, nh), Image.LANCZOS)
    try:
        rgb = cut.convert("RGB")
        rgb = ImageEnhance.Sharpness(rgb).enhance(1.65)
        rgb = ImageEnhance.Contrast(rgb).enhance(1.08)
        rgb = ImageEnhance.Color(rgb).enhance(1.08)
        rgb = rgb.filter(ImageFilter.UnsharpMask(radius=1.4, percent=150, threshold=2))
        cut = Image.merge("RGBA", (*rgb.split(), cut.getchannel("A")))
    except Exception:
        pass
    # Чистим край маски от светлого ореола исходной вебкамеры и делаем его мягче.
    try:
        alpha = cut.getchannel("A").filter(ImageFilter.MinFilter(3)).filter(ImageFilter.GaussianBlur(0.55))
        cut.putalpha(alpha)
    except Exception:
        pass
    pad = 34
    cw, ch = nw + pad * 2, nh + pad * 2
    a_full = Image.new("L", (cw, ch), 0)
    a_full.paste(cut.getchannel("A"), (pad, pad))

    # Только мягкая тень: никакой белой/жёлтой обводки-«наклейки».
    shadow_mask = Image.new("L", (cw, ch), 0)
    shadow_mask.paste(a_full, (14, 16))
    shadow_mask = shadow_mask.filter(ImageFilter.GaussianBlur(19))
    canvas = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    shadow = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    shadow.putalpha(shadow_mask.point(lambda p: int(p * 0.66)))
    canvas.alpha_composite(shadow)
    canvas.alpha_composite(cut, (pad, pad))
    return canvas


def _render_emoji(emoji: str, size: int = 80, angle: float = 0.0):
    from PIL import Image, ImageDraw, ImageFilter, ImageFont

    path = Path(r"C:\Windows\Fonts\seguiemj.ttf")
    if not path.is_file():
        return None
    try:
        font = ImageFont.truetype(str(path), size)
        layer = Image.new("RGBA", (size * 2, size * 2), (0, 0, 0, 0))
        d = ImageDraw.Draw(layer)
        d.text((size // 2, size // 2), emoji, font=font, embedded_color=True)
        bbox = layer.getbbox()
        if not bbox:
            return None
        layer = layer.crop(bbox)
        pad = 14
        out = Image.new("RGBA", (layer.width + pad * 2, layer.height + pad * 2), (0, 0, 0, 0))
        alpha = layer.getchannel("A")
        outline_mask = Image.new("L", out.size, 0)
        outline_mask.paste(alpha.filter(ImageFilter.MaxFilter(7)), (pad - 3, pad - 3))
        outline = Image.new("RGBA", out.size, (255, 255, 255, 0))
        outline.putalpha(outline_mask)
        out.alpha_composite(outline)
        out.alpha_composite(layer, (pad, pad))
        if abs(angle) > 0.1:
            out = out.rotate(angle, expand=True, resample=Image.BICUBIC)
        return out
    except Exception:
        return None


def _draw_rec_badge(img) -> None:
    from PIL import Image, ImageDraw, ImageFont

    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    font = ImageFont.truetype(_find_font(_UI_FONT_FILES), 24)
    bx, by, bw, bh = 28, 28, 112, 46
    d.rounded_rectangle([bx + 4, by + 5, bx + bw + 4, by + bh + 5], radius=bh // 2, fill=(0, 0, 0, 155))
    d.rounded_rectangle(
        [bx, by, bx + bw, by + bh], radius=bh // 2,
        fill=(205, 26, 38, 242), outline=(255, 255, 255, 230), width=2,
    )
    d.ellipse([bx + 17, by + bh // 2 - 8, bx + 33, by + bh // 2 + 8], fill=(255, 255, 255, 255))
    d.text((bx + 44, by + 10), "REC", font=font, fill=(255, 255, 255, 255))
    _paste_rgba(img, overlay, 0, 0)


def _draw_emojis(img, title: str) -> None:
    sets = (
        ("🔥", "😂"), ("😱", "🔥"), ("💀", "😂"),
        ("🤯", "🔥"), ("😎", "🔥"), ("😂", "💯"),
    )
    pair = sets[sum(ord(c) for c in (title or "")) % len(sets)]
    specs = (
        (pair[0], 80, 40, 92, -8.0),
        (pair[1], 66, 126, 90, 10.0),
    )
    for emoji, size, x, y, angle in specs:
        layer = _render_emoji(emoji, size, angle)
        if layer is not None:
            _paste_rgba(img, layer, x, y)


def _draw_arrow(img, x0: float, y0: float, x1: float, y1: float, color=_AMBER) -> None:
    from PIL import Image, ImageDraw

    dx, dy = x1 - x0, y1 - y0
    length = math.hypot(dx, dy) or 1.0
    ux, uy = dx / length, dy / length
    px, py = -uy, ux
    w, head, hw = 15.0, 42.0, 34.0
    bx, by = x1 - ux * head, y1 - uy * head
    pts = [
        (x0 + px * w, y0 + py * w), (bx + px * w, by + py * w),
        (bx + px * hw, by + py * hw), (x1, y1),
        (bx - px * hw, by - py * hw), (bx - px * w, by - py * w),
        (x0 - px * w, y0 - py * w),
    ]
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    d.polygon([(x + 6, y + 7) for x, y in pts], fill=(0, 0, 0, 170))
    d.polygon(pts, fill=_rgba(color, 255))
    d.line(pts + [pts[0]], fill=(15, 10, 18, 255), width=5, joint="curve")
    _paste_rgba(img, overlay, 0, 0)


def _candidate_times(
    duration_sec: float,
    at_sec: Optional[float],
    reaction_times: Optional[Sequence[float]] = None,
) -> List[float]:
    if at_sec is not None and float(at_sec) > 0:
        return [float(at_sec)]
    dur = float(duration_sec or 0.0)
    if dur <= 0:
        return [1.5]
    if dur <= 2.5:
        return [max(0.1, dur * 0.5)]
    out: List[float] = []

    def add(t: float, gap: float = 0.45) -> None:
        t = max(0.6, min(dur - 0.4, float(t)))
        if all(abs(t - x) > gap for x in out):
            out.append(round(t, 2))

    # Сначала кадры вокруг реальных реакций (громких пиков/хайлайтов).
    for rt in list(reaction_times or [])[:5]:
        try:
            rtv = float(rt)
        except (TypeError, ValueError):
            continue
        for delta in (-0.45, -0.15, 0.15, 0.45):
            add(rtv + delta)
    # Плюс плотная сетка по ролику: больше шансов поймать яркий фон и эмоцию.
    for frac in (0.05, 0.11, 0.17, 0.23, 0.29, 0.35, 0.41, 0.47, 0.53, 0.59, 0.65, 0.71, 0.77, 0.83, 0.89, 0.95):
        add(dur * frac, gap=0.8)
    return out[:22] or [round(dur * 0.5, 2)]


def _paste_rgba(base, layer, x: int, y: int) -> None:
    """Накладывает RGBA-слой на base с обрезкой по границам (x, y могут быть < 0)."""
    x, y = int(round(x)), int(round(y))
    sx, sy = max(0, -x), max(0, -y)
    if sx >= layer.width or sy >= layer.height:
        return
    ex = min(layer.width, base.width - x)
    ey = min(layer.height, base.height - y)
    if ex <= sx or ey <= sy:
        return
    crop = layer.crop((sx, sy, ex, ey))
    base.alpha_composite(crop, (max(0, x), max(0, y)))


def _render_line_layer(
    text: str,
    font,
    fill: Tuple[int, int, int, int],
    stroke: int,
    depth: int = 0,
    angle: float = 0.0,
    tail: Optional[Tuple[str, str, Tuple[int, int, int, int]]] = None,
):
    """Современная строка заголовка: ровная, белая/жёлтая, с тенью и чёткой обводкой."""
    from PIL import Image, ImageDraw, ImageFilter

    probe = ImageDraw.Draw(Image.new("RGBA", (8, 8)))
    bbox = probe.textbbox((0, 0), text, font=font, stroke_width=stroke)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    pad = stroke + 30
    layer_size = (tw + pad * 2 + 36, th + pad * 2 + 36)
    ox = pad - bbox[0]
    oy = pad - bbox[1]

    shadow = Image.new("RGBA", layer_size, (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.text(
        (ox + 7, oy + 10), text, font=font,
        fill=(0, 0, 0, 210), stroke_width=stroke, stroke_fill=(0, 0, 0, 210),
    )
    layer = shadow.filter(ImageFilter.GaussianBlur(max(5, stroke // 2)))
    d = ImageDraw.Draw(layer)
    d.text((ox, oy), text, font=font, fill=fill, stroke_width=stroke, stroke_fill=_BLACK)

    if tail:
        prefix, word, word_color = tail
        if word and word != text:
            xoff = d.textlength(prefix, font=font)
            d.text((ox + xoff, oy), word, font=font, fill=word_color, stroke_width=stroke, stroke_fill=_BLACK)
    return layer


def _draw_sparkle(draw, cx: float, cy: float, r: float, color) -> None:
    k = 0.28
    pts = [
        (cx, cy - r), (cx + r * k, cy - r * k), (cx + r, cy), (cx + r * k, cy + r * k),
        (cx, cy + r), (cx - r * k, cy + r * k), (cx - r, cy), (cx - r * k, cy - r * k),
    ]
    draw.polygon(pts, fill=_rgba(color, 235))


def _draw_decorations(img, title: str, channel: str) -> None:
    """Цветные брызги, диагональные клинья, полутоновые точки и звёздочки."""
    from PIL import Image, ImageDraw

    deco = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(deco)
    rng = random.Random(sum(ord(c) for c in (title + "|" + channel)) or 7)

    # диагональные цветные клинья в правом верхнем углу
    d.polygon([(W - 300, 0), (W, 0), (W, 190)], fill=_rgba(_ORANGE, 120))
    d.polygon([(W - 175, 0), (W, 0), (W, 112)], fill=_rgba(_MAGENTA, 150))

    # брызги по нижним углам (за заголовком)
    palette = (_ORANGE, _MAGENTA, _PURPLE, _AMBER, _CYAN)
    for side in (0, 1):
        for _ in range(5):
            r = rng.randint(16, 72)
            if side == 0:
                x = rng.randint(-20, 330)
            else:
                x = W - rng.randint(-20, 330)
            y = H - rng.randint(-30, 210)
            color = palette[rng.randrange(len(palette))]
            d.ellipse([x - r, y - r, x + r, y + r], fill=_rgba(color, rng.randint(55, 95)))

    # полутоновые точки в правом верхнем углу (под плашкой)
    for row in range(5):
        for col in range(9):
            cx = W - 320 + col * 34 + (row % 2) * 17
            cy = 16 + row * 26
            if cx > W - 8:
                continue
            rad = max(2, 8 - row)
            d.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], fill=_rgba(_AMBER, 150))

    _paste_rgba(img, deco, 0, 0)


def _draw_text_block(
    img,
    title: str,
    font_path: str,
    max_width: Optional[int] = None,
    center_x: Optional[int] = None,
    max_height: int = 396,
    max_lines: int = 3,
    max_size: int = 200,
    align: str = "center",
    left_margin: int = 50,
) -> dict:
    """Крупный заголовок внизу: белые/жёлтые строки с обводкой."""
    from PIL import Image, ImageDraw, ImageFont

    draw = ImageDraw.Draw(img)
    upper = title.upper()
    max_width = int(max_width or (W - 110))
    center_x = int(center_x or (W // 2))
    align = str(align or "center").lower()
    font, lines, line_step, size = _fit_title(
        draw, upper, font_path, max_width, max_height,
        max_lines=max_lines, max_size=max_size,
    )
    stroke = max(7, min(13, int(round(size * 0.075))))

    layers = []
    for i, line in enumerate(lines):
        is_last = i == len(lines) - 1
        fill = _AMBER if is_last else _WHITE
        tail = None
        if len(lines) == 1:
            parts = line.rsplit(" ", 1)
            if len(parts) == 2 and parts[1]:
                fill = _WHITE
                tail = (parts[0] + " ", parts[1], _AMBER)
            else:
                fill = _AMBER
        layer = _render_line_layer(line, font, fill, stroke, tail=tail)
        layers.append(layer)

    block_h = line_step * len(layers)
    block_top = H - 28 - block_h
    for i, layer in enumerate(layers):
        cy = block_top + line_step * i + line_step // 2
        if align == "left":
            bbox = layer.getbbox() or (0, 0, layer.width, layer.height)
            px = int(left_margin) - int(bbox[0])
            _paste_rgba(img, layer, px, cy - layer.height // 2 + 8)
        else:
            _paste_rgba(img, layer, center_x - layer.width // 2, cy - layer.height // 2)
    return {
        "font": font, "lines": lines, "line_step": line_step, "size": size,
        "block_top": block_top, "block_h": block_h,
    }


def _apply_color_grade(img):
    """Яркая современная цветокоррекция: сочный контраст и мягкие цветные акценты."""
    from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps, ImageStat

    img = img.convert("RGB")
    try:
        img = ImageOps.autocontrast(img, cutoff=1.5)
    except Exception:
        pass
    img = ImageEnhance.Color(img).enhance(1.62)
    img = ImageEnhance.Contrast(img).enhance(1.22)
    img = ImageEnhance.Sharpness(img).enhance(1.45)
    lum = float(ImageStat.Stat(img.convert("L")).mean[0])
    # Тёмные игровые кадры подтягиваем сильнее, пересвеченные — чуть приглушаем.
    if lum < 112.0:
        factor = min(1.50, 1.0 + (112.0 - lum) / 160.0)
        img = ImageEnhance.Brightness(img).enhance(factor)
    elif lum > 205.0:
        img = ImageEnhance.Brightness(img).enhance(0.88)
    wash = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(wash)
    d.ellipse([int(W * 0.46), int(-H * 0.45), int(W * 1.22), int(H * 0.78)], fill=_rgba(_ORANGE, 38))
    d.ellipse([int(-W * 0.35), int(H * 0.30), int(W * 0.60), int(H * 1.35)], fill=_rgba(_CYAN, 30))
    wash = wash.filter(ImageFilter.GaussianBlur(115))
    return Image.alpha_composite(img.convert("RGBA"), wash).convert("RGB")


def _darken_bottom(img):
    """Мягкое затемнение низа под заголовок, сохраняющее яркость фона."""
    from PIL import Image

    grad = Image.new("L", (1, H))
    for y in range(H):
        v = y / H
        if v <= 0.40:
            a = 0
        else:
            a = int(178 * ((v - 0.40) / 0.60) ** 1.35)
        grad.putpixel((0, y), a)
    overlay = Image.new("RGBA", (W, H), _DARK + (255,))
    overlay.putalpha(grad.resize((W, H)))
    return Image.alpha_composite(img, overlay)


def _darken_left(img):
    """Лёгкая тень слева под заголовок без превращения фона в чёрное пятно."""
    from PIL import Image

    grad = Image.new("L", (W, 1))
    for x in range(W):
        v = x / float(max(1, W))
        a = int(112 * max(0.0, 1.0 - v / 0.52) ** 1.2) if v < 0.52 else 0
        grad.putpixel((x, 0), a)
    overlay = Image.new("RGBA", (W, H), _DARK + (255,))
    overlay.putalpha(grad.resize((W, H)))
    return Image.alpha_composite(img, overlay)


def _document_like_ratio(img) -> float:
    """Доля почти белых/серых пикселей — таблицы, документы и скриншоты не лучший фон."""
    try:
        import numpy as np
        from PIL import Image

        arr = np.asarray(img.convert("RGB").resize((160, 90)), dtype=np.float32)
        mx = arr.max(axis=2)
        mn = arr.min(axis=2)
        lum = arr.mean(axis=2)
        sat = (mx - mn) / np.maximum(1.0, mx)
        return float(np.mean((lum > 185) & (sat < 0.22)))
    except Exception:
        return 0.0


def _theme_accent(text: str):
    """Подбирает акцент обложки под сюжет: деньги, игры, хоррор, реакции."""
    low = (text or "").lower()
    if any(w in low for w in ("миллион", "рубл", "деньг", "бизнес", "квартир", "студи", "доход", "цена", "$", "€")):
        return (255, 190, 40)  # золото
    if any(w in low for w in ("хоррор", "ужас", "страш", "монстр", "зомби", "кров", "смерт")):
        return (255, 55, 75)   # красный
    if any(w in low for w in ("реакц", "смотр", "обзор", "видео", "фильм", "сериал")):
        return (64, 210, 255)  # циан
    if any(w in low for w in ("дота", "кс", "cs2", "игр", "стрим", "катка", "ранкед", "побед")):
        return (255, 185, 45)
    return _AMBER


def _compose_right_panel(img, bg_source, accent=None, texture_source=None):
    """Дизайнерская правая панель: глубокий градиент, цветной свет и диагональный срез."""
    from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

    accent = accent or _AMBER
    base = img.convert("RGBA").copy()
    # Текстура фона едва заметна, чтобы не просвечивали чужие окна и таблицы.
    # Тематическая картинка из кэша становится чуть заметнее, но остаётся фоном.
    src = texture_source if texture_source is not None else bg_source
    blur_r = 18 if texture_source is not None else 28
    texture = src.convert("RGB").resize((W, H), Image.LANCZOS).filter(ImageFilter.GaussianBlur(blur_r))
    texture = ImageEnhance.Color(texture).enhance(1.32 if texture_source is not None else 1.25)
    texture = ImageEnhance.Brightness(texture).enhance(0.58 if texture_source is not None else 0.42)
    grad = Image.new("RGB", (1, H))
    gd = ImageDraw.Draw(grad)
    ar, ag, ab = [int(v) for v in accent[:3]]
    for y in range(H):
        t = y / max(1, H - 1)
        gd.point((0, y), fill=(
            int(30 + (10 - 30) * t),
            int(26 + (10 - 26) * t),
            int(64 + (26 - 64) * t),
        ))
    solid = grad.resize((W, H))
    panel = Image.blend(texture, solid, 0.68 if texture_source is not None else 0.80).convert("RGBA")

    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse([int(W * 0.62), int(-H * 0.32), int(W * 1.12), int(H * 0.68)], fill=_rgba(_PURPLE, 130))
    gd.ellipse([int(W * 0.70), int(H * 0.34), int(W * 1.15), int(H * 1.16)], fill=_rgba((ar, ag, ab), 95))
    gd.ellipse([int(W * 0.54), int(-H * 0.18), int(W * 0.86), int(H * 0.44)], fill=_rgba(_CYAN, 62))
    glow = glow.filter(ImageFilter.GaussianBlur(105))
    panel = Image.alpha_composite(panel, glow).convert("RGBA")

    top_x, bottom_x = int(W * 0.615), int(W * 0.545)
    mask = Image.new("L", (W, H), 0)
    ImageDraw.Draw(mask).polygon([(top_x, 0), (W, 0), (W, H), (bottom_x, H)], fill=255)
    panel.putalpha(mask)
    base.alpha_composite(panel)
    line = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ad = ImageDraw.Draw(line)
    ad.line([(top_x, 0), (bottom_x, H)], fill=_rgba((ar, ag, ab), 240), width=5)
    ad.line([(top_x + 8, 0), (bottom_x + 8, H)], fill=_rgba(_WHITE, 45), width=2)
    base.alpha_composite(line)
    return base


def _draw_frame(img):
    from PIL import Image, ImageDraw

    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    d.rectangle([0, 0, W - 1, H - 1], outline=_rgba(_AMBER, 235), width=6)
    return Image.alpha_composite(img, overlay)


def make_long_preview(
    video_path,
    out_jpg,
    title: str,
    channel: str = "",
    minutes: float = 0.0,
    duration_sec: float = 0.0,
    at_sec: Optional[float] = None,
    log: LogFn = None,
    avoid_ranges: Optional[Sequence[Tuple[float, float]]] = None,
    cover_title: Optional[str] = None,
    reaction_times: Optional[Sequence[float]] = None,
    variant: int = 0,
    use_theme_art: bool = True,
    theme_game: str = "",
    theme_title: str = "",
) -> bool:
    """Создаёт YouTube-обложку 1280×720: короткий заголовок, удачный кадр и стример."""
    try:
        from PIL import Image, ImageDraw
    except Exception as e:  # noqa: BLE001
        _log(log, f"Pillow не установлен — превью не создано ({e}). Запустите install.bat", "warn")
        return False
    if not ffmpeg_exe():
        return False

    out_path = Path(out_jpg)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temp_files: List[Path] = []
    try:
        if cover_title and str(cover_title).strip():
            clean_title = _cover_headline(str(cover_title), channel, 38)
            if len(clean_title) > 32 or len(clean_title.split()) > 5:
                clean_title = _short_cover_title(clean_title, channel, max_words=4, max_chars=30)
        else:
            clean_title = _short_cover_title(title, channel, max_words=4, max_chars=30)
        theme_path = None
        if use_theme_art and (theme_game or theme_title or clean_title):
            try:
                from . import cover_themes
                theme_path = cover_themes.find_theme_image(
                    theme_game, theme_title or clean_title, log=log,
                )
            except Exception as e:  # noqa: BLE001
                _log(log, f"Превью: тематический фон не найден ({e})", "debug")
                theme_path = None
        times = _candidate_times(duration_sec, at_sec, reaction_times=reaction_times)
        candidates: List[dict] = []
        for idx, t in enumerate(times):
            frame_path = out_path.with_name(f"{out_path.stem}_f{idx}.jpg")
            temp_files.append(frame_path)
            if not _extract_frame(video_path, frame_path, t):
                continue
            try:
                raw = Image.open(frame_path)
                raw.load()
                raw = raw.convert("RGB").resize((W, H))
            except Exception:  # noqa: BLE001
                continue
            raw = _strip_browser_chrome(raw)
            chat_region = _detect_chat_region(raw)
            prepared = _prepare_frame(raw, chat_region)
            bg_score = float(_interest_score(prepared))
            face = _pick_corner_face(prepared)
            expression = _expression_score(prepared, face=face)
            face_area = (float(face[2]) * float(face[3])) if face else 0.0
            face_score = (
                55.0 * float(expression.get("score") or 0.0)
                + (25.0 if face else 0.0)
                + min(30.0, face_area / 900.0)
            )
            chrome_factor = _chrome_penalty(prepared)
            if chrome_factor < 1.0:
                bg_score *= chrome_factor
                _log(log, f"Превью: кадр {float(t):.1f} с похож на окно браузера — штраф", "debug")
            if avoid_ranges and any(float(a) - 1.0 <= float(t) <= float(b) + 1.0 for a, b in avoid_ranges if float(b) >= float(a)):
                bg_score *= 0.05
                _log(log, f"Превью: кадр {float(t):.1f} с приходится на донат-алерт — штраф", "debug")
            alert = _detect_alert_overlay(prepared)
            if alert["score"] > 0.30:
                # Мягкий штраф: иначе яркий HUD игры ошибочно отбрасывает все лучшие кадры.
                bg_score *= max(0.15, 1.0 - max(0.0, float(alert["score"]) - 0.25) * 0.60)
                _log(
                    log,
                    f"Превью: на кадре {float(t):.1f} с найдена яркая плашка (похоже на донат-алерт, "
                    f"оценка {alert['score']:.2f}) — умеренный штраф",
                    "debug",
                )
            if _is_plain_frame(prepared):
                bg_score *= 0.35
            try:
                from PIL import ImageStat as _IS
                _lum = float(_IS.Stat(prepared.convert("L")).mean[0])
                _sat = float(_IS.Stat(prepared.convert("HSV")).mean[1])
                if _sat < 30.0:
                    bg_score *= 0.72  # белые документы/таблицы как фон выглядят бедно
                if _lum > 165.0:
                    bg_score *= 0.84
            except Exception:
                pass
            doc_ratio = _document_like_ratio(prepared)
            if doc_ratio > 0.16:
                bg_score *= max(0.30, 1.0 - doc_ratio * 1.25)
            candidates.append({
                "time": float(t),
                "img": prepared,
                "score": bg_score + face_score,
                "bg_score": bg_score,
                "face_score": face_score,
                "chat": chat_region,
                "alert": alert,
                "expression": expression,
                "face": face,
            })
        if not candidates:
            _log(log, "Превью: не удалось взять кадр из видео", "warn")
            return False
        candidates.sort(key=lambda c: -c["score"])
        # Лицо/эмоцию и фон выбираем раздельно: стример может быть выразительнее
        # в одном кадре, а интересный фон (без вебкамеры и плашек) — в другом.
        bg_ranked = sorted(candidates, key=lambda c: (-float(c.get("bg_score") or 0.0), float(c["time"])))
        bg_best = bg_ranked[min(max(0, int(variant or 0)), len(bg_ranked) - 1)]
        face_order = sorted(
            candidates,
            key=lambda c: (-float(c.get("face_score") or 0.0), -float(c.get("bg_score") or 0.0)),
        )
        cutout_img = None
        best_cut_rank = -1.0
        best_webcam_rect = None
        face_best = None
        for cand in face_order[:5]:
            cand_face = cand.get("face") or _pick_corner_face(cand["img"])
            if not cand_face:
                continue
            try:
                res = _extract_streamer_cutout(cand["img"], log=log, face=cand_face)
            except Exception as e:  # noqa: BLE001
                _log(log, f"Превью: вырезка стримера не удалась ({e})", "debug")
                res = None
            if res is None:
                continue
            cut, webcam_rect = res
            area = cut.width * cut.height
            # Крупная чёткая вырезка важнее миллиметровой разницы в «эмоции».
            rank = float(cand.get("face_score") or 0.0) + min(80.0, area / 2500.0)
            if rank > best_cut_rank:
                best_cut_rank = rank
                cutout_img = cut
                best_webcam_rect = webcam_rect
                face_best = cand
                face_best["face"] = cand_face
        if face_best is None:
            face_best = next((c for c in face_order if c.get("face") or _pick_corner_face(c["img"])), face_order[0])
            face_best["face"] = face_best.get("face") or _pick_corner_face(face_best["img"])
        best = bg_best
        chat = best.get("chat")
        chat_txt = f", чат срезан: {chat[0]} {chat[1] * 100:.0f}%" if chat else ""
        alert_best = best.get("alert") or {}
        expr_best = face_best.get("expression") or {}
        alert_txt = f", алертов на кадре: {len(alert_best.get('boxes') or [])}" if float(alert_best.get("score") or 0) > 0.15 else ""
        expr_txt = f", реакция {float(expr_best.get('score') or 0):.2f}" if float(expr_best.get("score") or 0) > 0 else ""
        _log(
            log,
            f"Превью: фон — кадр {best['time']:.1f} с (интерес {float(best.get('bg_score') or 0):.1f}), "
            f"стример — кадр {face_best['time']:.1f} с{expr_txt}{chat_txt}{alert_txt}",
        )
        _log(log, f"Превью: заголовок обложки — «{clean_title}»")

        source_frame = best["img"]
        face_frame = face_best["img"]
        best_face = best.get("face") or _pick_corner_face(source_frame)
        face_face = face_best.get("face") or _pick_corner_face(face_frame)
        base_frame = source_frame
        if alert_best and alert_best.get("boxes") and float(alert_best.get("score") or 0) > 0.15:
            try:
                base_frame = _remove_alert_overlay(base_frame, alert_best)
                _log(log, f"Превью: донат-плашка убрана с кадра ({len(alert_best.get('boxes') or [])} обл.)")
            except Exception as e:  # noqa: BLE001
                _log(log, f"Превью: не удалось убрать плашку ({e})", "debug")

        portrait = None
        if cutout_img is None and face_face is not None:
            try:
                portrait = _make_portrait_card(face_frame, face_face)
            except Exception as e:  # noqa: BLE001
                _log(log, f"Превью: портрет стримера не создан ({e})", "debug")
                portrait = None

        plain_bg = _is_plain_frame(base_frame)
        if plain_bg:
            graded = _brand_backdrop()
        else:
            # Если вебкамера оказалась слева, кадр перекашивается вправо; правую
            # вебкамеру закроет дизайнерская панель, поэтому фон не уродуем.
            if best_face is not None:
                try:
                    fx = float(best_face[0]) + float(best_face[2]) / 2.0
                    if fx < W * 0.50:
                        candidate_frame = _reframe_avoiding_webcam(base_frame, best_face)
                        if candidate_frame is not base_frame:
                            base_frame = candidate_frame
                            _log(log, "Превью: фон перекадрирован от левой веб-камеры")
                except Exception as e:  # noqa: BLE001
                    _log(log, f"Превью: не удалось перекадрировать фон ({e})", "debug")
            graded = _apply_color_grade(base_frame)
        theme_accent = _theme_accent(clean_title)
        theme_img = None
        if theme_path is not None:
            try:
                from PIL import ImageEnhance
                theme_img = Image.open(theme_path).convert("RGB").resize((W, H), Image.LANCZOS)
                theme_img = ImageEnhance.Color(theme_img).enhance(1.15)
                # Тематическая картинка остаётся атмосферным фоном и не мешает тексту/стримеру.
                graded = Image.blend(graded, theme_img, 0.24)
                _log(log, f"Превью: тематический фон — {Path(theme_path).name}")
            except Exception as e:  # noqa: BLE001
                _log(log, f"Превью: тематический фон не применён ({e})", "debug")
                theme_img = None
        img = _compose_right_panel(
            graded.convert("RGBA"), graded, accent=theme_accent, texture_source=theme_img,
        )
        img = _darken_left(img)
        img = _darken_bottom(img)

        sticker = None
        if cutout_img is not None:
            try:
                sticker = _make_streamer_sticker(cutout_img, accent=theme_accent, max_height=660.0, max_width=620.0)
            except Exception as e:  # noqa: BLE001
                _log(log, f"Превью: стикер стримера не создан ({e})", "debug")
                sticker = None
            else:
                _log(log, f"Превью: стример вырезан из фона ({cutout_img.width}×{cutout_img.height})")
        character = sticker if sticker is not None else portrait
        if character is not None:
            sx = W - character.width - (4 if sticker is not None else 8)
            sy = H - character.height + 12
            _paste_rgba(img, character, sx, max(0, sy))

        font_path = _find_font(_TITLE_FONT_FILES)
        title_width = 770 if character is not None else W - 120
        layout = _draw_text_block(
            img, clean_title, font_path,
            max_width=title_width, max_height=390,
            max_lines=3, max_size=126, align="left", left_margin=44,
        )
        if character is not None:
            _log(log, "Превью: композиция — яркий фон, крупный стример справа, заголовок слева")

        # Внешнюю жёлтую рамку убираем: современные превью чище без «рамки стикера».
        img.convert("RGB").save(out_path, "JPEG", quality=94, optimize=True)
        return out_path.is_file()
    except Exception as e:  # noqa: BLE001
        _log(log, f"Не удалось создать превью: {e}", "warn")
        return False
    finally:
        for p in temp_files:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
