# -*- coding: utf-8 -*-
"""История готовых нарезок (data/history/history.json)."""
from __future__ import annotations

import json
import re
import shutil
import threading
import time
from pathlib import Path
from typing import List, Optional

from .config import CACHE_DIR, DATA_DIR, HISTORY_PATH, OUTPUT_DIR, ensure_dirs

_lock = threading.RLock()


def load_history() -> List[dict]:
    ensure_dirs()
    with _lock:
        if not HISTORY_PATH.exists():
            return []
        try:
            data = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []


def _write(items: List[dict]) -> None:
    ensure_dirs()
    tmp = HISTORY_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(HISTORY_PATH)


def add_history(record: dict) -> None:
    """Добавляет запись в начало истории (новые сверху)."""
    with _lock:
        items = load_history()
        items.insert(0, record)
        _write(items[:500])


def remove_history(record_id: str) -> bool:
    """Удаляет запись из истории по id (файлы на диске не трогает)."""
    target = str(record_id or "").strip()
    if not target:
        return False
    with _lock:
        items = load_history()
        kept = [rec for rec in items if str(rec.get("id") or "") != target]
        if len(kept) == len(items):
            return False
        _write(kept)
        return True


def _safe_file_stem(title: str, max_len: int = 46) -> str:
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", str(title or ""))
    text = re.sub(r"\s+", " ", text).strip(" .")
    if len(text) > max_len:
        cut = text[:max_len]
        pos = cut.rfind(" ")
        text = cut[:pos].rstrip(" .,;:—-") if pos >= int(max_len * 0.55) else cut.rstrip()
    return text or "video"


def rename_record_files(record_id: str) -> Optional[dict]:
    """Переименовывает файлы ролика и запись JSON под текущее название (без перекодирования)."""
    target = str(record_id or "").strip()
    if not target:
        return None
    with _lock:
        items = load_history()
        item = next((rec for rec in items if str(rec.get("id") or "") == target), None)
        if not item:
            return None
        rel = str(item.get("file") or "").replace("\\", "/")
        if not rel:
            return None
        video = OUTPUT_DIR / rel
        if not video.is_file():
            raise FileNotFoundError("Видеофайл не найден на диске")
        old_stem = video.stem
        prefix_match = re.match(r"^(\d+_)", old_stem)
        prefix = prefix_match.group(1) if prefix_match else ""
        base = _safe_file_stem(item.get("title") or old_stem, 46)
        old_json_path = video.with_suffix(".json")
        old_paths = []
        for field in ("file", "thumbnail", "preview", "description_file"):
            val = str(item.get(field) or "").replace("\\", "/")
            if val:
                p = OUTPUT_DIR / val
                if p.is_file():
                    old_paths.append((field, p))
        if old_json_path.is_file():
            old_paths.append(("_json", old_json_path))
        old_resolved = {p.resolve() for _, p in old_paths}

        new_stem = f"{prefix}{base}"
        suffix_n = 2
        while True:
            probe_paths = []
            for field, oldp in old_paths:
                if field == "file":
                    p = oldp.with_name(new_stem + oldp.suffix)
                elif field == "thumbnail":
                    p = oldp.with_name(new_stem + oldp.suffix if oldp.name == old_stem + oldp.suffix else new_stem + oldp.suffix)
                elif field == "preview":
                    p = oldp.with_name(new_stem + "_preview" + oldp.suffix)
                elif field == "description_file":
                    p = oldp.with_name(new_stem + ".description.txt")
                else:
                    p = oldp.with_name(new_stem + ".json")
                probe_paths.append((field, oldp, p))
            conflict = any(p.exists() and p.resolve() not in old_resolved for _, _, p in probe_paths)
            if not conflict:
                break
            new_stem = f"{prefix}{base}_{suffix_n}"
            suffix_n += 1
            if suffix_n > 99:
                raise OSError("Не удалось подобрать свободное имя файла")

        json_data = None
        if old_json_path.is_file():
            try:
                json_data = json.loads(old_json_path.read_text(encoding="utf-8"))
            except Exception:
                json_data = None

        updated = {}
        for field, oldp, newp in probe_paths:
            if oldp.resolve() != newp.resolve():
                oldp.replace(newp)
            if field == "_json":
                continue
            updated[field] = newp.relative_to(OUTPUT_DIR).as_posix()
        item.update(updated)
        if "_json" in {f for f, _, _ in probe_paths}:
            new_json_path = video.with_name(new_stem + ".json")
            if json_data is not None:
                if isinstance(json_data.get("record"), dict):
                    json_data["record"].update(updated)
                if item.get("preview") and "preview" in json_data:
                    json_data["preview"] = item["preview"]
                new_json_path.write_text(json.dumps(json_data, ensure_ascii=False, indent=2), encoding="utf-8")
        _write(items)
        return item


def _trash_root() -> Path:
    return OUTPUT_DIR / "_trash"


def load_trash() -> List[dict]:
    path = _trash_root() / "trash.json"
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _write_trash(items: List[dict]) -> None:
    root = _trash_root()
    root.mkdir(parents=True, exist_ok=True)
    path = root / "trash.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def trash_record_files(record_id: str) -> Optional[dict]:
    """Перемещает запись и её файлы в корзину output/_trash (можно восстановить)."""
    target = str(record_id or "").strip()
    if not target:
        return None
    with _lock:
        items = load_history()
        item = next((rec for rec in items if str(rec.get("id") or "") == target), None)
        if not item:
            return None
        paths = []
        for field in ("file", "thumbnail", "preview", "description_file"):
            rel = str(item.get(field) or "").replace("\\", "/")
            if rel:
                paths.append(rel)
        rel_video = str(item.get("file") or "").replace("\\", "/")
        if rel_video:
            paths.append(str(Path(rel_video).with_suffix(".json")).replace("\\", "/"))
            preview_rel = str(item.get("preview") or "").replace("\\", "/")
            if preview_rel:
                prev = Path(preview_rel)
                for idx in (1, 2, 3):
                    paths.append((prev.with_name(prev.stem + f"_opt{idx}.jpg")).as_posix())
        for sh in item.get("shorts") or []:
            if not isinstance(sh, dict):
                continue
            for field in ("file", "preview"):
                rel = str(sh.get(field) or "").replace("\\", "/")
                if rel:
                    paths.append(rel)
        trash_id = f"{target}_{int(time.time())}"
        dest_root = _trash_root() / trash_id
        moved = []
        seen = set()
        for rel in paths:
            if rel in seen:
                continue
            seen.add(rel)
            src = OUTPUT_DIR / rel
            if not src.is_file() or not _safe_output_file(src):
                continue
            dst = dest_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.move(str(src), str(dst))
                moved.append({"original": rel, "trashed": rel})
            except OSError:
                continue
        entries = load_trash()
        entries.insert(0, {
            "trash_id": trash_id, "record_id": target, "record": item,
            "deleted_at": time.time(), "files": moved,
        })
        _write_trash(entries[:500])
        kept = [rec for rec in items if str(rec.get("id") or "") != target]
        _write(kept)
        return {"ok": True, "trash_id": trash_id, "record_id": target, "moved": len(moved), "remaining": len(kept)}


def restore_trash(trash_id: str) -> Optional[dict]:
    """Возвращает запись и файлы из корзины обратно в output и историю."""
    target = str(trash_id or "").strip()
    if not target:
        return None
    with _lock:
        entries = load_trash()
        entry = next((x for x in entries if str(x.get("trash_id") or "") == target), None)
        if not entry:
            return None
        dest_root = _trash_root() / target
        restored = 0
        for rel in entry.get("files") or []:
            orig = str((rel or {}).get("original") or "").replace("\\", "/")
            if not orig:
                continue
            src = dest_root / orig
            dst = OUTPUT_DIR / orig
            if not src.is_file() or not _safe_output_file(dst):
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.move(str(src), str(dst))
                restored += 1
            except OSError:
                continue
        record = entry.get("record")
        if isinstance(record, dict):
            items = load_history()
            rid = str(record.get("id") or "")
            if not any(str(x.get("id") or "") == rid for x in items):
                items.insert(0, record)
                _write(items)
        shutil.rmtree(dest_root, ignore_errors=True)
        _write_trash([x for x in entries if str(x.get("trash_id") or "") != target])
        return {"ok": True, "trash_id": target, "restored_files": restored, "record": record}


def purge_trash(trash_id: Optional[str] = None) -> dict:
    """Удаляет одну запись корзины или всю корзину безвозвратно."""
    with _lock:
        entries = load_trash()
        if trash_id:
            target = str(trash_id)
            chosen = [x for x in entries if str(x.get("trash_id") or "") == target]
            kept = [x for x in entries if str(x.get("trash_id") or "") != target]
        else:
            chosen = list(entries)
            kept = []
        freed = 0
        removed = 0
        for entry in chosen:
            folder = _trash_root() / str(entry.get("trash_id") or "")
            if folder.is_dir():
                freed += _folder_size(folder)
                shutil.rmtree(folder, ignore_errors=True)
                removed += 1
        _write_trash(kept)
        return {"ok": True, "removed": removed, "freed_bytes": freed, "remaining": len(kept)}


def trash_stats() -> dict:
    entries = load_trash()
    size = _folder_size(_trash_root())
    return {"count": len(entries), "bytes": max(0, size), "items": entries[:50]}


def _folder_size(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for p in path.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            continue
    return total


def disk_stats() -> dict:
    """Размеры папок приложения и количество записей истории."""
    items = load_history()
    out_bytes = _folder_size(OUTPUT_DIR)
    drafts_dir = DATA_DIR / "drafts"
    temp_dir = CACHE_DIR / "work"
    files_count = 0
    for rec in items:
        rel = str(rec.get("file") or "").replace("\\", "/")
        if rel and (OUTPUT_DIR / rel).is_file():
            files_count += 1
    imports_dir = DATA_DIR / "imports"
    sessions_dir = imports_dir / ".upload_sessions"
    trash_bytes = _folder_size(_trash_root())
    export_bytes = _folder_size(OUTPUT_DIR / "export")
    return {
        "output_bytes": out_bytes,
        "drafts_bytes": _folder_size(drafts_dir),
        "temp_bytes": _folder_size(temp_dir),
        "vod_cache_bytes": _folder_size(CACHE_DIR / "vod"),
        "imports_bytes": max(0, _folder_size(imports_dir) - _folder_size(sessions_dir)),
        "upload_sessions_bytes": _folder_size(sessions_dir),
        "trash_bytes": trash_bytes,
        "trash_count": len(load_trash()),
        "export_bytes": export_bytes,
        "history_count": len(items),
        "video_count": files_count,
        "output_dir": str(OUTPUT_DIR),
    }


def cleanup_temp() -> dict:
    """Удаляет временные файлы рендера и битые черновики без draft.json."""
    freed = 0
    removed_dirs = 0
    temp_dir = CACHE_DIR / "work"
    if temp_dir.is_dir():
        for child in list(temp_dir.iterdir()):
            try:
                size = _folder_size(child) if child.is_dir() else child.stat().st_size
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
                freed += size
                removed_dirs += 1
            except OSError:
                continue
    drafts_dir = DATA_DIR / "drafts"
    if drafts_dir.is_dir():
        for child in list(drafts_dir.iterdir()):
            if child.is_dir() and not (child / "draft.json").is_file():
                size = _folder_size(child)
                shutil.rmtree(child, ignore_errors=True)
                freed += size
                removed_dirs += 1
    # Старые импортированные видео (7 дней) и брошенные сессии chunked-загрузки (24 часа).
    now = time.time()
    imports_dir = DATA_DIR / "imports"
    sessions_dir = imports_dir / ".upload_sessions"
    if imports_dir.is_dir():
        for child in list(imports_dir.iterdir()):
            if not child.is_file():
                continue
            try:
                if now - child.stat().st_mtime > 7 * 86400:
                    size = child.stat().st_size
                    child.unlink(missing_ok=True)
                    freed += size
                    removed_dirs += 1
            except OSError:
                continue
    if sessions_dir.is_dir():
        for child in list(sessions_dir.iterdir()):
            try:
                if child.is_file() and now - child.stat().st_mtime > 86400:
                    size = child.stat().st_size
                    child.unlink(missing_ok=True)
                    freed += size
                    removed_dirs += 1
            except OSError:
                continue
    return {"ok": True, "freed_bytes": freed, "removed": removed_dirs}


def _safe_output_file(path: Path) -> bool:
    try:
        root = OUTPUT_DIR.resolve()
        p = path.resolve()
        return p != root and root in p.parents
    except OSError:
        return False


def delete_record_files(record_id: str) -> Optional[dict]:
    """Удаляет запись истории вместе с её видео, обложками, описанием и Shorts."""
    target = str(record_id or "").strip()
    if not target:
        return None
    with _lock:
        items = load_history()
        item = next((rec for rec in items if str(rec.get("id") or "") == target), None)
        if not item:
            return None
        paths = []
        for field in ("file", "thumbnail", "preview", "description_file"):
            rel = str(item.get(field) or "").replace("\\", "/")
            if rel:
                paths.append(OUTPUT_DIR / rel)
        rel_video = str(item.get("file") or "").replace("\\", "/")
        if rel_video:
            video = OUTPUT_DIR / rel_video
            paths.append(video.with_suffix(".json"))
            preview_rel = str(item.get("preview") or "").replace("\\", "/")
            if preview_rel:
                prev = OUTPUT_DIR / preview_rel
                for idx in (1, 2, 3):
                    paths.append(prev.with_name(prev.stem + f"_opt{idx}.jpg"))
        for sh in item.get("shorts") or []:
            if not isinstance(sh, dict):
                continue
            for field in ("file", "preview"):
                rel = str(sh.get(field) or "").replace("\\", "/")
                if rel:
                    paths.append(OUTPUT_DIR / rel)
        seen = set()
        removed = []
        freed = 0
        for p in paths:
            try:
                key = p.resolve()
            except OSError:
                continue
            if key in seen or not _safe_output_file(p) or not p.is_file():
                continue
            seen.add(key)
            try:
                size = p.stat().st_size
                p.unlink()
                freed += size
                removed.append(p.relative_to(OUTPUT_DIR).as_posix())
            except OSError:
                continue
        kept = [rec for rec in items if str(rec.get("id") or "") != target]
        _write(kept)
        return {
            "ok": True,
            "deleted_id": target,
            "removed_files": removed,
            "freed_bytes": freed,
            "remaining": len(kept),
        }


def history_with_urls() -> List[dict]:
    """История с готовыми ссылками для интерфейса (и проверкой наличия файлов)."""
    items = load_history()
    result: List[dict] = []
    try:
        from .feedback import feedback_map
        ratings = feedback_map()
    except Exception:  # noqa: BLE001
        ratings = {}
    for rec in items:
        item = dict(rec)
        item["rating"] = int(ratings.get(str(item.get("id") or ""), 0) or 0)
        rel = (item.get("file") or "").replace("\\", "/")
        path = OUTPUT_DIR / rel if rel else None
        item["exists"] = bool(path and path.is_file())
        item["url"] = ("/media/" + rel) if rel else ""
        thumb = (item.get("thumbnail") or "").replace("\\", "/")
        thumb_path = OUTPUT_DIR / thumb if thumb else None
        item["thumbnail_url"] = ("/media/" + thumb) if thumb else ""
        preview = (item.get("preview") or "").replace("\\", "/")
        preview_path = OUTPUT_DIR / preview if preview else None
        item["preview_url"] = ("/media/" + preview) if preview else ""
        if preview_path and preview_path.is_file():
            try:
                item["preview_url"] += f"?v={int(preview_path.stat().st_mtime)}"
            except OSError:
                pass
        desc_file = (item.get("description_file") or "").replace("\\", "/")
        item["description_url"] = ("/media/" + desc_file) if desc_file else ""
        shorts_out = []
        for sh in item.get("shorts") or []:
            if not isinstance(sh, dict):
                continue
            s = dict(sh)
            srel = str(s.get("file") or "").replace("\\", "/")
            spath = OUTPUT_DIR / srel if srel else None
            s["exists"] = bool(spath and spath.is_file())
            s["url"] = ("/media/" + srel) if srel else ""
            sprev = str(s.get("preview") or "").replace("\\", "/")
            s["preview_url"] = ("/media/" + sprev) if sprev else ""
            spath_prev = OUTPUT_DIR / sprev if sprev else None
            if spath_prev and spath_prev.is_file():
                try:
                    s["preview_url"] += f"?v={int(spath_prev.stat().st_mtime)}"
                except OSError:
                    pass
            shorts_out.append(s)
        item["shorts"] = shorts_out
        result.append(item)
    return result
