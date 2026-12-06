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

def test_status_subjects_use_the_payload_ordinal_order() -> None:
    from types import SimpleNamespace

    def version(vid, kind, created, name, logical=None, file_id=None):
        return SimpleNamespace(
            version_id=vid,
            media_kind=kind,
            created_at=created,
            name=name,
            logical_asset_id=logical or f"asset-{vid}",
            file_id=file_id or f"file-{vid}",
        )

    versions = {
        "v-wang": version("v-wang", "image", "2026-12-06T11:03:39.935Z", "wang_yousheng_boxed.jpg"),
        "v-clip": version("v-clip", "video", "2026-12-06T11:03:40.097Z", "clip.mp4"),
        "v-wushi": version("v-wushi", "image", "2026-12-06T11:03:40.203Z", "wushi_soldier_boxed.jpg"),
        "v-sturdy": version("v-sturdy", "image", "2026-12-06T11:03:40.235Z", "person_sturdy_man.png"),
        "v-young": version("v-young", "image", "2026-12-06T11:03:40.256Z", "person_young_man.png"),
        "v-bg": version("v-bg", "image", "2026-12-06T11:03:40.300Z", "street.png"),
        "v-person": version(
            "v-person", "image", "2026-12-06T11:03:40.400Z", "crop.png",
            logical="person-abc",
        ),
    }
    snap = SimpleNamespace(
        project=SimpleNamespace(
            assets=SimpleNamespace(source_versions_by_id=versions),
            settings=SimpleNamespace(replica_background="v-bg"),
        ),
    )

    subjects = video_replica._status_subjects(snap)

    assert [item["ordinal"] for item in subjects] == [1, 2, 3, 4]
    assert [item["name"] for item in subjects] == [
        "wang_yousheng_boxed.jpg",
        "wushi_soldier_boxed.jpg",
        "person_sturdy_man.png",
        "person_young_man.png",
    ]


def test_status_reports_the_saved_role_binding() -> None:
    from types import SimpleNamespace

    def version(vid, created, name):
        return SimpleNamespace(
            version_id=vid,
            media_kind="image",
            created_at=created,
            name=name,
            logical_asset_id=f"asset-{vid}",
            file_id=f"file-{vid}",
        )

    versions = {
        "v-wang": version("v-wang", "2026-12-06T11:03:39.9Z", "wang.jpg"),
        "v-wushi": version("v-wushi", "2026-12-06T11:03:40.2Z", "wushi.jpg"),
        "v-sturdy": version("v-sturdy", "2026-12-06T11:03:40.3Z", "sturdy.png"),
        "v-young": version("v-young", "2026-12-06T11:03:40.4Z", "young.png"),
    }
    settings = SimpleNamespace(
        replica_background=None,
        replica_targets=[
            SimpleNamespace(person_version_id="v-wang", subject_index=2),
            SimpleNamespace(person_version_id="v-wushi", subject_index=3),
        ],
        replica_last_prompt="",
        replica_last_error="",
        replica_adhoc=True,
        replica_template_id=None,
    )
    snap = SimpleNamespace(
        project=SimpleNamespace(
            assets=SimpleNamespace(source_versions_by_id=versions),
            settings=settings,
            timelines=SimpleNamespace(
                items={"timeline:main": SimpleNamespace(elements_by_id={})},
            ),
        ),
        generation=1,
    )
    services = SimpleNamespace(
        projects=SimpleNamespace(read=lambda _project_id: snap),
    )

    status = video_replica.replica_status(services, "project-x")

    assert status["targets"] == [
        {"anchorOrdinal": 1, "anchorName": "wang.jpg", "targetOrdinal": 3},
        {"anchorOrdinal": 2, "anchorName": "wushi.jpg", "targetOrdinal": 4},
    ]
