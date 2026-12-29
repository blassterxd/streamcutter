# -*- coding: utf-8 -*-
"""Экспорт готовых материалов: видео, обложки, Shorts, метаданные и шаблоны под канал."""
from __future__ import annotations

import csv
import json
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .config import DATA_DIR, OUTPUT_DIR
from .history import load_history

TEMPLATES_PATH = DATA_DIR / "export_templates.json"
EXPORT_DIR = OUTPUT_DIR / "export"

DEFAULT_TEMPLATES: Dict[str, dict] = {
    "default": {
        "title": "{title}",
        "description": "{description}\n\n{chapters}\n\nИсточник: {source_url}",
        "tags": "{hashtags}",
    },
    "youtube": {
        "title": "{title}",
        "description": "{description}\n\n{chapters}\n\nИсточник: {source_url}",
        "tags": "{hashtags}",
    },
    "tiktok": {
        "title": "{title} #shorts",
        "description": "{hook}\n\n{description}\n\n{hashtags}",
        "tags": "{hashtags} #shorts",
    },
    "vk": {
        "title": "{title}",
        "description": "{description}\n\n{chapters}\n\n{hashtags}",
        "tags": "{hashtags}",
    },
}


def cleanup_old_exports(keep_days: Optional[float] = None) -> dict:
    """Удаляет старые папки экспорта из output/export (по возрасту mtime)."""
    import time as _time

    if keep_days is None:
        try:
            from .config import load_settings
            keep_days = float(load_settings().get("export_keep_days") or 14.0)
        except Exception:  # noqa: BLE001
            keep_days = 14.0
    result = {"removed": 0, "freed_bytes": 0}
    if not EXPORT_DIR.is_dir():
        return result
    cutoff = _time.time() - max(0.0, float(keep_days)) * 86400.0
    for child in list(EXPORT_DIR.iterdir()):
        try:
            if not child.is_dir() or child.name.startswith("."):
                continue
            if child.stat().st_mtime > cutoff:
                continue
            size = sum(p.stat().st_size for p in child.rglob("*") if p.is_file())
            shutil.rmtree(child, ignore_errors=True)
            result["removed"] += 1
            result["freed_bytes"] += size
        except OSError:
            continue
    return result


def _safe_stem(text: str, max_len: int = 60) -> str:
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", str(text or ""))
    s = re.sub(r"\s+", " ", s).strip(" .")
    s = s[:max_len].rstrip(" .")
    return s or "export"


def _is_under_output(path: Path) -> bool:
    try:
        root = OUTPUT_DIR.resolve()
        p = path.resolve()
        return p == root or root in p.parents
    except OSError:
        return False


def load_templates() -> Dict[str, dict]:
    templates = {k: dict(v) for k, v in DEFAULT_TEMPLATES.items()}
    try:
        if TEMPLATES_PATH.is_file():
            user = json.loads(TEMPLATES_PATH.read_text(encoding="utf-8"))
            if isinstance(user, dict):
                for name, tpl in user.items():
                    if isinstance(tpl, dict):
                        base = templates.get(str(name), {})
                        merged = dict(base)
                        for key in ("title", "description", "tags"):
                            if key in tpl:
                                merged[key] = str(tpl.get(key) or "")
                        templates[str(name)] = merged
    except Exception:
        pass
    return templates


def save_template(name: str, template: dict) -> Dict[str, dict]:
    key = str(name or "").strip()
    if not key:
        raise ValueError("Укажите имя шаблона")
    if len(key) > 60:
        raise ValueError("Слишком длинное имя шаблона")
    clean = {k: str((template or {}).get(k) or "") for k in ("title", "description", "tags")}
    user: Dict[str, dict] = {}
    try:
        if TEMPLATES_PATH.is_file():
            raw = json.loads(TEMPLATES_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                user = raw
    except Exception:
        user = {}
    user[key] = clean
    TEMPLATES_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = TEMPLATES_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(user, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(TEMPLATES_PATH)
    return load_templates()


def _format(template: str, context: dict) -> str:
    class _Safe(dict):
        def __missing__(self, key):
            return ""

    try:
        return str(template or "").format_map(_Safe(**context)).strip()
    except Exception:  # noqa: BLE001
        return str(template or "").strip()


def _record_context(rec: dict) -> dict:
    chapters = []
    for ch in rec.get("chapters") or []:
        if isinstance(ch, dict):
            t = float(ch.get("time") or 0.0)
            m, s = divmod(int(round(t)), 60)
            chapters.append(f"{m}:{s:02d} {ch.get('title') or ''}".strip())
    hashtags = " ".join(str(x) for x in (rec.get("hashtags") or []) if str(x).strip())
    description = str(rec.get("description") or "").strip()
    return {
        "title": str(rec.get("title") or ""),
        "description": description,
        "tags": hashtags,
        "hashtags": hashtags,
        "chapters": "\n".join(("Главы:\n" + "\n".join(chapters)) if chapters else []),
        "channel": str(rec.get("channel") or ""),
        "channel_display": str(rec.get("channel_display") or rec.get("channel") or ""),
        "source_url": str(rec.get("source_url") or ""),
        "source_title": str(rec.get("source_title") or ""),
        "game": str(rec.get("game") or ""),
        "topic": str(rec.get("topic") or ""),
        "duration": str(int(round(float(rec.get("duration") or 0.0)))),
        "hook": description[:180],
        "short_title": str(rec.get("title") or ""),
    }


def export_record(record_id: str, template_name: str = "") -> Optional[dict]:
    """Копирует материалы записи в output/export/<id>_<название> и пишет metadata.json/csv."""
    rid = str(record_id or "").strip()
    if not rid:
        return None
    rec = next((x for x in load_history() if str(x.get("id") or "") == rid), None)
    if not rec:
        return None
    templates = load_templates()
    chosen = str(template_name or "").strip()
    if not chosen:
        for key in (str(rec.get("channel") or ""), str(rec.get("channel_display") or "")):
            if key and key in templates:
                chosen = key
                break
    if not chosen or chosen not in templates:
        chosen = "default"
    tpl = templates[chosen]
    base_ctx = _record_context(rec)
    folder_name = f"{rid}_{_safe_stem(rec.get('title') or rec.get('id'))}"
    out_dir = EXPORT_DIR / folder_name
    out_dir.mkdir(parents=True, exist_ok=True)
    copied: List[str] = []
    errors: List[str] = []

    def copy_file(rel: str, target_name: str) -> str:
        rel_clean = str(rel or "").replace("\\", "/")
        if not rel_clean:
            return ""
        src = OUTPUT_DIR / rel_clean
        if not src.is_file() or not _is_under_output(src):
            return ""
        dest = out_dir / target_name
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(src, dest)
            copied.append(dest.relative_to(out_dir).as_posix())
            return dest.relative_to(out_dir).as_posix()
        except OSError as exc:
            errors.append(f"{src.name}: {exc}")
            return ""

    video_rel = str(rec.get("file") or "").replace("\\", "/")
    video_ext = Path(video_rel).suffix if video_rel else ".mp4"
    title_stem = _safe_stem(rec.get("title") or rid, 70)
    main_video = copy_file(video_rel, title_stem + (video_ext or ".mp4"))
    main_preview = copy_file(rec.get("preview") or "", title_stem + "_preview.jpg")
    main_desc = copy_file(rec.get("description_file") or "", title_stem + ".description.txt")
    items: List[dict] = []
    main_meta = {
        "type": "video",
        "title": _format(tpl.get("title") or "", base_ctx),
        "description": _format(tpl.get("description") or "", base_ctx),
        "tags": _format(tpl.get("tags") or "", base_ctx),
        "file": main_video,
        "preview": main_preview,
        "description_file": main_desc,
        "duration": rec.get("duration") or 0,
        "source_url": rec.get("source_url") or "",
        "channel": rec.get("channel") or "",
        "template": chosen,
    }
    items.append(main_meta)
    for idx, short in enumerate(rec.get("shorts") or [], 1):
        if not isinstance(short, dict):
            continue
        srel = str(short.get("file") or "").replace("\\", "/")
        if not srel:
            continue
        s_ext = Path(srel).suffix or ".mp4"
        s_stem = _safe_stem(short.get("title") or f"{title_stem}_short_{idx}", 64)
        s_video = copy_file(srel, f"shorts/{s_stem}{s_ext}")
        s_preview = copy_file(short.get("preview") or "", f"shorts/{s_stem}_preview.jpg")
        sctx = dict(base_ctx)
        sctx.update({
            "title": short.get("title") or base_ctx["title"],
            "short_title": short.get("title") or base_ctx["title"],
            "hook": short.get("hook") or base_ctx["hook"],
            "duration": str(int(round(float(short.get("duration") or 0.0)))),
            "hashtags": (base_ctx["hashtags"] + " #shorts").strip(),
            "tags": (base_ctx["tags"] + " #shorts").strip(),
        })
        items.append({
            "type": "short",
            "title": _format(tpl.get("title") or "", sctx),
            "description": _format(tpl.get("description") or "", sctx),
            "tags": _format(tpl.get("tags") or "", sctx),
            "file": s_video,
            "preview": s_preview,
            "duration": short.get("duration") or 0,
            "source_url": rec.get("source_url") or "",
            "channel": rec.get("channel") or "",
            "template": chosen,
        })
    metadata = {
        "record_id": rid,
        "exported_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "template": chosen,
        "source": {
            "channel": rec.get("channel") or "",
            "channel_display": rec.get("channel_display") or "",
            "url": rec.get("source_url") or "",
            "title": rec.get("source_title") or "",
        },
        "items": items,
        "errors": errors,
    }
    (out_dir / "metadata.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    copied.append("metadata.json")
    # Человекочитаемая памятка для загрузки: не нужно открывать JSON вручную.
    try:
        main = items[0] if items else {}
        readme = [
            "StreamCutter — пакет для загрузки",
            "=" * 36,
            "",
            f"Название: {main.get('title') or rec.get('title') or ''}",
            "",
            "Описание:",
            str(main.get("description") or "").strip(),
            "",
            "Теги: " + str(main.get("tags") or "").strip(),
            "",
            "Файлы пакета:",
            "- основное видео и обложка;",
            "- папка shorts — вертикальные ролики;",
            "- metadata.json / metadata.csv — метаданные для загрузки.",
            "",
            f"Источник: {rec.get('source_url') or ''}".strip(),
            "",
        ]
        (out_dir / "README.txt").write_text("\n".join(readme), encoding="utf-8")
        copied.append("README.txt")
    except OSError:
        pass
    with (out_dir / "metadata.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["type", "title", "description", "tags", "file", "preview", "duration", "source_url", "channel", "template"])
        for it in items:
            writer.writerow([
                it.get("type", ""), it.get("title", ""), it.get("description", ""), it.get("tags", ""),
                it.get("file", ""), it.get("preview", ""), it.get("duration", ""),
                it.get("source_url", ""), it.get("channel", ""), it.get("template", ""),
            ])
    copied.append("metadata.csv")
    try:
        rel_out = out_dir.relative_to(OUTPUT_DIR).as_posix()
    except ValueError:
        rel_out = str(out_dir)
    return {
        "ok": True,
        "record_id": rid,
        "template": chosen,
        "items": len(items),
        "files": copied,
        "errors": errors,
        "export_dir": str(out_dir),
        "export_rel": rel_out,
    }
