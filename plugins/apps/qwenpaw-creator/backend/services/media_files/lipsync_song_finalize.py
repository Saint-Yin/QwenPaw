# -*- coding: utf-8 -*-
"""Whole-song 口型对准收尾：拼接各段视频 + 用整条原始歌曲做一次总 mux。

段内 remux 只保证"单段可独立预览"；这里在交付侧把各段视频按 span 顺序拼成
一整条，再用**原始完整歌曲**音轨覆盖一次，音轨天然连续、没有逐段接缝裁音与
累积误差。输出写到 <project_root>/final/ 下，作为交付文件（不入时间线为不可变
资产，避免破坏已发布的 sha 不可变性）。
"""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
import subprocess
import tempfile
from typing import Any

from domain.errors import ValidationError
from services.project_files.facade import CreatorFileServices
from services.runtime_files.runtime_dependencies import (
    resolve_ffmpeg,
    resolve_ffprobe,
)
from utils.logger import setup_logger

logger = setup_logger("creator.media_files.lipsync_song_finalize")


def _indexed_path(root: Path, relative_uri: str) -> Path:
    return root.joinpath(*PurePosixPath(relative_uri).parts)


def _probe_video_seconds(path: Path, ffprobe: str) -> float:
    result = subprocess.run(
        [
            ffprobe, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=duration", "-of", "csv=p=0",
            os.fspath(path),
        ],
        capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
    )
    value = result.stdout.strip()
    if not value or value == "N/A":
        raise ValidationError(f"无法读取视频流时长：{path}")
    return float(value)


def _has_stream(path: Path, ffprobe: str, selector: str) -> bool:
    result = subprocess.run(
        [
            ffprobe, "-v", "error", "-select_streams", selector,
            "-show_entries", "stream=codec_type", "-of", "csv=p=0",
            os.fspath(path),
        ],
        capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
    )
    return bool(result.stdout.strip())


def _ordered_lipsync_elements(project: Any) -> list[Any]:
    elements: list[Any] = []
    for timeline in project.timelines.items.values():
        for element in sorted(
            timeline.elements_by_id.values(),
            key=lambda item: (item.span.start_tick, item.element_id),
        ):
            creation = element.creation
            if not element.enabled or getattr(creation, "type", "") != "r2v":
                continue
            if not getattr(creation, "driving_audio_version_id", None):
                continue
            elements.append(element)
    return elements


def _ordered_segment_videos(
    project: Any,
    root: Path,
    elements: list[Any],
) -> list[Path]:
    videos: list[Path] = []
    for element in elements:
        slot = project.assets.artifact_slots_by_id.get(
            f"element:{element.element_id}:main",
        )
        version_id = slot.selected_version_id if slot else None
        if not version_id:
            raise ValidationError(
                f"分段 {element.element_id} 还没有已发布的视频，无法整首总 mux",
            )
        version = project.assets.artifact_versions_by_id.get(version_id)
        file_id = version.file_id if version else None
        indexed = project.assets.files_by_id.get(file_id) if file_id else None
        if indexed is None:
            raise ValidationError(
                f"分段 {element.element_id} 的产物文件未索引",
            )
        videos.append(_indexed_path(root, indexed.relative_uri))
    return videos


def _full_song_source_path(
    project: Any,
    root: Path,
    elements: list[Any],
) -> Path:
    """整条原始歌曲：从任一分片资产的 metadata.parentVersionId 反查。"""
    for element in elements:
        version_id = str(
            getattr(element.creation, "driving_audio_version_id", "") or "",
        )
        version = project.assets.source_versions_by_id.get(version_id)
        meta = (version.metadata if version else {}) or {}
        parent_id = str(meta.get("parentVersionId") or "")
        if not parent_id:
            continue
        parent = project.assets.source_versions_by_id.get(parent_id)
        indexed = project.assets.files_by_id.get(parent.file_id) if parent else None
        if indexed is not None:
            return _indexed_path(root, indexed.relative_uri)
    raise ValidationError("找不到整条原始歌曲（分片缺少 parentVersionId）")


def _resolve_song_path(
    project: Any,
    root: Path,
    elements: list[Any],
    song_version_id: str | None,
) -> Path:
    if not song_version_id:
        return _full_song_source_path(project, root, elements)
    version = project.assets.source_versions_by_id.get(song_version_id)
    indexed = (
        project.assets.files_by_id.get(version.file_id) if version else None
    )
    if indexed is None:
        raise ValidationError(f"整条歌曲版本不存在：{song_version_id}")
    return _indexed_path(root, indexed.relative_uri)


def finalize_lipsync_song(
    services: CreatorFileServices,
    project_id: str,
    *,
    song_version_id: str | None = None,
    out_dir: Path | None = None,
) -> dict[str, Any]:
    """拼各段视频 + 用整条原始歌曲做一次总 mux，返回交付文件路径。"""

    snapshot = services.projects.read(project_id)
    project = snapshot.project
    root = services.projects.project_root(project_id)
    ffmpeg = resolve_ffmpeg() or "ffmpeg"
    ffprobe = resolve_ffprobe(ffmpeg_path=ffmpeg)

    elements = _ordered_lipsync_elements(project)
    if not elements:
        raise ValidationError("时间线没有口型对准分段，无法整首总 mux")
    videos = _ordered_segment_videos(project, root, elements)
    song = _resolve_song_path(project, root, elements, song_version_id)

    work = Path(tempfile.mkdtemp(prefix="lipsync-final-", dir=os.fspath(root)))
    try:
        listing = work / "segments.txt"
        listing.write_text(
            "".join(f"file '{path}'\n" for path in videos),
            encoding="utf-8",
        )
        concat_video = work / "concat.mp4"
        subprocess.run(
            [
                ffmpeg, "-y", "-v", "error", "-f", "concat", "-safe", "0",
                "-i", os.fspath(listing), "-c", "copy",
                os.fspath(concat_video),
            ],
            check=True, capture_output=True, stdin=subprocess.DEVNULL,
            timeout=600,
        )
        if not concat_video.is_file() or not _has_stream(concat_video, ffprobe, "v:0"):
            raise ValidationError("分段拼接未产出视频流；请检查各段产物是否同参数")
        video_seconds = _probe_video_seconds(concat_video, ffprobe)

        target_dir = out_dir or (root / "final")
        target_dir.mkdir(parents=True, exist_ok=True)
        output = target_dir / "lipsync-whole-song.mp4"
        # Full original song over the concatenated video, cut to the video's
        # stream duration so A/V lengths match exactly (-t, not just -shortest).
        subprocess.run(
            [
                ffmpeg, "-y", "-v", "error",
                "-i", os.fspath(concat_video), "-i", os.fspath(song),
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                "-t", f"{video_seconds:.3f}",
                "-movflags", "+faststart",
                os.fspath(output),
            ],
            check=True, capture_output=True, stdin=subprocess.DEVNULL,
            timeout=600,
        )
        if not _has_stream(output, ffprobe, "v:0") or not _has_stream(
            output, ffprobe, "a:0",
        ):
            raise ValidationError("整首总 mux 输出缺少视频或音频流")
        logger.info(
            "lipsync whole-song mux done: project=%s segments=%d video=%.2fs -> %s",
            project_id,
            len(videos),
            video_seconds,
            output,
        )
        return {
            "output": os.fspath(output),
            "segments": len(videos),
            "videoSeconds": round(video_seconds, 3),
        }
    finally:
        (work / "segments.txt").unlink(missing_ok=True)
        (work / "concat.mp4").unlink(missing_ok=True)
        try:
            work.rmdir()
        except OSError:
            pass