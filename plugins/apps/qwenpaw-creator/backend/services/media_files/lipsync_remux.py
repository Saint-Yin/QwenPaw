# -*- coding: utf-8 -*-
"""Mux the 口型对准 driving track back onto the produced clip (similarity-gated).

The provider keeps the driving ``reference_audio`` as the finished soundtrack,
but the returned track can differ from the source by a hair (re-encode, a
sub-second pad/offset). Instead of blindly re-muxing, this step *measures* the
produced audio against the original driving file:

- normalized FFT cross-correlation (mono 8 kHz) yields
    * ``similarity`` — how much the produced track really is the source, and
    * ``lag``        — the sub-second shift the provider introduced.
- ``similarity >= LIPSYNC_SIMILARITY_MIN`` means the measured lag is
  trustworthy, so the original is aligned to the video timeline by ``lag``
  (delay or head-trim) before muxing.
- A weak match means the provider re-sang instead of keeping the track. The
  original is STILL muxed (soundtrack consistency across segments is the
  contract) at offset 0, with a warning that this segment's mouth shapes
  follow the provider's own audio and may not align — regenerate it if the
  desync matters.

Alignment derivation: with ``x`` = driving and ``y`` = produced,
``c[L] = sum_n x[n+L] y[n]`` peaks at ``L = -s`` when ``y[n] = x[n-s]`` (the
produced content is delayed by ``s``). Hence ``s = -lag``; ``s > 0`` delays the
driving input, ``s < 0`` trims ``|s|`` from the driving head.
"""

from dataclasses import replace
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
from urllib.parse import urlsplit
from urllib.request import url2pathname

import numpy as np

from services.runtime_files.media_probe import probe_media
from services.runtime_files.runtime_dependencies import resolve_ffmpeg
from utils.logger import setup_logger

from .secure_video_stream import MaterializedVideo

logger = setup_logger("creator.media_files.lipsync_remux")

# Correlation floor: below this the produced track is not the source (the
# provider re-sang), so muxing the original would desync the lips.
LIPSYNC_SIMILARITY_MIN = 0.6
# How far the aligned driving audio may fall short of the produced clip before
# we refuse (a much shorter track cannot cover the video, so do not guess).
LIPSYNC_MAX_TAIL_SHORTFALL_SECONDS = 1.5
# Lag search window (the provider drift is documented as sub-second).
_LAG_SEARCH_SECONDS = 2.0
# Shifts below this are noise; mux without any alignment filter.
_SHIFT_EPSILON_SECONDS = 0.01
_CORR_SAMPLE_RATE = 8000


def _local_path(uri: str) -> Path | None:
    split = urlsplit(uri)
    if split.scheme not in ("", "file"):
        return None
    return Path(url2pathname(split.path))


def _decode_mono(target: str, executable: str) -> np.ndarray | None:
    """Decode any media's first audio stream to mono s16 @ 8 kHz."""

    try:
        result = subprocess.run(
            [
                executable,
                "-v",
                "error",
                "-nostdin",
                "-i",
                target,
                "-map",
                "0:a:0",
                "-ac",
                "1",
                "-ar",
                str(_CORR_SAMPLE_RATE),
                "-f",
                "s16le",
                "-",
            ],
            check=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=120,
        )
    except Exception as error:  # noqa: BLE001 - treat as "cannot align"
        logger.warning("lipsync align: decode failed for %s (%s)", target, error)
        return None
    if not result.stdout:
        return None
    return np.frombuffer(result.stdout, dtype=np.int16).astype(np.float64)


def _similarity_and_shift(
    driving: np.ndarray,
    produced: np.ndarray,
) -> tuple[float, float]:
    """Return ``(similarity, lag_seconds)`` for produced vs driving."""

    size = 1 << int(np.ceil(np.log2(len(driving) + len(produced))))
    spectrum = np.fft.rfft(driving, size) * np.conj(np.fft.rfft(produced, size))
    corr = np.fft.irfft(spectrum, size)
    window = int(_LAG_SEARCH_SECONDS * _CORR_SAMPLE_RATE)
    corr = np.concatenate([corr[-window:], corr[:window]])
    norm = float(np.linalg.norm(driving) * np.linalg.norm(produced))
    if norm == 0.0:
        return (0.0, 0.0)
    index = int(np.argmax(np.abs(corr)))
    similarity = float(corr[index] / norm)
    lag_seconds = (index - window) / _CORR_SAMPLE_RATE
    return (similarity, lag_seconds)


def remux_materialized_lipsync_audio(
    video: MaterializedVideo,
    driving_audio_uri: str,
) -> MaterializedVideo:
    """Align + mux the original driving track when it provably matches.

    Returns the input unchanged when the driving file is unavailable, when
    alignment cannot be measured, when similarity is below
    :data:`LIPSYNC_SIMILARITY_MIN` (provider re-sang), or when the aligned
    track cannot cover the clip within
    :data:`LIPSYNC_MAX_TAIL_SHORTFALL_SECONDS` (defer to Agent/human).
    """

    driving = _local_path(driving_audio_uri or "")
    if driving is None or not driving.is_file():
        logger.warning(
            "lipsync remux skipped: driving audio not a local file: %s",
            driving_audio_uri[:120],
        )
        return video
    executable = resolve_ffmpeg() or "ffmpeg"
    produced_probe = probe_media(video.path, ffmpeg_path=executable)
    source_probe = probe_media(os.fspath(driving), ffmpeg_path=executable)
    if produced_probe.duration_seconds is None or source_probe.duration_seconds is None:
        logger.warning("lipsync remux skipped: unprobeable duration")
        return video

    driving_pcm = _decode_mono(os.fspath(driving), executable)
    produced_pcm = _decode_mono(os.fspath(video.path), executable)
    if driving_pcm is None or produced_pcm is None:
        logger.warning("lipsync remux skipped: could not align (no audio)")
        return video
    similarity, lag_seconds = _similarity_and_shift(driving_pcm, produced_pcm)
    if similarity >= LIPSYNC_SIMILARITY_MIN:
        shift = -lag_seconds  # produced = driving delayed by ``shift``
    else:
        # Provider re-sang: the measured lag is meaningless. Mux the original
        # at offset 0 anyway so every segment carries the same soundtrack,
        # and warn that this segment's lips follow the provider's audio.
        shift = 0.0
        logger.warning(
            "lipsync remux: similarity %.3f < %.2f (provider did not keep the "
            "driving track); muxing the original at offset 0 for soundtrack "
            "consistency — mouth shapes in this segment follow the provider's "
            "own audio and may not align; regenerate this segment if the "
            "desync matters",
            similarity,
            LIPSYNC_SIMILARITY_MIN,
        )
    aligned_seconds = (
        source_probe.duration_seconds + max(shift, 0.0) - max(-shift, 0.0)
    )
    if (
        produced_probe.duration_seconds - aligned_seconds
        > LIPSYNC_MAX_TAIL_SHORTFALL_SECONDS
    ):
        logger.warning(
            "lipsync remux skipped: aligned driving %.2fs cannot cover the "
            "%.2fs clip; deferring to Agent",
            aligned_seconds,
            produced_probe.duration_seconds,
        )
        return video

    descriptor, name = tempfile.mkstemp(
        prefix="lipsync-remux-",
        suffix=video.path.suffix or ".mp4",
        dir=video.path.parent,
    )
    os.close(descriptor)
    output = Path(name)
    # Align the original to the produced track's timeline. ``adelay``
    # (prepend silence) is the reliable positive-shift mechanism — an
    # ``-itsoffset`` input option was measured to not move the audio; a
    # negative shift advances the original by trimming its head.
    arguments = [executable, "-v", "error", "-nostdin", "-y", "-i", os.fspath(video.path)]
    if shift > _SHIFT_EPSILON_SECONDS:
        milliseconds = int(round(shift * 1000))
        arguments.extend(
            [
                "-i",
                os.fspath(driving),
                "-filter_complex",
                f"[1:a]adelay={milliseconds}:all=1[a]",
                "-map",
                "0:v:0",
                "-map",
                "[a]",
            ],
        )
    elif shift < -_SHIFT_EPSILON_SECONDS:
        arguments.extend(
            [
                "-ss",
                f"{-shift:.3f}",
                "-i",
                os.fspath(driving),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
            ],
        )
    else:
        arguments.extend(
            [
                "-i",
                os.fspath(driving),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
            ],
        )
    arguments.extend(["-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-shortest"])
    if video.container in {"mp4", "quicktime"}:
        arguments.extend(["-movflags", "+faststart"])
    try:
        subprocess.run(
            [*arguments, os.fspath(output)],
            check=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=300,
        )
        remuxed = probe_media(output, ffmpeg_path=executable)
        if not remuxed.has_audio:
            raise subprocess.SubprocessError("remuxed clip has no audio track")
        digest = hashlib.sha256()
        with output.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        result = replace(
            video,
            path=output,
            sha256=digest.hexdigest(),
            size_bytes=output.stat().st_size,
        )
    except Exception as error:  # noqa: BLE001 - keep the paid provider bytes
        output.unlink(missing_ok=True)
        logger.warning(
            "lipsync remux failed (%s); keeping provider audio", error,
        )
        return video
    video.path.unlink(missing_ok=True)
    logger.info(
        "lipsync remux applied: similarity=%.3f shift=%+.3fs published=%.2fs",
        similarity,
        shift,
        remuxed.duration_seconds or -1.0,
    )
    return result