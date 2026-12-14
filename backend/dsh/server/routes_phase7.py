"""REST routes for Phase 7 capabilities: jobs, subagents, team, goals, schedules, skills, presets, MCP, search."""

from __future__ import annotations

from pathlib import Path
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from dsh.contracts import HarnessError, ToolRunContext
from dsh.goal import GoalStore
from dsh.jobs import JobManager
from dsh.jobs.activity import activity
from dsh.mcp import McpManager
from dsh.preset import PresetRegistry
from dsh.schedule import ScheduleManager
from dsh.session_query import SessionSearchIndex
from dsh.skill import SkillLoader
from dsh.subagent import SubagentManager
from dsh.team import TeamBoard

from .state import SESSIONS_DIRNAME, default_home

__all__ = ["router"]

router = APIRouter(prefix="/api", tags=["phase7"])

_STATUS_BY_CODE: dict[str, int] = {
    "JOB_NOT_FOUND": 404,
    "JOB_EXPIRED": 410,
    "JOB_CAPACITY_EXCEEDED": 409,
    "SUBAGENT_NOT_FOUND": 404,
    "TASK_NOT_FOUND": 404,
    "TEAM_TASK_NOT_FOUND": 404,
    "SCHEDULE_NOT_FOUND": 404,
    "SCHEDULE_BUSY": 409,
    "SCHEDULE_COOLDOWN": 409,
    "SCHEDULE_DELIVERY_FAILED": 503,
    "INVALID_SCHEDULE_CURSOR": 400,
    "SKILL_NOT_FOUND": 404,
    "PRESET_NOT_FOUND": 404,
    "MCP_SERVER_NOT_FOUND": 404,
    "SESSION_NOT_FOUND": 404,
    "DELEGATION_DEPTH_EXCEEDED": 409,
    "INVALID_REQUEST": 400,
    "TEAM_CONFLICT": 409,
    "GOAL_CHANGED": 409,
    "INVALID_CRON": 400,
}


def _err(error: HarnessError) -> JSONResponse:
    return JSONResponse(
        status_code=_STATUS_BY_CODE.get(error.code, 500),
        content={"error": {"code": error.code, "message": error.message}},
    )


def _home_of(request: Request) -> Path:
    dsh_state = getattr(request.app.state, "dsh", None)
    if dsh_state is not None and getattr(dsh_state, "home", None) is not None:
        return Path(dsh_state.home)
    return default_home()


def _resolve(request: Request, attr: str, factory: Any) -> Any:
    dsh_state = getattr(request.app.state, "dsh", None)
    target = dsh_state if dsh_state is not None else request.app.state
    existing = getattr(target, attr, None)
    if existing is not None:
        return existing
    created = factory()
    setattr(target, attr, created)
    return created


def _jobs(request: Request) -> JobManager:
    return _resolve(request, "jobs", lambda: JobManager())


def _subagents(request: Request) -> SubagentManager:
    return _resolve(request, "subagents", lambda: SubagentManager())


def _team(request: Request) -> TeamBoard:
    return _resolve(request, "team", lambda: TeamBoard(_home_of(request)))


def _goals(request: Request) -> GoalStore:
    return _resolve(request, "goals", lambda: GoalStore(_home_of(request)))


def _schedules(request: Request) -> ScheduleManager:
    return _resolve(request, "schedules", lambda: ScheduleManager(_home_of(request)))


def _skills(request: Request) -> SkillLoader:
    return _resolve(request, "skills", lambda: SkillLoader(_home_of(request)))


def _presets(request: Request) -> PresetRegistry:
    return _resolve(request, "presets", lambda: PresetRegistry())


def _mcp(request: Request) -> McpManager:
    return _resolve(request, "mcp", lambda: McpManager(_home_of(request)))


def _search(request: Request) -> SessionSearchIndex:
    return _resolve(request, "search_index", lambda: SessionSearchIndex(_home_of(request)))


def _dump(item: Any) -> Any:
    if hasattr(item, "to_dict"):
        return item.to_dict()
    if hasattr(item, "model_dump"):
        return item.model_dump(mode="json", exclude_none=True)
    return item


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------


class StartJobBody(BaseModel):
    command: str
    cwd: str | None = None


class SetTeamModeBody(BaseModel):
    enabled: bool


class CreateTeamTaskBody(BaseModel):
    title: str
    description: str = ""
    owner: str | None = None
    dependencies: list[str] = Field(default_factory=list)
    status: str = "pending"


class UpdateTeamTaskBody(BaseModel):
    revision: int = Field(ge=1)
    title: str | None = None
    description: str | None = None
    status: str | None = None
    owner: str | None = None
    dependencies: list[str] | None = None
    result: str | None = None


class GoalActionBody(BaseModel):
    action: Literal["pause", "resume", "clear"]
    updatedAt: int


class SetGoalBody(BaseModel):
    maxRounds: int | None = Field(default=None, ge=1, le=10000)
    autoContinue: bool = False
    updatedAt: int | None = None
    objective: str
    criteria: list[dict[str, Any]] = Field(default_factory=list)
    status: str = "active"


class CreateScheduleBody(BaseModel):
    prompt: str
    title: str | None = None
    sessionId: str | None = None
    cwd: str | None = None
    agentPreset: str | None = None
    targetKind: Literal["session", "new", "new_once"] | None = None
    delaySeconds: float | None = None
    cronExpression: str | None = None


class UpdateScheduleBody(BaseModel):
    title: str | None = None
    prompt: str | None = None
    cwd: str | None = None
    delaySeconds: float | None = None
    cronExpression: str | None = None
    status: str | None = None
    targetKind: Literal["session", "new", "new_once"] | None = None


# ---------------------------------------------------------------------------
# Background jobs
# ---------------------------------------------------------------------------


class WorkflowBatch(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    prompts: list[str] = Field(min_length=1, max_length=8)


@router.post("/sessions/{session_id}/workflows")
async def start_batch(session_id: str, body: WorkflowBatch, request: Request) -> Any:
    host = request.app.state.dsh
    session = host.session(session_id)
    tool = host.registry.resolve("workflow")
    args = {"meta": {"name": body.name, "description": "Parallel review"},
            "args": {"prompts": body.prompts}, "run_in_background": True,
            "script": 'phase("并行处理"); return await parallel(args.prompts.map((p,i)=>()=>agent(p,{label:"成员"+(i+1)})))'}
    ctx = ToolRunContext(uuid.uuid4().hex, tool.name, args, session_id=session_id, cwd=session.header.cwd)
    denial = await host._enforce_tool_policy(tool, args, ctx)
    if denial or not body.name.strip() or not all(p.strip() for p in body.prompts):
        return _err(HarnessError(denial or "任务名和成员指令不能为空", "INVALID_REQUEST"))
    # A manually launched batch belongs to the UI, not a model tool call.
    return await tool.start_batch(args, ctx)


@router.get("/sessions/{session_id}/activity")
async def session_activity(session_id: str, request: Request) -> Any:
    return activity(request.app.state.dsh, session_id)


@router.get("/sessions/{session_id}/jobs")
async def list_jobs(session_id: str, request: Request) -> dict[str, Any]:
    return {"jobs": [_dump(j) for j in _jobs(request).list(session_id)]}


@router.post("/sessions/{session_id}/jobs")
async def start_job(session_id: str, body: StartJobBody, request: Request) -> Any:
    try:
        record = await _jobs(request).start(session_id, body.command, cwd=body.cwd)
    except HarnessError as error:
        return _err(error)
    return {"job": _dump(record)}


@router.get("/sessions/{session_id}/jobs/{job_id}/output")
async def read_job_output(
    session_id: str,
    job_id: str,
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=2000),
) -> Any:
    try:
        return _jobs(request).output(session_id, job_id, offset=offset, limit=limit)
    except HarnessError as error:
        return _err(error)


@router.post("/sessions/{session_id}/jobs/{job_id}/stop")
async def stop_job(session_id: str, job_id: str, request: Request) -> Any:
    try:
        record = await _jobs(request).stop(session_id, job_id)
    except HarnessError as error:
        return _err(error)
    return {"job": _dump(record)}


# ---------------------------------------------------------------------------
# Subagents
# ---------------------------------------------------------------------------


class DelegateBody(BaseModel):
    prompt: str = Field(min_length=1)
    role: str = Field(default="reviewer", min_length=1, max_length=64)


@router.post("/sessions/{session_id}/subagents")
async def delegate(session_id: str, body: DelegateBody, request: Request) -> Any:
    host = request.app.state.dsh
    try:
        session = host.session(session_id)
        tool = host.registry.resolve("invoke_subagent")
        args = {"prompt": body.prompt, "role": body.role.strip() or "reviewer"}
        ctx = ToolRunContext("manual", tool.name, args, session_id=session_id, cwd=session.header.cwd)
        denial = await host._enforce_tool_policy(tool, args, ctx)
        if denial:
            raise HarnessError(denial, "INVALID_REQUEST")
        return await tool.execute(args, ctx)
    except HarnessError as error:
        return _err(error)


@router.get("/sessions/{session_id}/subagents")
async def list_subagents(session_id: str, request: Request) -> dict[str, Any]:
    dsh_state = getattr(request.app.state, "dsh", None)
    if dsh_state is not None and hasattr(dsh_state, "list_subagents"):
        return {"subagents": dsh_state.list_subagents(session_id)}
    return {"subagents": [_dump(a) for a in _subagents(request).list(session_id)]}


@router.post("/sessions/{session_id}/subagents/{agent_id}/stop")
async def stop_subagent(session_id: str, agent_id: str, request: Request) -> Any:
    try:
        record = await _subagents(request).stop_agent(session_id, agent_id)
    except HarnessError as error:
        return _err(error)
    return {"subagent": _dump(record)}


# ---------------------------------------------------------------------------
# Team board & Agent Team Collaboration Mode
# ---------------------------------------------------------------------------


@router.get("/sessions/{session_id}/team/mode")
async def get_team_mode(session_id: str, request: Request) -> dict[str, Any]:
    """Return whether Agent Team Collaboration Mode is enabled for ``session_id``."""
    return _team(request).get_mode_state(session_id)


@router.put("/sessions/{session_id}/team/mode")
async def set_team_mode(session_id: str, body: SetTeamModeBody, request: Request) -> dict[str, Any]:
    """Enable or disable Agent Team Collaboration Mode on ``session_id``'s root session."""
    return _team(request).set_mode_enabled(session_id, body.enabled)


@router.get("/sessions/{session_id}/team/tasks")
async def list_team_tasks(session_id: str, request: Request) -> dict[str, Any]:
    board = _team(request)
    return {
        "tasks": [_dump(t) for t in board.list_tasks(session_id)],
        "messages": [_dump(m) for m in board.list_messages(session_id)],
    }


@router.post("/sessions/{session_id}/team/tasks")
async def create_team_task(session_id: str, body: CreateTeamTaskBody, request: Request) -> Any:
    try:
        task = _team(request).create_task(
            session_id,
            body.title,
            description=body.description,
            owner=body.owner,
            dependencies=body.dependencies,
            status=body.status,
        )
    except HarnessError as error:
        return _err(error)
    return {"task": _dump(task)}


@router.patch("/sessions/{session_id}/team/tasks/{task_id}")
async def update_team_task(
    session_id: str, task_id: str, body: UpdateTeamTaskBody, request: Request
) -> Any:
    try:
        task = _team(request).update_task(
            session_id,
            task_id, revision=body.revision,
            title=body.title,
            description=body.description,
            status=body.status,
            owner=body.owner,
            dependencies=body.dependencies,
            result=body.result,
        )
    except HarnessError as error:
        return _err(error)
    return {"task": _dump(task)}


# ---------------------------------------------------------------------------
# Goals
# ---------------------------------------------------------------------------


@router.get("/sessions/{session_id}/goal")
async def get_goal(session_id: str, request: Request) -> dict[str, Any]:
    request.app.state.dsh.session(session_id)
    goal = _goals(request).get(session_id)
    return {"goal": {**goal.to_dict(), "armed": session_id in _goals(request).armed} if goal else None}


@router.patch("/sessions/{session_id}/goal")
async def change_goal(session_id: str, body: GoalActionBody, request: Request) -> Any:
    request.app.state.dsh.session(session_id)
    store = _goals(request)
    current = store.get(session_id)
    if not current or current.updatedAt != body.updatedAt:
        return JSONResponse(
            status_code=409,
            content={"error": {"code": "GOAL_CHANGED", "message": "目标已更新，请核对后重试。"}},
        )
    host = request.app.state.dsh
    if body.action == "clear":
        store.clear(session_id)
        host.cancel_goal(session_id)
        return {"goal": None}
    if body.action == "pause" and current.status != "active":
        return _err(HarnessError("当前目标不在运行中", "INVALID_REQUEST"))
    if current.status == "achieved" or (body.action == "resume" and current.rounds >= current.maxRounds):
        return _err(HarnessError("目标已完成或轮次耗尽", "INVALID_REQUEST"))
    if host._is_subagent_session(session_id):
        return _err(HarnessError("请在主会话管理目标", "INVALID_REQUEST"))
    goal = store.set(
        session_id, current.objective, criteria=current.criteria,
        status="paused" if body.action == "pause" else "active",
    )
    if body.action == "pause":
        host.cancel_goal(session_id)
    else:
        host.arm_goal(session_id)
    return {"goal": {**goal.to_dict(), "armed": session_id in store.armed}}


@router.put("/sessions/{session_id}/goal")
async def set_goal(session_id: str, body: SetGoalBody, request: Request) -> Any:
    try:
        host = request.app.state.dsh
        host.session(session_id)
        current = host.goals.get(session_id)
        if body.updatedAt is not None and (not current or current.updatedAt != body.updatedAt):
            raise HarnessError("目标已更新", "GOAL_CHANGED")
        if host._is_subagent_session(session_id):
            raise HarnessError("请在主会话管理目标", "INVALID_REQUEST")
        goal = _goals(request).set(
            session_id,
            body.objective, max_rounds=body.maxRounds, new=not current or current.status == "achieved",
            criteria=body.criteria,
            status=body.status,
        )
    except HarnessError as error:
        return _err(error)
    if body.autoContinue and body.status == "active":
        host.arm_goal(session_id)
    elif body.status != "active":
        host.cancel_goal(session_id)
    return {"goal": {**goal.to_dict(), "armed": session_id in host.goals.armed}}


# ---------------------------------------------------------------------------
# Schedules
# ---------------------------------------------------------------------------


@router.get("/schedules")
async def list_all_schedules(
    request: Request,
    sessionId: str | None = Query(None),
    status: str | None = Query(None),
) -> dict[str, Any]:
    records = _schedules(request).list(sessionId)
    if status and status != "all":
        normalized = "completed" if status == "ended" else status
        records = [r for r in records if r.status == normalized]
    return {"schedules": [_dump(s) for s in records]}


@router.post("/schedules")
async def create_global_schedule(body: CreateScheduleBody, request: Request) -> Any:
    try:
        record = _schedules(request).create(
            body.sessionId or "",
            body.prompt,
            title=body.title,
            cwd=body.cwd,
            agent_preset=body.agentPreset,
            target_kind=body.targetKind,
            delay_seconds=body.delaySeconds,
            cron_expression=body.cronExpression,
        )
    except (HarnessError, ValueError) as error:
        if isinstance(error, HarnessError):
            return _err(error)
        return _err(HarnessError(str(error), "INVALID_REQUEST"))
    return {"schedule": _dump(record)}


@router.patch("/schedules/{schedule_id}")
async def update_global_schedule(schedule_id: str, body: UpdateScheduleBody, request: Request) -> Any:
    try:
        record = _schedules(request).update(
            schedule_id,
            title=body.title,
            prompt=body.prompt,
            cwd=body.cwd,
            delay_seconds=body.delaySeconds,
            cron_expression=body.cronExpression,
            status=body.status,
            target_kind=body.targetKind,
            clear_cwd="cwd" in body.model_fields_set and body.cwd is None,
        )
    except (HarnessError, ValueError) as error:
        if isinstance(error, HarnessError):
            return _err(error)
        return _err(HarnessError(str(error), "INVALID_REQUEST"))
    return {"schedule": _dump(record)}


@router.post("/schedules/{schedule_id}/run")
async def run_schedule_now(schedule_id: str, request: Request) -> Any:
    state = getattr(request.app.state, "dsh", None)
    try:
        schedule = await _schedules(request).run_now(
            schedule_id, delivery_pending=getattr(state, "schedule_delivery_pending", None)
        )
    except HarnessError as error:
        return _err(error)
    return {"schedule": _dump(schedule)}


@router.get("/schedules/{schedule_id}/deliveries")
async def list_schedule_deliveries(
    schedule_id: str,
    request: Request,
    before: int | None = Query(None, ge=1),
    limit: int = Query(20, ge=1, le=20),
) -> Any:
    try:
        return _schedules(request).delivery_history(schedule_id, before=before, limit=limit)
    except HarnessError as error:
        return _err(error)


@router.delete("/schedules/{schedule_id}")
async def delete_global_schedule(schedule_id: str, request: Request) -> Any:
    try:
        removed = _schedules(request).delete(schedule_id)
    except HarnessError as error:
        return _err(error)
    return {"ok": True, "removed": removed}


@router.post("/schedules/clear-ended")
async def clear_ended_schedules(request: Request) -> dict[str, Any]:
    removed = _schedules(request).clear_completed()
    return {"ok": True, "removed": removed}


@router.get("/sessions/{session_id}/schedules")
async def list_schedules(session_id: str, request: Request) -> dict[str, Any]:
    return {"schedules": [_dump(s) for s in _schedules(request).list(session_id)]}


@router.post("/sessions/{session_id}/schedules")
async def create_schedule(session_id: str, body: CreateScheduleBody, request: Request) -> Any:
    try:
        record = _schedules(request).create(
            session_id,
            body.prompt,
            title=body.title,
            cwd=body.cwd,
            delay_seconds=body.delaySeconds,
            cron_expression=body.cronExpression,
        )
    except (HarnessError, ValueError) as error:
        if isinstance(error, HarnessError):
            return _err(error)
        return _err(HarnessError(str(error), "INVALID_REQUEST"))
    return {"schedule": _dump(record)}


@router.delete("/sessions/{session_id}/schedules/{schedule_id}")
async def delete_schedule(session_id: str, schedule_id: str, request: Request) -> Any:
    del session_id
    try:
        removed = _schedules(request).delete(schedule_id)
    except HarnessError as error:
        return _err(error)
    return {"ok": True, "removed": removed}


# ---------------------------------------------------------------------------
# Skills & Presets
# ---------------------------------------------------------------------------


@router.get("/skills")
async def list_skills(request: Request, cwd: str | None = Query(None)) -> dict[str, Any]:
    skills = _skills(request).list_skills(cwd=cwd)
    return {"skills": [_dump(s) for s in skills]}


@router.get("/skills/{name}")
async def read_skill(name: str, request: Request, cwd: str | None = Query(None)) -> Any:
    try:
        doc = _skills(request).load_skill(name, cwd=cwd)
    except HarnessError as error:
        return _err(error)
    return {"skill": _dump(doc)}


@router.get("/presets")
async def list_presets(request: Request) -> dict[str, Any]:
    return {"presets": [_dump(p) for p in _presets(request).list()]}


# ---------------------------------------------------------------------------
# MCP connectors
# ---------------------------------------------------------------------------


@router.get("/mcp/servers")
async def list_mcp_servers(request: Request) -> dict[str, Any]:
    return {"servers": [_dump(s) for s in _mcp(request).list_servers()]}


@router.post("/mcp/servers")
async def upsert_mcp_server(body: dict[str, Any], request: Request) -> Any:
    try:
        mgr = _mcp(request)
        cfg = mgr.upsert_server(body)
        dsh_state = getattr(request.app.state, "dsh", None)
        if dsh_state is not None and getattr(dsh_state, "registry", None) is not None:
            mgr.sync_tools_into(dsh_state.registry, server_id=cfg.id)
    except HarnessError as error:
        return _err(error)
    return {"server": cfg.to_dict()}


@router.delete("/mcp/servers/{server_id}")
async def delete_mcp_server(server_id: str, request: Request) -> dict[str, Any]:
    mgr = _mcp(request)
    mgr.unregister_server_tools(server_id)
    removed = mgr.delete_server(server_id)
    return {"ok": True, "removed": removed}


@router.post("/mcp/servers/{server_id}/test")
async def test_mcp_server(server_id: str, request: Request) -> Any:
    try:
        mgr = _mcp(request)
        result = await mgr.test_connection(server_id)
        dsh_state = getattr(request.app.state, "dsh", None)
        if dsh_state is not None and getattr(dsh_state, "registry", None) is not None:
            mgr.sync_tools_into(dsh_state.registry, server_id=server_id)
        return result
    except HarnessError as error:
        return _err(error)


# ---------------------------------------------------------------------------
# SQLite FTS5 session search
# ---------------------------------------------------------------------------


@router.get("/sessions/search")
async def search_sessions(
    request: Request,
    q: str = Query("", description="Full-text search query"),
    limit: int = Query(20, ge=1, le=100),
    reindex: bool = Query(False),
    cwd: str | None = Query(None, description="Optional workspace cwd filter"),
) -> dict[str, Any]:
    index = _search(request)
    if reindex:
        index.reindex_all(_home_of(request) / SESSIONS_DIRNAME)
    hits = index.search(q, limit=limit, cwd=cwd)
    return {"hits": [h.to_dict() for h in hits], "query": q}
