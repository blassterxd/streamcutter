# -*- coding: utf-8 -*-
"""Настройки и пути приложения StreamCutter."""
from __future__ import annotations

import json
import os
import shutil
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SETTINGS_PATH = ROOT / "settings.json"
DATA_DIR = ROOT / "data"
OUTPUT_DIR = ROOT / "output"
CACHE_DIR = DATA_DIR / "cache"
HISTORY_DIR = DATA_DIR / "history"
HISTORY_PATH = HISTORY_DIR / "history.json"
MODELS_DIR = ROOT / "models"
TEMPLATES_DIR = ROOT / "templates"
STATIC_DIR = ROOT / "static"
TOOLS_DIR = ROOT / "tools"
FFMPEG_DIR = TOOLS_DIR / "ffmpeg"

# Веса рейтинга моментов (используются chat_analyzer)
DEFAULTS = {
    "twitch_channel": "",
    # Сколько и каких клипов делать
    "clip_count": 5,
    "clip_min_sec": 25,
    "clip_max_sec": 55,
    "analysis_hours": 0,          # 0 = анализировать весь VOD
    "max_messages": 60000,        # предохранитель при загрузке чата
    # Цензура мата
    "censor_enabled": True,
    "censor_mode": "mute",        # mute (тишина, по умолчанию) | beep
    "censor_extra_words": "",
    # Распознавание речи
    "stt_model": "small",         # tiny | base | small | medium | large-v3
    "stt_language": "ru",         # ru | auto | en | uk | ...
    "stt_hotwords": "",            # ники, сленг, названия игр — подсказка для распознавания
    # Автомонтаж
    "cut_pauses": True,
    "pause_min_sec": 1.6,
    "donation_mode": "cut",       # cut | keep | separate
    "donation_keep_interesting": True,  # в режиме cut оставлять супер-интересные донаты с хорошим ответом
    # Формат
    "format": "source",           # source | vertical
    "vertical_mode": "blur",      # blur | crop
    "max_height": 1080,
    # Генерация названий (OpenAI-совместимый API)
    "llm_enabled": True,
    "llm_autodetect": True,       # искать локальные Ollama / LM Studio автоматически
    "llm_base_url": "https://api.openai.com/v1",
    "llm_api_key": "",
    "llm_model": "gpt-4o-mini",
    "llm_timeout": 30,            # таймаут запроса к LLM, сек (5–180)
    "llm_cache": True,            # кэшировать ответы LLM по одинаковому запросу
    "audio_prescan": True,        # анализировать громкость/реакции до выбора моментов
    "audio_prescan_max_minutes": 180,  # не сканировать звук у VOD длиннее, мин
    "cover_variants": True,       # сохранять 3 варианта обложки для выбора/A-B
    # Ускорение на видеокарте
    "stt_device": "auto",         # auto | gpu (Vulkan) | cpu (faster-whisper)
    "encoder": "auto",            # auto | gpu (AMF/NVENC/QSV) | cpu (libx264)
    # Автосубтитры
    "subtitles_enabled": True,
    "subtitles_style": "calm",    # calm | bold | highlight | pop
    "shorts_subtitles_style": "pop",  # pop | calm | bold | highlight
    "make_shorts": True,
    "shorts_auto_crop": True,     # авто-кадрирование 9:16 по лицу/активному окну
    "subtitles_font": "Segoe UI",
    "chapters_ai": True,          # осмысленные названия глав (LLM/ключевые слова)
    "long_cleanup": True,         # резать рекламу, длинные паузы и «воду» внутри длинных
    "long_zoom": True,            # лёгкий акцентный зум на реакциях в длинных
    "reaction_zoom": False,       # экспериментальный авто-зум на реакциях (Shorts и клипы)
    "vod_cache_limit_gb": 5.0,    # авто-лимит кэша скачанных фрагментов VOD (0 = без лимита)
    "export_keep_days": 14.0,     # старые папки output/export удаляются при очистке
    "cover_avoid_alerts": True,   # обходить чужие донат-алерты на обложках
    "cover_theme_images": True,   # добавлять тематические фоновые картинки (CC0/PD, Openverse) на обложки
    # Длинные видео (истории/реакции): 0 = авто по активности чата (3–60 мин)
    "long_minutes": 0,
    # Сколько длинных роликов делать: 0 = авто (до 5 сильных независимых окон)
    "long_count": 0,
}

_LOCK = threading.RLock()
_cache = None


def _as_bool(value, default):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "да", "вкл")
    return default


def _as_int(value, default, lo, hi):
    try:
        return max(lo, min(hi, int(float(value))))
    except (TypeError, ValueError):
        return default


def _as_float(value, default, lo, hi):
    try:
        return max(lo, min(hi, float(value)))
    except (TypeError, ValueError):
        return default


def _as_choice(value, default, choices):
    if isinstance(value, str):
        v = value.strip().lower()
        if v in choices:
            return v
    return default


def normalize_settings(raw: dict) -> dict:
    """Приводит словарь настроек к корректному виду (значения + типы)."""
    src = raw if isinstance(raw, dict) else {}
    s = dict(DEFAULTS)
    for key in DEFAULTS:
        if key in src:
            s[key] = src[key]

    s["twitch_channel"] = str(s.get("twitch_channel") or "").strip().lstrip("@").strip("/")

    s["clip_count"] = _as_int(s["clip_count"], DEFAULTS["clip_count"], 1, 12)
    s["clip_min_sec"] = _as_int(s["clip_min_sec"], DEFAULTS["clip_min_sec"], 10, 90)
    s["clip_max_sec"] = _as_int(s["clip_max_sec"], DEFAULTS["clip_max_sec"], 15, 120)
    if s["clip_max_sec"] < s["clip_min_sec"] + 5:
        s["clip_max_sec"] = s["clip_min_sec"] + 5
        if s["clip_max_sec"] > 120:
            s["clip_max_sec"] = 120
            s["clip_min_sec"] = min(s["clip_min_sec"], 115)
    s["analysis_hours"] = _as_float(s["analysis_hours"], DEFAULTS["analysis_hours"], 0, 48)
    s["max_messages"] = _as_int(s["max_messages"], DEFAULTS["max_messages"], 500, 200000)

    s["censor_enabled"] = _as_bool(s["censor_enabled"], DEFAULTS["censor_enabled"])
    s["censor_mode"] = _as_choice(s["censor_mode"], DEFAULTS["censor_mode"], ("beep", "mute"))
    s["censor_extra_words"] = str(s.get("censor_extra_words") or "")[:4000]

    model = str(s.get("stt_model") or "small").strip()
    if len(model) > 60:
        model = "small"
    s["stt_model"] = model or "small"
    lang = str(s.get("stt_language") or "ru").strip().lower()[:10]
    s["stt_language"] = lang or "ru"
    s["stt_hotwords"] = str(s.get("stt_hotwords") or "").strip()[:800]

    s["cut_pauses"] = _as_bool(s["cut_pauses"], DEFAULTS["cut_pauses"])
    s["pause_min_sec"] = _as_float(s["pause_min_sec"], DEFAULTS["pause_min_sec"], 0.6, 6.0)
    s["donation_mode"] = _as_choice(s["donation_mode"], DEFAULTS["donation_mode"], ("cut", "keep", "separate"))
    s["donation_keep_interesting"] = _as_bool(
        s["donation_keep_interesting"], DEFAULTS["donation_keep_interesting"]
    )

    s["format"] = _as_choice(s["format"], DEFAULTS["format"], ("source", "vertical"))
    s["vertical_mode"] = _as_choice(s["vertical_mode"], DEFAULTS["vertical_mode"], ("blur", "crop"))
    s["max_height"] = _as_int(s["max_height"], DEFAULTS["max_height"], 360, 2160)

    s["llm_enabled"] = _as_bool(s["llm_enabled"], DEFAULTS["llm_enabled"])
    s["llm_autodetect"] = _as_bool(s.get("llm_autodetect", DEFAULTS["llm_autodetect"]), DEFAULTS["llm_autodetect"])
    base = str(s.get("llm_base_url") or DEFAULTS["llm_base_url"]).strip().rstrip("/")
    s["llm_base_url"] = base[:300]
    s["llm_api_key"] = str(s.get("llm_api_key") or "").strip()[:400]
    s["llm_model"] = str(s.get("llm_model") or DEFAULTS["llm_model"]).strip()[:120] or DEFAULTS["llm_model"]
    s["llm_timeout"] = _as_float(s.get("llm_timeout", DEFAULTS["llm_timeout"]), DEFAULTS["llm_timeout"], 5.0, 180.0)
    s["llm_cache"] = _as_bool(s.get("llm_cache", DEFAULTS["llm_cache"]), DEFAULTS["llm_cache"])
    s["audio_prescan"] = _as_bool(s.get("audio_prescan", DEFAULTS["audio_prescan"]), DEFAULTS["audio_prescan"])
    s["audio_prescan_max_minutes"] = _as_int(
        s.get("audio_prescan_max_minutes", DEFAULTS["audio_prescan_max_minutes"]),
        DEFAULTS["audio_prescan_max_minutes"], 1, 480,
    )
    s["cover_variants"] = _as_bool(s.get("cover_variants", DEFAULTS["cover_variants"]), DEFAULTS["cover_variants"])

    s["stt_device"] = _as_choice(s["stt_device"], DEFAULTS["stt_device"], ("auto", "gpu", "cpu"))
    s["encoder"] = _as_choice(s["encoder"], DEFAULTS["encoder"], ("auto", "gpu", "cpu"))
    s["subtitles_enabled"] = _as_bool(s["subtitles_enabled"], DEFAULTS["subtitles_enabled"])
    s["subtitles_style"] = _as_choice(s.get("subtitles_style"), DEFAULTS["subtitles_style"], ("calm", "bold", "highlight", "pop"))
    s["shorts_subtitles_style"] = _as_choice(
        s.get("shorts_subtitles_style"), DEFAULTS["shorts_subtitles_style"],
        ("pop", "calm", "bold", "highlight"),
    )
    s["make_shorts"] = _as_bool(s.get("make_shorts", DEFAULTS["make_shorts"]), DEFAULTS["make_shorts"])
    s["shorts_auto_crop"] = _as_bool(s.get("shorts_auto_crop", DEFAULTS["shorts_auto_crop"]), DEFAULTS["shorts_auto_crop"])
    s["chapters_ai"] = _as_bool(s.get("chapters_ai", DEFAULTS["chapters_ai"]), DEFAULTS["chapters_ai"])
    s["long_cleanup"] = _as_bool(s.get("long_cleanup", DEFAULTS["long_cleanup"]), DEFAULTS["long_cleanup"])
    s["long_zoom"] = _as_bool(s.get("long_zoom", DEFAULTS["long_zoom"]), DEFAULTS["long_zoom"])
    s["reaction_zoom"] = _as_bool(s.get("reaction_zoom", DEFAULTS["reaction_zoom"]), DEFAULTS["reaction_zoom"])
    s["vod_cache_limit_gb"] = _as_float(
        s.get("vod_cache_limit_gb", DEFAULTS["vod_cache_limit_gb"]),
        DEFAULTS["vod_cache_limit_gb"], 0.0, 200.0,
    )
    s["export_keep_days"] = _as_float(
        s.get("export_keep_days", DEFAULTS["export_keep_days"]),
        DEFAULTS["export_keep_days"], 0.0, 365.0,
    )
    s["cover_avoid_alerts"] = _as_bool(s.get("cover_avoid_alerts", DEFAULTS["cover_avoid_alerts"]), DEFAULTS["cover_avoid_alerts"])
    s["cover_theme_images"] = _as_bool(s.get("cover_theme_images", DEFAULTS["cover_theme_images"]), DEFAULTS["cover_theme_images"])
    font = str(s.get("subtitles_font") or DEFAULTS["subtitles_font"]).strip()[:40]
    s["subtitles_font"] = font or DEFAULTS["subtitles_font"]
    long_minutes = _as_int(s["long_minutes"], DEFAULTS["long_minutes"], 0, 90)
    if 0 < long_minutes < 8:
        long_minutes = 8  # длинные ролики — минимум 8 минут
    s["long_minutes"] = long_minutes
    s["long_count"] = _as_int(s["long_count"], DEFAULTS["long_count"], 0, 12)
    return s


def load_settings(force: bool = False) -> dict:
    """Читает settings.json (создаёт файл при первом запуске)."""
    global _cache
    with _LOCK:
        if _cache is not None and not force:
            return dict(_cache)
        raw = {}
        if SETTINGS_PATH.exists():
            try:
                raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            except Exception:
                raw = {}
        s = normalize_settings(raw)
        _cache = dict(s)
        try:
            if not SETTINGS_PATH.exists():
                SETTINGS_PATH.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
        ensure_dirs()
        return dict(s)


def save_settings(new_settings: dict) -> dict:
    """Объединяет новые значения с текущими, сохраняет и возвращает результат."""
    global _cache
    with _LOCK:
        current = load_settings()
        merged = dict(current)
        if isinstance(new_settings, dict):
            for key in DEFAULTS:
                if key in new_settings:
                    merged[key] = new_settings[key]
        s = normalize_settings(merged)
        SETTINGS_PATH.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
        _cache = dict(s)
        return dict(s)


def ensure_dirs() -> None:
    for d in (DATA_DIR, OUTPUT_DIR, CACHE_DIR, HISTORY_DIR, MODELS_DIR, TOOLS_DIR):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass


def ffmpeg_exe() -> str:
    """Путь к ffmpeg.exe (или пустая строка, если не найден)."""
    for candidate in (
        os.environ.get("STREAMCUTTER_FFMPEG", ""),
        os.environ.get("FFMPEG_PATH", ""),
        str(FFMPEG_DIR / "ffmpeg.exe"),
        str(FFMPEG_DIR / "bin" / "ffmpeg.exe"),
    ):
        if candidate and Path(candidate).is_file():
            return str(Path(candidate))
    found = shutil.which("ffmpeg")
    return found or ""


def ffprobe_exe() -> str:
    """Путь к ffprobe.exe (или пустая строка)."""
    for candidate in (
        os.environ.get("STREAMCUTTER_FFPROBE", ""),
        str(FFMPEG_DIR / "ffprobe.exe"),
        str(FFMPEG_DIR / "bin" / "ffprobe.exe"),
    ):
        if candidate and Path(candidate).is_file():
            return str(Path(candidate))
    found = shutil.which("ffprobe")
    return found or ""


def ffmpeg_dir() -> str:
    exe = ffmpeg_exe()
    if exe:
        return str(Path(exe).parent)
    return str(FFMPEG_DIR)
