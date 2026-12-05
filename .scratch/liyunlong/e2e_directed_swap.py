"""E2E directed (targeted) replica: YOLO person crops as identity anchors.

Prompt has no image-to-image mapping, so the pipeline accepts replica_targets
(configured via persons/select). We pick the dirty-soldier crop and map it to
the sturdy-man subject image.
"""

import json
import os
import time
import uuid

import httpx

BASE = "http://127.0.0.1:8088/api/qwenpaw-creator"
RUNTIME = "/Users/saint-yin/.qwenpaw/creator-runtime"
MATERIALS = "/Users/saint-yin/projects/QwenPaw/.scratch/liyunlong"

DESC = (
    "把视频里穿灰绿色军装、脸上有灰的那个士兵替换成图2中的形象，"
    "其余人物和环境全部保持不变。"
)

FILES = [
    f"{MATERIALS}/clip_2m19.50-2m29.60.mp4",
    f"{MATERIALS}/subjects/wushi_soldier.jpg",
    f"{MATERIALS}/subjects-people/person_sturdy_man.png",
]


def main() -> None:
    client = httpx.Client(timeout=120)
    crid = f"e2e-directed-{uuid.uuid4().hex[:10]}"
    resp = client.post(
        f"{BASE}/projects",
        headers={"Idempotency-Key": crid},
        json={
            "clientRequestId": crid,
            "name": "directed-swap-soldier",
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
    for _ in range(90):
        snapshot = json.load(open(root))
        if len(snapshot["assets"]["source_versions_by_id"]) >= len(FILES):
            break
        time.sleep(2)

    print("ANALYZE persons ...", flush=True)
    resp = client.post(f"{BASE}/projects/{project_id}/persons/analyze")
    print("ANALYZE:", resp.status_code, flush=True)
    persons = resp.json().get("persons", [])
    for person in persons:
        print(
            "PERSON:",
            person.get("version_id"),
            "|",
            (person.get("description") or "")[:60],
            flush=True,
        )

    # Subject order = created_at asc: 图1 = wushi_soldier.jpg, 图2 = sturdy man.
    target = None
    for person in persons:
        text = person.get("description") or ""
        if "灰绿" in text or "灰蓝" in text or "污" in text or "脏" in text:
            target = person
            break
    if target is None and persons:
        target = persons[-1]
    if target is None:
        print("NO PERSONS EXTRACTED", flush=True)
        return

    resp = client.post(
        f"{BASE}/projects/{project_id}/persons/select",
        json={
            "selections": [
                {
                    "personId": target["version_id"],
                    "subjectIndex": 1,
                },
            ],
        },
    )
    print("SELECT:", resp.status_code, resp.text[:150], flush=True)

    resp = client.post(
        f"{BASE}/projects/{project_id}/replica-run",
        json={"prompt": DESC, "resume": False},
    )
    print("REPLICA-RUN:", resp.status_code, resp.text[:100], flush=True)

    deadline = time.time() + 15 * 60
    printed = False
    while time.time() < deadline:
        time.sleep(10)
        log = f"{RUNTIME}/{project_id}/observability/logs/creator.log"
        if os.path.exists(log):
            text_log = open(log, encoding="utf-8", errors="ignore").read()
            if not printed and "replica edit prompt" in text_log:
                line = [
                    item for item in text_log.splitlines()
                    if "replica edit prompt" in item
                ][-1]
                print("EDIT PROMPT:", line[line.find("prompt="):][:220], flush=True)
                printed = True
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