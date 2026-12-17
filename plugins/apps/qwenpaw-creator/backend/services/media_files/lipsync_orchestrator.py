# -*- coding: utf-8 -*-
"""Whole-song 口型对准 orchestration (Creator, Agent-driven).

Turns one uploaded driving-audio asset into N sequential r2v Elements whose
driving audio is a model-ceiling chunk of the song, so the whole track is
covered instead of one capped clip:

1. :func:`plan_chunks` splits the track into <= model-ceiling chunks at nearby
   silence; each chunk is re-encoded and imported as an audio SourceAssetVersion
   (``_register_audio_asset``) so it can be a ``driving_audio_version_id``.
2. One commit creates N ``R2VCreation`` Elements, sequential spans, each bound
   to its chunk + the portrait reference, with the keep-original prompt.
3. Each Element is dispatched through the normal r2v command, so the existing
   executor generates/aligns it and compose concatenates in order.

The keep-original alignment and per-clip remux already live in the r2v path;
this module only plans chunks, imports them, places Elements and dispatches.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence

from domain.errors import ValidationError
from models import config as model_config
from models.video_capabilities import video_lipsync_support
from services.project_files.facade import CreatorFileServices
from services.project_files.models import (
    DEFAULT_TIMELINE_ID,
    ElementLocation,
    R2VCreation,
    R2VGenerationPlan,
    TimelineElement,
    TimelineSpan,
)
from services.runtime_files.models import ChangeOrigin, ReviewPolicy
from utils.logger import setup_logger

from .audio_execution import _register_audio_asset
from .lipsync_segmentation import cut_window, plan_chunks

logger = setup_logger("creator.media_files.lipsync_orchestrator")

# A sanity bound: a 45 s ceiling on a ~45 min track is already extreme.
MAX_LIPSYNC_SEGMENTS = 90

DEFAULT_LIPSYNC_PROMPT = (
    "图1中的人物演唱，口型只跟随音频1里真实的人声歌词逐句精准对齐。"
    "必须完整保留音频1的原始音轨作为成片声音，旋律、歌词、人声与音频1完全一致，"
    "禁止重新生成、替换或重唱；仅生成与音轨同步的画面与口型表演。"
    "严格区分人声与伴奏：音频1中没有歌词/人声的段落（前奏、间奏、尾奏、纯伴奏）"
    "人物必须保持闭口，不得张嘴、不得随鼓点或旋律做任何口型动作，只能以呼吸、"
    "眼神、头部与肢体表演；伴奏、鼓点、和声垫不得被当作唱词驱动口型。"
    "伴随自然眨眼与轻微头部点动，电影级光影。"
)

# Marks a chunk with no sung vocals. It still keeps its driving audio so the
# soundtrack stays the original, but the runtime swaps the lip-sync instruction
# for a closed-mouth one, so instrumental sections never lip-sync to the band.
NO_VOCAL_MARKER = "【无唱词段】"
NO_VOCAL_PROMPT = (
    NO_VOCAL_MARKER
    + "本段为纯器乐/伴奏段落，没有任何人声歌词。人物全程闭口，不得张嘴、"
    "不得做口型、不得随鼓点或旋律动嘴，只以呼吸、眼神、头部与肢体动作表演；"
    "成片声音仍是音频1的原始伴奏，不得重新生成或替换。"
)


def _vocal_ranges(
    project_root: Path,
    audio_version_id: str,
) -> list[tuple[float, float]] | None:
    """ASR-derived vocal intervals (seconds) for the driving audio, if any.

    ``None`` means no transcript exists; callers must then keep every chunk on
    the lip-sync path (the prompt's own vocal/backing rules still apply).
    """

    base = project_root / "assets" / "source-intelligence"
    if not base.is_dir():
        return None
    for path in sorted(base.glob("*/*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - skip unreadable intelligence
            continue
        lines = [
            line
            for line in (
                data.get("asr") or data.get("transcript") or []
            )
            if isinstance(line, dict)
        ]
        owned = str(data.get("assetVersionId") or "") == audio_version_id
        if not owned and not any(
            str(line.get("assetVersionId") or "") == audio_version_id
            for line in lines
        ):
            continue
        ranges = [
            (line["startMs"] / 1000.0, line["endMs"] / 1000.0)
            for line in lines
            if isinstance(line.get("startMs"), (int, float))
            and isinstance(line.get("endMs"), (int, float))
            and line["endMs"] > line["startMs"]
        ]
        if ranges:
            return ranges
    return None

_MEDIA_TYPES = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
}


def _stable(prefix: str, *parts: object) -> str:
    digest = hashlib.sha256(
        "|".join(str(part) for part in parts).encode(),
    ).hexdigest()[:20]
    return f"{prefix}-{digest}"


def _indexed_source(
    services: CreatorFileServices,
    project: Any,
    project_root: Path,
    version_id: str,
) -> tuple[Path, str]:
    version = project.assets.source_versions_by_id.get(version_id)
    if version is None:
        raise ValidationError(f"口型对准音频版本不存在：{version_id}")
    indexed = project.assets.files_by_id.get(version.file_id)
    if indexed is None:
        raise ValidationError(f"口型对准音频文件未索引：{version_id}")
    path = project_root.joinpath(*PurePosixPath(indexed.relative_uri).parts)
    if not path.exists():
        raise ValidationError(f"口型对准音频文件缺失：{version_id}")
    return (path, str(version.checksum))


def _portrait_exists(project: Any, version_id: str) -> bool:
    return (
        version_id in project.assets.source_versions_by_id
        or version_id in project.assets.artifact_versions_by_id
    )


def _register_chunk(
    services: CreatorFileServices,
    *,
    project_id: str,
    parent_version_id: str,
    index: int,
    start: float,
    duration: float,
    path: Path,
) -> str:
    media_type = _MEDIA_TYPES.get(path.suffix.lower(), "audio/mpeg")
    return _register_audio_asset(
        services,
        project_id=project_id,
        idempotency_key=_stable(
            "lipsync-chunk", project_id, parent_version_id, f"{start:.3f}",
            f"{duration:.3f}",
        ),
        content=path.read_bytes(),
        media_type=media_type,
        name=f"口型对准切片 {index + 1}",
        duration_seconds=duration,
        metadata={
            "sourceKind": "lipsync_chunk",
            "parentVersionId": parent_version_id,
            "startSeconds": start,
            "durationSeconds": duration,
        },
        provenance_refs=(f"asset-version:{parent_version_id}",),
        caused_by_request_id=_stable(
            "lipsync-chunk-request", project_id, parent_version_id,
        ),
    ).source_asset_version_id


def _pick_timeline(project: Any, timeline_id: str) -> str:
    timelines = project.timelines.items
    if timeline_id:
        if timeline_id not in timelines:
            raise ValidationError(f"Timeline 不存在：{timeline_id}")
        return timeline_id
    if DEFAULT_TIMELINE_ID in timelines:
        return DEFAULT_TIMELINE_ID
    if project.timelines.order:
        return project.timelines.order[0]
    raise ValidationError("项目没有可用 Timeline")


def _normalize_agent_segments(
    segments: Sequence[Mapping[str, Any]] | None,
    max_seconds: float,
) -> list[tuple[float, float, bool]] | None:
    """Validate the Agent-authored cut plan (start, duration, vocals%).

    ASR timestamps drift by 1-3s, so the cut is the Agent's call: its explicit
    segment plan wins verbatim. Omitted → auto plan_chunks fallback.
    """

    if not segments:
        return None
    items: list[tuple[float, float, bool]] = []
    for raw in segments:
        if not isinstance(raw, Mapping):
            raise ValidationError("segments 每项必须是对象")
        try:
            start = float(raw.get("startSeconds"))
            duration = float(raw.get("durationSeconds"))
        except (TypeError, ValueError) as error:
            raise ValidationError(
                "segments 的 startSeconds/durationSeconds 必填且为数字",
            ) from error
        if start < -0.01:
            raise ValidationError("segments.startSeconds 不能为负")
        if duration <= 0.05:
            raise ValidationError("segments.durationSeconds 必须大于 0")
        if duration > max_seconds + 0.05:
            raise ValidationError(
                f"分段时长 {duration:.1f}s 超过当前模型上限 {max_seconds:g}s",
            )
        items.append(
            (round(start, 3), round(duration, 3), bool(raw.get("vocals", True))),
        )
    items.sort(key=lambda item: item[0])
    if items[0][0] > 0.5:
        raise ValidationError(
            "segments 必须从 0s 起覆盖整首（前奏也算一段，vocals=false）",
        )
    for (s1, d1, _v1), (s2, _d2, _v2) in zip(items, items[1:]):
        if s2 < s1 + d1 - 0.05:
            raise ValidationError("segments 互相重叠；请首尾相接、互不重叠")
        if s2 > s1 + d1 + 0.5:
            raise ValidationError("segments 之间存在空档；请覆盖整首、首尾相接")
    if len(items) > MAX_LIPSYNC_SEGMENTS:
        raise ValidationError(
            f"segments 数量 {len(items)} 超过上限 {MAX_LIPSYNC_SEGMENTS}",
        )
    return items


async def orchestrate_lipsync(
    services: CreatorFileServices,
    project_id: str,
    *,
    audio_version_id: str,
    portrait_version_id: str,
    prompt: str = "",
    timeline_id: str = "",
    start_seconds: float = 0.0,
    continuity: str = "chain",
    segments: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Plan, import, place and dispatch the whole-song lipsync segments."""

    mode = "independent" if str(continuity).strip() == "independent" else "chain"

    supported, max_seconds = video_lipsync_support(
        model_config.get_video_model_name(),
        model_config.get_video_backend(),
    )
    if not supported:
        raise ValidationError(
            "当前视频模型不支持口型对准；请改用 wan3.0-video / happywan",
        )
    snapshot = services.projects.read(project_id)
    project = snapshot.project
    project_root = services.projects.project_root(project_id)
    source, _checksum = _indexed_source(
        services, project, project_root, audio_version_id,
    )
    if not _portrait_exists(project, portrait_version_id):
        raise ValidationError("人物参考图 version 不存在，请先选定人物图")
    # The cut is the Agent's call when it supplies ``segments`` (ASR timestamps
    # drift by 1-3s, so they are only a reference). Otherwise fall back to the
    # automatic plan_chunks + ASR vocal detection.
    agent_segments = _normalize_agent_segments(segments, max_seconds)
    if agent_segments is not None:
        chunks = [
            (start, start + duration)
            for start, duration, _vocals in agent_segments
        ]
        vocal_flags: list[bool] | None = [
            vocals for _start, _duration, vocals in agent_segments
        ]
        vocal_ranges = None
        no_vocal_segments = sum(1 for flag in vocal_flags if not flag)
    else:
        chunks = plan_chunks(source, max_seconds)
        vocal_flags = None
        # Chunks that overlap no ASR vocal interval are instrumental/backing.
        vocal_ranges = _vocal_ranges(project_root, audio_version_id)
        no_vocal_segments = 0
    if not chunks:
        raise ValidationError("驱动音频无法切片")
    if len(chunks) > MAX_LIPSYNC_SEGMENTS:
        raise ValidationError(
            f"驱动音频需要 {len(chunks)} 段，超过上限 {MAX_LIPSYNC_SEGMENTS} 段；"
            "请缩短音频或改用更长上限的模型",
        )

    keep_prompt = (prompt or "").strip() or DEFAULT_LIPSYNC_PROMPT
    cache_dir = project_root / "runtime" / "media-cache" / "lipsync-chunks"
    cache_dir.mkdir(parents=True, exist_ok=True)

    # Phase 1: cut each chunk to disk and import it as an audio asset. These
    # commits take the lifecycle lock individually, so they happen before the
    # element commit (never while holding that lock).
    registered: list[tuple[str, float, float]] = []
    for index, (start, end) in enumerate(chunks):
        duration = round(end - start, 3)
        chunk_path = cache_dir / (
            f"seg{index:03d}-{start:.2f}-{duration:.2f}{source.suffix or '.mp3'}"
        )
        if not chunk_path.is_file() or chunk_path.stat().st_size == 0:
            cut_window(source, start, duration, chunk_path)
        version_id = _register_chunk(
            services,
            project_id=project_id,
            parent_version_id=audio_version_id,
            index=index,
            start=start,
            duration=duration,
            path=chunk_path,
        )
        registered.append((version_id, start, duration))

    # Phase 2: one commit creates the N sequential Elements. Whether they
    # chain (each segment anchored on its predecessor's last frame) is the
    # Agent's call via ``continuity``: "chain" for one continuous take,
    # "independent" when shots/scenes change and continuity is not wanted.
    target_timeline = ""
    with services.projects.lifecycle_lock(project_id):
        base = services.projects.read(project_id)
        target_timeline = _pick_timeline(base.project, timeline_id)
        candidate = base.project.model_dump(mode="json")
        timeline_json = candidate["timelines"]["items"][target_timeline]
        ticks = int(timeline_json.get("ticks_per_second") or 1000)
        # Timeline is a StrictModel with NO ``order`` field: element order is
        # carried by each Element's span.start_tick (elements_at sorts by
        # (start_tick, element_id)). Writing an ``order`` key here raised
        # extra_forbidden and aborted the whole commit.
        total = len(registered)
        cursor_tick = int(round(max(start_seconds, 0.0) * ticks))
        element_ids = [
            _stable(
                "lipsync-element",
                project_id,
                audio_version_id,
                f"{start:.2f}",
                f"{duration:.2f}",
            )
            for _version_id, start, duration in registered
        ]
        for index, (version_id, _start, duration) in enumerate(registered):
            element_id = element_ids[index]
            chained = mode == "chain" and index > 0
            predecessor = element_ids[index - 1] if chained else None
            has_vocals = True
            if vocal_flags is not None:
                has_vocals = vocal_flags[index]
            elif vocal_ranges is not None:
                chunk_end = _start + duration
                has_vocals = any(
                    vs < chunk_end - 0.05 and ve > _start + 0.05
                    for vs, ve in vocal_ranges
                )
            # Instrumental chunks are labelled distinctly in the timeline so
            # "口型对准" never implies a closed-mouth backing segment lip-syncs.
            segment_kind = "口型对准" if has_vocals else "伴奏段"
            segment_prompt = keep_prompt
            if not has_vocals:
                if vocal_flags is None:
                    no_vocal_segments += 1
                # Keep the chunk's audio for a correct soundtrack, but drop the
                # lip-sync objective: the runtime swaps in a closed-mouth
                # instruction when it sees NO_VOCAL_MARKER.
                segment_prompt = (
                    f"{NO_VOCAL_PROMPT}这是同一首歌曲的第 {index + 1}/{total} 段，"
                    "画面沿用同一人物与场景风格。"
                )
            elif total > 1:
                segment_prompt = (
                    f"这是同一首歌曲的第 {index + 1}/{total} 段"
                    + ("，承接上一段的动作与口型节奏。" if chained else "。")
                    + keep_prompt
                )
            creation = R2VCreation(
                intent=f"{segment_kind} {index + 1}/{total}",
                narrative=segment_prompt,
                video_prompt=segment_prompt,
                generate_audio=True,
                video_reference_version_ids=[portrait_version_id],
                driving_audio_version_id=version_id,
                # chain: anchor each segment on its predecessor's last frame so
                # the work-graph gates successors on the published video.
                # independent: plain reference video, no predecessor, so
                # segments may render in parallel.
                generation_plan=R2VGenerationPlan(
                    method="r2v_last_frame" if chained else "r2v",
                    use_storyboard=False,
                    predecessor_element_id=predecessor,
                    anchor_instruction=(
                        ""
                        if not chained
                        else (
                            "延续上一段末帧的人物、机位、光线与场景，"
                            "仅按本段音频改变口型与动作"
                        )
                    ),
                ),
            )
            element = TimelineElement(
                element_id=element_id,
                label=f"{segment_kind} {index + 1}/{total}",
                span=TimelineSpan(
                    start_tick=cursor_tick,
                    duration_tick=max(1, int(round(duration * ticks))),
                ),
                location=ElementLocation(
                    x=0.5, y=0.5, width=1.0, height=1.0,
                ),
                creation=creation,
            )
            timeline_json["elements_by_id"][element_id] = element.model_dump(
                mode="json",
            )
            cursor_tick += max(1, int(round(duration * ticks)))
        commit = services.commits.commit(
            base=base,
            candidate=candidate,
            origin=ChangeOrigin.RUNTIME_TASK,
            review_policy=ReviewPolicy.AUTO_FIX,
            caused_by_request_id=_stable(
                "lipsync-orchestrate", project_id, audio_version_id, timeline_id,
            ),
            round_id=_stable(
                "round", project_id, audio_version_id, time.time_ns(),
            ),
            transaction_id=_stable(
                "transaction", project_id, audio_version_id, time.time_ns(),
            ),
            advance_accepted_baseline=True,
            _lifecycle_lock_held=True,
        )
        services.poller.note_commit(commit.snapshot)

    # Phase 3: chain dispatches ONLY its head (successors are gated on the
    # predecessor's published video); independent has no dependencies, so all
    # segments dispatch now and may run in parallel.
    from .r2v_execution import execute_file_r2v_command

    dispatched: list[str] = []
    failed: list[dict[str, str]] = []
    targets = element_ids[:1] if mode == "chain" else list(element_ids)
    for target in targets:
        try:
            await execute_file_r2v_command(
                services,
                project_id=project_id,
                target_ref=f"element:{target}",
                arguments={"generateAudio": True},
                idempotency_key=_stable(
                    "lipsync-dispatch", project_id, target,
                ),
            )
            dispatched.append(target)
        except Exception as error:  # noqa: BLE001 - report, keep the rest
            logger.warning(
                "lipsync dispatch failed for %s: %s", target, error,
            )
            failed.append({"elementId": target, "error": str(error)[:300]})
    pending = element_ids[len(targets):]

    logger.info(
        "lipsync orchestrate: project=%s continuity=%s segments=%d "
        "dispatched=%d pending=%d failed=%d",
        project_id,
        mode,
        len(element_ids),
        len(dispatched),
        len(pending),
        len(failed),
    )
    return {
        "timelineId": target_timeline,
        "modelMaxSeconds": max_seconds,
        "continuity": mode,
        "segments": len(element_ids),
        "segmentsSource": "agent" if agent_segments is not None else "auto",
        "asrAvailable": vocal_ranges is not None,
        "noVocalSegments": no_vocal_segments,
        "elementIds": element_ids,
        "dispatched": dispatched,
        "pendingElementIds": pending,
        "failed": failed,
        "note": (
            "chain：段间链式，后继段必须等前段发布后依序派发，不要并行。"
            if mode == "chain"
            else "independent：各段独立（无 predecessor），已全部派发，可并行。"
        ),
    }