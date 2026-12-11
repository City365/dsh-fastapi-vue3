"""WebSocket transport for one session: snapshot, then durable events and frames.

Deviation: the TS Host multiplexes every remote stream over one socket
(``/api/remote.mux`` with ``open``/``item``/``end`` envelopes and per-stream ids).
This port opens one socket per session at ``/api/sessions/{id}/stream`` and pushes
tagged frames, which is what a browser SPA needs and what
``docs/03-WIRE-API.md`` specifies.

Deviation: the TS gateway forwards Cordis events through a Host-side forwarded
event stream and lets the client call back into waterfalls. Here the downlink is
three fixed frame kinds (``event``, ``stream``, ``status``) and the uplink is four
fixed messages (``message``, ``interrupt``, ``ping``, ``pong``); nothing is
invoked in the other direction.

Frame ordering guarantees that a client may rely on:

* the first frame is always ``snapshot``;
* session subscriptions are attached in the same event-loop step that queues the
  snapshot, so no event is lost or duplicated between them;
* every ``stream`` frame precedes the ``event`` frame that supersedes it;
* every appended event is forwarded verbatim, whatever its type. The subscription
  does not filter, so lifecycle events such as ``request/header`` and the
  ``compaction/start|summary|end|prune`` family reach the client without the
  transport knowing their payloads.
"""

from __future__ import annotations

import asyncio
from collections import deque
import contextlib
import logging
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from dsh.contracts import HarnessError, TextBlock, create_user_message

from . import schemas
from .state import AppState, dump_any


logger = logging.getLogger("dsh.server")

router = APIRouter(tags=["stream"])

HEARTBEAT_SECONDS = 25.0
"""Idle interval after which the server sends an unsolicited ``ping``."""

STREAM_QUEUE_LIMIT = 1024
"""Bound on ephemeral (non-durable) frames buffered for a slow client."""


def _state_of(websocket: WebSocket) -> AppState | None:
    """Read the assembled application state from the ASGI application.

    :param websocket: the open connection.
    :returns: the application state, or ``None`` when the app was not assembled.
    """
    holder = getattr(websocket.app.state, "dsh", None)
    return holder if isinstance(holder, AppState) else None


def _push_ephemeral(
    ephemeral: deque[tuple[int, dict[str, Any]]],
    wakeup: asyncio.Event,
    frame: dict[str, Any],
    *, after_seq: int = -1,
) -> None:
    """Buffer one ephemeral/control frame without blocking the producer.

    Durable session events are streamed directly from the session log by
    sequence cursor and are never queued here or dropped.
    """
    if ephemeral and ephemeral[0][1]["type"] == "reconnect":
        return
    if len(ephemeral) >= STREAM_QUEUE_LIMIT:
        # Reconnect to a fresh snapshot rather than rendering an incomplete stream.
        ephemeral.clear()
        ephemeral.append((-1, {"type": "reconnect"}))
    else:
        ephemeral.append((after_seq, frame))
    wakeup.set()


def _on_agent_frame(
    ephemeral: deque[tuple[int, dict[str, Any]]],
    wakeup: asyncio.Event,
    frame: dict[str, Any],
    after_seq: int,
) -> None:
    """Translate one live agent frame into a wire frame."""
    frame_type = frame.get("type")
    if frame_type == "agent/status":
        status = frame.get("status")
        _push_ephemeral(
            ephemeral,
            wakeup,
            {
                "type": "status",
                "status": {
                    "turn": frame.get("turn", 0),
                    "step": frame.get("step", 0),
                    "state": status if isinstance(status, str) else "idle",
                },
            },
            after_seq=after_seq,
        )
    elif frame_type == "agent/queue":
        _push_ephemeral(ephemeral, wakeup, {"type": "queue", "messages": dump_any(frame["messages"])}, after_seq=after_seq)
    elif frame_type == "agent/assistant-stream":
        payload = frame.get("frame")
        if isinstance(payload, dict):
            _push_ephemeral(ephemeral, wakeup, {"type": "stream", "frame": dump_any(payload)}, after_seq=after_seq)


async def _reject(websocket: WebSocket, code: str, message: str, close_code: int) -> None:
    """Send one error frame and close the socket."""
    with contextlib.suppress(Exception):
        await websocket.send_json({"type": "error", "error": {"code": code, "message": message}})
    with contextlib.suppress(Exception):
        await websocket.close(code=close_code)


def _event_at(session: Any, seq: int) -> Any | None:
    getter = getattr(session, "event_at", None)
    if callable(getter):
        return getter(seq)
    for ev in getattr(session, "events", ()):
        if getattr(ev, "seq", None) == seq:
            return ev
    return None


async def _writer(
    websocket: WebSocket,
    session: Any,
    snapshot: dict[str, Any],
    initial_cursor: int,
    ephemeral: deque[tuple[int, dict[str, Any]]],
    wakeup: asyncio.Event,
    closed: asyncio.Event,
) -> None:
    """Drain initial snapshot, ephemeral frames, and durable session events in strict order."""
    await websocket.send_json(snapshot)
    cursor = initial_cursor
    while True:
        if ephemeral and ephemeral[0][0] <= cursor:
            _, frame = ephemeral.popleft()
            if frame["type"] == "reconnect":
                return
            await websocket.send_json(frame)
            continue
        next_seq = cursor + 1
        event = _event_at(session, next_seq)
        if event is not None:
            await websocket.send_json({"type": "event", "event": dump_any(event)})
            cursor = next_seq
            continue
        if closed.is_set() or session.last_seq > cursor:
            return
        wakeup.clear()
        if ephemeral or getattr(session, "last_seq", -1) > cursor or closed.is_set():
            continue
        await wakeup.wait()


async def _reader(
    websocket: WebSocket,
    state: AppState,
    session_id: str,
    ephemeral: deque[tuple[int, dict[str, Any]]],
    wakeup: asyncio.Event,
    closed: asyncio.Event,
) -> None:
    """Apply client messages until the peer disconnects."""
    try:
        while True:
            try:
                raw = await websocket.receive_text()
            except (WebSocketDisconnect, RuntimeError):
                return
            try:
                frame = schemas.parse_client_frame(raw)
            except HarnessError as error:
                _push_ephemeral(
                    ephemeral,
                    wakeup,
                    {"type": "error", "error": {"code": error.code, "message": error.message}},
                )
                continue
            if isinstance(frame, schemas.ClientMessageFrame):
                if not frame.text.strip():
                    _push_ephemeral(
                        ephemeral,
                        wakeup,
                        {
                            "type": "error",
                            "error": {
                                "code": "INVALID_MESSAGE",
                                "message": "message text must contain visible characters",
                            },
                        },
                    )
                    continue
                try:
                    state.enqueue(session_id, create_user_message([TextBlock(text=frame.text)]))
                except HarnessError as error:
                    _push_ephemeral(
                        ephemeral,
                        wakeup,
                        {"type": "error", "error": {"code": error.code, "message": error.message}},
                    )
            elif isinstance(frame, schemas.ClientInterruptFrame):
                try:
                    state.interrupt(session_id)
                except HarnessError as error:
                    _push_ephemeral(
                        ephemeral,
                        wakeup,
                        {"type": "error", "error": {"code": error.code, "message": error.message}},
                    )
            elif isinstance(frame, schemas.ClientPingFrame):
                _push_ephemeral(ephemeral, wakeup, {"type": "pong"})
    finally:
        closed.set()
        wakeup.set()


async def _heartbeat(ephemeral: deque[tuple[int, dict[str, Any]]], wakeup: asyncio.Event) -> None:
    """Send an unsolicited ``ping`` on an idle cadence."""
    while True:
        await asyncio.sleep(HEARTBEAT_SECONDS)
        _push_ephemeral(ephemeral, wakeup, {"type": "ping"})


@router.websocket("/api/sessions/{session_id}/stream")
async def session_stream(websocket: WebSocket, session_id: str) -> None:
    """Stream one session's state, durable events, and live assistant frames."""
    auth = getattr(websocket.app.state, "auth", None)
    if auth is not None and not auth.is_ws_authenticated(websocket):
        await websocket.close(code=4401)
        return
    await websocket.accept()
    state = _state_of(websocket)
    if state is None:
        await _reject(websocket, "INTERNAL_ERROR", "application state is not assembled", 1011)
        return
    try:
        session = state.session(session_id)
    except HarnessError as error:
        await _reject(websocket, error.code, error.message, 4404)
        return

    ephemeral: deque[tuple[int, dict[str, Any]]] = deque()
    wakeup = asyncio.Event()
    closed = asyncio.Event()

    try:
        agent = state.agent_for(session_id)
    except HarnessError as error:
        await _reject(websocket, error.code, error.message, 4404)
        return
    snapshot = {
        "type": "snapshot",
        "payload": state.snapshot(session_id),
        "streamPrefix": agent.active_stream_frames(),
        "queuedMessages": dump_any(agent.inbox.next_turn),
    }
    initial_cursor = session.last_seq
    unsubscribe_events = session.subscribe(lambda _event: wakeup.set())
    unsubscribe_agent = None
    subscribe = getattr(agent, "subscribe", None)
    if callable(subscribe):
        unsubscribe_agent = subscribe(lambda frame: _on_agent_frame(ephemeral, wakeup, frame, session.last_seq))

    unsubscribe_permissions = None
    perms = getattr(state, "permissions", None)
    if perms is not None and callable(getattr(perms, "subscribe", None)):
        def _on_perm_event(evt: dict[str, Any]) -> None:
            if evt.get("sessionId") == session_id:
                _push_ephemeral(ephemeral, wakeup, {"type": "interaction", "event": dump_any(evt)})

        unsubscribe_permissions = perms.subscribe(_on_perm_event)

    tasks = {
        asyncio.create_task(
            _writer(websocket, session, snapshot, initial_cursor, ephemeral, wakeup, closed),
            name="dsh-ws-writer",
        ),
        asyncio.create_task(
            _reader(websocket, state, session_id, ephemeral, wakeup, closed),
            name="dsh-ws-reader",
        ),
        asyncio.create_task(_heartbeat(ephemeral, wakeup), name="dsh-ws-heartbeat"),
    }
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        closed.set()
        wakeup.set()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(BaseException):
                await task
        for unsubscribe in (unsubscribe_events, unsubscribe_agent, unsubscribe_permissions):
            if callable(unsubscribe):
                with contextlib.suppress(Exception):
                    unsubscribe()
        with contextlib.suppress(Exception):
            await websocket.close()


__all__ = ["HEARTBEAT_SECONDS", "STREAM_QUEUE_LIMIT", "router", "session_stream"]
