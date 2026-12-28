# -*- coding: utf-8 -*-
"""Автопоиск локальных LLM (Ollama / LM Studio) и проверка подключения."""
from __future__ import annotations

import time
from typing import Dict, List, Optional

import requests

# OpenAI-совместимые адреса локальных серверов и способы узнать список моделей.
LOCAL_PROVIDERS = (
    {
        "provider": "Ollama",
        "base_url": "http://127.0.0.1:11434/v1",
        "models_url": "http://127.0.0.1:11434/api/tags",
        "parse": "ollama",
    },
    {
        "provider": "LM Studio",
        "base_url": "http://127.0.0.1:1234/v1",
        "models_url": "http://127.0.0.1:1234/v1/models",
        "parse": "openai",
    },
)


def _model_names(payload, kind: str) -> List[str]:
    names: List[str] = []
    if not isinstance(payload, dict):
        return names
    if kind == "ollama":
        for item in payload.get("models") or []:
            if isinstance(item, dict):
                name = str(item.get("name") or item.get("model") or "").strip()
                if name and name not in names:
                    names.append(name)
    else:
        for item in payload.get("data") or []:
            if isinstance(item, dict):
                name = str(item.get("id") or item.get("name") or "").strip()
                if name and name not in names:
                    names.append(name)
    return names


def discover_local_llm(timeout: float = 1.2, probes=None) -> Dict[str, object]:
    """Ищет запущенные локальные Ollama / LM Studio и возвращает лучший вариант."""
    found: List[Dict[str, object]] = []
    errors: List[str] = []
    for probe in probes or LOCAL_PROVIDERS:
        url = str(probe.get("models_url") or "")
        provider = str(probe.get("provider") or "Local LLM")
        try:
            resp = requests.get(url, timeout=timeout)
            if resp.status_code >= 400:
                errors.append(f"{provider}: HTTP {resp.status_code}")
                continue
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{provider}: {type(exc).__name__}")
            continue
        names = _model_names(payload, str(probe.get("parse") or "openai"))
        if not names:
            errors.append(f"{provider}: нет моделей")
            continue
        found.append({
            "provider": provider,
            "base_url": str(probe.get("base_url") or "").rstrip("/"),
            "model": names[0],
            "models": names,
        })
    if found:
        best = found[0]
        return {
            "found": True,
            "provider": best["provider"],
            "base_url": best["base_url"],
            "model": best["model"],
            "models": best["models"],
            "alternatives": found[1:],
        }
    return {"found": False, "provider": "", "base_url": "", "model": "", "models": [], "errors": errors}


def _is_local_url(base_url: str) -> bool:
    low = str(base_url or "").lower()
    return any(host in low for host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"))


def resolve_llm_config(settings: dict, auto: Optional[bool] = None) -> Dict[str, str]:
    """Достаёт base_url/ключ/модель; при желании подставляет найденную локальную LLM."""
    base = str(settings.get("llm_base_url") or "").strip().rstrip("/")
    key = str(settings.get("llm_api_key") or "").strip()
    model = str(settings.get("llm_model") or "").strip()
    use_auto = bool(settings.get("llm_autodetect", True)) if auto is None else bool(auto)
    # Если выбран внешний сервис без ключа, имеет смысл поискать локальный сервер.
    if use_auto and (not base or (not key and not _is_local_url(base)) or not model):
        local = discover_local_llm(timeout=0.9)
        if local.get("found"):
            base = str(local["base_url"])
            model = str(local["model"])
            key = ""
    return {"base_url": base, "api_key": key, "model": model}


def check_llm_connection(settings: dict, timeout: float = 20.0, auto: bool = False) -> Dict[str, object]:
    """Проверяет доступность модели и делает короткий тестовый запрос."""
    cfg = resolve_llm_config(settings, auto=auto)
    base, key, model = cfg["base_url"], cfg["api_key"], cfg["model"]
    if not base:
        raise RuntimeError("Не указан адрес API (base URL)")
    if not model:
        raise RuntimeError("Не указана модель LLM")
    if not key and not _is_local_url(base):
        raise RuntimeError("Не указан API-ключ для внешнего сервиса LLM")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    started = time.perf_counter()
    try:
        listing = requests.get(base + "/models", headers=headers, timeout=min(timeout, 8.0))
    except requests.RequestException as exc:
        raise RuntimeError(f"Сервер LLM недоступен: {exc}") from exc
    available: List[str] = []
    if listing.status_code < 400:
        try:
            for item in (listing.json() or {}).get("data") or []:
                name = str((item or {}).get("id") or "").strip()
                if name:
                    available.append(name)
        except Exception:  # noqa: BLE001
            available = []
    if listing.status_code >= 400:
        raise RuntimeError(f"Сервер LLM вернул HTTP {listing.status_code}: {listing.text[:160]}")
    if available and model not in available:
        # Некоторые серверы добавляют префикс или отдают укороченные имена — не блокируем,
        # но покажем список в ответе.
        pass
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": "Ты кратко подтверждаешь работу."},
            {"role": "user", "content": "Ответь одним словом: работает"},
        ],
        "temperature": 0.0,
        "max_tokens": 16,
    }
    try:
        resp = requests.post(base + "/chat/completions", headers=headers, json=payload, timeout=timeout)
    except requests.RequestException as exc:
        raise RuntimeError(f"Не удалось выполнить тестовый запрос: {exc}") from exc
    latency_ms = int(round((time.perf_counter() - started) * 1000))
    if resp.status_code >= 400:
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise RuntimeError("Сервер вернул не JSON — проверьте base URL") from exc
    content = ((((data.get("choices") or [{}])[0]).get("message") or {}).get("content") or "").strip()
    if not content:
        raise RuntimeError("Модель вернула пустой ответ")
    return {
        "ok": True,
        "provider": "Локальная LLM" if _is_local_url(base) else "Внешний API",
        "base_url": base,
        "model": model,
        "models": available,
        "latency_ms": latency_ms,
        "reply": content[:200],
    }
