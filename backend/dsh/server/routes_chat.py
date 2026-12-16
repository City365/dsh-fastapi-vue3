"""Chat commands: submit a prompt, interrupt the live turn.

Deviation: the TS controller exposes ``SessionPrompt``/``SessionCancel`` methods
over typert RPC and answers with a queued-message receipt. Here they are two REST
endpoints that return as soon as the turn is scheduled; progress arrives on
``/api/sessions/{id}/stream`` (see :mod:`dsh.server.ws`) or through repeated
``GET /api/sessions/{id}``.

Deviation: the TS service drains an Agent-owned inbox inside an already-running
loop. This port starts the ``agent.run()`` background task on the first queued
message and keeps it alive across turns, so a prompt submitted while a turn is
running is consumed by the same run.

Deviation: the handlers are ``async`` because they create that background task on
the running event loop; ``POST /messages`` therefore returns before any model call
happens.
"""

from __future__ import annotations

import logging
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Request

from dsh.contracts import (
    FileAttachmentRef,
    FileBlock,
    HarnessError,
    ImageAttachmentRef,
    ImageBlock,
    TextBlock,
    create_user_message,
)

from dsh.contracts.messages import UserSource

from . import schemas
from .routes_sessions import state_of


logger = logging.getLogger("dsh.server")

router = APIRouter(prefix="/api", tags=["chat"])

BLANK_MESSAGE_MESSAGE = "message text must contain visible characters"
"""Refusal text for a whitespace-only prompt, matching ``hasPromptContent``."""


@router.get("/sessions/{session_id}/references")
async def list_references(session_id: str, request: Request):
    from dsh.context.session_reference import candidates

    host = state_of(request)
    return candidates(host, host.session(session_id))


@router.post(
    "/sessions/{session_id}/messages",
    response_model=schemas.MessageAcceptedResponse,
    status_code=202,
)
async def post_message(
    session_id: str, body: schemas.SendMessageRequest, request: Request
) -> schemas.MessageAcceptedResponse:
    """Queue one user prompt and make sure its turn is running.

    :param session_id: target session.
    :param body: the prompt text.
    :param request: the current request.
    :returns: the turn index the prompt will run in.
    :raises HarnessError: ``INVALID_MESSAGE`` for a blank prompt,
        ``SESSION_NOT_FOUND`` for an unknown session.
    """
    state = state_of(request)
    text = body.text
    attachment_ids = [aid for aid in body.attachments if isinstance(aid, str) and aid.strip()]
    if not text.strip() and not attachment_ids:
        raise HarnessError(BLANK_MESSAGE_MESSAGE, "INVALID_MESSAGE")
    session = state.session(session_id)
    blocks: list[Any] = []
    if text.strip():
        blocks.append(TextBlock(text=text))
    for aid in attachment_ids:
        try:
            meta = state.attachments.require_available(aid)
        except (HarnessError, OSError) as error:
            raise HarnessError("附件缺失或不完整，请移除后重新上传。", "INVALID_MESSAGE") from error
        if meta.mediaType.startswith("image/"):
            blocks.append(
                ImageBlock(
                    attachment=ImageAttachmentRef(
                        attachmentId=meta.attachmentId,
                        mediaType=meta.mediaType,
                        bytes=meta.bytes,
                        width=meta.width or 1,
                        height=meta.height or 1,
                        name=meta.name,
                    )
                )
            )
        else:
            blocks.append(
                FileBlock(
                    attachment=FileAttachmentRef(
                        attachmentId=meta.attachmentId,
                        name=meta.name,
                        bytes=meta.bytes,
                    )
                )
            )
    if not blocks:
        raise HarnessError(BLANK_MESSAGE_MESSAGE, "INVALID_MESSAGE")
    source = None
    if body.clientTimeZone is not None and state.uses_windows_standard_context(session):
        zone = body.clientTimeZone
        try:
            if zone != "UTC" and ("/" not in zone or zone != zone.strip()):
                raise ValueError(zone)
            ZoneInfo(zone)
        except (ValueError, ZoneInfoNotFoundError) as error:
            raise HarnessError("clientTimeZone must be UTC or a supported IANA zone", "INVALID_REQUEST") from error
        source = UserSource(clientTimeZone=zone)
    message = create_user_message(blocks, source=source)
    turn = state.enqueue(session_id, message, mode=body.mode)
    logger.debug("queued prompt for session %s in turn %s", session_id, turn)
    return schemas.MessageAcceptedResponse(accepted=True, turn=turn)


@router.post("/sessions/{session_id}/interrupt", response_model=schemas.OkResponse)
async def post_interrupt(session_id: str, request: Request) -> schemas.OkResponse:
    """Cancel the live turn and retain queued prompts for the next wake.

    :param session_id: session to interrupt.
    :param request: the current request.
    :returns: ``{"ok": true}``.
    """
    state = state_of(request)
    state.session(session_id)
    state.interrupt(session_id)
    return schemas.OkResponse()


__all__ = ["router"]
