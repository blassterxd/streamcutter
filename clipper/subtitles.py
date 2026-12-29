# -*- coding: utf-8 -*-
"""Автосубтитры: генерация ASS-файла со спокойным стилем по пословным таймкодам.

Стиль «Calm»: тёплый светлый текст без капса, мягкая тёмная обводка и тень,
лёгкое появление/исчезновение (fad), без прыжков и караоке. Субтитры
вжигаются в видео через ffmpeg-фильтр ass (libass).
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

_NOISE_RE = re.compile(r"^[\[\(\{<].*[\]\)\}>]$")
_HAS_TEXT_RE = re.compile(r"[0-9A-Za-zА-Яа-яЁё]")
_WORD_RE = re.compile(r"\s+")


# ---------------------------------------------------------------------------
# Таймлайн
# ---------------------------------------------------------------------------
def remap_words(words: Sequence[dict], keep_ranges: Sequence[Tuple[float, float]]) -> List[dict]:
    """Переносит слова из исходного таймлайна в таймлайн после склейки keep_ranges."""
    mapped: List[dict] = []
    offset = 0.0
    for ks, ke in keep_ranges or []:
        ks = float(ks)
        ke = float(ke)
        if ke <= ks:
            continue
        for w in words or []:
            try:
                ws = float(w.get("start", 0.0))
                we = float(w.get("end", ws))
            except (TypeError, ValueError):
                continue
            text = str(w.get("word") or "").strip()
            if not text or we <= ks or ws >= ke:
                continue
            a = max(ws, ks)
            b = min(we, ke)
            if b - a < 0.02:
                continue
            mapped.append({"start": offset + (a - ks), "end": offset + (b - ks), "word": text})
        offset += ke - ks
    mapped.sort(key=lambda item: item["start"])
    return mapped


def clean_word(text: str) -> str:
    """Убирает служебный шум whisper.cpp вроде [Музыка], [BLANK_AUDIO], ♪."""
    t = _WORD_RE.sub(" ", (text or "").strip())
    if not t:
        return ""
    if _NOISE_RE.match(t):
        return ""
    if not _HAS_TEXT_RE.search(t):
        return ""
    return t


# ---------------------------------------------------------------------------
# Группировка слов в реплики
# ---------------------------------------------------------------------------
def build_cues(
    words: Sequence[dict],
    max_line_chars: int = 52,
    max_words: int = 8,
    max_dur: float = 4.8,
    gap_break: float = 1.0,
    lead: float = 0.05,
    hold: float = 0.30,
    min_dur: float = 0.7,
) -> List[dict]:
    """Собирает слова в короткие реплики (1–2 строки), не пересекающиеся по времени."""
    cue_char_limit = max_line_chars * 2 - 4
    raw: List[dict] = []
    cur: Optional[dict] = None
    for w in words or []:
        text = clean_word(str(w.get("word") or ""))
        if not text:
            continue
        try:
            ws = float(w.get("start", 0.0))
            we = max(ws, float(w.get("end", ws)))
        except (TypeError, ValueError):
            continue
        if cur is not None:
            gap = ws - cur["end"]
            prospective = len(cur["text"]) + 1 + len(text)
            too_long = prospective > cue_char_limit
            too_many = cur["n"] >= max_words
            too_dur = (we - cur["start"]) > max_dur
            if gap > gap_break or too_long or too_many or too_dur:
                raw.append(cur)
                cur = None
        if cur is None:
            cur = {"start": ws, "end": we, "text": text, "n": 1, "words": [{"start": ws, "end": we, "text": text}]}
        else:
            cur["end"] = max(cur["end"], we)
            cur["text"] = cur["text"] + " " + text
            cur["n"] += 1
            cur["words"].append({"start": ws, "end": we, "text": text})
    if cur is not None:
        raw.append(cur)

    cues: List[dict] = []
    for i, c in enumerate(raw):
        start = max(0.0, c["start"] - lead)
        next_start = max(0.0, raw[i + 1]["start"] - lead) if i + 1 < len(raw) else None
        end = max(c["end"] + hold, start + min_dur)
        if next_start is not None and end > next_start - 0.03:
            end = max(start + 0.25, next_start - 0.03)
        if end <= start + 0.05:
            end = start + 0.3
        cues.append({"start": start, "end": end, "text": c["text"], "words": list(c.get("words") or [])})
    return cues


def wrap_cue_text(text: str, max_line_chars: int) -> str:
    """Аккуратно делит длинную реплику на две сбалансированные строки (ASS '\\N')."""
    text = _WORD_RE.sub(" ", (text or "").strip())
    if len(text) <= max_line_chars:
        return text
    parts = text.split(" ")
    if len(parts) < 2:
        return text
    best = None
    for i in range(1, len(parts)):
        left = " ".join(parts[:i])
        right = " ".join(parts[i:])
        score = max(len(left), len(right))
        balance = abs(len(left) - len(right))
        if best is None or (score, balance) < (best[0], best[1]):
            best = (score, balance, left, right)
    if best is None:
        return text
    return best[2] + r"\N" + best[3]


# ---------------------------------------------------------------------------
# ASS
# ---------------------------------------------------------------------------
def _ass_time(seconds: float) -> str:
    t = max(0.0, float(seconds))
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t - h * 3600 - m * 60
    return f"{h}:{m:02d}:{s:05.2f}"


def build_ass(
    cues: Sequence[dict],
    width: int = 1920,
    height: int = 1080,
    font: str = "Segoe UI",
    vertical: bool = False,
    style: str = "calm",
) -> str:
    """ASS-файл субтитров: calm, bold, highlight и pop (короткие анимированные фразы для Shorts)."""
    width = int(width or (1080 if vertical else 1920))
    height = int(height or (1920 if vertical else 1080))
    style = str(style or "calm").lower()
    if style not in ("calm", "bold", "highlight", "pop"):
        style = "calm"
    if vertical:
        fontsize = max(34, int(round(width * 0.052)))        # 1080 → 56
        margin_v = int(round(height * 0.172))                # 1920 → 330 (на размытом фоне)
        margin_lr = int(round(width * 0.065))                # 1080 → 70
        outline = round(max(2.2, fontsize * 0.055), 1)       # ≈3.1
        shadow = round(max(1.2, fontsize * 0.03), 1)         # ≈1.7
        max_line = 30
    else:
        fontsize = max(26, int(round(height * 0.048)))       # 1080 → 52
        margin_v = int(round(height * 0.068))                # 1080 → 73
        margin_lr = max(60, int(round(width * 0.10)))        # 1920 → 192
        outline = round(max(2.0, fontsize * 0.05), 1)        # ≈2.6
        shadow = round(max(1.0, fontsize * 0.028), 1)        # ≈1.5
        max_line = 52

    if style in ("bold", "highlight", "pop"):
        if vertical:
            fontsize = max(54, int(round(width * 0.074)))    # 1080 → 80
            margin_v = int(round(height * 0.195))
            margin_lr = int(round(width * 0.045))
            outline = round(max(5.0, fontsize * 0.11), 1)
            shadow = 2.2
            max_line = 22
        else:
            fontsize = max(42, int(round(height * 0.060)))
            margin_v = int(round(height * 0.08))
            margin_lr = max(40, int(round(width * 0.06)))
            outline = round(max(4.0, fontsize * 0.09), 1)
            shadow = 2.0
            max_line = 38

    if style == "pop":
        if vertical:
            fontsize = max(60, int(round(width * 0.087)))    # 1080 → 94
            margin_v = int(round(height * 0.18))
            margin_lr = int(round(width * 0.04))
            outline = round(max(5.5, fontsize * 0.095), 1)
            shadow = 2.0
            max_line = 16
        else:
            fontsize = max(46, int(round(height * 0.068)))   # 1080 → 73
            margin_v = int(round(height * 0.085))
            margin_lr = max(36, int(round(width * 0.05)))
            outline = round(max(4.5, fontsize * 0.08), 1)
            shadow = 2.0
            max_line = 26

    # Цвета ASS: &HAABBGGRR (alpha 00 — непрозрачно, FF — прозрачно)
    if style in ("bold", "highlight", "pop"):
        primary = "&H00FFFFFF"
        outline_col = "&H00000000"
        back_col = "&H80000000"
        bold_flag = 1
        style_name = {"highlight": "Highlight", "pop": "Pop"}.get(style, "Bold")
        spacing = 1.0
    else:
        primary = "&H00E4EDF1"        # тёплый молочно-белый (#F1EDE4)
        outline_col = "&H55101214"    # мягкая тёмная обводка (67% непрозрачности)
        back_col = "&H78101214"       # мягкая тень
        bold_flag = 0
        style_name = "Calm"
        spacing = 0.4
    font_name = (font or "Segoe UI").replace(",", " ").strip() or "Segoe UI"

    header = (
        "[Script Info]\n"
        "Title: StreamCutter subtitles\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {width}\n"
        f"PlayResY: {height}\n"
        "WrapStyle: 0\n"
        "ScaledBorderAndShadow: yes\n"
        "YCbCr Matrix: TV.709\n"
        "\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: {style_name},{font_name},{fontsize},{primary},{primary},{outline_col},{back_col},"
        f"{bold_flag},0,0,0,100,100,{spacing},0,1,{outline},{shadow},2,{margin_lr},{margin_lr},{margin_v},1\n"
        "\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines: List[str] = []
    for cue in cues or []:
        raw_text = cue.get("text") or ""
        if style == "pop":
            cue_words = list(cue.get("words") or [])
            if not cue_words:
                continue
            display_words = [str(w.get("text") or "").upper() for w in cue_words]
            cue_start = float(cue.get("start", 0.0))
            cue_end = float(cue.get("end", cue_start))
            cx = width // 2
            base_y = height - margin_v
            slide = max(18, int(round(fontsize * 0.28)))
            for wi, w in enumerate(cue_words):
                start = max(cue_start, float(w.get("start", cue_start)))
                if wi + 1 < len(cue_words):
                    end = max(start + 0.08, float(cue_words[wi + 1].get("start", start)))
                else:
                    end = max(start + 0.15, cue_end)
                visible = []
                for ti in range(wi + 1):
                    safe = display_words[ti].replace("{", "(").replace("}", ")")
                    if ti == wi:
                        visible.append(
                            "{\\c&H0000D7FF&\\fscx112\\fscy112"
                            "\\t(0,110,\\fscx100\\fscy100)}" + safe
                            + "{\\c&H00FFFFFF&\\fscx100\\fscy100}"
                        )
                    else:
                        visible.append(safe)
                prefix = ""
                if wi == 0:
                    prefix = (
                        f"{{\\an2\\move({cx},{base_y + slide},{cx},{base_y},0,130)"
                        f"\\fscx86\\fscy86\\t(0,130,\\fscx107\\fscy107)"
                        f"\\t(130,230,\\fscx100\\fscy100)}}"
                    )
                lines.append(
                    f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},{style_name},,0,0,0,,{prefix}{' '.join(visible)}\n"
                )
            continue
        if style == "highlight":
            cue_words = list(cue.get("words") or [])
            if not cue_words:
                continue
            display_words = [str(w.get("text") or "").upper() for w in cue_words]
            for wi, w in enumerate(cue_words):
                start = max(float(cue.get("start", 0.0)), float(w.get("start", cue.get("start", 0.0))))
                if wi + 1 < len(cue_words):
                    end = max(start + 0.08, float(cue_words[wi + 1].get("start", start)))
                else:
                    end = max(start + 0.15, float(cue.get("end", start)))
                tokens = []
                for ti, tok in enumerate(display_words):
                    safe = tok.replace("{", "(").replace("}", ")")
                    if ti == wi:
                        tokens.append(
                            "{\\c&H0066D1FF&\\fscx112\\fscy112"
                            "\\t(0,110,\\fscx100\\fscy100)}" + safe
                            + "{\\c&H00FFFFFF&\\fscx100\\fscy100}"
                        )
                    else:
                        tokens.append(safe)
                lines.append(
                    f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},{style_name},,0,0,0,,{' '.join(tokens)}\n"
                )
            continue
        text = wrap_cue_text(raw_text.upper() if style == "bold" else raw_text, max_line)
        if not text:
            continue
        text = text.replace("{", "(").replace("}", ")")
        lines.append(
            f"Dialogue: 0,{_ass_time(cue['start'])},{_ass_time(cue['end'])},{style_name},,0,0,0,,{{\\fad(140,140)}}{text}\n"
        )
    return header + "".join(lines)


def write_subtitle_file(
    path,
    words: Sequence[dict],
    keep_ranges: Sequence[Tuple[float, float]],
    pf=None,
    mask: bool = False,
    width: int = 1920,
    height: int = 1080,
    font: str = "Segoe UI",
    vertical: bool = False,
    style: str = "calm",
) -> Optional[Dict[str, object]]:
    """Создаёт ASS-файл субтитров. Возвращает {"path", "cues"} или None, если слов нет."""
    mapped = remap_words(words, keep_ranges)
    if not mapped:
        return None
    prepared: List[dict] = []
    for w in mapped:
        text = clean_word(w["word"])
        if not text:
            continue
        if mask and pf is not None:
            text = pf.mask(text)
        prepared.append({"start": w["start"], "end": w["end"], "word": text})
    if not prepared:
        return None
    style_name = str(style or "calm").lower()
    bold_style = style_name in ("bold", "highlight", "pop")
    if vertical:
        max_line = 22 if bold_style else 30
    else:
        max_line = 38 if bold_style else 52
    if style_name == "pop":
        max_line = 16 if vertical else 26
        cues = build_cues(
            prepared,
            max_line_chars=max_line,
            max_words=3 if vertical else 4,
            max_dur=2.8,
            gap_break=0.7,
            hold=0.20,
        )
    else:
        cues = build_cues(prepared, max_line_chars=max_line, max_words=6 if bold_style else 8)
    if not cues:
        return None
    content = build_ass(cues, width=width, height=height, font=font, vertical=vertical, style=style_name)
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(content, encoding="utf-8")
    return {"path": out_path, "cues": len(cues)}
