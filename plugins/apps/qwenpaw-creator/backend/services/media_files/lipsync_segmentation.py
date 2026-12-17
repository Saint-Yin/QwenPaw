# -*- coding: utf-8 -*-
"""Silence-aware segmentation/windowing for 口型对准 driving audio.

Models cap the driving ``reference_audio`` per clip (wan3.0 15s, HappyWan 45s).
Rather than refusing an over-length track, Creator derives a clip-length window:

- :func:`select_best_window` picks the highest-energy contiguous ``seconds``
  window (loudest sung passage), so a capped single clip lands on singing, not
  an instrumental intro.
- :func:`cached_window` materialises that window once (content-addressed cache)
  and is what the r2v resolver uses to auto-cut to the model ceiling.
- :func:`plan_chunks` is the whole-song plan: split the track into chunks of at
  most the model ceiling, snapping cut points to nearby silence so a phrase is
  never split mid-mouth. It backs the future N-element lipsync orchestrator.
"""

import hashlib
import os
from pathlib import Path
import re
import subprocess

import numpy as np

from services.runtime_files.runtime_dependencies import resolve_ffmpeg
from utils.logger import setup_logger

logger = setup_logger("creator.media_files.lipsync_segmentation")

LIPSYNC_MIN_CHUNK_SECONDS = 2.0
# Vocal intervals closer than this are one continuous sung region.
_VOCAL_MERGE_GAP_SECONDS = 1.0
_ENERGY_WINDOW_STEP_SECONDS = 0.25
_CORR_SAMPLE_RATE = 8000
_SILENCE_NOISE = "-32dB"
_SILENCE_MIN_SECONDS = 0.35


def _decode_mono(target: str, executable: str) -> np.ndarray | None:
    try:
        result = subprocess.run(
            [
                executable, "-v", "error", "-nostdin", "-i", target,
                "-map", "0:a:0", "-ac", "1", "-ar", str(_CORR_SAMPLE_RATE),
                "-f", "s16le", "-",
            ],
            check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=120,
        )
    except Exception as error:  # noqa: BLE001
        logger.warning("lipsync window: decode failed for %s (%s)", target, error)
        return None
    if not result.stdout:
        return None
    return np.frombuffer(result.stdout, dtype=np.int16).astype(np.float64)


def _rms_envelope(samples: np.ndarray, per_second: float) -> np.ndarray:
    step = max(1, int(_CORR_SAMPLE_RATE / per_second))
    usable = len(samples) // step * step
    if usable == 0:
        return np.asarray([0.0])
    return np.sqrt((samples[:usable].reshape(-1, step) ** 2).mean(axis=1))


def select_best_window(
    source: str,
    seconds: float,
    executable: str | None = None,
) -> float:
    """Start offset of the highest-energy contiguous ``seconds`` window."""

    executable = executable or resolve_ffmpeg() or "ffmpeg"
    samples = _decode_mono(source, executable)
    if samples is None or len(samples) == 0:
        return 0.0
    envelope = _rms_envelope(samples, 1.0 / _ENERGY_WINDOW_STEP_SECONDS)
    span = max(1, int(round(seconds / _ENERGY_WINDOW_STEP_SECONDS)))
    if span >= len(envelope):
        return 0.0
    # Rolling window sum of squared energy (RMS already magnitude).
    squared = envelope**2
    cumulative = np.concatenate([[0.0], np.cumsum(squared)])
    totals = cumulative[span:] - cumulative[:-span]
    index = int(np.argmax(totals))
    return index * _ENERGY_WINDOW_STEP_SECONDS


def cut_window(
    source: Path,
    start_seconds: float,
    seconds: float,
    output: Path,
    executable: str | None = None,
) -> Path:
    """Re-encode ``[start, start+seconds)`` of *source* to *output*."""

    executable = executable or resolve_ffmpeg() or "ffmpeg"
    output.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            executable, "-v", "error", "-nostdin", "-y",
            "-ss", f"{max(start_seconds, 0.0):.3f}", "-t", f"{seconds:.3f}",
            "-i", os.fspath(source), os.fspath(output),
        ],
        check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=180,
    )
    return output


def cached_window(
    source: Path,
    seconds: float,
    cache_dir: Path,
    *,
    source_identity: str,
) -> tuple[Path, float]:
    """Content-addressed highest-energy ``seconds`` window of *source*."""

    key = hashlib.sha256(
        f"{source_identity}|{source.name}|{seconds:.2f}".encode(),
    ).hexdigest()[:16]
    suffix = source.suffix or ".mp3"
    target = cache_dir / f"lipsync-{key}-{seconds:.2f}{suffix}"
    if target.is_file() and target.stat().st_size > 0:
        return (target, select_best_window(os.fspath(source)))
    start = select_best_window(os.fspath(source), seconds)
    cut_window(source, start, seconds, target)
    if not target.is_file() or target.stat().st_size == 0:
        raise RuntimeError(f"lipsync window cut produced no bytes: {target}")
    return (target, start)


def _silence_boundaries(source: str, executable: str) -> list[float]:
    """Midpoints of short silences, candidate cut points (seconds)."""

    try:
        result = subprocess.run(
            [
                executable, "-hide_banner", "-nostdin", "-i", source,
                "-af", f"silencedetect=noise={_SILENCE_NOISE}:d={_SILENCE_MIN_SECONDS}",
                "-f", "null", "-",
            ],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=180,
        )
    except Exception:  # noqa: BLE001 - fall back to hard cuts
        return []
    starts = [float(m) for m in re.findall(r"silence_start:\s*([0-9.]+)", result.stderr)]
    ends = [float(m) for m in re.findall(r"silence_end:\s*([0-9.]+)", result.stderr)]
    return [round((s + e) / 2, 3) for s, e in zip(starts, ends)]


def _merge_vocal_ranges(
    ranges: list[tuple[float, float]],
) -> list[tuple[float, float]]:
    merged: list[tuple[float, float]] = []
    for start, end in sorted(ranges):
        if end <= start:
            continue
        if merged and start - merged[-1][1] <= _VOCAL_MERGE_GAP_SECONDS:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def plan_chunks(
    source: Path,
    max_seconds: float,
    *,
    vocal_ranges: list[tuple[float, float]] | None = None,
    vocal_max_seconds: float | None = None,
    executable: str | None = None,
) -> list[tuple[float, float]]:
    """Split into chunks, capping vocal-bearing chunks for lip-sync.

    Vocal-bearing regions (from ASR ``vocal_ranges``) are cut into chunks of
    at most ``vocal_max_seconds`` (default: the model ceiling
    ``max_seconds``) so the provider's per-clip limit is honoured; when a
    caller passes a smaller cap it applies to vocal chunks only, while
    non-vocal gaps stay as single "normal" chunks up to ``max_seconds``.
    Cut points snap to nearby silence so a sung phrase is not split
    mid-mouth. With no ``vocal_ranges`` the whole track is treated as vocal.
    """

    executable = executable or resolve_ffmpeg() or "ffmpeg"
    samples = _decode_mono(os.fspath(source), executable)
    if samples is None:
        raise RuntimeError("lipsync plan: cannot decode driving audio")
    total = len(samples) / _CORR_SAMPLE_RATE
    boundaries = _silence_boundaries(os.fspath(source), executable)
    vocal = (
        _merge_vocal_ranges(vocal_ranges)
        if vocal_ranges is not None
        else [(0.0, total)]
    )
    cap = max_seconds if vocal_max_seconds is None else vocal_max_seconds

    def vocal_at(cursor: float) -> tuple[float, float] | None:
        for start, end in vocal:
            if start - _VOCAL_MERGE_GAP_SECONDS <= cursor < end:
                return (start, end)
        return None

    def next_vocal_start(cursor: float) -> float:
        for start, _end in vocal:
            if start > cursor:
                return start
        return total

    chunks: list[tuple[float, float]] = []
    cursor = 0.0
    while cursor < total - 0.05:
        region = vocal_at(cursor)
        if region is None:
            # Non-vocal gap: one normal chunk up to the next vocal or ceiling.
            end = min(next_vocal_start(cursor), cursor + max_seconds, total)
        else:
            end = min(cursor + cap, region[1], total)
        if end < total - 0.05:
            snaps = [
                b
                for b in boundaries
                if cursor + LIPSYNC_MIN_CHUNK_SECONDS <= b <= end
            ]
            if snaps:
                end = snaps[-1]
        if end - cursor < LIPSYNC_MIN_CHUNK_SECONDS:
            end = min(cursor + LIPSYNC_MIN_CHUNK_SECONDS, total)
        chunks.append((cursor, end))
        cursor = end
    return chunks