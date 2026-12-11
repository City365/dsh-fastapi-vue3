"""End-to-end transport checks for the FastAPI REST + WebSocket surface.

Every test drives the real application: a real :class:`~dsh.server.state.AppState`
assembled by :func:`~dsh.server.state.build_state` over a temporary home, the real
JSONL session store, and the offline ``mock`` provider. Only the model transport
is substituted — it is the one boundary the transport layer does not own.

The turn is asynchronous by design (``POST /messages`` returns before the model
runs), so the helpers below poll the snapshot until the loop settles instead of
sleeping for a fixed duration.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Importing `dsh.server.app` builds the module-level application; point its home at
# a throwaway directory so collection never writes into the repository.
os.environ.setdefault("DSH_HOME", tempfile.mkdtemp(prefix="dsh-server-home-"))

from dsh.contracts import SESSION_FORMAT_VERSION, parse_event  # noqa: E402
from dsh.server.app import create_app  # noqa: E402
from dsh.server.state import AppState, build_state  # noqa: E402

SETTLE_TIMEOUT_SECONDS = 60.0
POLL_INTERVAL_SECONDS = 0.02
EXPECTED_TOOL_NAMES = {
    "bash",
    "read",
    "write",
    "edit",
    "glob",
    "grep",
    "todo_write",
    "web_search",
}


@dataclass
class Harness:
    """One running application plus the state its routes read."""

    client: TestClient
    state: AppState


@pytest.fixture()
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Assemble the app over a temporary home and the offline mock provider.

    :param tmp_path: per-test data directory.
    :param monkeypatch: used to hide any real credential from the environment.
    :yields: a :class:`Harness` bound to the live app.
    """
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_BASE_URL", raising=False)
    state = build_state(tmp_path)
    state.settings.provider = "mock"
    state.settings.model = "mock-echo"
    state.settings.cwd = str(tmp_path)
    # Transport tests exercise mock-echo tool turns without an interactive approval UI.
    state.permissions.default_preset = "danger-full-access"
    app = create_app(state)
    with TestClient(app) as client:
        yield Harness(client=client, state=state)


def create_session(harness: Harness, **body: Any) -> dict[str, Any]:
    """Create one session and return its snapshot.

    :param harness: the running application.
    :param body: optional request fields.
    :returns: the created session snapshot.
    """
    response = harness.client.post("/api/sessions", json=body)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert set(payload) == {"session"}
    return payload["session"]


def read_snapshot(harness: Harness, session_id: str) -> dict[str, Any]:
    """Read one session snapshot.

    :param harness: the running application.
    :param session_id: session to read.
    :returns: the snapshot body.
    """
    response = harness.client.get(f"/api/sessions/{session_id}")
    assert response.status_code == 200, response.text
    return response.json()


def wait_until_idle(harness: Harness, session_id: str) -> dict[str, Any]:
    """Poll the snapshot until the loop leaves the ``running`` state.

    :param harness: the running application.
    :param session_id: session to watch.
    :returns: the settled snapshot.
    """
    deadline = time.monotonic() + SETTLE_TIMEOUT_SECONDS
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = read_snapshot(harness, session_id)
        if last["status"]["state"] != "running":
            return last
        time.sleep(POLL_INTERVAL_SECONDS)
    raise AssertionError(f"session {session_id} never settled; last snapshot: {last}")


def wait_for_event(
    harness: Harness, session_id: str, event_type: str, *, timeout: float = 30.0
) -> dict[str, Any]:
    """Poll until the log holds one event of the requested type.

    :param harness: the running application.
    :param session_id: session to watch.
    :param event_type: discriminator to wait for.
    :param timeout: seconds to wait.
    :returns: the settled snapshot containing that event.
    """
    deadline = time.monotonic() + timeout
    snapshot: dict[str, Any] = {}
    while time.monotonic() < deadline:
        snapshot = read_snapshot(harness, session_id)
        if event_type in event_types(snapshot):
            return snapshot
        time.sleep(POLL_INTERVAL_SECONDS)
    raise AssertionError(f"event {event_type} never appeared in {session_id}: {snapshot}")


def send_message(harness: Harness, session_id: str, text: str) -> dict[str, Any]:
    """Submit one prompt and require acceptance.

    :param harness: the running application.
    :param session_id: target session.
    :param text: prompt text.
    :returns: the acceptance body.
    """
    response = harness.client.post(f"/api/sessions/{session_id}/messages", json={"text": text})
    assert response.status_code == 202, response.text
    return response.json()


def event_types(snapshot: dict[str, Any]) -> list[str]:
    """List the event discriminators of one snapshot.

    :param snapshot: a session snapshot.
    :returns: event types in log order.
    """
    return [event["type"] for event in snapshot["events"]]


def error_of(response: Any) -> dict[str, Any]:
    """Read the uniform error body of a failed response.

    :param response: an HTTP response.
    :returns: the ``error`` object.
    """
    payload = response.json()
    assert set(payload) == {"error"}, payload
    assert set(payload["error"]) == {"code", "message"}, payload
    return payload["error"]


# ---------------------------------------------------------------------------
# Health and catalogue
# ---------------------------------------------------------------------------


def test_health_reports_session_format(harness: Harness) -> None:
    """The liveness probe exposes the version pair a client gates on."""
    response = harness.client.get("/api/health")
    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["sessionFormatVersion"] == SESSION_FORMAT_VERSION
    assert isinstance(payload["version"], str) and payload["version"]


def test_catalog_lists_mock_provider_models_and_tools(harness: Harness) -> None:
    """The catalogue offers the offline route and every registered tool."""
    response = harness.client.get("/api/catalog")
    assert response.status_code == 200
    payload = response.json()
    provider_ids = [provider["id"] for provider in payload["providers"]]
    assert "mock" in provider_ids
    assert any(model["provider"] == "mock" for model in payload["models"])
    tool_names = {tool["name"] for tool in payload["tools"]}
    assert EXPECTED_TOOL_NAMES <= tool_names, sorted(EXPECTED_TOOL_NAMES - tool_names)


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------


def test_create_session_returns_idle_snapshot(harness: Harness) -> None:
    """A new session starts empty, idle, and routed at the mock provider."""
    snapshot = create_session(harness)
    assert snapshot["header"]["version"] == SESSION_FORMAT_VERSION
    assert snapshot["header"]["id"]
    assert snapshot["header"]["cwd"] == str(harness.state.home)
    assert snapshot["events"] == []
    assert snapshot["messages"] == []
    assert snapshot["status"]["turn"] == 0
    assert snapshot["status"]["step"] == 0
    assert snapshot["status"]["state"] == "idle"
    assert snapshot["model"]["provider"] == "mock"


def test_session_appears_in_list_and_is_deletable(harness: Harness) -> None:
    """Conversation summaries round-trip through the list endpoint."""
    created = create_session(harness, title="hello")
    listed = harness.client.get("/api/sessions", params={"limit": 10}).json()["sessions"]
    assert [summary["id"] for summary in listed] == [created["header"]["id"]]
    assert listed[0]["title"] == "hello"

    deleted = harness.client.delete(f"/api/sessions/{created['header']['id']}")
    assert deleted.status_code == 200
    assert deleted.json() == {"ok": True}

    missing = harness.client.get(f"/api/sessions/{created['header']['id']}")
    assert missing.status_code == 404
    assert error_of(missing)["code"] == "SESSION_NOT_FOUND"


def test_message_runs_a_turn_with_assistant_text_and_tool_result(harness: Harness) -> None:
    """One prompt produces assistant text plus a settled tool result."""
    session_id = create_session(harness)["header"]["id"]
    accepted = send_message(harness, session_id, "hello from the transport test")
    assert accepted == {"accepted": True, "turn": 1}

    snapshot = wait_until_idle(harness, session_id)
    types = event_types(snapshot)
    assert "turn/start" in types
    assert "user/message" in types
    assert "assistant/message" in types
    assert "tool/call" in types
    assert "tool/result" in types
    assert "step/start" in types and "step/end" in types
    assert types[-1] == "turn/end"
    assert types.index("turn/start") < types.index("user/message")
    assert types.index("user/message") < types.index("assistant/message")
    assert types.index("tool/call") < types.index("tool/result")

    roles = [message["role"] for message in snapshot["messages"]]
    assert "user" in roles
    assert "assistant" in roles
    assert "tool" in roles

    assistant = next(message for message in snapshot["messages"] if message["role"] == "assistant")
    text = "".join(
        block.get("text", "") for block in assistant["content"] if block["type"] == "text"
    )
    assert text.strip()
    assert snapshot["status"]["turn"] == 1


def test_events_endpoint_serves_incremental_suffix(harness: Harness) -> None:
    """``?after=seq`` returns exactly the events the caller has not seen."""
    session_id = create_session(harness)["header"]["id"]
    send_message(harness, session_id, "incremental")
    snapshot = wait_until_idle(harness, session_id)
    last_seq = snapshot["events"][-1]["seq"]

    everything = harness.client.get(f"/api/sessions/{session_id}/events").json()["events"]
    assert [event["seq"] for event in everything] == [
        event["seq"] for event in snapshot["events"]
    ]

    empty = harness.client.get(
        f"/api/sessions/{session_id}/events", params={"after": last_seq}
    ).json()["events"]
    assert empty == []

    tail = harness.client.get(
        f"/api/sessions/{session_id}/events", params={"after": last_seq - 1}
    ).json()["events"]
    assert [event["seq"] for event in tail] == [last_seq]


def test_export_returns_the_jsonl_log(harness: Harness) -> None:
    """Export serves the stored log as newline-delimited JSON."""
    session_id = create_session(harness)["header"]["id"]
    send_message(harness, session_id, "export me")
    wait_until_idle(harness, session_id)

    response = harness.client.get(f"/api/sessions/{session_id}/export")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert session_id in response.headers["content-disposition"]

    lines = [line for line in response.text.splitlines() if line]
    assert len(lines) >= 2
    header_record = json.loads(lines[0])
    assert header_record["type"] == "session"
    assert header_record["version"] == 4
    assert header_record["id"] == session_id
    records = [json.loads(line) for line in lines[1:]]
    assert all({"type", "seq", "time"} <= set(record) for record in records)
    assert [record["seq"] for record in records] == list(range(len(records)))
    assert "turn/start" in [record["type"] for record in records]
    assert records[-1]["type"] == "turn/end"
    assert [parse_event(record).type for record in records] == [
        record["type"] for record in records
    ]


def test_interrupt_acknowledges_and_settles(harness: Harness) -> None:
    """Interrupt answers immediately and still leaves a closed turn bracket."""
    session_id = create_session(harness)["header"]["id"]
    send_message(harness, session_id, "please stop")
    wait_for_event(harness, session_id, "turn/start")

    response = harness.client.post(f"/api/sessions/{session_id}/interrupt")
    assert response.status_code == 200
    assert response.json() == {"ok": True}

    snapshot = wait_until_idle(harness, session_id)
    assert "turn/end" in event_types(snapshot)


# ---------------------------------------------------------------------------
# Tool result presentation payloads
# ---------------------------------------------------------------------------

EXPECTED_CARDS = {
    "bash": "terminal",
    "read": "read",
    "write": "diff",
    "edit": "diff",
    "glob": "search",
    "grep": "search",
    "todo_write": "generic",
    "web_search": "web",
    "web_fetch": "web",
}
"""Card discriminator each tool must publish in ``tool/result.data.meta``."""


async def test_tool_result_meta_carries_its_card_discriminator(tmp_path: Path) -> None:
    """Every tool publishes the card tag the frontend switches on.

    ``present_result`` never reaches the wire, so the only card signal a client
    receives is ``tool/result.data.meta.card``. The pipeline is exercised through
    the assembled state, with the working directory seeded from ``settings.json``
    so filesystem tools stay inside the temporary workspace.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").write_text(
        json.dumps({"provider": "mock", "model": "mock-echo", "cwd": str(workspace)}),
        encoding="utf-8",
    )
    state = build_state(home)
    assert state.pipeline.cwd == str(workspace)
    # Explicitly grant full access for this synthetic card-discriminator probe so bash runs without UI approval.
    state.permissions.set_preset("card-probe", "danger-full-access")
    # Inject deterministic offline providers for web tools so this card test stays hermetic.
    from dsh.tools.web import WebFetchTool, WebSearchTool
    state.registry._tools["web_search"] = WebSearchTool()
    state.registry._tools["web_fetch"] = WebFetchTool()

    target = workspace / "alpha.txt"
    target.write_text("first line\nsecond line\n", encoding="utf-8")
    calls = {
        "bash": {"command": "echo card-probe", "description": "Print a card probe"},
        "read": {"path": str(target)},
        "write": {"path": str(workspace / "beta.txt"), "content": "written\n"},
        "edit": {"path": str(target), "old_string": "first", "new_string": "FIRST"},
        "glob": {"pattern": "*.txt", "path": str(workspace)},
        "grep": {"pattern": "line", "path": str(workspace)},
        "todo_write": {"todos": [{"content": "a", "status": "in_progress"}]},
        "web_search": {"queries": ["card probe"]},
        "web_fetch": {"url": "https://example.invalid/card"},
    }
    for name, arguments in calls.items():
        result = await state.pipeline.execute(
            call_id=f"call-{name}",
            name=name,
            arguments=json.dumps(arguments),
            session_id="card-probe",
        )
        payload = result.model_dump(mode="json", exclude_none=True)
        assert payload["isError"] is False, payload
        meta = payload["meta"]
        assert meta["card"] == EXPECTED_CARDS[name], (name, meta)

    assert (
        (await state.pipeline.execute(
            call_id="call-todo-again",
            name="todo_write",
            arguments=json.dumps({"todos": [{"content": "b", "status": "completed"}]}),
            session_id="card-probe",
        )).model_dump(mode="json", exclude_none=True)["meta"]["counts"]["inProgress"]
        == 0
    )

    todo_meta = (
        await state.pipeline.execute(
            call_id="call-todo-vocabulary",
            name="todo_write",
            arguments=json.dumps({"todos": [{"content": "c", "status": "in_progress"}]}),
            session_id="card-probe",
        )
    ).model_dump(mode="json", exclude_none=True)["meta"]
    assert todo_meta["todos"][0]["status"] == "in_progress"
    assert set(todo_meta["counts"]) == {"pending", "inProgress", "completed"}


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def test_settings_masks_the_key_and_round_trips_safely(harness: Harness, tmp_path: Path) -> None:
    """The credential is write-only: reads mask it and masks are not persisted."""
    saved = harness.client.put(
        "/api/settings", json={"apiKey": "sk-test-abcdef123456", "temperature": 0.5}
    )
    assert saved.status_code == 200
    masked = saved.json()["apiKey"]
    assert masked != "sk-test-abcdef123456"
    assert masked.endswith("3456")
    assert saved.json()["temperature"] == 0.5

    stored = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert stored["apiKey"] == "sk-test-abcdef123456"

    echoed = harness.client.put("/api/settings", json={"apiKey": masked})
    assert echoed.status_code == 200
    assert echoed.json()["apiKey"] == masked
    stored = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert stored["apiKey"] == "sk-test-abcdef123456"

    cleared = harness.client.put("/api/settings", json={"apiKey": None})
    assert cleared.status_code == 200
    assert cleared.json()["apiKey"] is None
    stored = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert "apiKey" not in stored

    current = harness.client.get("/api/settings").json()
    assert current["provider"] == "mock"
    assert current["temperature"] == 0.5


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


def test_error_bodies_are_uniform(harness: Harness) -> None:
    """Every failure carries the same ``{"error": {code, message}}`` body."""
    session_id = create_session(harness)["header"]["id"]

    missing = harness.client.get("/api/sessions/nope")
    assert missing.status_code == 404
    assert error_of(missing)["code"] == "SESSION_NOT_FOUND"

    missing_chat = harness.client.post("/api/sessions/nope/messages", json={"text": "hi"})
    assert missing_chat.status_code == 404
    assert error_of(missing_chat)["code"] == "SESSION_NOT_FOUND"

    blank = harness.client.post(f"/api/sessions/{session_id}/messages", json={"text": "   "})
    assert blank.status_code == 400
    error = error_of(blank)
    assert error["code"] == "INVALID_MESSAGE"
    assert error["message"]

    invalid_query = harness.client.get("/api/sessions", params={"limit": "many"})
    assert invalid_query.status_code == 400
    assert error_of(invalid_query)["code"] == "INVALID_REQUEST"

    unknown_route = harness.client.get("/api/definitely-not-a-route")
    assert unknown_route.status_code == 404
    assert error_of(unknown_route)["code"] == "NOT_FOUND"


# ---------------------------------------------------------------------------
# WebSocket
# ---------------------------------------------------------------------------


def test_stream_pushes_snapshot_then_events(harness: Harness) -> None:
    """The socket opens with a snapshot and then streams the running turn."""
    session_id = create_session(harness)["header"]["id"]
    url = f"/api/sessions/{session_id}/stream"
    with harness.client.websocket_connect(url) as socket:
        first = socket.receive_json()
        assert first["type"] == "snapshot"
        assert first["payload"]["header"]["id"] == session_id

        socket.send_json({"type": "message", "text": "hello over the stream"})

        seen: list[str] = []
        event_names: list[str] = []
        streamed = False
        for _ in range(200):
            frame = socket.receive_json()
            seen.append(frame["type"])
            if frame["type"] == "event":
                event_names.append(frame["event"]["type"])
                if frame["event"]["type"] == "turn/end":
                    break
            elif frame["type"] == "stream":
                streamed = True
        assert "event" in seen
        assert "user/message" in event_names
        assert event_names[-1] == "turn/end"
        assert streamed, seen

    settled = wait_until_idle(harness, session_id)
    assert "assistant/message" in event_types(settled)


@pytest.mark.parametrize("stop", [False, True])
def test_queued_prompt_survives_reconnect(harness: Harness, monkeypatch: pytest.MonkeyPatch, stop: bool) -> None:
    session_id = create_session(harness)["header"]["id"]
    endpoint = f"/api/sessions/{session_id}"
    agent = harness.state.agent_for(session_id)
    release = asyncio.Event()
    original = agent._run_step

    async def gated(turn, step, messages):
        if turn == 1 and step == 1:
            await asyncio.wait_for(release.wait(), 10)
        return await original(turn, step, messages)

    monkeypatch.setattr(agent, "_run_step", gated)
    client = harness.client
    with client.websocket_connect(endpoint + "/stream") as socket:
        client.post(endpoint + "/messages", json={"text": "first"}).raise_for_status()
        while True:
            frame = socket.receive_json()
            if frame["type"] == "event" and frame["event"]["type"] == "step/start":
                break
        client.post(endpoint + "/messages", json={"text": "queued"}).raise_for_status()
        while True:
            frame = socket.receive_json()
            if frame["type"] == "queue" and frame["messages"]:
                queued = frame["messages"]
                assert [m["content"][0]["text"] for m in queued] == ["queued"]
                break
    if stop:
        client.post(endpoint + "/interrupt").raise_for_status()
    with client.websocket_connect(endpoint + "/stream") as socket:
        assert socket.receive_json()["queuedMessages"] == queued
    client.portal.call(release.set)
    client.portal.call(harness.state.wait_idle, session_id)
    with client.websocket_connect(endpoint + "/stream") as socket:
        assert socket.receive_json()["queuedMessages"] == (queued if stop else [])
    if stop:
        client.post(endpoint + "/messages", json={"text": "wake"}).raise_for_status()
        client.portal.call(harness.state.wait_idle, session_id)
    messages = read_snapshot(harness, session_id)["messages"]
    texts = [m["content"][0]["text"] for m in messages if m["role"] == "user"]
    assert texts.count("queued") == 1
    if stop:
        assert texts.index("queued") < texts.index("wake")


def test_stream_rejects_unknown_session(harness: Harness) -> None:
    """An unknown session gets one error frame naming the documented code."""
    with harness.client.websocket_connect("/api/sessions/nope/stream") as socket:
        frame = socket.receive_json()
    assert frame["type"] == "error"
    assert frame["error"]["code"] == "SESSION_NOT_FOUND"
    assert frame["error"]["message"]


def test_standard_browser_prompt_admits_client_time_zone(harness: Harness) -> None:
    session_id = create_session(harness, agentPreset="standard")["header"]["id"]
    endpoint = f"/api/sessions/{session_id}/messages"
    response = harness.client.post(endpoint, json={"text": "browser prompt", "clientTimeZone": "UTC"})
    assert response.status_code == 202, response.text
    snapshot = wait_until_idle(harness, session_id)
    user_message = next(event["data"] for event in snapshot["events"] if event["type"] == "user/message")
    assert user_message["content"][0]["text"] == "browser prompt"
    if sys.platform == "win32":
        assert user_message["source"]["clientTimeZone"] == "UTC"
