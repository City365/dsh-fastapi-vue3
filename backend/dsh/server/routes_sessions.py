"""Session resources: health, catalogue, CRUD, incremental events, JSONL export.

Deviation: ``packages/api/session-controller`` is one typert Remote service whose
methods are dispatched over ``/api/remote.mux``. Here each method that the Vue
client needs becomes an ordinary REST resource under ``/api``; there is no type
graph and no per-endpoint descriptor, so request and response models are declared
in :mod:`dsh.server.schemas`.

Deviation: the TS controller resolves Agent/Session/Workspace services per call.
This port reads the assembled :class:`dsh.server.state.AppState` from
``request.app.state.dsh``.

Deviation: handlers are ``async`` and call the synchronous JSONL store inline, so
a slow disk blocks the event loop; session persistence has no async provider here
and moving the writes off-loop would reorder them.

Deviation: ``/compact``, ``/context``, and ``/usage`` answer with the lowercase
codes of ``docs/05`` §4 (``unavailable``, ``busy``, ``changed``, ``summary``,
``commit``, ``persistence``, ``not_found``) instead of the ``UPPER_SNAKE`` codes
``docs/03`` §5 lists for the older resources. Those endpoints build their own
``JSONResponse`` so the failure body and status stay exactly as specified, without
widening the application-level code table. ``empty`` is this port's answer for a
session with nothing worth compacting, which §4 does not name.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, File, Form, Query, Request, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse

from dsh import __version__ as server_version
from dsh.contracts import SESSION_FORMAT_VERSION, HarnessError
from dsh.session.import_jsonl import (
    MAX_IMPORT_ATTACHMENT_BYTES, MAX_LOG_BYTES, ImportedAttachment, prepare_session_import,
)

from . import schemas
from .state import COMPACTION_UNAVAILABLE_MESSAGE, AppState, dump_any


router = APIRouter(prefix="/api", tags=["sessions"])


def state_of(request: Request) -> AppState:
    """Read the assembled application state from the ASGI application.

    :param request: the current request.
    :returns: the application state built by :func:`dsh.server.state.build_state`.
    """
    return request.app.state.dsh


@router.get("/health", response_model=schemas.HealthResponse)
async def health() -> schemas.HealthResponse:
    """Report liveness and the session format this build reads.

    :returns: ``ok``, package version, and session format version.
    """
    return schemas.HealthResponse(
        ok=True, version=server_version, sessionFormatVersion=SESSION_FORMAT_VERSION
    )


@router.get("/catalog", response_model=schemas.CatalogResponse)
async def catalog(request: Request) -> schemas.CatalogResponse:
    """List selectable providers, models, tools, and agent presets.

    :param request: the current request.
    :returns: the catalogue the model picker and settings view render.
    """
    state = state_of(request)
    return schemas.CatalogResponse(
        providers=[dump_any(provider) for provider in state.llm.list_providers()],
        models=[dump_any(model) for model in state.llm.list_models()],
        agents=state.presets.to_catalog_agents() if getattr(state, "presets", None) else [],
        tools=[
            schemas.ToolInfo(name=tool.name, description=tool.description)
            for tool in state.registry.list()
        ],
    )


@router.get("/sessions", response_model=schemas.SessionListResponse)
async def list_sessions(
    request: Request,
    limit: int = Query(50, ge=1, le=200, description="page size"),
    offset: int = Query(0, ge=0, description="page offset"),
    include_subagents: bool = Query(False, description="include delegated subagent child sessions"),
) -> schemas.SessionListResponse:
    """List conversation summaries for the sidebar.

    :param request: the current request.
    :param limit: page size.
    :param offset: page offset.
    :param include_subagents: whether to include ``origin == "subagent"`` sessions.
    :returns: summaries in store order.
    """
    state = state_of(request)
    return schemas.SessionListResponse(
        sessions=state.list_sessions(limit=limit, offset=offset, include_subagents=include_subagents)
    )


@router.post("/sessions", response_model=schemas.SessionResponse)
async def create_session(body: schemas.CreateSessionRequest, request: Request) -> schemas.SessionResponse:
    """Create a session and return its initial snapshot.

    :param body: optional cwd, route, and title.
    :param request: the current request.
    :returns: the created session snapshot.
    """
    state = state_of(request)
    session = state.create_session(
        cwd=body.cwd,
        model=body.model,
        provider=body.provider,
        reasoning_effort=body.reasoningEffort,
        title=body.title,
        agent_preset=body.agentPreset or body.preset,
    )
    return schemas.SessionResponse(session=_snapshot(state.snapshot(session.id)))


@router.post("/sessions/import", response_model=schemas.SessionResponse, status_code=201)
async def import_session(
    request: Request,
    log: Annotated[UploadFile, File()],
    attachments: Annotated[list[UploadFile] | None, File()] = None,
    cwd: Annotated[str | None, Form()] = None,
) -> schemas.SessionResponse:
    state = state_of(request)
    data = await log.read(MAX_LOG_BYTES + 1)
    if len(data) > MAX_LOG_BYTES:
        raise HarnessError("会话日志超过 32 MiB。", "SESSION_IMPORT_TOO_LARGE")
    if len(attachments or ()) > 32:
        raise HarnessError("一次最多导入 32 个附件。", "SESSION_IMPORT_TOO_LARGE")
    uploads = []
    remaining = MAX_IMPORT_ATTACHMENT_BYTES
    for upload in attachments or ():
        limit = min(remaining, state.attachments.max_bytes)
        content = await upload.read(limit + 1)
        if len(content) > limit:
            raise HarnessError("会话附件超过上传大小限制。", "SESSION_IMPORT_TOO_LARGE")
        remaining -= len(content)
        uploads.append(ImportedAttachment(
            upload.filename or "attachment", upload.content_type or "application/octet-stream", content,
        ))
    try:
        prepared = await asyncio.to_thread(prepare_session_import, data, state.attachments, uploads)
    except (ValueError, RecursionError) as error:
        detail = str(error).splitlines()[0][:400]
        raise HarnessError(f"无法导入会话：{detail}", "INVALID_REQUEST") from error
    session = state.publish_imported_session(prepared, cwd)
    return schemas.SessionResponse(session=_snapshot(state.snapshot(session.id)))


@router.get("/sessions/{session_id}", response_model=schemas.Snapshot)
async def read_session(
    session_id: str,
    request: Request,
    limit: int | None = Query(None, ge=1, le=2000, description="optional tail event limit"),
    before: int | None = Query(None, ge=0, description="optional exclusive upper seq bound"),
) -> schemas.Snapshot:
    """Return the render-ready state of one session, optionally cursor-paginated.

    :param session_id: session to read.
    :param request: the current request.
    :param limit: optional max number of tail events.
    :param before: optional exclusive upper sequence cursor.
    :returns: the session snapshot.
    """
    return _snapshot(state_of(request).snapshot(session_id, limit=limit, before_seq=before))


@router.post("/sessions/{session_id}/title", response_model=schemas.RenameSessionResponse)
async def rename_session(
    session_id: str, body: schemas.RenameSessionRequest, request: Request
) -> schemas.RenameSessionResponse:
    """Rename one conversation.

    :param session_id: session to rename.
    :param body: the requested title.
    :param request: the current request.
    :returns: the stored title after normalization.
    """
    return schemas.RenameSessionResponse(title=state_of(request).rename_session(session_id, body.title))


@router.patch("/sessions/{session_id}/model", response_model=schemas.ModelRef)
async def update_session_model(
    session_id: str, body: schemas.UpdateSessionModelRequest, request: Request
) -> schemas.ModelRef:
    """Switch one session's active provider/model route after verifying target-window compaction.

    :param session_id: session to update.
    :param body: requested provider and/or model id.
    :param request: the current request.
    :returns: the resolved active route for this session.
    """
    kwargs: dict[str, Any] = {"provider": body.provider, "model": body.model}
    if "reasoningEffort" in body.model_fields_set:
        kwargs["reasoning_effort"] = body.reasoningEffort
    updated = await state_of(request).switch_session_model(session_id, **kwargs)
    return schemas.ModelRef.model_validate(updated)


@router.post("/sessions/{session_id}/fork", response_model=schemas.SessionResponse)
async def fork_session_route(
    session_id: str, body: schemas.ForkSessionRequest, request: Request
) -> schemas.SessionResponse:
    """Fork one session from an optional turn or sequence boundary into a new session.

    :param session_id: parent session to branch from.
    :param body: optional ``upToTurn``, ``upToSeq``, and ``title``.
    :param request: the current request.
    :returns: snapshot of the newly forked session.
    """
    state = state_of(request)
    forked = state.fork_session(
        session_id,
        up_to_turn=body.upToTurn,
        up_to_seq=body.atSeq if body.atSeq is not None else body.upToSeq,
        origin=body.origin,
        title=body.title,
    )
    return schemas.SessionResponse(session=_snapshot(state.snapshot(forked.id)))


@router.delete("/sessions/{session_id}", response_model=schemas.OkResponse)
async def delete_session(session_id: str, request: Request) -> schemas.OkResponse:
    """Delete one session and its stored log.

    :param session_id: session to delete.
    :param request: the current request.
    :returns: ``{"ok": true}``.
    """
    state = state_of(request)
    await state.jobs.close_owner(session_id)
    state.delete_session(session_id)
    return schemas.OkResponse()


@router.get("/sessions/{session_id}/events", response_model=schemas.EventsResponse)
async def read_events(
    session_id: str,
    request: Request,
    after: int = Query(-1, ge=-1, description="last sequence the caller already holds"),
    before: int | None = Query(None, ge=0, description="exclusive upper seq for backward paging"),
    limit: int = Query(100, ge=1, le=2000, description="page size when paging backward"),
) -> schemas.EventsResponse:
    """Return either forward tail events (``after``) or a backward page (``before`` + ``limit``).

    :param session_id: session to read.
    :param request: the current request.
    :param after: last sequence the caller holds; ``-1`` returns everything.
    :param before: when set, returns up to ``limit`` events strictly before ``before``.
    :param limit: backward page size.
    :returns: matching events and ``hasMore`` indicator.
    """
    state = state_of(request)
    if before is not None:
        page, has_more = state.events_before(session_id, before, limit=limit)
        return schemas.EventsResponse(events=page, hasMore=has_more)
    return schemas.EventsResponse(events=state.events_after(session_id, after), hasMore=False)


@router.get(
    "/sessions/{session_id}/export",
    response_class=PlainTextResponse,
    responses={200: {"content": {"text/plain": {}}}},
)
async def export_session(session_id: str, request: Request) -> PlainTextResponse:
    """Download one session log as JSONL, byte for byte as stored.

    :param session_id: session to export.
    :param request: the current request.
    :returns: the JSONL body as an attachment.
    """
    body = state_of(request).export_jsonl(session_id)
    return PlainTextResponse(
        content=body,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{session_id}.jsonl"'},
    )


def _snapshot(raw: dict[str, Any]) -> schemas.Snapshot:
    """Validate a snapshot payload into its response model.

    :param raw: the snapshot dictionary built by ``AppState.snapshot``.
    :returns: the same data as a :class:`schemas.Snapshot`.
    """
    return schemas.Snapshot.model_validate(raw)


COMPACTION_STATUS: dict[str, int] = {
    "unavailable": 503,
    "not_found": 404,
    "busy": 409,
    "changed": 409,
    "summary": 409,
    "commit": 409,
    "persistence": 409,
    "empty": 409,
}
"""HTTP status per compaction failure code (``docs/05`` §4)."""


def _compaction_error(code: str, message: str) -> JSONResponse:
    """Build one compaction-failure response in the documented envelope.

    :param code: stable failure code from the compaction layer.
    :param message: human-readable failure text.
    :returns: the response with ``{"error": {"code", "message"}}``.
    """
    status = COMPACTION_STATUS.get(code, 409)
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


def _failure_code(error: BaseException) -> str:
    """Read the stable failure code of a compaction or harness failure.

    :param error: the raised failure.
    :returns: the documented lowercase code, or ``"commit"`` for an uncoded defect.
    """
    code = getattr(error, "code", None)
    if code == "SESSION_NOT_FOUND":
        return "not_found"
    if isinstance(code, str) and code in COMPACTION_STATUS:
        return code
    return "commit"


@router.post(
    "/sessions/{session_id}/compact",
    response_model=schemas.CompactResponse,
    responses={404: {}, 409: {}, 503: {}},
)
async def compact_session(session_id: str, request: Request) -> Any:
    """Run one manual compaction transaction over an idle session.

    :param session_id: session to compact.
    :param request: the current request.
    :returns: the committed transaction, or a documented failure body.
    """
    state = state_of(request)
    if not state.compaction_ready:
        return _compaction_error("unavailable", COMPACTION_UNAVAILABLE_MESSAGE)
    try:
        payload = await state.compact_now(session_id)
    except Exception as error:  # noqa: BLE001 - compaction failures are data for the client
        return _compaction_error(_failure_code(error), str(error))
    return schemas.CompactResponse.model_validate(payload)


@router.get(
    "/sessions/{session_id}/context",
    response_model=schemas.ContextResponse,
    response_model_exclude_none=True,
    responses={404: {}, 503: {}},
)
async def read_context(session_id: str, request: Request) -> Any:
    """Report the token pressure and per-node measurement of one session.

    Unknown optional fields (capacity, pressure, compaction targets) are omitted
    rather than reported as zero, so the client can degrade to a bar without a
    percentage instead of drawing a wrong one.

    :param session_id: session to measure.
    :param request: the current request.
    :returns: the measurement, or a documented failure body.
    """
    state = state_of(request)
    if not state.compaction_ready:
        return _compaction_error("unavailable", COMPACTION_UNAVAILABLE_MESSAGE)
    try:
        payload = state.context_report(session_id)
    except Exception as error:  # noqa: BLE001 - reported through the error envelope
        return _compaction_error(_failure_code(error), str(error))
    return schemas.ContextResponse.model_validate(payload)


@router.get(
    "/sessions/{session_id}/usage",
    response_model=schemas.UsageResponse,
    responses={404: {}, 503: {}},
)
async def read_usage(session_id: str, request: Request) -> Any:
    """Report per-turn token usage and compaction savings of one session.

    :param session_id: session to summarise.
    :param request: the current request.
    :returns: the usage report, or a documented failure body.
    """
    state = state_of(request)
    if not state.compaction_ready:
        return _compaction_error("unavailable", COMPACTION_UNAVAILABLE_MESSAGE)
    try:
        payload = state.usage_report(session_id)
    except Exception as error:  # noqa: BLE001 - reported through the error envelope
        return _compaction_error(_failure_code(error), str(error))
    return schemas.UsageResponse.model_validate(payload)


__all__ = ["COMPACTION_STATUS", "router", "state_of"]
