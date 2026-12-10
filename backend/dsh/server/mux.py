"""Multiplexed real-time WebSocket endpoint (``/api/mux``).

1:1 Python counterpart of DSH's multiplexed ``/api/remote.mux`` socket:
one WebSocket per browser tab carries concurrent subscriptions to multiple
sessions (events, live assistant streams, agent status, projection deltas)
plus global channels (settings updates, session list changes, workspace updates).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from dsh.contracts import HarnessError, TextBlock, create_user_message
from .state import AppState, dump_any
from .ws import HEARTBEAT_SECONDS, STREAM_QUEUE_LIMIT

logger = logging.getLogger("dsh.server.mux")
router = APIRouter(tags=["mux"])


def _queue(outbound: asyncio.Queue[dict[str, Any] | None], frame: dict[str, Any]) -> None:
    try:
        outbound.put_nowait(frame)
    except asyncio.QueueFull:
        logger.warning("mux outbound queue full; dropping %s", frame.get("type"))


async def _writer(websocket: WebSocket, outbound: asyncio.Queue[dict[str, Any] | None]) -> None:
    while True:
        frame = await outbound.get()
        if frame is None:
            return
        await websocket.send_json(frame)


async def _heartbeat(outbound: asyncio.Queue[dict[str, Any] | None]) -> None:
    while True:
        await asyncio.sleep(HEARTBEAT_SECONDS)
        _queue(outbound, {"type": "ping"})


@router.websocket("/api/mux")
async def mux_stream(websocket: WebSocket) -> None:
    """Multiplexed real-time transport for sessions and global host events."""
    auth = getattr(websocket.app.state, "auth", None)
    if auth is not None and not auth.is_ws_authenticated(websocket):
        await websocket.close(code=4401)
        return

    await websocket.accept()
    state: AppState | None = getattr(websocket.app.state, "dsh", None)
    if state is None:
        await websocket.send_json({"type": "error", "error": {"code": "INTERNAL_ERROR", "message": "state uninitialized"}})
        await websocket.close(code=1011)
        return

    outbound: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=STREAM_QUEUE_LIMIT)
    session_subs: dict[str, list[Any]] = {}
    global_subs: list[Any] = []

    def unsubscribe_session(session_id: str) -> None:
        disposers = session_subs.pop(session_id, None)
        if not disposers:
            return
        for dispose in disposers:
            with contextlib.suppress(Exception):
                dispose()

    def subscribe_session(session_id: str, limit: int | None = None) -> None:
        unsubscribe_session(session_id)
        try:
            session = state.session(session_id)
            agent = state.agent_for(session_id)
        except HarnessError as error:
            _queue(
                outbound,
                {
                    "type": "error",
                    "sessionId": session_id,
                    "error": {"code": error.code, "message": error.message},
                },
            )
            return

        snap = state.snapshot(session_id, limit=limit)
        _queue(outbound, {"type": "snapshot", "sessionId": session_id, "payload": snap})

        disposers: list[Any] = []
        disposers.append(
            session.subscribe(
                lambda ev, sid=session_id: _queue(
                    outbound, {"type": "event", "sessionId": sid, "event": dump_any(ev)}
                )
            )
        )
        if state.projections is not None:
            state.projections.attach(session)
            disposers.append(
                state.projections.subscribe(
                    session_id,
                    lambda sid, changed: _queue(
                        outbound, {"type": "projection", "sessionId": sid, "projections": changed}
                    ),
                )
            )
        sub_agent = getattr(agent, "subscribe", None)
        if callable(sub_agent):
            def on_frame(frame: dict[str, Any], sid: str = session_id) -> None:
                kind = frame.get("type")
                if kind == "agent/status":
                    _queue(
                        outbound,
                        {
                            "type": "status",
                            "sessionId": sid,
                            "status": {
                                "turn": frame.get("turn", 0),
                                "step": frame.get("step", 0),
                                "state": frame.get("status", "idle"),
                            },
                        },
                    )
                elif kind == "agent/assistant-stream" and isinstance(frame.get("frame"), dict):
                    _queue(
                        outbound,
                        {"type": "stream", "sessionId": sid, "frame": dump_any(frame["frame"])},
                    )

            disposers.append(sub_agent(on_frame))
        session_subs[session_id] = disposers

    def subscribe_global() -> None:
        if global_subs or state.ctx is None:
            return
        global_subs.append(
            state.ctx.on(
                "settings/updated",
                lambda view: _queue(outbound, {"type": "global", "event": "settings/updated", "data": view}),
            )
        )
        global_subs.append(
            state.ctx.on(
                "sessions/changed",
                lambda info: _queue(outbound, {"type": "global", "event": "sessions/changed", "data": info}),
            )
        )

    async def reader() -> None:
        while True:
            try:
                raw = await websocket.receive_text()
            except (WebSocketDisconnect, RuntimeError):
                return
            try:
                msg = json.loads(raw)
            except ValueError:
                _queue(outbound, {"type": "error", "error": {"code": "INVALID_FRAME", "message": "invalid JSON"}})
                continue
            if not isinstance(msg, dict):
                continue
            kind = msg.get("type")
            if kind == "ping":
                _queue(outbound, {"type": "pong"})
            elif kind == "pong":
                continue
            elif kind == "subscribe":
                channel = msg.get("channel")
                if channel == "session" and isinstance(msg.get("sessionId"), str):
                    lim = msg.get("limit")
                    subscribe_session(msg["sessionId"], limit=lim if isinstance(lim, int) and lim > 0 else None)
                elif channel == "global":
                    subscribe_global()
                    _queue(outbound, {"type": "subscribed", "channel": "global"})
            elif kind == "unsubscribe":
                channel = msg.get("channel")
                if channel == "session" and isinstance(msg.get("sessionId"), str):
                    unsubscribe_session(msg["sessionId"])
            elif kind == "message" and isinstance(msg.get("sessionId"), str):
                text = msg.get("text")
                mode = msg.get("mode") if msg.get("mode") in ("next-turn", "next-step") else "next-turn"
                if not isinstance(text, str) or not text.strip():
                    _queue(
                        outbound,
                        {
                            "type": "error",
                            "sessionId": msg["sessionId"],
                            "error": {"code": "INVALID_MESSAGE", "message": "message text must contain visible characters"},
                        },
                    )
                    continue
                try:
                    state.enqueue(msg["sessionId"], create_user_message([TextBlock(text=text)]), mode=mode)
                except HarnessError as error:
                    _queue(
                        outbound,
                        {
                            "type": "error",
                            "sessionId": msg["sessionId"],
                            "error": {"code": error.code, "message": error.message},
                        },
                    )
            elif kind == "interrupt" and isinstance(msg.get("sessionId"), str):
                try:
                    state.interrupt(msg["sessionId"])
                except HarnessError as error:
                    _queue(
                        outbound,
                        {
                            "type": "error",
                            "sessionId": msg["sessionId"],
                            "error": {"code": error.code, "message": error.message},
                        },
                    )

    tasks = {
        asyncio.create_task(_writer(websocket, outbound), name="dsh-mux-writer"),
        asyncio.create_task(reader(), name="dsh-mux-reader"),
        asyncio.create_task(_heartbeat(outbound), name="dsh-mux-heartbeat"),
    }
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(BaseException):
                await task
        for sid in list(session_subs):
            unsubscribe_session(sid)
        for dispose in global_subs:
            with contextlib.suppress(Exception):
                dispose()
        with contextlib.suppress(Exception):
            await websocket.close()


__all__ = ["mux_stream", "router"]
