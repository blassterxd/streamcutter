# -*- coding: utf-8 -*-
"""Анализ громкости/реакций по звуку: стриминговый декод в 8 кГц и поиск пиков."""
from __future__ import annotations

import math
import re
import subprocess
from array import array
from typing import List, Optional, Sequence, Tuple

from .config import ffmpeg_exe


def _rms_scores(chunks: Sequence[bytes], sample_rate: int, frame_sec: float) -> List[Tuple[float, float]]:
    """Считает RMS по фрагментам и возвращает [(время_центра, rms), ...]."""
    out: List[Tuple[float, float]] = []
    total_samples = 0
    for raw in chunks:
        if not raw:
            continue
        try:
            import numpy as np  # type: ignore
            arr = np.frombuffer(raw, dtype=np.int16).astype("float32")
            rms = float(np.sqrt(np.mean(arr * arr))) if arr.size else 0.0
            n = int(arr.size)
        except Exception:  # noqa: BLE001
            samples = array("h")
            samples.frombytes(raw)
            n = len(samples)
            if n == 0:
                continue
            rms = math.sqrt(sum(float(v) * float(v) for v in samples) / n)
        t = (total_samples + n / 2.0) / float(sample_rate or 8000)
        total_samples += n
        out.append((t, rms))
    return out


def _rms_chunk(raw: bytes) -> float:
    if not raw:
        return 0.0
    try:
        import numpy as np  # type: ignore
        arr = np.frombuffer(raw, dtype=np.int16).astype("float32")
        return float(np.sqrt(np.mean(arr * arr))) if arr.size else 0.0
    except Exception:  # noqa: BLE001
        samples = array("h")
        samples.frombytes(raw)
        if not samples:
            return 0.0
        return math.sqrt(sum(float(v) * float(v) for v in samples) / len(samples))


def detect_peaks_from_rms(rms_values: Sequence[Tuple[float, float]], threshold_factor: float = 1.45) -> List[dict]:
    """Выделяет громкие участки относительно глобального и локального уровня.

    Глобальный порог ловит обычные реакции. Локальный (скользящая медиана ±15 с)
    помогает заметить крик/смех даже на фоне громкой игры или музыки.
    """
    if not rms_values:
        return []
    vals = sorted(v for _, v in rms_values)
    median = vals[len(vals) // 2]
    mean = sum(vals) / float(len(vals))
    baseline = max(60.0, median, mean * 0.75)
    p90 = vals[min(len(vals) - 1, int(len(vals) * 0.9))]
    threshold = max(baseline * float(threshold_factor), p90 * 0.9)
    if threshold <= 1.0:
        return []
    n = len(rms_values)
    local_half = 15
    local_medians: List[float] = []
    if n >= 30:
        seq = [float(v) for _, v in rms_values]
        for i in range(n):
            lo = max(0, i - local_half)
            hi = min(n, i + local_half + 1)
            chunk = sorted(seq[lo:hi])
            local_medians.append(chunk[len(chunk) // 2])
    qualified: List[bool] = []
    for i, (_, val) in enumerate(rms_values):
        ok = val >= threshold
        if not ok and local_medians:
            local_med = max(60.0, local_medians[i])
            # Небольшой локальный всплеск тоже важен, если он выше фона.
            ok = val >= max(baseline * 1.12, local_med * 1.55)
        qualified.append(ok)
    peaks_raw: List[Tuple[float, float, float]] = []
    cur_s = None
    cur_e = None
    cur_max = 0.0
    for (t, val), ok in zip(rms_values, qualified):
        if ok:
            if cur_s is None:
                cur_s = t
            cur_e = t
            cur_max = max(cur_max, val)
        elif cur_s is not None:
            peaks_raw.append((cur_s, cur_e, cur_max))
            cur_s = None
            cur_max = 0.0
    if cur_s is not None:
        peaks_raw.append((cur_s, cur_e, cur_max))
    # Склеиваем короткие провалы между соседними кадрами (джиттер RMS).
    merged: List[Tuple[float, float, float]] = []
    for s, e, mx in peaks_raw:
        if merged and s - merged[-1][1] <= 0.8:
            ps, pe, pm = merged[-1]
            merged[-1] = (ps, max(pe, e), max(pm, mx))
        else:
            merged.append((s, e, mx))
    top = max((v for _, v in rms_values), default=1.0) or 1.0
    out: List[dict] = []
    for s, e, mx in merged:
        score = max(0.05, min(1.0, (mx - baseline) / max(1.0, top - baseline)))
        out.append({
            "start": round(max(0.0, s), 2),
            "end": round(max(s, e), 2),
            "time": round((s + e) / 2.0, 2),
            "score": round(score, 3),
        })
    return out


def analyze_audio_energy(
    video_path,
    frame_sec: float = 0.5,
    sample_rate: int = 8000,
    keep: Optional[Sequence[Tuple[float, float]]] = None,
    log=None,
) -> List[dict]:
    """Потоково декодирует звук и возвращает громкие участки.

    Если передан keep (склейка исходного таймлайна), пики пересчитываются в финальный таймлайн.
    """
    ff = ffmpeg_exe()
    if not ff:
        return []
    frame_bytes = max(2, int(sample_rate * frame_sec) * 2)
    cmd = [
        ff, "-v", "error", "-i", str(video_path), "-vn", "-ac", "1",
        "-ar", str(int(sample_rate)), "-f", "s16le", "-",
    ]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except Exception as exc:  # noqa: BLE001
        if log:
            try:
                log(f"Анализ звука недоступен: {exc}", "debug")
            except Exception:
                pass
        return []
    rms_values: List[Tuple[float, float]] = []
    total_samples = 0
    try:
        while True:
            buf = proc.stdout.read(frame_bytes)
            if not buf:
                break
            if len(buf) % 2:
                buf += b"\x00"
            n = len(buf) // 2
            if n <= 0:
                continue
            rms_values.append(((total_samples + n / 2.0) / float(sample_rate), _rms_chunk(buf)))
            total_samples += n
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=15)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    if proc.returncode not in (0, None):
        return []
    peaks = detect_peaks_from_rms(rms_values)
    if not keep:
        return peaks
    # Пересчёт исходных пиков в финальный таймлайн склейки.
    mapped: List[dict] = []
    offset = 0.0
    ranges = [(float(s), float(e)) for s, e in keep if float(e) > float(s)]
    for s, e in ranges:
        for pk in peaks:
            lo = max(s, float(pk["start"]))
            hi = min(e, float(pk["end"]))
            if hi <= lo:
                continue
            mapped.append({
                "start": round(offset + lo - s, 2),
                "end": round(offset + hi - s, 2),
                "time": round(offset + (lo + hi) / 2.0 - s, 2),
                "score": pk["score"],
            })
        offset += e - s
    return mapped


def score_window(peaks: Sequence[dict], start: float, end: float) -> float:
    """Максимальная сила реакции внутри окна."""
    best = 0.0
    for pk in peaks or []:
        try:
            a, b = float(pk.get("start", 0.0)), float(pk.get("end", 0.0))
        except (TypeError, ValueError):
            continue
        if b >= start and a <= end:
            best = max(best, float(pk.get("score") or 0.0))
    return best


def parse_silencedetect(stderr: str) -> List[Tuple[float, float]]:
    """Разбирает вывод ffmpeg silencedetect в интервалы реальной тишины."""
    out: List[Tuple[float, float]] = []
    start: Optional[float] = None
    for line in str(stderr or "").splitlines():
        m = re.search(r"silence_start:\s*([0-9.]+)", line)
        if m:
            try:
                start = max(0.0, float(m.group(1)))
            except ValueError:
                start = None
            continue
        m = re.search(r"silence_end:\s*([0-9.]+)", line)
        if m and start is not None:
            try:
                end = float(m.group(1))
            except ValueError:
                start = None
                continue
            if end > start + 0.05:
                out.append((round(start, 3), round(end, 3)))
            start = None
    return out


def detect_silences(
    video_path,
    threshold_db: float = -38.0,
    min_silence: float = 0.7,
    log=None,
) -> List[Tuple[float, float]]:
    """Находит паузы по реальной звуковой дорожке (только анализ, звук не меняется)."""
    ff = ffmpeg_exe()
    if not ff:
        return []
    cmd = [
        ff, "-hide_banner", "-nostats", "-i", str(video_path), "-vn",
        "-af", f"silencedetect=noise={float(threshold_db):.0f}dB:d={max(0.2, float(min_silence)):.2f}",
        "-f", "null", "-",
    ]
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            timeout=300, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:  # noqa: BLE001
        if log:
            try:
                log(f"Анализ пауз недоступен: {exc}", "debug")
            except Exception:
                pass
        return []
    err = (proc.stderr or b"").decode("utf-8", "replace")
    return parse_silencedetect(err)


def zoom_times_from_peaks(
    peaks: Sequence[dict],
    duration: float,
    limit: int = 3,
    min_score: float = 0.30,
    min_gap: float = 1.8,
) -> List[float]:
    """Выбирает таймкоды 1–3 самых сильных реакций для акцентного зума."""
    dur = max(0.0, float(duration or 0.0))
    if dur <= 0.2 or not peaks:
        return []
    candidates = []
    for pk in peaks:
        try:
            score = float(pk.get("score") or 0.0)
            t = pk.get("time")
            if t is None:
                a = float(pk.get("start", 0.0) or 0.0)
                b = float(pk.get("end", a) or a)
                t = (a + b) / 2.0
            t = float(t)
            length = max(0.0, float(pk.get("end", t) or t) - float(pk.get("start", t) or t))
        except (TypeError, ValueError):
            continue
        if score < min_score or not (0.0 <= t <= dur):
            continue
        candidates.append((score, length, t))
    candidates.sort(key=lambda item: (-item[0], -item[1], item[2]))
    selected: List[float] = []
    for _, _, t in candidates:
        if all(abs(t - old) >= min_gap for old in selected):
            selected.append(round(t, 3))
        if len(selected) >= max(1, int(limit or 1)):
            break
    return sorted(selected)
