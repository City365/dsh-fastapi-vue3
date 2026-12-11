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
"""Bound on frames buffered for a slow client before newer frames are dropped."""


def _state_of(websocket: WebSocket) -> AppState | None:
    """Read the assembled application state from the ASGI application.

    :param websocket: the open connection.
    :returns: the application state, or ``None`` when the app was not assembled.
    """
    holder = getattr(websocket.app.state, "dsh", None)
    return holder if isinstance(holder, AppState) else None


def _queue(outbound: asyncio.Queue[dict[str, Any] | None], frame: dict[str, Any]) -> None:
    """Buffer one downlink frame without blocking the producer.

    :param outbound: the socket's outbound queue.
    :param frame: the frame to send.
    """
    try:
        outbound.put_nowait(frame)
    except asyncio.QueueFull:
        logger.warning("stream queue is full; dropping a %s frame", frame.get("type"))


def _on_agent_frame(outbound: asyncio.Queue[dict[str, Any] | None], frame: dict[str, Any]) -> None:
    """Translate one live agent frame into a wire frame.

    :param outbound: the socket's outbound queue.
    :param frame: ``agent/status`` or ``agent/assistant-stream`` from the agent.
    """
    frame_type = frame.get("type")
    if frame_type == "agent/status":
        status = frame.get("status")
        _queue(
            outbound,
            {
                "type": "status",
                "status": {
                    "turn": frame.get("turn", 0),
                    "step": frame.get("step", 0),
                    "state": status if isinstance(status, str) else "idle",
                },
            },
        )
    elif frame_type == "agent/queue":
        _queue(outbound, {"type": "queue", "messages": dump_any(frame["messages"])})
    elif frame_type == "agent/assistant-stream":
        payload = frame.get("frame")
        if isinstance(payload, dict):
            _queue(outbound, {"type": "stream", "frame": dump_any(payload)})


async def _reject(websocket: WebSocket, code: str, message: str, close_code: int) -> None:
    """Send one error frame and close the socket.

    :param websocket: the open connection.
    :param code: stable error code.
    :param message: human-readable failure text.
    :param close_code: WebSocket close code.
    """
    with contextlib.suppress(Exception):
        await websocket.send_json({"type": "error", "error": {"code": code, "message": message}})
    with contextlib.suppress(Exception):
        await websocket.close(code=close_code)


async def _writer(websocket: WebSocket, outbound: asyncio.Queue[dict[str, Any] | None]) -> None:
    """Drain the outbound queue onto the socket.

    :param websocket: the open connection.
    :param outbound: the socket's outbound queue; ``None`` ends the writer.
    """
    while True:
        frame = await outbound.get()
        if frame is None:
            return
        await websocket.send_json(frame)


async def _reader(
    websocket: WebSocket,
    state: AppState,
    session_id: str,
    outbound: asyncio.Queue[dict[str, Any] | None],
) -> None:
    """Apply client messages until the peer disconnects.

    :param websocket: the open connection.
    :param state: the application state.
    :param session_id: session this socket is bound to.
    :param outbound: the socket's outbound queue, used for failures and pongs.
    """
    while True:
        try:
            raw = await websocket.receive_text()
        except (WebSocketDisconnect, RuntimeError):
            return
        try:
            frame = schemas.parse_client_frame(raw)
        except HarnessError as error:
            _queue(outbound, {"type": "error", "error": {"code": error.code, "message": error.message}})
            continue
        if isinstance(frame, schemas.ClientMessageFrame):
            if not frame.text.strip():
                _queue(
                    outbound,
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
                _queue(
                    outbound,
                    {"type": "error", "error": {"code": error.code, "message": error.message}},
                )
        elif isinstance(frame, schemas.ClientInterruptFrame):
            try:
                state.interrupt(session_id)
            except HarnessError as error:
                _queue(
                    outbound,
                    {"type": "error", "error": {"code": error.code, "message": error.message}},
                )
        elif isinstance(frame, schemas.ClientPingFrame):
            _queue(outbound, {"type": "pong"})


async def _heartbeat(outbound: asyncio.Queue[dict[str, Any] | None]) -> None:
    """Send an unsolicited ``ping`` on an idle cadence.

    :param outbound: the socket's outbound queue.
    """
    while True:
        await asyncio.sleep(HEARTBEAT_SECONDS)
        _queue(outbound, {"type": "ping"})


@router.websocket("/api/sessions/{session_id}/stream")
async def session_stream(websocket: WebSocket, session_id: str) -> None:
    """Stream one session's state, durable events, and live assistant frames.

    :param websocket: the connection offered by the server.
    :param session_id: session this socket is bound to.
    """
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

    outbound: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=STREAM_QUEUE_LIMIT)
    snapshot = {"type": "snapshot", "payload": state.snapshot(session_id)}
    unsubscribe_events = session.subscribe(
        lambda event: _queue(outbound, {"type": "event", "event": dump_any(event)})
    )
    unsubscribe_agent = None
    try:
        agent = state.agent_for(session_id)
    except HarnessError as error:
        await _reject(websocket, error.code, error.message, 4404)
        with contextlib.suppress(Exception):
            unsubscribe_events()
        return
    prefix = getattr(agent, "active_stream_frames", None)
    if callable(prefix):
        snapshot["streamPrefix"] = prefix()
    snapshot["queuedMessages"] = dump_any(getattr(getattr(agent, "inbox", None), "next_turn", []))
    _queue(outbound, snapshot)
    subscribe = getattr(agent, "subscribe", None)
    if callable(subscribe):
        unsubscribe_agent = subscribe(lambda frame: _on_agent_frame(outbound, frame))

    unsubscribe_permissions = None
    perms = getattr(state, "permissions", None)
    if perms is not None and callable(getattr(perms, "subscribe", None)):
        def _on_perm_event(evt: dict[str, Any]) -> None:
            if evt.get("sessionId") == session_id:
                _queue(outbound, {"type": "interaction", "event": dump_any(evt)})

        unsubscribe_permissions = perms.subscribe(_on_perm_event)

    tasks = {
        asyncio.create_task(_writer(websocket, outbound), name="dsh-ws-writer"),
        asyncio.create_task(_reader(websocket, state, session_id, outbound), name="dsh-ws-reader"),
        asyncio.create_task(_heartbeat(outbound), name="dsh-ws-heartbeat"),
    }
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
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


__all__ = ["HEARTBEAT_SECONDS", "router", "session_stream"]
