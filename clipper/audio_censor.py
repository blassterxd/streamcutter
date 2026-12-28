# -*- coding: utf-8 -*-
"""Цензура звука: «бип» или тишина на матерных словах.

Также содержит функции пересчёта таймкодов при склейке фрагментов.
"""
from __future__ import annotations

import array
import math
import shutil
import subprocess
import wave
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

from .config import ffmpeg_exe


def merge_intervals(intervals: Sequence[Tuple[float, float]], gap: float = 0.0) -> List[Tuple[float, float]]:
    items = sorted((float(a), float(b)) for a, b in intervals if float(b) > float(a))
    merged: List[List[float]] = []
    for start, end in items:
        if merged and start <= merged[-1][1] + gap:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(round(a, 3), round(b, 3)) for a, b in merged]


def remap_intervals(
    intervals: Sequence[Tuple[float, float]],
    keep_ranges: Sequence[Tuple[float, float]],
) -> List[Tuple[float, float]]:
    """Переводит интервалы из исходного таймлайна в таймлайн после склейки keep_ranges."""
    result: List[Tuple[float, float]] = []
    offset = 0.0
    for ks, ke in keep_ranges:
        klen = float(ke) - float(ks)
        if klen <= 0:
            continue
        for s, e in intervals:
            a = max(float(s), float(ks))
            b = min(float(e), float(ke))
            if b - a > 0.01:
                result.append((offset + (a - ks), offset + (b - ks)))
        offset += klen
    result.sort()
    merged: List[Tuple[float, float]] = []
    for s, e in result:
        if merged and s <= merged[-1][1] + 0.02:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return [(round(a, 3), round(b, 3)) for a, b in merged]


def build_enable_expr(intervals: Sequence[Tuple[float, float]]) -> str:
    """Выражение enable= для фильтра ffmpeg: истина внутри любого из интервалов."""
    parts = []
    for s, e in intervals:
        if e - s <= 0:
            continue
        parts.append(f"between(t,{max(0.0, s):.3f},{e:.3f})")
    return "+".join(parts)


def generate_beep_wav(
    path,
    duration: float,
    intervals: Sequence[Tuple[float, float]],
    sample_rate: int = 48000,
    freq: float = 1000.0,
    amplitude: float = 0.25,
) -> None:
    """Создаёт моно-WAV длиной duration с тоном 1 кГц на заданных интервалах."""
    duration = max(0.1, float(duration))
    total = int(round(duration * sample_rate))
    samples = array.array("h", [0]) * total
    max_val = int(32767 * amplitude)
    fade = max(1, int(0.012 * sample_rate))
    two_pi_f = 2.0 * math.pi * freq / sample_rate

    for s, e in intervals:
        i0 = max(0, int(round(float(s) * sample_rate)))
        i1 = min(total, int(round(float(e) * sample_rate)))
        n = i1 - i0
        if n <= 0:
            continue
        fade_len = min(fade, max(1, n // 2))
        for k in range(n):
            env = 1.0
            if k < fade_len:
                env = k / fade_len
            elif k > n - fade_len:
                env = (n - k) / fade_len
            samples[i0 + k] = int(max_val * env * math.sin(two_pi_f * k))

    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(samples.tobytes())


def _run(cmd: List[str], timeout: int = 900) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def censor_audio(
    input_video,
    output_video,
    intervals: Sequence[Tuple[float, float]],
    mode: str = "mute",
    duration: Optional[float] = None,
    log: Optional[Callable[[str, str], None]] = None,
) -> None:
    """Заглушает/запикивает указанные интервалы в звуке, видео копируется без перекодирования."""
    input_path = Path(input_video)
    output_path = Path(output_video)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    intervals = merge_intervals(intervals, gap=0.02)

    if not intervals:
        if input_path.resolve() != output_path.resolve():
            shutil.copyfile(input_path, output_path)
        return

    ffmpeg = ffmpeg_exe()
    if not ffmpeg:
        raise RuntimeError("ffmpeg не найден")

    expr = build_enable_expr(intervals)
    if not expr:
        shutil.copyfile(input_path, output_path)
        return

    mode = (mode or "mute").lower()
    beep_wav: Optional[Path] = None
    try:
        if mode == "mute":
            filter_complex = f"[0:a:0]volume=volume=0:enable='{expr}'[aout]"
            cmd = [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(input_path),
                "-filter_complex", filter_complex,
                "-map", "0:v:0", "-map", "[aout]",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart", str(output_path),
            ]
        else:
            if duration is None:
                raise ValueError("Для режима «бип» нужна длительность")
            beep_wav = input_path.parent / f"{input_path.stem}_beep_tmp.wav"
            generate_beep_wav(beep_wav, float(duration), intervals)
            filter_complex = (
                f"[0:a:0]volume=volume=0:enable='{expr}'[a0];"
                f"[1:a:0]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo[bp];"
                f"[a0][bp]amix=inputs=2:duration=first:normalize=0,aresample=48000[aout]"
            )
            cmd = [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(input_path), "-i", str(beep_wav),
                "-filter_complex", filter_complex,
                "-map", "0:v:0", "-map", "[aout]",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart", str(output_path),
            ]
        proc = _run(cmd)
        if proc.returncode != 0 or not output_path.is_file():
            err = (proc.stderr or b"").decode("utf-8", "replace").strip()
            raise RuntimeError(f"ffmpeg не смог обработать звук: {err[-600:]}")
        if log:
            log(f"Звук обработан ({mode}), интервалов: {len(intervals)}", "debug")
    finally:
        if beep_wav is not None:
            try:
                beep_wav.unlink(missing_ok=True)
            except OSError:
                pass
