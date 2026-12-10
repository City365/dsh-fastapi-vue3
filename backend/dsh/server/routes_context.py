"""REST routes for the adapted ``dsh-context`` (v0.81.0) plugin."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from dsh.contracts import HarnessError
from dsh.plugins import (
    apply_context_prompt_sections,
    build_context_overview,
    build_session_context_detail,
    load_context_config,
    save_context_config,
)

__all__ = ["router"]

router = APIRouter(prefix="/api/plugins/dsh-context", tags=["plugin-dsh-context"])


class ContextConfigPatch(BaseModel):
    enabled: bool | None = None
    defaultOverviewRange: str | None = None
    promptPrefix: str | None = None
    promptSuffix: str | None = None


@router.get("/config")
async def get_context_plugin_config(request: Request) -> dict[str, Any]:
    state = request.app.state.dsh
    return {"config": load_context_config(state.home), "version": "0.81.0"}


@router.put("/config")
async def update_context_plugin_config(body: ContextConfigPatch, request: Request) -> dict[str, Any]:
    state = request.app.state.dsh
    updated = save_context_config(state.home, body.model_dump(exclude_none=True))
    apply_context_prompt_sections(state)
    return {"config": updated, "version": "0.81.0"}


@router.get("/overview")
async def get_context_overview(
    request: Request,
    range: str = Query("7d", description="today | 7d | 30d | all"),
) -> dict[str, Any]:
    state = request.app.state.dsh
    return build_context_overview(state, range_key=range)


@router.get("/sessions/{session_id}")
async def get_session_context(session_id: str, request: Request) -> Any:
    state = request.app.state.dsh
    try:
        return build_session_context_detail(state, session_id)
    except HarnessError as err:
        status = 404 if err.code == "SESSION_NOT_FOUND" else 400
        return JSONResponse(status_code=status, content={"error": {"code": err.code, "message": err.message}})
