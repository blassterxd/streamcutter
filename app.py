# -*- coding: utf-8 -*-
"""StreamCutter — локальный веб-интерфейс для автонарезок со стримов Twitch."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import uuid
import webbrowser
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from flask import Flask, jsonify, render_template, request, send_from_directory

from clipper import __version__, editor, eval_selection, export as export_mod, feedback, local_llm, pipeline, stt, thumbnails, titles, watchlist
from clipper.config import (
    DATA_DIR,
    OUTPUT_DIR,
    ROOT,
    ensure_dirs,
    ffmpeg_exe,
    ffprobe_exe,
    load_settings,
    normalize_settings,
    save_settings,
)
from clipper.history import (
    cleanup_temp, delete_record_files, disk_stats, history_with_urls,
    load_trash, purge_trash, remove_history, rename_record_files, restore_trash,
    trash_record_files, trash_stats,
)
from clipper.jobs import manager
from clipper.profanity import ProfanityFilter
from clipper.twitch_gql import TwitchError, TwitchGQL, normalize_login

app = Flask(__name__, template_folder=str(ROOT / "templates"), static_folder=str(ROOT / "static"))
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024 * 1024  # локальные видеофайлы до 32 ГБ
try:
    app.json.ensure_ascii = False
except Exception:  # noqa: BLE001
    pass

_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _host_only(value: str) -> str:
    raw = str(value or "").strip().lower()
    if raw.startswith("["):
        return raw[1:].split("]", 1)[0]
    return raw.split(":", 1)[0]


@app.before_request
def _local_only_guard():
    """Не даёт открыть локальный API с чужого сайта (CSRF/DNS-rebinding)."""
    if _host_only(request.host) not in _LOCAL_HOSTS:
        return jsonify({"error": "Доступ разрешён только с локального компьютера (localhost)"}), 403
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        for header in ("Origin", "Referer"):
            value = request.headers.get(header) or ""
            if not value:
                continue
            try:
                other_host = (urlparse(value).hostname or "").lower()
            except Exception:
                other_host = ""
            if other_host not in _LOCAL_HOSTS:
                return jsonify({"error": "Запрос с другого сайта запрещён"}), 403
    return None

# Параметры, которые можно переопределить прямо в форме запуска
RUN_OVERRIDES = (
    "clip_count", "analysis_hours", "format", "vertical_mode", "censor_enabled",
    "censor_mode", "cut_pauses", "donation_mode", "max_height",
    "clip_min_sec", "clip_max_sec", "subtitles_enabled", "make_shorts",
    "long_minutes", "long_count", "donation_keep_interesting",
)


# ---------------------------------------------------------------------------
# Страницы и медиа
# ---------------------------------------------------------------------------
@app.get("/")
def index():
    return render_template("index.html", version=__version__)


@app.get("/api/ping")
def api_ping():
    return jsonify({"ok": True, "app": "StreamCutter", "version": __version__})


@app.get("/media/<path:rel_path>")
def media(rel_path: str):
    """Отдаёт готовые клипы и превью из папки output (с поддержкой перемотки)."""
    return send_from_directory(str(OUTPUT_DIR), rel_path, conditional=True)


# ---------------------------------------------------------------------------
# Настройки и окружение
# ---------------------------------------------------------------------------
@app.get("/api/settings")
def api_settings_get():
    return jsonify(load_settings())


@app.post("/api/settings")
def api_settings_post():
    data = request.get_json(silent=True) or {}
    try:
        saved = save_settings(data)
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"Не удалось сохранить настройки: {e}"}), 500
    return jsonify({"ok": True, "settings": saved})


@app.get("/api/check")
def api_check():
    settings = load_settings()
    ffmpeg = ffmpeg_exe()
    ffprobe = ffprobe_exe()
    model = str(settings.get("stt_model") or "small")
    model_path = stt.local_model_path(model)
    base_url = str(settings.get("llm_base_url") or "")
    key = str(settings.get("llm_api_key") or "")
    llm_configured = bool(
        settings.get("llm_enabled") and base_url and settings.get("llm_model")
        and (key or "localhost" in base_url or "127.0.0.1" in base_url)
    )
    twitch = TwitchGQL(timeout=6).check_connection()
    hw = editor.detect_hw_encoder()
    gst = stt.engine_status(model)
    gpu_info = {
        "stt_device": settings.get("stt_device"),
        "encoder_setting": settings.get("encoder"),
        "stt_installed": bool(gst.get("gpu_installed")),
        "stt_model_ready": bool(gst.get("gpu_model_ready")),
        "stt_model": gst.get("gpu_model") or "",
        "encoder_ok": bool(hw.get("ok")),
        "encoder": hw.get("encoder") or "",
        "encoder_label": hw.get("label") or "",
    }
    return jsonify({
        "version": __version__,
        "ffmpeg": {"ok": bool(ffmpeg and ffprobe), "path": ffmpeg},
        "stt": {"ok": model_path is not None, "model": model, "path": str(model_path or "")},
        "twitch": twitch,
        "llm": {"enabled": bool(settings.get("llm_enabled")), "configured": llm_configured},
        "gpu": gpu_info,
        "output_dir": str(OUTPUT_DIR),
    })


@app.get("/api/vods")
def api_vods():
    """Список сохранённых стримов (VOD) канала для выбора в форме запуска."""
    channel = str(request.args.get("channel") or "").strip()
    login = normalize_login(channel)
    if not login or not login.replace("_", "").isalnum():
        return jsonify({"error": "Укажите корректный канал Twitch (логин)"}), 400
    try:
        videos = TwitchGQL(timeout=15).get_videos(login, first=20)
    except TwitchError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"Не удалось получить список стримов: {e}"}), 502
    items = []
    for v in videos or []:
        vid = str(v.get("id") or "").strip()
        if not vid:
            continue
        items.append({
            "id": vid,
            "title": str(v.get("title") or ""),
            "length_seconds": int(v.get("length_seconds") or 0),
            "created_at": str(v.get("created_at") or ""),
            "game": str(v.get("game") or ""),
            "url": f"https://www.twitch.tv/videos/{vid}",
        })
    return jsonify({"ok": True, "channel": login, "items": items})


@app.get("/api/llm/discover")
def api_llm_discover():
    """Ищет запущенные локальные Ollama / LM Studio."""
    result = local_llm.discover_local_llm(timeout=1.2)
    return jsonify(result)


@app.post("/api/llm/check")
def api_llm_check():
    """Проверяет подключение и модель LLM с текущими (или переданными) настройками."""
    data = request.get_json(silent=True) or {}
    merged = dict(load_settings())
    for key in ("llm_enabled", "llm_autodetect", "llm_base_url", "llm_api_key", "llm_model"):
        if key in data and data[key] is not None:
            merged[key] = data[key]
    settings = normalize_settings(merged)
    try:
        result = local_llm.check_llm_connection(settings, auto=False)
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 502
    return jsonify({"ok": True, **result})


@app.post("/api/test_title")
def api_test_title():
    """Проверка генерации заголовка с текущими (или переданными) настройками LLM."""
    data = request.get_json(silent=True) or {}
    merged = dict(load_settings())
    for key in ("llm_enabled", "llm_autodetect", "llm_base_url", "llm_api_key", "llm_model", "censor_extra_words"):
        if key in data and data[key] is not None:
            merged[key] = data[key]
    settings = normalize_settings(merged)
    pf = ProfanityFilter(str(settings.get("censor_extra_words") or ""))
    context = {
        "channel": "example",
        "channel_display": "Example",
        "game": "Just Chatting",
        "kind": "chat",
        "reasons": ["всплеск чата ×3.2 к среднему", "45 сообщений, 30 зрителей"],
        "top_phrase": "не шуми братан",
        "chat_samples": ["ОН СЕЙЧАС ВЗОРВЁТСЯ", "ахахахах", "клипай срочно"],
        "transcript": "Блять, да вы видели, что он только что сделал?! Это просто невозможно.",
        "original_title": "",
        "amount": "",
        "source_type": "vod",
        "vod_time": "0:42:10–0:43:00",
        "source_url": "https://www.twitch.tv/videos/0",
    }
    try:
        bundle = titles.generate_bundle(context, settings, pf, log=None)
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": True, "bundle": bundle})


# ---------------------------------------------------------------------------
# Задачи
# ---------------------------------------------------------------------------
@app.get("/api/jobs")
def api_jobs_list():
    return jsonify({"jobs": manager.list()})


@app.post("/api/local/upload")
def api_local_upload():
    """Загружает локальный видеофайл для нарезки без Twitch."""
    file = request.files.get("file")
    if file is None or not str(file.filename or "").strip():
        return jsonify({"error": "Файл не выбран"}), 400
    original = str(file.filename or "").strip()
    ext = Path(original).suffix.lower()
    allowed = {".mp4", ".mkv", ".mov", ".m4v", ".ts", ".webm", ".avi"}
    if ext not in allowed:
        return jsonify({"error": "Поддерживаются видеофайлы MP4, MKV, MOV, M4V, TS, WEBM, AVI"}), 400
    folder = DATA_DIR / "imports"
    folder.mkdir(parents=True, exist_ok=True)
    file_id = uuid.uuid4().hex[:12]
    dest = folder / f"{file_id}{ext}"
    try:
        file.save(str(dest))
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"Не удалось сохранить файл: {e}"}), 500
    try:
        info = editor.probe_media(dest)
        duration = float(info.get("duration") or 0.0)
        if duration <= 0.5:
            raise RuntimeError("длительность не определена")
    except Exception as e:  # noqa: BLE001
        try:
            dest.unlink(missing_ok=True)
        except OSError:
            pass
        return jsonify({"error": f"Не удалось прочитать видеофайл: {e}"}), 400
    return jsonify({
        "ok": True,
        "file_id": file_id,
        "name": original,
        "duration": round(duration, 2),
        "width": int(info.get("width") or 0),
        "height": int(info.get("height") or 0),
        "size_bytes": dest.stat().st_size,
    })


LOCAL_CHUNK_SIZE = 8 * 1024 * 1024  # 8 МБ
LOCAL_MAX_UPLOAD = 32 * 1024 * 1024 * 1024
LOCAL_VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".m4v", ".ts", ".webm", ".avi"}


def _upload_sessions_dir():
    folder = DATA_DIR / "imports" / ".upload_sessions"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _upload_session(upload_id: str):
    if not re.fullmatch(r"[a-f0-9]{12,32}", upload_id or ""):
        return None, None
    folder = DATA_DIR / "imports" / ".upload_sessions"
    meta_path = folder / f"{upload_id}.json"
    part_path = folder / f"{upload_id}.part"
    if not meta_path.is_file():
        return None, None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return None, None
    return meta, part_path


@app.post("/api/local/upload/init")
def api_local_upload_init():
    """Начинает chunked-загрузку (или возвращает точку для докачки)."""
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    ext = Path(name).suffix.lower()
    if not name or ext not in LOCAL_VIDEO_EXTS:
        return jsonify({"error": "Поддерживаются видеофайлы MP4, MKV, MOV, M4V, TS, WEBM, AVI"}), 400
    try:
        size = int(data.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    if size <= 0 or size > LOCAL_MAX_UPLOAD:
        return jsonify({"error": "Некорректный размер файла (максимум 32 ГБ)"}), 400
    fingerprint = str(data.get("fingerprint") or f"{name}|{size}")[:200]
    sessions = _upload_sessions_dir()
    # Ищем незавершённую сессию с тем же файлом — можно продолжить загрузку.
    for mf in sessions.glob("*.json"):
        try:
            meta = json.loads(mf.read_text(encoding="utf-8"))
        except Exception:
            continue
        part = sessions / f"{meta.get('upload_id')}.part"
        if meta.get("fingerprint") == fingerprint and int(meta.get("size") or 0) == size and part.is_file():
            return jsonify({
                "ok": True, "upload_id": meta["upload_id"], "chunk_size": LOCAL_CHUNK_SIZE,
                "uploaded_bytes": part.stat().st_size, "size": size, "name": meta.get("name") or name,
            })
    upload_id = uuid.uuid4().hex[:16]
    meta = {
        "upload_id": upload_id, "name": name, "ext": ext, "size": size,
        "fingerprint": fingerprint, "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    (sessions / f"{upload_id}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    (sessions / f"{upload_id}.part").write_bytes(b"")
    return jsonify({"ok": True, "upload_id": upload_id, "chunk_size": LOCAL_CHUNK_SIZE, "uploaded_bytes": 0, "size": size, "name": name})


@app.post("/api/local/upload/chunk/<upload_id>")
def api_local_upload_chunk(upload_id: str):
    """Принимает очередной фрагмент chunked-загрузки."""
    meta, part = _upload_session(upload_id)
    if not meta or part is None:
        return jsonify({"error": "Сессия загрузки не найдена"}), 404
    chunk = request.files.get("chunk")
    if chunk is None:
        return jsonify({"error": "Фрагмент не передан"}), 400
    try:
        offset = int(request.form.get("offset") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "Некорректный offset"}), 400
    current = part.stat().st_size if part.is_file() else 0
    if offset != current:
        return jsonify({"error": "offset не совпадает с уже загруженной частью", "uploaded_bytes": current}), 409
    blob = chunk.read()
    if current + len(blob) > int(meta.get("size") or 0):
        return jsonify({"error": "Фрагмент выходит за размер файла"}), 400
    with part.open("ab") as fh:
        fh.write(blob)
    return jsonify({"ok": True, "received": part.stat().st_size, "size": int(meta.get("size") or 0)})


@app.post("/api/local/upload/complete/<upload_id>")
def api_local_upload_complete(upload_id: str):
    """Завершает chunked-загрузку, проверяет видео и переносит его в imports."""
    meta, part = _upload_session(upload_id)
    if not meta or part is None:
        return jsonify({"error": "Сессия загрузки не найдена"}), 404
    size = int(meta.get("size") or 0)
    current = part.stat().st_size if part.is_file() else 0
    if current != size:
        return jsonify({"error": "Файл загружен не полностью", "uploaded_bytes": current, "size": size}), 400
    folder = DATA_DIR / "imports"
    folder.mkdir(parents=True, exist_ok=True)
    file_id = uuid.uuid4().hex[:12]
    dest = folder / f"{file_id}{meta.get('ext') or '.mp4'}"
    try:
        part.replace(dest)
    except OSError as e:
        return jsonify({"error": f"Не удалось сохранить файл: {e}"}), 500
    try:
        info = editor.probe_media(dest)
        duration = float(info.get("duration") or 0.0)
        if duration <= 0.5:
            raise RuntimeError("длительность не определена")
    except Exception as e:  # noqa: BLE001
        try:
            dest.unlink(missing_ok=True)
        except OSError:
            pass
        return jsonify({"error": f"Не удалось прочитать видеофайл: {e}"}), 400
    finally:
        try:
            (folder / ".upload_sessions" / f"{upload_id}.json").unlink(missing_ok=True)
        except OSError:
            pass
    return jsonify({
        "ok": True, "file_id": file_id, "name": meta.get("name") or dest.name,
        "duration": round(duration, 2), "width": int(info.get("width") or 0),
        "height": int(info.get("height") or 0), "size_bytes": dest.stat().st_size,
    })


@app.post("/api/candidates")
def api_candidates():
    """Показывает лучшие моменты VOD с причинами до запуска нарезки."""
    data = request.get_json(silent=True) or {}
    settings = load_settings()
    channel = str(data.get("channel") or "").strip()
    video_id = str(data.get("video_id") or data.get("vod_id") or "").strip() or None
    url = str(data.get("url") or "").strip()
    try:
        count = int(data.get("count") or 8)
    except (TypeError, ValueError):
        count = 8
    try:
        result = pipeline.analyze_candidate_moments(
            settings, channel=channel, video_id=video_id, url=url, count=count,
        )
    except pipeline.PipelineError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"Не удалось получить кандидатов: {e}"}), 500
    return jsonify({"ok": True, **result})


@app.get("/api/watch")
def api_watch_list():
    return jsonify({"channels": watchlist.load_watch()})


@app.post("/api/watch")
def api_watch_add():
    data = request.get_json(silent=True) or {}
    try:
        channels = watchlist.add_channel(str(data.get("channel") or ""))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "channels": channels})


@app.delete("/api/watch/<channel>")
def api_watch_remove(channel: str):
    return jsonify({"ok": True, "channels": watchlist.remove_channel(channel)})


@app.post("/api/watch/check")
def api_watch_check():
    try:
        channels = watchlist.check_channels()
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"Не удалось проверить каналы: {e}"}), 500
    return jsonify({"ok": True, "channels": channels})


@app.post("/api/jobs")
def api_jobs_create():
    data = request.get_json(silent=True) or {}
    mode = str(data.get("mode") or "").strip().lower()
    if mode not in ("clips", "vod", "url", "long", "local"):
        return jsonify({"error": "Неизвестный режим нарезки"}), 400

    params = {"mode": mode}
    if mode == "local":
        fid = str(data.get("file_id") or "").strip()
        if not re.fullmatch(r"[a-f0-9]{8,32}", fid):
            return jsonify({"error": "Загрузите локальный видеофайл"}), 400
        params["file_id"] = fid
        params["name"] = str(data.get("name") or "").strip()[:200]
    if mode in ("clips", "vod", "long"):
        channel = str(data.get("channel") or "").strip()
        if not channel:
            return jsonify({"error": "Укажите канал Twitch (логин или ссылку)"}), 400
        params["channel"] = channel
    if mode in ("vod", "long"):
        vod_id = str(data.get("video_id") or data.get("vod_id") or "").strip()
        if vod_id:
            if not vod_id.isdigit():
                return jsonify({"error": "Некорректный ID стрима (VOD)"}), 400
            params["video_id"] = vod_id
    if mode == "clips":
        period = str(data.get("period") or "week").lower()
        if period not in ("day", "week", "month", "all"):
            period = "week"
        params["period"] = period
    if mode == "url":
        url = str(data.get("url") or "").strip()
        if not url:
            return jsonify({"error": "Вставьте ссылку на VOD, клип или канал Twitch"}), 400
        params["url"] = url
    if mode == "vod" and isinstance(data.get("selected_window"), (list, tuple, dict)):
        sw = data.get("selected_window")
        try:
            if isinstance(sw, dict):
                sw0, sw1 = float(sw.get("start")), float(sw.get("end"))
            else:
                sw0, sw1 = float(sw[0]), float(sw[1])
            if sw0 >= 0 and sw1 > sw0 + 2.0:
                params["selected_window"] = [sw0, sw1]
        except (TypeError, ValueError, IndexError):
            pass
    if mode == "long" and bool(data.get("draft")):
        params["draft"] = True
    if mode == "local":
        for key in ("long_minutes", "long_count", "make_shorts"):
            if key in data and data[key] is not None:
                params[key] = data[key]
        if bool(data.get("draft")):
            params["draft"] = True

    current = load_settings()
    merged = dict(current)
    for key in RUN_OVERRIDES:
        if key in data and data[key] is not None:
            merged[key] = data[key]
    settings = normalize_settings(merged)

    overrides = {k: data[k] for k in RUN_OVERRIDES if k in data and data[k] is not None}
    display_params = dict(params)
    if overrides:
        display_params["overrides"] = overrides

    def runner(job):
        return pipeline.run(job, params, settings)

    job = manager.create(mode, display_params, runner)
    return jsonify({"job_id": job.id}), 202


@app.get("/api/jobs/<job_id>")
def api_job_get(job_id: str):
    job = manager.get(job_id)
    if not job:
        return jsonify({"error": "Задача не найдена (возможно, приложение перезапускалось)"}), 404
    try:
        since = max(0, int(request.args.get("since", "0") or 0))
    except ValueError:
        since = 0
    return jsonify(job.to_dict(since=since))


@app.post("/api/jobs/<job_id>/cancel")
def api_job_cancel(job_id: str):
    job = manager.get(job_id)
    if not job:
        return jsonify({"error": "Задача не найдена"}), 404
    if not manager.cancel(job_id):
        return jsonify({"error": "Задача уже завершена"}), 400
    return jsonify({"ok": True})


@app.post("/api/jobs/<job_id>/pause")
def api_job_pause(job_id: str):
    if not manager.pause(job_id):
        return jsonify({"error": "Задача уже на паузе, завершена или не найдена"}), 400
    return jsonify({"ok": True})


@app.post("/api/jobs/<job_id>/resume")
def api_job_resume(job_id: str):
    if not manager.resume(job_id):
        return jsonify({"error": "Задача не на паузе или уже завершена"}), 400
    return jsonify({"ok": True})


@app.post("/api/jobs/<job_id>/priority")
def api_job_priority(job_id: str):
    job = manager.get(job_id)
    if not job:
        return jsonify({"error": "Задача не найдена"}), 404
    data = request.get_json(silent=True) or {}
    try:
        if "priority" in data:
            value = int(data.get("priority") or 0)
        else:
            value = int(job.priority or 0) + int(data.get("delta") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "Некорректный приоритет"}), 400
    if not manager.set_priority(job_id, value):
        return jsonify({"error": "Приоритет можно менять только у ожидающей задачи"}), 400
    return jsonify({"ok": True, "priority": manager.get(job_id).priority})


# ---------------------------------------------------------------------------
# История и файлы
# ---------------------------------------------------------------------------
@app.get("/api/history")
def api_history():
    return jsonify({"items": history_with_urls(), "output_dir": str(OUTPUT_DIR)})


def _history_record(record_id: str):
    return next(
        (x for x in history_with_urls() if str(x.get("id") or "") == str(record_id)),
        None,
    )


@app.get("/api/feedback")
def api_feedback_get():
    """Сводка оценок роликов и текущие веса выбора моментов."""
    return jsonify(feedback.feedback_summary())


@app.post("/api/feedback")
def api_feedback_post():
    """Ставит/снимает оценку готовому ролику или черновику и обновляет веса выбора."""
    data = request.get_json(silent=True) or {}
    rid = str(data.get("record_id") or data.get("draft_id") or "").strip()
    if not rid:
        return jsonify({"error": "Не указан идентификатор ролика"}), 400
    try:
        rating = int(data.get("rating") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "Некорректная оценка"}), 400
    reasons = data.get("reasons") if isinstance(data.get("reasons"), list) else []
    rec = _history_record(rid) or {
        "title": data.get("title") or "",
        "channel": data.get("channel") or "",
        "mode": data.get("mode") or "",
        "features": data.get("features") if isinstance(data.get("features"), dict) else {},
    }
    try:
        entry = feedback.record_feedback(rid, rating, reasons, rec)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "entry": entry, "feedback": feedback.feedback_summary()})


@app.post("/api/history/<record_id>/feedback")
def api_history_feedback(record_id: str):
    """Оценка готового ролика (обёртка с проверкой записи истории)."""
    item = _history_record(record_id)
    if not item:
        return jsonify({"error": "Запись истории не найдена"}), 404
    data = request.get_json(silent=True) or {}
    try:
        rating = int(data.get("rating") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "Некорректная оценка"}), 400
    reasons = data.get("reasons") if isinstance(data.get("reasons"), list) else []
    entry = feedback.record_feedback(record_id, rating, reasons, item)
    return jsonify({"ok": True, "entry": entry, "feedback": feedback.feedback_summary()})


@app.get("/api/disk")
def api_disk():
    """Размеры папок output/черновиков/временных файлов."""
    return jsonify(disk_stats())


@app.post("/api/disk/cleanup")
def api_disk_cleanup():
    """Очищает временные файлы рендера, битые черновики и старые экспорты."""
    res = cleanup_temp()
    try:
        exp = export_mod.cleanup_old_exports()
        res["export_removed"] = exp.get("removed", 0)
        res["freed_bytes"] = int(res.get("freed_bytes") or 0) + int(exp.get("freed_bytes") or 0)
        res["removed"] = int(res.get("removed") or 0) + int(exp.get("removed", 0))
    except Exception as e:  # noqa: BLE001
        res["export_error"] = str(e)
    return jsonify(res)


@app.post("/api/export/cleanup")
def api_export_cleanup():
    """Удаляет старые папки output/export по настройке export_keep_days."""
    data = request.get_json(silent=True) or {}
    keep = data.get("keep_days")
    try:
        keep_val = float(keep) if keep is not None else None
    except (TypeError, ValueError):
        return jsonify({"error": "Некорректный срок хранения"}), 400
    res = export_mod.cleanup_old_exports(keep_val)
    return jsonify({"ok": True, **res})


@app.get("/api/trash")
def api_trash_list():
    return jsonify({"ok": True, **trash_stats()})


@app.post("/api/trash/purge")
def api_trash_purge():
    return jsonify(purge_trash(None))


@app.post("/api/trash/<trash_id>/restore")
def api_trash_restore(trash_id: str):
    res = restore_trash(trash_id)
    if not res:
        return jsonify({"error": "Запись корзины не найдена"}), 404
    return jsonify(res)


@app.delete("/api/trash/<trash_id>")
def api_trash_delete(trash_id: str):
    res = purge_trash(trash_id)
    if not res.get("removed"):
        return jsonify({"error": "Запись корзины не найдена"}), 404
    return jsonify(res)


@app.post("/api/history/bulk-delete")
def api_history_bulk_delete():
    """Массово удаляет выбранные записи истории вместе с файлами."""
    data = request.get_json(silent=True) or {}
    ids = data.get("ids")
    if not isinstance(ids, list) or not ids:
        return jsonify({"error": "Не выбраны записи для удаления"}), 400
    deleted = []
    failed = []
    freed = 0
    for rid in ids[:500]:
        res = trash_record_files(str(rid))
        if res:
            deleted.append(str(rid))
            freed += int(res.get("freed_bytes") or 0)
        else:
            failed.append(str(rid))
    return jsonify({"ok": True, "deleted": deleted, "failed": failed, "freed_bytes": freed})


@app.delete("/api/history/<record_id>")
def api_history_delete(record_id: str):
    """Убирает запись из истории (файл на диске остаётся)."""
    if not remove_history(record_id):
        return jsonify({"error": "Запись истории не найдена"}), 404
    return jsonify({"ok": True})


@app.delete("/api/history/<record_id>/files")
def api_history_delete_files(record_id: str):
    """Перемещает запись и файлы ролика в корзину (можно восстановить)."""
    result = trash_record_files(record_id)
    if not result:
        return jsonify({"error": "Запись истории не найдена"}), 404
    return jsonify(result)


@app.post("/api/history/<record_id>/preview")
def api_history_preview(record_id: str):
    """Пересобирает обложку ролика (автоматический выбор кадра)."""
    item = _history_record(record_id)
    if not item:
        return jsonify({"error": "Запись истории не найдена"}), 404
    if not item.get("exists") or not item.get("preview"):
        return jsonify({"error": "Видеофайл или обложка не найдены на диске"}), 400
    video = OUTPUT_DIR / str(item["file"])
    preview = OUTPUT_DIR / str(item["preview"])
    dur = float(item.get("duration") or 0.0)
    settings = load_settings()
    ok = thumbnails.make_long_preview(
        video, preview, str(item.get("title") or ""),
        channel=str(item.get("channel_display") or item.get("channel") or ""),
        minutes=dur / 60.0, duration_sec=dur, log=None,
        cover_title=str(item.get("cover_title") or ""),
        use_theme_art=bool(settings.get("cover_theme_images", True)),
        theme_game=str(item.get("game") or ""),
        theme_title=str(item.get("title") or ""),
    )
    if not ok:
        return jsonify({"error": "Не удалось пересобрать обложку"}), 500
    # Старые варианты A/B относятся к прежней обложке — не даём им подменять новую версию.
    for idx in (1, 2, 3):
        old_opt = preview.with_name(preview.stem + f"_opt{idx}.jpg")
        try:
            old_opt.unlink(missing_ok=True)
        except OSError:
            pass
    return jsonify({"ok": True, "preview_url": "/media/" + str(item["preview"]).replace("\\", "/")})


@app.post("/api/history/<record_id>/preview/options")
def api_history_preview_options(record_id: str):
    """Генерирует 3 варианта обложки с разными кадрами."""
    item = _history_record(record_id)
    if not item:
        return jsonify({"error": "Запись истории не найдена"}), 404
    if not item.get("exists") or not item.get("preview"):
        return jsonify({"error": "Видеофайл или обложка не найдены на диске"}), 400
    video = OUTPUT_DIR / str(item["file"])
    preview = OUTPUT_DIR / str(item["preview"])
    dur = float(item.get("duration") or 0.0)
    if dur <= 1.0:
        return jsonify({"error": "Неизвестная длительность ролика"}), 400
    options = []
    # Если варианты уже сохранены при рендере — показываем их сразу (A/B).
    stored = []
    for idx in (1, 2, 3):
        opt_path = preview.with_name(preview.stem + f"_opt{idx}.jpg")
        if opt_path.is_file():
            rel = opt_path.relative_to(OUTPUT_DIR).as_posix()
            stored.append({"index": idx, "time": round(dur * 0.5, 1), "url": "/media/" + rel})
    if len(stored) >= 2:
        return jsonify({"ok": True, "options": stored})
    settings = load_settings()
    for idx, frac in enumerate((0.18, 0.48, 0.78), 1):
        t = max(0.6, min(dur - 0.5, dur * frac))
        opt_path = preview.with_name(preview.stem + f"_opt{idx}.jpg")
        ok = thumbnails.make_long_preview(
            video, opt_path, str(item.get("title") or ""),
            channel=str(item.get("channel_display") or item.get("channel") or ""),
            minutes=dur / 60.0, duration_sec=dur, at_sec=t, log=None,
            cover_title=str(item.get("cover_title") or ""),
            variant=idx - 1,
            use_theme_art=bool(settings.get("cover_theme_images", True)),
            theme_game=str(item.get("game") or ""),
            theme_title=str(item.get("title") or ""),
        )
        if ok:
            rel = opt_path.relative_to(OUTPUT_DIR).as_posix()
            options.append({"index": idx, "time": round(t, 1), "url": "/media/" + rel})
    if not options:
        return jsonify({"error": "Не удалось подготовить варианты обложки"}), 500
    return jsonify({"ok": True, "options": options})


@app.post("/api/history/<record_id>/preview/apply")
def api_history_preview_apply(record_id: str):
    """Сохраняет выбранный вариант обложки как основной."""
    item = _history_record(record_id)
    if not item or not item.get("preview"):
        return jsonify({"error": "Запись истории не найдена"}), 404
    data = request.get_json(silent=True) or {}
    try:
        idx = int(data.get("index") or 0)
    except (TypeError, ValueError):
        idx = 0
    if idx not in (1, 2, 3):
        return jsonify({"error": "Некорректный вариант обложки"}), 400
    preview = OUTPUT_DIR / str(item["preview"])
    opt_path = preview.with_name(preview.stem + f"_opt{idx}.jpg")
    if not opt_path.is_file():
        return jsonify({"error": "Вариант обложки ещё не создан"}), 404
    try:
        shutil.copyfile(opt_path, preview)
    except OSError as e:
        return jsonify({"error": f"Не удалось сохранить обложку: {e}"}), 500
    return jsonify({"ok": True, "preview_url": "/media/" + str(item["preview"]).replace("\\", "/")})


@app.post("/api/history/<record_id>/shorts")
def api_history_shorts(record_id: str):
    """Запускает фоновое создание вертикальных Shorts для готового ролика."""
    item = _history_record(record_id)
    if not item:
        return jsonify({"error": "Запись истории не найдена"}), 404
    if not item.get("exists"):
        return jsonify({"error": "Видеофайл не найден на диске"}), 400
    settings = load_settings()
    def runner(job):
        return pipeline.render_shorts_for_record(job, settings, record_id)
    job = manager.create("shorts", {"record_id": record_id}, runner)
    return jsonify({"job_id": job.id}), 202


@app.post("/api/history/<record_id>/edit")
def api_history_edit(record_id: str):
    """Меняет название/описание/варианты готовой записи без перерендера."""
    item = _history_record(record_id)
    if not item:
        return jsonify({"error": "Запись истории не найдена"}), 404
    data = request.get_json(silent=True) or {}
    try:
        rec = pipeline.update_record_meta(record_id, data, load_settings())
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"Не удалось обновить запись: {e}"}), 500
    if not rec:
        return jsonify({"error": "Запись истории не найдена"}), 404
    return jsonify({"ok": True, "item": _history_record(record_id) or rec})


@app.get("/api/eval/reference")
def api_eval_reference():
    """Список эталонных наборов моментов (без тяжёлых транскриптов)."""
    sets = eval_selection.load_reference_sets()
    items = []
    for raw in sets:
        items.append({
            "name": raw.get("name") or "",
            "record_id": raw.get("record_id") or "",
            "title": raw.get("title") or "",
            "duration": raw.get("duration") or 0,
            "expected": raw.get("expected") or [],
            "has_words": bool(raw.get("words")),
            "transcript_chars": len(str(raw.get("transcript") or "")),
        })
    return jsonify({"ok": True, "count": len(items), "sets": items})


@app.post("/api/eval/reference")
def api_eval_reference_add():
    """Добавляет ручной эталон: duration, transcript/words и expected-окна."""
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Укажите имя эталонного набора"}), 400
    try:
        duration = float(data.get("duration") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "Некорректная длительность"}), 400
    expected = data.get("expected") if isinstance(data.get("expected"), list) else []
    if duration <= 0 or not expected or not (data.get("transcript") or data.get("words")):
        return jsonify({"error": "Нужны duration, expected-окна и transcript или words"}), 400
    sets = eval_selection.load_reference_sets()
    sets = [x for x in sets if str(x.get("name") or "") != name]
    sets.append({
        "name": name, "duration": duration, "transcript": str(data.get("transcript") or "")[:20000],
        "expected": expected, "words": data.get("words") if isinstance(data.get("words"), list) else None,
        "source": "manual",
    })
    eval_selection.save_reference_sets(sets)
    return jsonify({"ok": True, "count": len(sets)})


@app.post("/api/history/<record_id>/reference")
def api_history_reference(record_id: str):
    """Добавляет ручной эталон из готового ролика: пользователь задаёт лучшие окна."""
    item = _history_record(record_id)
    if not item:
        return jsonify({"error": "Запись истории не найдена"}), 404
    data = request.get_json(silent=True) or {}
    expected = data.get("expected") if isinstance(data.get("expected"), list) else []
    clean_expected = []
    for pair in expected[:10]:
        try:
            s, e = float(pair[0]), float(pair[1])
        except (TypeError, ValueError, IndexError):
            continue
        if e > s + 0.5:
            clean_expected.append([round(max(0.0, s), 2), round(e, 2)])
    if not clean_expected:
        return jsonify({"error": "Укажите лучшие окна, например 60-100 или 120-160"}), 400
    try:
        duration = float(item.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        return jsonify({"error": "Не удалось определить длительность ролика"}), 400
    rel = str(item.get("file") or "").replace("\\", "/")
    meta_path = (OUTPUT_DIR / rel).with_suffix(".json") if rel else None
    words = []
    transcript = ""
    try:
        if meta_path and meta_path.is_file():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(meta.get("words"), list):
                words = meta.get("words")
            transcript = str(meta.get("transcript_masked") or "")
    except Exception:
        pass
    if not transcript:
        transcript = str(item.get("description") or "")
    if not words:
        words = eval_selection.words_from_transcript(transcript, duration)
    if not words:
        return jsonify({"error": "Нет ни слов, ни текста для эталона"}), 400
    name = str(data.get("name") or f"{item.get('channel') or 'stream'}_{record_id}").strip()[:80]
    sets = [x for x in eval_selection.load_reference_sets() if str(x.get("name") or "") != name]
    sets.append({
        "name": name, "record_id": record_id, "title": item.get("title") or "",
        "duration": round(duration, 2), "transcript": transcript[:12000],
        "words": words[:25000], "expected": clean_expected, "source": "manual",
    })
    eval_selection.save_reference_sets(sets)
    return jsonify({"ok": True, "name": name, "count": len(sets), "words_source": "provided" if words else "approx"})


@app.post("/api/eval/build_starter")
def api_eval_build_starter():
    """Собирает стартовый эталон из 3 готовых длинных роликов (их текущих Shorts-окон)."""
    existing = eval_selection.load_reference_sets()
    starter = eval_selection.build_starter_sets(limit=3)
    if not starter:
        return jsonify({"error": "Не нашлось длинных роликов с транскриптом и Shorts для эталона"}), 400
    # Сохраняем ручные наборы и заменяем только автоматические стартовые.
    manual = [x for x in existing if x.get("source") != "starter_from_existing_shorts"]
    sets = manual + starter
    eval_selection.save_reference_sets(sets)
    result = eval_selection.evaluate_all(sets)
    return jsonify({"ok": True, "built": len(starter), "evaluation": result})


@app.post("/api/eval/run")
def api_eval_run():
    """Сравнивает текущий выбор моментов с эталонным набором."""
    result = eval_selection.evaluate_all()
    return jsonify(result)


@app.get("/api/export/templates")
def api_export_templates():
    """Список шаблонов метаданных для экспорта."""
    templates = export_mod.load_templates()
    return jsonify({"ok": True, "templates": templates, "names": sorted(templates.keys())})


@app.post("/api/export/templates")
def api_export_template_save():
    """Сохраняет пользовательский шаблон (например, с именем канала)."""
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    tpl = {
        "title": data.get("title") or "",
        "description": data.get("description") or "",
        "tags": data.get("tags") or "",
    }
    try:
        templates = export_mod.save_template(name, tpl)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except OSError as e:
        return jsonify({"error": f"Не удалось сохранить шаблон: {e}"}), 500
    return jsonify({"ok": True, "templates": templates, "names": sorted(templates.keys())})


@app.post("/api/history/<record_id>/export")
def api_history_export(record_id: str):
    """Экспортирует ролик, обложку, Shorts и метаданные в output/export."""
    item = _history_record(record_id)
    if not item:
        return jsonify({"error": "Запись истории не найдена"}), 404
    data = request.get_json(silent=True) or {}
    try:
        res = export_mod.export_record(record_id, str(data.get("template") or ""))
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"Не удалось экспортировать: {e}"}), 500
    if not res:
        return jsonify({"error": "Запись истории не найдена"}), 404
    return jsonify(res)


@app.post("/api/export/bulk")
def api_export_bulk():
    """Экспортирует несколько выбранных записей истории одним запросом."""
    data = request.get_json(silent=True) or {}
    ids = data.get("ids")
    if not isinstance(ids, list) or not ids:
        return jsonify({"error": "Не выбраны ролики для экспорта"}), 400
    template = str(data.get("template") or "")
    results = []
    failed = []
    for rid in ids[:200]:
        try:
            res = export_mod.export_record(str(rid), template)
            if res:
                results.append(res)
            else:
                failed.append(str(rid))
        except Exception as e:  # noqa: BLE001
            failed.append(f"{rid}: {e}")
    return jsonify({"ok": True, "exported": results, "failed": failed})


@app.post("/api/history/<record_id>/rename")
def api_history_rename(record_id: str):
    """Переименовывает файлы ролика под текущее название."""
    try:
        rec = rename_record_files(record_id)
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except OSError as e:
        return jsonify({"error": f"Не удалось переименовать файлы: {e}"}), 500
    if not rec:
        return jsonify({"error": "Запись истории не найдена"}), 404
    item = _history_record(record_id) or rec
    return jsonify({"ok": True, "item": item})


# ---------------------------------------------------------------------------
# Черновики перед рендером и вертикальные Shorts
# ---------------------------------------------------------------------------
@app.get("/api/drafts/<draft_id>/<path:name>")
def api_draft_media(draft_id: str, name: str):
    if not re.fullmatch(r"[a-f0-9]{8,32}", draft_id or ""):
        return jsonify({"error": "Некорректный черновик"}), 404
    folder = DATA_DIR / "drafts" / draft_id
    if not folder.is_dir():
        return jsonify({"error": "Черновик не найден"}), 404
    return send_from_directory(str(folder), name)


def _saved_drafts() -> list:
    """Черновики с диска (переживают перезапуск приложения)."""
    root = DATA_DIR / "drafts"
    if not root.is_dir():
        return []
    out = []
    for folder in sorted(root.iterdir(), key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True):
        if not folder.is_dir() or not re.fullmatch(r"[a-f0-9]{8,32}", folder.name):
            continue
        meta_path = folder / "draft.json"
        if not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(meta, dict):
            continue
        raw_name = str(meta.get("raw_name") or "").strip()
        if not raw_name:
            raw_file = str(meta.get("raw_file") or "").replace("\\", "/")
            cand = (DATA_DIR / raw_file) if raw_file else None
            if cand is not None and cand.parent == folder and cand.is_file():
                raw_name = cand.name
        item = dict(meta)
        item.pop("render_settings", None)
        item.pop("raw_file", None)
        item["draft_id"] = folder.name
        item["draft"] = True
        item["video_url"] = f"/api/drafts/{folder.name}/{raw_name}" if raw_name else ""
        frames = []
        for fi, frac in enumerate((0.2, 0.5, 0.8), 1):
            fp = folder / f"frame_{fi}.jpg"
            if fp.is_file():
                frames.append({
                    "index": fi,
                    "time": float(next((f.get("time") for f in (meta.get("frame_options") or []) if isinstance(f, dict) and f.get("index") == fi), 0.0) or 0.0),
                    "url": f"/api/drafts/{folder.name}/frame_{fi}.jpg?v={int(fp.stat().st_mtime)}",
                })
        if frames:
            item["frame_options"] = frames
        try:
            starts = [w for w in [float(meta.get("vod_start") or 0), float(meta.get("vod_end") or 0)]]
            if len(starts) == 2 and starts[1] > starts[0]:
                item["duration"] = round(starts[1] - starts[0], 2)
        except (TypeError, ValueError):
            pass
        out.append(item)
    return out


@app.get("/api/drafts")
def api_drafts_list():
    items = _saved_drafts()
    return jsonify({"ok": True, "items": items})


@app.post("/api/drafts/save")
def api_drafts_save():
    """Сохраняет правки черновиков на диск без запуска рендера."""
    data = request.get_json(silent=True) or {}
    drafts = data.get("drafts")
    if not isinstance(drafts, list) or not drafts:
        return jsonify({"error": "Нет черновиков для сохранения"}), 400
    saved = 0
    for item in drafts:
        if not isinstance(item, dict):
            continue
        did = str(item.get("draft_id") or "").strip()
        if not re.fullmatch(r"[a-f0-9]{8,32}", did):
            continue
        meta_path = DATA_DIR / "drafts" / did / "draft.json"
        if not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(meta, dict):
            continue
        if "title" in item:
            meta["title"] = str(item.get("title") or "")[:160]
        if "description" in item:
            meta["description"] = str(item.get("description") or "")[:2000]
        if isinstance(item.get("title_variants"), list):
            meta["title_variants"] = [str(v)[:160] for v in item["title_variants"][:3] if str(v).strip()]
        for key in ("start", "end", "frame_time"):
            if key in item and item[key] is not None:
                try:
                    val = float(item[key])
                except (TypeError, ValueError):
                    continue
                if key == "start":
                    meta["vod_start"] = round(val, 2)
                elif key == "end":
                    meta["vod_end"] = round(val, 2)
                else:
                    meta["frame_time"] = round(val, 2)
        try:
            # Перед сохранением храним предыдущую версию черновика (последние 10).
            try:
                old_raw = meta_path.read_text(encoding="utf-8")
                new_raw = json.dumps(meta, ensure_ascii=False, indent=2)
                if old_raw != new_raw:
                    vdir = meta_path.parent / "versions"
                    vdir.mkdir(parents=True, exist_ok=True)
                    vname = "draft_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f") + ".json"
                    (vdir / vname).write_text(old_raw, encoding="utf-8")
                    versions = sorted(vdir.glob("draft_*.json"))
                    for stale in versions[:-10]:
                        stale.unlink(missing_ok=True)
            except OSError:
                pass
            meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            saved += 1
        except OSError:
            continue
    return jsonify({"ok": True, "saved": saved})


@app.get("/api/drafts/<draft_id>/versions")
def api_draft_versions(draft_id: str):
    if not re.fullmatch(r"[a-f0-9]{8,32}", draft_id or ""):
        return jsonify({"error": "Некорректный черновик"}), 404
    vdir = DATA_DIR / "drafts" / draft_id / "versions"
    if not vdir.is_dir():
        return jsonify({"ok": True, "versions": []})
    items = []
    for p in sorted(vdir.glob("draft_*.json"), reverse=True):
        try:
            items.append({"name": p.name, "saved_at": p.stat().st_mtime})
        except OSError:
            continue
    return jsonify({"ok": True, "versions": items})


@app.post("/api/drafts/<draft_id>/versions/<ver_name>/restore")
def api_draft_version_restore(draft_id: str, ver_name: str):
    if not re.fullmatch(r"[a-f0-9]{8,32}", draft_id or "") or not re.fullmatch(r"draft_[0-9_]+\.json", ver_name or ""):
        return jsonify({"error": "Некорректная версия черновика"}), 400
    folder = DATA_DIR / "drafts" / draft_id
    vpath = folder / "versions" / ver_name
    meta_path = folder / "draft.json"
    if not vpath.is_file() or not meta_path.is_file():
        return jsonify({"error": "Версия черновика не найдена"}), 404
    try:
        meta_path.write_bytes(vpath.read_bytes())
    except OSError as e:
        return jsonify({"error": f"Не удалось восстановить версию: {e}"}), 500
    return jsonify({"ok": True})


@app.post("/api/drafts/render")
def api_drafts_render():
    data = request.get_json(silent=True) or {}
    drafts = data.get("drafts")
    if not isinstance(drafts, list) or not drafts:
        return jsonify({"error": "Нет черновиков для рендера"}), 400
    clean = []
    for item in drafts:
        if not isinstance(item, dict):
            continue
        did = str(item.get("draft_id") or "").strip()
        if not re.fullmatch(r"[a-f0-9]{8,32}", did):
            continue
        allowed = ("draft_id", "start", "end", "title", "description", "title_variants", "frame_time")
        clean.append({k: item[k] for k in allowed if k in item})
    if not clean:
        return jsonify({"error": "Некорректные данные черновиков"}), 400
    def runner(job):
        return pipeline.render_drafts(job, {"drafts": clean})
    job = manager.create("draft_render", {"drafts": clean}, runner)
    return jsonify({"job_id": job.id}), 202


@app.post("/api/open")
def api_open():
    """Открывает папку output или выделяет готовый файл в Проводнике."""
    data = request.get_json(silent=True) or {}
    rel = str(data.get("path") or "").strip().replace("\\", "/")
    out_root = OUTPUT_DIR.resolve()
    target = (OUTPUT_DIR / rel).resolve() if rel else out_root
    if target != out_root and out_root not in target.parents:
        return jsonify({"error": "Недопустимый путь"}), 400
    if not target.exists():
        return jsonify({"error": "Файл ещё не создан или был удалён"}), 404
    try:
        if target.is_dir():
            os.startfile(str(target))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["explorer", "/select,", str(target)])
        return jsonify({"ok": True})
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"Не удалось открыть папку: {e}"}), 500


# ---------------------------------------------------------------------------
# Ошибки API
# ---------------------------------------------------------------------------
@app.errorhandler(413)
def handle_too_large(e):  # noqa: ANN001
    if request.path.startswith("/api/"):
        return jsonify({"error": "Файл слишком большой (максимум 32 ГБ)"}), 413
    return "Файл слишком большой", 413


@app.errorhandler(404)
def handle_not_found(e):  # noqa: ANN001
    if request.path.startswith("/api/"):
        return jsonify({"error": "Не найдено"}), 404
    return render_template("index.html", version=__version__), 404


@app.errorhandler(500)
def handle_server_error(e):  # noqa: ANN001
    if request.path.startswith("/api/"):
        return jsonify({"error": "Внутренняя ошибка сервера"}), 500
    return "Внутренняя ошибка сервера", 500


# ---------------------------------------------------------------------------
# Запуск
# ---------------------------------------------------------------------------
def _find_port(host: str, start: int) -> int:
    for port in range(start, start + 25):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((host, port))
                return port
            except OSError:
                continue
    return start


def _open_browser_when_ready(url: str, host: str, port: int, timeout: float = 30.0) -> None:
    """Открывает браузер только после того, как сервер реально начал отвечать."""
    import time
    import urllib.request

    deadline = time.time() + timeout
    ping_url = f"http://{host}:{port}/api/ping"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(ping_url, timeout=1.0) as resp:
                if resp.status == 200:
                    webbrowser.open(url)
                    return
        except Exception:  # noqa: BLE001
            time.sleep(0.25)
    try:
        webbrowser.open(url)
    except Exception:  # noqa: BLE001
        pass


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001
            pass

    parser = argparse.ArgumentParser(description="StreamCutter - автонарезки со стримов Twitch")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--open", action="store_true", help="открыть интерфейс в браузере")
    parser.add_argument("--no-open", action="store_true", help="не открывать браузер")
    args = parser.parse_args()

    ensure_dirs()
    load_settings()
    port = _find_port(args.host, args.port)
    display_host = "127.0.0.1" if args.host in ("0.0.0.0", "::", "") else args.host
    url = f"http://{display_host}:{port}/"

    print("=" * 64)
    print("  StreamCutter - автонарезки со стримов Twitch")
    print(f"  Интерфейс: {url}")
    print(f"  Готовые клипы: {OUTPUT_DIR}")
    print("  Не закрывайте это окно, пока пользуетесь приложением.")
    print("  Остановить: Ctrl+C в этом окне")
    print("=" * 64)

    if args.open and not args.no_open:
        threading.Thread(
            target=_open_browser_when_ready,
            args=(url, display_host, port),
            daemon=True,
        ).start()

    app.run(host=args.host, port=port, debug=False, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
