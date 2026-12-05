"""E2E replica verification: replace two soldiers with original AI people.

Creates a fresh project over the HTTP API (no UI agent turn), uploads the
clip plus four images in the documented order, starts the replica directly,
then polls until the timeline element lands.
"""

import json
import os
import sys
import time
import uuid

import httpx

BASE = "http://127.0.0.1:8088/api/qwenpaw-creator"
RUNTIME = "/Users/saint-yin/.qwenpaw/creator-runtime"
MATERIALS = "/Users/saint-yin/projects/QwenPaw/.scratch/liyunlong"

DESC = (
    "将视频中与 wang_yousheng.jpg 中人脸一致、穿卡其色军装的士兵替换为 "
    "person_young_man.png 中的形象；将视频中与 wushi_soldier.jpg 中人脸一致、"
    "穿灰绿色军装、脸上带灰的士兵替换为 person_sturdy_man.png 中的形象。"
    "替换后的五官、发型、肤色以 person_young_man.png、person_sturdy_man.png "
    "为最高优先级，保持原人物的站姿、动作与表情节奏，写实光影与原片融合。"
    "视频中其余人物、老街背景、机位运镜、台词口型与剪辑节奏全部保持不变。"
)

FILES = [
    f"{MATERIALS}/clip_2m19.50-2m29.60.mp4",
    f"{MATERIALS}/subjects/wang_yousheng.jpg",
    f"{MATERIALS}/subjects-people/person_young_man.png",
    f"{MATERIALS}/subjects/wushi_soldier.jpg",
    f"{MATERIALS}/subjects-people/person_sturdy_man.png",
]


def main() -> None:
    client = httpx.Client(timeout=60)
    crid = f"e2e-human-{uuid.uuid4().hex[:10]}"
    resp = client.post(
        f"{BASE}/projects",
        headers={"Idempotency-Key": crid},
        json={
            "clientRequestId": crid,
            "name": "human-swap-e2e-2",
            "description": DESC,
            "scenario": "short_drama",
            "aspectRatio": "16:9",
            "resolution": "720P",
        },
    )
    resp.raise_for_status()
    project_id = resp.json()["projectId"]
    print("PROJECT:", project_id, flush=True)

    for path in FILES:
        acrid = f"asset-{uuid.uuid4().hex[:10]}"
        with open(path, "rb") as fh:
            resp = client.post(
                f"{BASE}/projects/{project_id}/assets",
                headers={"Idempotency-Key": acrid},
                data={
                    "clientRequestId": acrid,
                    "postIngestAction": "ATTACH_SOURCE",
                    "notifyAgent": "false",
                },
                files={"file": (os.path.basename(path), fh)},
            )
        print(
            "UPLOAD", os.path.basename(path), resp.status_code,
            resp.text[:80].replace("\n", " "), flush=True,
        )
        time.sleep(2)

    root = f"{RUNTIME}/{project_id}/project.json"
    snapshot = {}
    for _ in range(90):
        snapshot = json.load(open(root))
        versions = snapshot["assets"]["source_versions_by_id"]
        if len(versions) >= len(FILES):
            break
        time.sleep(2)
    print(
        "VERSIONS:",
        [
            (v.get("name"), v.get("media_kind"))
            for v in snapshot["assets"]["source_versions_by_id"].values()
        ],
        flush=True,
    )

    resp = client.post(
        f"{BASE}/projects/{project_id}/replica-run",
        json={"prompt": DESC, "resume": False},
    )
    print("REPLICA-RUN:", resp.status_code, resp.text[:120], flush=True)

    deadline = time.time() + 15 * 60
    printed_prompt = False
    while time.time() < deadline:
        time.sleep(10)
        log = f"{RUNTIME}/{project_id}/observability/logs/creator.log"
        if os.path.exists(log):
            text_log = open(log, encoding="utf-8", errors="ignore").read()
            if not printed_prompt and "replica edit prompt" in text_log:
                line = [
                    item for item in text_log.splitlines()
                    if "replica edit prompt" in item
                ][-1]
                print("EDIT PROMPT:", line[line.find("prompt="):][:260], flush=True)
                printed_prompt = True
            tail = text_log[-4000:]
            if "复刻失败" in tail or "task failed" in tail:
                print("FAILURE DETECTED", flush=True)
                print(tail[-800:], flush=True)
                break
        snapshot = json.load(open(root))
        elements = (
            snapshot["timelines"]["items"].get("timeline:main", {})
            .get("elements_by_id", {})
        )
        if elements:
            print("TIMELINE:", list(elements), flush=True)
            break
    print("DONE project_id=" + project_id, flush=True)


if __name__ == "__main__":
    sys.exit(main())