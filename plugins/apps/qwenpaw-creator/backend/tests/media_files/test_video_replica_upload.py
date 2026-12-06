# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio

from models import config as model_config
from services.media_files import video_replica


def test_segment_upload_uses_the_configured_video_transport(
    tmp_path,
    monkeypatch,
) -> None:
    segment = tmp_path / "seg0.mp4"
    segment.write_bytes(b"segment-bytes")
    captured: dict = {}

    async def provider_upload(
        path,
        *,
        api_key,
        model_name,
        media_type,
        base_url,
        protocol="",
    ):
        captured.update(
            path=path,
            api_key=api_key,
            model_name=model_name,
            media_type=media_type,
            base_url=base_url,
            protocol=protocol,
        )
        return "https://platform.agentscope.io/media/seg0.mp4"

    monkeypatch.setattr(
        video_replica,
        "upload_reference_file_for_provider",
        provider_upload,
    )
    monkeypatch.setattr(
        model_config,
        "get_video_base_url",
        lambda: "https://platform.agentscope.io/v1",
    )
    monkeypatch.setattr(
        model_config,
        "get_video_protocol",
        lambda: "DashScope（百炼）",
    )

    url = asyncio.run(
        video_replica._upload_segment(
            {"path": segment},
            "wan3.0-video",
            "sk-as-test",
        ),
    )

    assert url == "https://platform.agentscope.io/media/seg0.mp4"
    assert captured == {
        "path": segment,
        "api_key": "sk-as-test",
        "model_name": "wan3.0-video",
        "media_type": "video/mp4",
        "base_url": "https://platform.agentscope.io/v1",
        "protocol": "DashScope（百炼）",
    }


def test_bare_confirmation_reuses_the_stored_goal() -> None:
    assert (
        video_replica._replica_intent("继续", "", "详细项目描述")
        == "详细项目描述"
    )
    assert (
        video_replica._replica_intent("继续复刻！", "最近一次指令", "描述")
        == "最近一次指令"
    )
    assert video_replica._replica_intent("确认重试", "", "描述") == "描述"
    # A real edit still wins over the stored goal.
    assert (
        video_replica._replica_intent("把背景换成夜景", "旧指令", "描述")
        == "把背景换成夜景"
    )
    assert (
        video_replica._replica_intent("继续，背景保持原样", "", "描述")
        == "继续，背景保持原样"
    )