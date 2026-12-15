"""REST routes for Phase 4 capabilities: permissions, approvals, questions,
plan mode, slash commands, and attachments.

Uses lazy resolvers on ``request.app.state.dsh`` (matching
:mod:`dsh.server.routes_workspace`) so standalone router tests work even when
``AppState`` has not pre-wired those managers.
"""

from __future__ import annotations

import base64
import binascii
from types import SimpleNamespace
from typing import Any

from urllib.parse import quote

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from dsh.attachment import AttachmentStore
from dsh.commands import SlashCommandRegistry
from dsh.contracts import HarnessError
from dsh.interaction import AskUserQuestionManager
from dsh.plan import PlanManager
from dsh.sandbox import PermissionManager

from .state import default_home

__all__ = ["router"]

router = APIRouter(prefix="/api", tags=["phase4"])

_STATUS_BY_CODE: dict[str, int] = {
    "APPROVAL_NOT_FOUND": 404,
    "QUESTION_NOT_FOUND": 404,
    "ATTACHMENT_NOT_FOUND": 404,
    "SESSION_NOT_FOUND": 404,
    "UNKNOWN_COMMAND": 404,
    "ATTACHMENT_TOO_LARGE": 413,
    "INVALID_PERMISSION_PRESET": 400,
    "INVALID_DECISION": 400,
    "INVALID_PLAN_DECISION": 400,
    "INVALID_REQUEST": 400,
}


def _error_response(error: HarnessError) -> JSONResponse:
    status = _STATUS_BY_CODE.get(error.code, 500)
    return JSONResponse(
        status_code=status,
        content={"error": {"code": error.code, "message": error.message}},
    )


def _home_dir(request: Request) -> Any:
    dsh_state = getattr(request.app.state, "dsh", None)
    if dsh_state is not None and getattr(dsh_state, "home", None) is not None:
        return dsh_state.home
    app_home = getattr(request.app.state, "home", None)
    if app_home is not None:
        return app_home
    return default_home()


def _permissions(request: Request) -> PermissionManager:
    dsh_state = getattr(request.app.state, "dsh", None)
    if dsh_state is not None:
        existing = getattr(dsh_state, "permissions", None)
        if isinstance(existing, PermissionManager):
            return existing
        manager = PermissionManager(home=dsh_state.home)
        setattr(dsh_state, "permissions", manager)
        return manager

    existing_app = getattr(request.app.state, "permissions", None)
    if isinstance(existing_app, PermissionManager):
        return existing_app
    manager = PermissionManager(home=_home_dir(request))
    request.app.state.permissions = manager
    return manager


def _ask_user(request: Request) -> AskUserQuestionManager:
    dsh_state = getattr(request.app.state, "dsh", None)
    if dsh_state is not None:
        existing = getattr(dsh_state, "ask_user", None)
        if isinstance(existing, AskUserQuestionManager):
            return existing
        manager = AskUserQuestionManager()
        setattr(dsh_state, "ask_user", manager)
        return manager

    existing_app = getattr(request.app.state, "ask_user", None)
    if isinstance(existing_app, AskUserQuestionManager):
        return existing_app
    manager = AskUserQuestionManager()
    request.app.state.ask_user = manager
    return manager


def _plan_manager(request: Request) -> PlanManager:
    dsh_state = getattr(request.app.state, "dsh", None)
    if dsh_state is not None:
        existing = getattr(dsh_state, "plan_manager", None) or getattr(dsh_state, "plans", None)
        if isinstance(existing, PlanManager):
            return existing
        manager = PlanManager(dsh_state.home)
        setattr(dsh_state, "plan_manager", manager)
        return manager

    existing_app = getattr(request.app.state, "plan_manager", None)
    if isinstance(existing_app, PlanManager):
        return existing_app
    manager = PlanManager(_home_dir(request))
    request.app.state.plan_manager = manager
    return manager


def _commands(request: Request) -> SlashCommandRegistry:
    dsh_state = getattr(request.app.state, "dsh", None)
    if dsh_state is not None:
        existing = getattr(dsh_state, "commands", None)
        if isinstance(existing, SlashCommandRegistry):
            return existing
        registry = SlashCommandRegistry()
        setattr(dsh_state, "commands", registry)
        return registry

    existing_app = getattr(request.app.state, "commands", None)
    if isinstance(existing_app, SlashCommandRegistry):
        return existing_app
    registry = SlashCommandRegistry()
    request.app.state.commands = registry
    return registry


def _attachments(request: Request) -> AttachmentStore:
    dsh_state = getattr(request.app.state, "dsh", None)
    if dsh_state is not None:
        existing = getattr(dsh_state, "attachments", None)
        if isinstance(existing, AttachmentStore):
            return existing
        store = AttachmentStore(dsh_state.home)
        setattr(dsh_state, "attachments", store)
        return store

    existing_app = getattr(request.app.state, "attachments", None)
    if isinstance(existing_app, AttachmentStore):
        return existing_app
    store = AttachmentStore(_home_dir(request))
    request.app.state.attachments = store
    return store


def _command_state(request: Request) -> Any:
    """Resolve the state object passed to :meth:`SlashCommandRegistry.execute_command`."""
    permissions = _permissions(request)
    plan_manager = _plan_manager(request)
    dsh_state = getattr(request.app.state, "dsh", None)
    if dsh_state is not None:
        return dsh_state
    return SimpleNamespace(
        home=_home_dir(request),
        permissions=permissions,
        plan_manager=plan_manager,
    )


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------


class SetPermissionBody(BaseModel):
    preset: str


class ResolveApprovalBody(BaseModel):
    decision: str
    note: str = ""


class AnswerQuestionBody(BaseModel):
    answers: dict[str, Any] = Field(default_factory=dict)
    dismiss: bool = False
    dismissed: bool = False
    reason: str = ""

    @property
    def should_dismiss(self) -> bool:
        return self.dismiss or self.dismissed


class UpdatePlanBody(BaseModel):
    content: str | None = None
    active: bool | None = None
    goal: str | None = None


class PlanDecisionBody(BaseModel):
    decision: str
    feedback: str = ""


class ExecuteCommandBody(BaseModel):
    args: str = ""


# ---------------------------------------------------------------------------
# Permission & Approval routes
# ---------------------------------------------------------------------------


@router.get("/sessions/{session_id}/permission")
async def get_session_permission(session_id: str, request: Request) -> dict[str, Any]:
    """Return the active permission preset and session allowlist."""
    return _permissions(request).get_state(session_id)


@router.put("/sessions/{session_id}/permission")
async def set_session_permission(
    session_id: str,
    body: SetPermissionBody,
    request: Request,
) -> Any:
    """Switch the active permission preset for ``session_id``."""
    manager = _permissions(request)
    try:
        manager.set_preset(session_id, body.preset)
    except HarnessError as error:
        return _error_response(error)
    return manager.get_state(session_id)


@router.get("/sessions/{session_id}/approvals")
async def list_session_approvals(session_id: str, request: Request) -> dict[str, Any]:
    """List pending tool approval requests for ``session_id``."""
    return {"approvals": _permissions(request).list_pending(session_id)}


@router.post("/sessions/{session_id}/approvals/{approval_id}")
@router.post("/sessions/{session_id}/approvals/{approval_id}/resolve")
async def resolve_session_approval(
    session_id: str,
    approval_id: str,
    body: ResolveApprovalBody,
    request: Request,
) -> Any:
    """Resolve one pending tool approval request."""
    manager = _permissions(request)
    try:
        result = manager.resolve(
            session_id,
            approval_id,
            body.decision,  # type: ignore[arg-type]
            note=body.note,
        )
    except HarnessError as error:
        return _error_response(error)
    return {"ok": True, "decision": result.to_dict()}


# ---------------------------------------------------------------------------
# Ask-User Question routes
# ---------------------------------------------------------------------------


@router.get("/sessions/{session_id}/questions")
async def list_session_questions(session_id: str, request: Request) -> dict[str, Any]:
    """List pending interactive questions for ``session_id``."""
    return {"questions": _ask_user(request).list_pending(session_id)}


@router.post("/sessions/{session_id}/questions/{question_id}")
@router.post("/sessions/{session_id}/questions/{question_id}/answer")
async def respond_session_question(
    session_id: str,
    question_id: str,
    body: AnswerQuestionBody,
    request: Request,
) -> Any:
    """Submit answers for or dismiss one pending interactive question."""
    manager = _ask_user(request)
    try:
        if body.should_dismiss:
            result = manager.dismiss(session_id, question_id, reason=body.reason)
        else:
            result = manager.answer(session_id, question_id, body.answers)
    except HarnessError as error:
        return _error_response(error)
    return {"ok": True, "result": result}


# ---------------------------------------------------------------------------
# Plan Mode routes
# ---------------------------------------------------------------------------


@router.get("/sessions/{session_id}/plan")
async def get_session_plan(session_id: str, request: Request) -> dict[str, Any]:
    """Read the current plan mode state and markdown content."""
    return {"plan": _plan_manager(request).get_state(session_id)}


@router.put("/sessions/{session_id}/plan")
async def update_session_plan(
    session_id: str,
    body: UpdatePlanBody,
    request: Request,
) -> dict[str, Any]:
    """Enter plan mode and/or update the session's ``plan.md`` content."""
    manager = _plan_manager(request)
    if body.active is True:
        manager.enter(session_id, goal=body.goal or "")
    elif body.active is False:
        manager.exit(session_id)
    if body.content is not None:
        manager.update_plan(session_id, body.content)
    return {"plan": manager.get_state(session_id)}


@router.post("/sessions/{session_id}/plan/decision")
async def decide_session_plan(
    session_id: str,
    body: PlanDecisionBody,
    request: Request,
) -> Any:
    """Approve, request revisions for, or reject a session's plan."""
    manager = _plan_manager(request)
    try:
        result = manager.decide(
            session_id,
            body.decision,  # type: ignore[arg-type]
            feedback=body.feedback,
        )
    except HarnessError as error:
        return _error_response(error)
    return {"ok": True, **result}


# ---------------------------------------------------------------------------
# Slash Command routes
# ---------------------------------------------------------------------------


@router.get("/commands")
async def list_slash_commands(request: Request) -> dict[str, Any]:
    """List all registered DSH slash commands."""
    return {"commands": _commands(request).list_commands()}


@router.post("/sessions/{session_id}/commands/{name}")
async def execute_slash_command(
    session_id: str,
    name: str,
    request: Request,
) -> Any:
    """Execute one slash command for ``session_id``."""
    args = ""
    raw_body = await request.body()
    if raw_body.strip():
        try:
            payload = await request.json()
        except ValueError as error:
            return _error_response(
                HarnessError(f"invalid JSON body: {error}", "INVALID_REQUEST")
            )
        if isinstance(payload, dict):
            parsed = ExecuteCommandBody.model_validate(payload)
            args = parsed.args
    registry = _commands(request)
    state_obj = _command_state(request)
    return await registry.execute_command(state_obj, session_id, name, args)


# ---------------------------------------------------------------------------
# Attachment routes
# ---------------------------------------------------------------------------


def _decode_base64_payload(raw_b64: str) -> bytes:
    cleaned = raw_b64.strip()
    if cleaned.startswith("data:") and "," in cleaned:
        cleaned = cleaned.split(",", 1)[1]
    try:
        return base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as error:
        raise HarnessError(f"invalid base64 payload: {error}", "INVALID_REQUEST") from error


@router.post("/attachments")
async def upload_attachment(request: Request) -> Any:
    """Upload a binary attachment via JSON ``{filename, mediaType, dataBase64}`` or raw bytes."""
    store = _attachments(request)
    content_type = (request.headers.get("content-type") or "").lower()

    try:
        if "application/json" in content_type or not content_type:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise HarnessError("attachment body must be a JSON object", "INVALID_REQUEST")
            filename = str(payload.get("filename") or payload.get("name") or "upload.bin")
            media_type = str(
                payload.get("mediaType")
                or payload.get("media_type")
                or "application/octet-stream"
            )
            data_b64 = payload.get("dataBase64")
            if data_b64 is None:
                data_b64 = payload.get("data_base64")
            if not isinstance(data_b64, str):
                raise HarnessError(
                    "attachment JSON requires a 'dataBase64' string",
                    "INVALID_REQUEST",
                )
            raw = _decode_base64_payload(data_b64)
        else:
            raw = await request.body()
            filename = (
                request.headers.get("x-filename")
                or request.query_params.get("filename")
                or "upload.bin"
            )
            media_type = content_type.split(";", 1)[0].strip() or "application/octet-stream"

        record = store.save(raw, filename, media_type)
    except ValueError as error:
        return _error_response(HarnessError(f"invalid request body: {error}", "INVALID_REQUEST"))
    except HarnessError as error:
        return _error_response(error)

    return {"attachment": record.to_dict()}


@router.get("/attachments/{attachment_id}")
async def download_attachment(attachment_id: str, request: Request) -> Any:
    """Serve stored attachment bytes with their recorded media type."""
    store = _attachments(request)
    try:
        record, raw = store.read_bytes(attachment_id)
    except HarnessError as error:
        return _error_response(error)
    encoded_name = quote(record.name, safe="")
    return Response(
        content=raw,
        media_type=record.mediaType,
        headers={
            "X-Attachment-Name": encoded_name,
            "Content-Disposition": f"inline; filename*=UTF-8''{encoded_name}",
        },
    )


@router.get("/sessions/{session_id}/browser")
async def browser_status(session_id: str, request: Request):
    browser = getattr(request.app.state.dsh, "browser", None)
    connection = browser.connections.get(session_id) if browser else None
    return {"origins": browser.origins if browser else [], "active": bool(connection and connection.process),
            "cleanupFailed": bool(browser and browser.endpoint and browser.cleanup_failed),
            "provider": browser.name if browser else None, "attached": bool(browser and browser.endpoint),
            "busy": bool(browser and browser.endpoint and not connection and (browser.connections or browser.closing))}


@router.delete("/sessions/{session_id}/browser")
async def close_browser(session_id: str, request: Request):
    browser = getattr(request.app.state.dsh, "browser", None)
    if browser:
        browser.release(session_id)
    return {"ok": True}


@router.get("/sessions/{session_id}/desktop-grants")
async def desktop_grants(session_id: str, request: Request):
    tool = getattr(request.app.state.dsh, "desktop", None)
    return {"grants": tool.visible(session_id) if tool else []}


@router.delete("/sessions/{session_id}/desktop-grants/{grant_id}")
async def revoke_desktop(session_id: str, grant_id: str, request: Request):
    tool = getattr(request.app.state.dsh, "desktop", None)
    if not tool or not any(g["id"] == grant_id for g in tool.visible(session_id)):
        return JSONResponse({"error": "Grant not found"}, status_code=404)
    tool.revoke(session_id, grant_id)
    return {"ok": True}
