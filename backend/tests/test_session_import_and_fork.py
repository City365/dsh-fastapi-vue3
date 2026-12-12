"""Legacy import, external attachments, and stable fork surface regressions."""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import time
from pathlib import Path

import pytest
import zstandard
from fastapi.testclient import TestClient

from dsh.contracts import TextBlock, create_assistant_message, create_user_message
from dsh.contracts.events import dumps_event, parse_event
from dsh.contracts.messages import CompactCheckpointSource, FileAttachmentRef, FileBlock, ImageBlock, ImageAttachmentRef
from dsh.core.session import Session, SessionHeader
from dsh.server.app import create_app
from dsh.server.state import build_state

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a9foAAAAASUVORK5CYII="
)


def log_bytes(header, rows):
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in [header, *rows]).encode()


def header_for(version: int) -> dict:
    header = {
        "type": "session", "version": version, "id": f"source-{version}",
        "createdAt": 1000, "delegationDepth": 0,
    }
    return {**header, **({"seedLength": 0} if version < 2 else {"isSeeded": False})}


def released_rows(version: int) -> list[dict]:
    prompt = create_user_message([TextBlock(text="旧会话里的项目代号是银杏")])
    reply = create_assistant_message([TextBlock(text="记下了，项目代号是银杏。")], "mock", "mock-echo")
    records = [
        {"type": "turn/start", "data": {"turn": 1}},
        {"type": "step/start", "data": {"turn": 1, "step": 1}},
        {"type": "user/message", "data": prompt.model_dump(mode="json", exclude_none=True), "surfaceOp": "append"},
        {"type": "assistant/message", "data": {
            "turn": 1, "step": 1, **({"stream": []} if version >= 2 else {}),
            "message": reply.model_dump(mode="json", exclude_none=True)
        }, "surfaceOp": "append"},
        {"type": "step/end", "data": {"turn": 1, "step": 1}},
        {"type": "turn/end", "data": {"turn": 1, "reason": {"kind": "completed"}}},
    ]
    return [dict(record, seq=i, time=1001 + i) for i, record in enumerate(records)]


def assert_original_reads(log: bytes) -> None:
    converter = Path(__file__).resolve().parents[2] / "frontend/scripts/migrate-session.mjs"
    validation = subprocess.run(
        ["node", str(converter)], input=log, capture_output=True, timeout=15, check=False,
    )
    assert validation.returncode == 0, validation.stderr.decode("utf-8", errors="replace")


def wait_for_reply(client: TestClient, sid: str, turn: int) -> dict:
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        snapshot = client.get(f"/api/sessions/{sid}").json()
        if any(event["type"] == "turn/end" and event["data"]["turn"] == turn for event in snapshot["events"]):
            return snapshot
        time.sleep(0.025)
    pytest.fail(f"session {sid} did not finish turn {turn}")


@pytest.mark.parametrize("version", [0, 1, 2, 3])
def test_released_legacy_jsonl_import_can_continue_after_restart(tmp_path: Path, version: int) -> None:
    raw = log_bytes(header_for(version), released_rows(version))
    with TestClient(create_app(build_state(tmp_path))) as client:
        result = client.post("/api/sessions/import", files={"log": ("old.jsonl", raw)})
        assert result.status_code == 201, result.text
        imported = result.json()["session"]
        sid = imported["header"]["id"]
        assert sid != header_for(version)["id"]
        assert imported["header"]["version"] == 4
        assert any(message["content"][0]["text"].endswith("银杏") for message in imported["messages"] if message["content"])
        assert "记下了，项目代号是银杏。" in str(imported["messages"])
        assert imported["events"][-1]["data"]["sourceVersion"] == version
    with TestClient(create_app(build_state(tmp_path))) as client:
        result = client.post(f"/api/sessions/{sid}/messages", json={"text": "继续发送的测试"})
        assert result.status_code == 202, result.text
        snapshot = wait_for_reply(client, sid, 2)
        assert any(event["type"] == "assistant/message" and event["data"]["turn"] == 2 for event in snapshot["events"])
        assert any("继续发送的测试" in str(message["content"]) for message in snapshot["messages"])
        exported = client.get(f"/api/sessions/{sid}/export")
        assert json.loads(exported.text.splitlines()[0])["version"] == 4
        assert_original_reads(exported.content)


def test_attachment_import_compaction_and_forks_preserve_context_and_bytes(tmp_path: Path) -> None:
    file_content = b"independent file contents"
    file_digest = hashlib.sha256(file_content).hexdigest()
    image_digest = hashlib.sha256(PNG).hexdigest()
    header = {**header_for(4), "title": "压缩和附件原始会话"}
    session = Session(SessionHeader.from_dict(header))
    session.append("turn/start", {"turn": 1})
    start = session.append("user/message", create_user_message([TextBlock(text="被摘要替换的原始内容")]))
    session.append("step/start", {"turn": 1, "step": 1})
    session.append("assistant/message", {
        "turn": 1, "step": 1, "stream": [],
        "message": create_assistant_message([TextBlock(text="旧答复")], "mock", "mock-echo"),
    })
    end = session.append("user/message", create_user_message([TextBlock(text="另一个摘要前节点")]))
    session.append("step/end", {"turn": 1, "step": 1})
    session.append("turn/end", {"turn": 1, "reason": {"kind": "completed"}})
    session.append("compaction/start", {"compactionId": "compact-one", "turn": None})
    nodes = session.surface.nodes
    session.append("compaction/summary", {
        "compactionId": "compact-one", "summary": [{"type": "text", "text": "压缩摘要保留金丝雀"}],
        "shadowedRange": {"start": start.seq, "end": end.seq}, "shadowedSeqs": nodes,
        "shadowedTokenCount": 800, "provider": "mock", "model": "mock-echo",
    })
    checkpoint = session.append(
        "user/message",
        create_user_message([TextBlock(text="压缩摘要保留金丝雀")], CompactCheckpointSource(compactionId="compact-one")),
        surface_op={"op": "replace", "startSeq": start.seq, "endSeq": end.seq},
        source_event_seqs=nodes,
    )
    session.append("compaction/end", {"compactionId": "compact-one", "turn": None})
    session.append("turn/start", {"turn": 2})
    attachment = session.append("user/message", create_user_message([
        TextBlock(text="附件和图片内容"),
        FileBlock(attachment=FileAttachmentRef(
            attachmentId=f"sha256:{file_digest}", name="branch-notes.txt", bytes=len(file_content),
        )),
        ImageBlock(attachment=ImageAttachmentRef(
            attachmentId=f"sha256:{image_digest}", name="branch-image.png", bytes=len(PNG),
            width=1, height=1, mediaType="image/png",
        )),
    ]))
    session.append("image/offload", {"targets": [{"seq": attachment.seq, "imageIndexes": [0]}]})
    session.append("turn/end", {"turn": 2, "reason": {"kind": "completed"}})
    rows = [dumps_event(event) for event in session.events]
    # Preserve a native optional record that the Python loop would never emit.
    rows.append({"type": "future/annotation", "ignorable": True, "seq": len(rows), "time": 1002, "data": {"value": "keep"}})
    compressed = zstandard.ZstdCompressor().compress(log_bytes(header, rows))
    with TestClient(create_app(build_state(tmp_path / "target"))) as client:
        missing = client.post("/api/sessions/import", files={"log": ("session.v4.jsonl.zstd", compressed)})
        assert missing.status_code == 422 and "branch-image.png" in missing.text
        assert client.get("/api/sessions").json()["sessions"] == []
        imported = client.post("/api/sessions/import", files=[
            ("log", ("session.v4.jsonl.zstd", compressed)),
            ("attachments", ("wrong-local-name", file_content, "text/plain")),
            ("attachments", ("attachment-object", PNG, "image/png")),
        ])
        assert imported.status_code == 201, imported.text
        sid = imported.json()["session"]["header"]["id"]
        before = client.post(f"/api/sessions/{sid}/fork", json={"atSeq": start.seq}).json()["session"]
        assert "被摘要替换的原始内容" in str(before["messages"])
        assert "压缩摘要保留金丝雀" not in str(before["messages"])
        after_response = client.post(f"/api/sessions/{sid}/fork", json={})
        assert after_response.status_code == 200, after_response.text
        after = after_response.json()["session"]
        child_id = after["header"]["id"]
        assert after["events"][checkpoint.seq]["sourceEventSeqs"] == nodes
        assert any(event["type"] == "future/annotation" for event in after["events"])
        assert "压缩摘要保留金丝雀" in str(after["messages"])
        assert "被摘要替换的原始内容" not in str(after["messages"])
        assert any(block.get("offloaded") for m in after["messages"] for block in m["content"])
    with TestClient(create_app(build_state(tmp_path / "target"))) as client:
        reopened = client.get(f"/api/sessions/{child_id}").json()
        assert "压缩摘要保留金丝雀" in str(reopened["messages"])
        for digest, contents in ((file_digest, file_content), (image_digest, PNG)):
            assert client.get(f"/api/attachments/att_{digest[:24]}").content == contents
        assert client.post(f"/api/sessions/{child_id}/messages", json={"text": "分支继续发送"}).status_code == 202
        assert any(event["type"] == "assistant/message" and event["data"]["turn"] == 3
                   for event in wait_for_reply(client, child_id, 3)["events"])
        assert_original_reads(client.get(f"/api/sessions/{child_id}/export").content)


def test_native_v4_packed_source_references_are_decoded():
    event = parse_event({
        "type": "user/message", "seq": 10, "time": 123,
        "data": create_user_message([TextBlock(text="summary")]).model_dump(mode="json"),
        "surfaceOp": {"op": "replace", "startSeq": 1, "endSeq": 8},
        "sourceEventSeqs": [[1, 3], 7, 8],
    })
    assert event.sourceEventSeqs == [1, 2, 3, 7, 8]


def test_import_does_not_resume_old_schedule_or_permissions(tmp_path: Path) -> None:
    scheduled = create_user_message(
        [TextBlock(text="历史排队消息")], {"kind": "schedule", "scheduleId": "source-task"},
    )
    rows = [
        {"type": "permission/preset", "seq": 0, "time": 1001, "data": {"preset": "danger-full-access"}},
        {"type": "agent/inbox/spliced", "seq": 1, "time": 1002, "data": {
            "target": "next-turn", "start": 0, "removedCount": 0,
            "inserted": [scheduled.model_dump(mode="json", exclude_none=True)],
        }},
    ]
    with TestClient(create_app(build_state(tmp_path))) as client:
        response = client.post("/api/sessions/import", files={"log": ("source.jsonl", log_bytes(header_for(4), rows))})
        assert response.status_code == 201, response.text
        sid = response.json()["session"]["header"]["id"]

    with TestClient(create_app(build_state(tmp_path))) as client:
        snapshot = client.get(f"/api/sessions/{sid}").json()
        assert all(event["type"] in ("import/source-event", "plugin:session-import") for event in snapshot["events"])
        assert client.get(f"/api/sessions/{sid}/permission").json()["preset"] != "danger-full-access"
        assert client.post(f"/api/sessions/{sid}/messages", json={"text": "本机用户主动继续"}).status_code == 202
        finished = wait_for_reply(client, sid, 1)
        assert all("历史排队消息" not in str(message["content"]) for message in finished["messages"])
