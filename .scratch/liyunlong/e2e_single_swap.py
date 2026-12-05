"""E2E single-target replica: replace the dirty soldier with the sturdy man."""

import json
import os
import time
import uuid

import httpx

BASE = "http://127.0.0.1:8088/api/qwenpaw-creator"
RUNTIME = "/Users/saint-yin/.qwenpaw/creator-runtime"
MATERIALS = "/Users/saint-yin/projects/QwenPaw/.scratch/liyunlong"

DESC = (
    "将视频中与 wushi_soldier.jpg 中人脸完全一致、身穿灰绿色军装、脸上带灰、"
    "在特写镜头中张嘴惊愕的那个士兵，替换为 person_sturdy_man.png 中的形象。"
    "注意：左侧穿卡其色军装、正面站着的士兵，中央军官，以及右侧年轻士兵"
    "都不在替换范围内，必须完全保持原样。替换后的五官、发型、肤色以 "
    "person_sturdy_man.png 为最高优先级，保持原人物的动作与表情节奏，"
    "写实光影与原片融合。视频中其余人物、老街背景、机位运镜、台词口型与"
    "剪辑节奏全部保持不变。"
)

FILES = [
    f"{MATERIALS}/clip_2m19.50-2m29.60.mp4",
    f"{MATERIALS}/subjects/wushi_soldier.jpg",
    f"{MATERIALS}/subjects-people/person_sturdy_man.png",
]


def main() -> None:
    client = httpx.Client(timeout=60)
    crid = f"e2e-single-{uuid.uuid4().hex[:10]}"
    resp = client.post(
        f"{BASE}/projects",
        headers={"Idempotency-Key": crid},
        json={
            "clientRequestId": crid,
            "name": "single-swap-soldier-exclusion",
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
        print("UPLOAD", os.path.basename(path), resp.status_code, flush=True)
        time.sleep(2)

    root = f"{RUNTIME}/{project_id}/project.json"
    for _ in range(60):
        snapshot = json.load(open(root))
        if len(snapshot["assets"]["source_versions_by_id"]) >= len(FILES):
            break
        time.sleep(2)

    resp = client.post(
        f"{BASE}/projects/{project_id}/replica-run",
        json={"prompt": DESC, "resume": False},
    )
    print("REPLICA-RUN:", resp.status_code, resp.text[:100], flush=True)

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
                print("EDIT PROMPT:", line[line.find("prompt="):][:200], flush=True)
                printed_prompt = True
            tail = text_log[-4000:]
            if "复刻失败" in tail or "task failed" in tail:
                print("FAILURE DETECTED", flush=True)
                break
        snapshot = json.load(open(root))
        if (
            snapshot["timelines"]["items"].get("timeline:main", {})
            .get("elements_by_id")
        ):
            print("TIMELINE READY", flush=True)
            break
    print("DONE project_id=" + project_id, flush=True)


if __name__ == "__main__":
    main()