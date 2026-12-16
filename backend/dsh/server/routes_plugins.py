"""REST routes for the dynamic Plugin Runtime (``/api/plugins``)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from dsh.contracts import HarnessError
from dsh.plugins.loader import CATALOG, PluginRegistry

__all__ = ["router"]

router = APIRouter(prefix="/api/plugins", tags=["plugins"])


def _registry(request: Request) -> PluginRegistry:
    state = request.app.state.dsh
    reg = getattr(state, "plugins", None)
    if isinstance(reg, PluginRegistry):
        reg.bind_state(state)
        return reg
    reg = PluginRegistry(Path(state.home), state=state)
    state.plugins = reg
    return reg


class TogglePluginRequest(BaseModel):
    enabled: bool


class UpdatePluginConfigRequest(BaseModel):
    config: dict[str, Any] = Field(default_factory=dict)


class InstallPluginRequest(BaseModel):
    agentPreset: str = ''
    path: str
    config: dict[str, Any] = Field(default_factory=dict)


@router.get("")
async def list_plugins(request: Request) -> dict[str, Any]:
    reg = _registry(request)
    return {
        "plugins": reg.list(),
        "pluginsDir": str(reg.plugins_dir),
        "agentPresets": [p["id"] for p in request.app.state.dsh.presets.to_catalog_agents() if p["builtin"]],
    }


def _build_builtin_plugins_payload(request: Request) -> dict[str, Any]:
    """Build the 1:1 Settings -> 内置插件 inventory backed by live runtime state."""
    state = getattr(request.app.state, "dsh", None)
    registered_tools: set[str] = set()
    if state is not None and getattr(state, "registry", None) is not None:
        names_fn = getattr(state.registry, "names", None)
        if callable(names_fn):
            registered_tools = set(names_fn())

    def _bound(tools: list[str]) -> list[str]:
        if not registered_tools:
            return tools
        present = [t for t in tools if t in registered_tools]
        return present if present else tools

    settings_obj = getattr(state, "settings", None)
    context_limit = getattr(settings_obj, "contextLimitTokens", None)
    default_perm = (
        getattr(getattr(state, "permissions", None), "default_preset", "workspace-write")
        if state is not None
        else "workspace-write"
    )
    mcp_count = len(state.mcp.list_servers()) if state is not None and getattr(state, "mcp", None) else 0
    skills_count = len(state.skills.list_skills()) if state is not None and getattr(state, "skills", None) else 0
    builtin_cfg = getattr(state, "builtin_config", None)
    term_timeout_ms = getattr(getattr(builtin_cfg, "terminal", None), "timeoutMs", 120_000)
    term_max_bytes = getattr(getattr(builtin_cfg, "terminal", None), "maxOutputBytes", 65_536)
    web_search_provider = getattr(getattr(builtin_cfg, "webSearch", None), "searchProvider", "deepseek-search-api")
    web_fetch_provider = getattr(getattr(builtin_cfg, "webSearch", None), "fetchProvider", "http")
    sub_max_depth = getattr(getattr(builtin_cfg, "subagent", None), "maxDepth", 3)
    sub_max_parallel = getattr(getattr(builtin_cfg, "subagent", None), "maxParallel", 8)
    auto_compact = getattr(getattr(builtin_cfg, "agentLoop", None), "autoCompact", True)

    presets = [
        {
            "id": "standard",
            "name": "标准模式",
            "isDefault": True,
            "description": "默认通用开发与研究智能体组合，包含完整文件、终端、搜索与多智能体能力。",
        },
        {
            "id": "ptc",
            "name": "PTC 模式",
            "isDefault": False,
            "description": "面向程序化工具编排的组合，保留文件、命令、后台任务与团队协作插件。",
        },
        {
            "id": "minimal",
            "name": "极简模式",
            "isDefault": False,
            "description": "轻量对话组合，仅装载角色设定、时间感知与用户交互等核心会话插件。",
        },
        {
            "id": "creative",
            "name": "创造模式",
            "isDefault": False,
            "description": "侧重写作、探索与方案设计，装配文件读写、检索、联网与计划模式插件。",
        },
    ]

    session_plugins = [
        {
            "id": "persona",
            "name": "智能体角色设定",
            "description": "为当前智能体提供组合中定义的角色与行为说明。",
            "presets": ["standard", "ptc", "minimal", "creative"],
            "status": "active",
            "tools": [],
            "config": {"source": "agent-preset", "scope": "session"},
        },
        {
            "id": "agent-instructions",
            "name": "工作区指令",
            "description": "读取 AGENTS.md / CLAUDE.md 为会话提供工作区规范。",
            "presets": ["standard", "ptc", "creative"],
            "status": "active",
            "tools": [],
            "config": {"files": ["AGENTS.md", "CLAUDE.md"], "enabled": True},
        },
        {
            "id": "time-context",
            "name": "时间感知",
            "description": "每一步把当前时间、浏览器时区和距上一条消息的时长告诉模型。",
            "presets": ["standard", "ptc", "minimal", "creative"],
            "status": "active",
            "tools": [],
            "config": {"includeTimezone": True, "perStep": True},
        },
        {
            "id": "tool-bash",
            "name": "Bash 命令工具",
            "description": "让 AI 执行 Bash 命令，并按配置管理后台运行和权限申请。",
            "presets": ["standard", "ptc"],
            "status": "active",
            "tools": _bound(["bash"]),
            "config": {
                "timeoutMs": term_timeout_ms,
                "maxOutputBytes": term_max_bytes,
                "permissionPolicy": default_perm,
            },
        },
        {
            "id": "tool-pwsh",
            "name": "PowerShell 命令工具",
            "description": "让 AI 执行 PowerShell 命令。",
            "presets": ["standard", "ptc"],
            "status": "active",
            "tools": _bound(["bash"]),
            "config": {"shell": "pwsh / powershell", "platform": "win32"},
        },
        {
            "id": "tool-fs",
            "name": "文件读写工具",
            "description": "让 AI 读取、创建和编辑工作文件。",
            "presets": ["standard", "ptc", "creative"],
            "status": "active",
            "tools": _bound(["read", "write", "edit", "apply_patch", "read_image"]),
            "config": {"workspaceConfinement": True},
        },
        {
            "id": "tool-fs-search",
            "name": "文件搜索工具",
            "description": "让 AI 按文件名或文本内容搜索本地文件。",
            "presets": ["standard", "ptc", "creative"],
            "status": "active",
            "tools": _bound(["glob", "grep"]),
            "config": {"respectGitignore": True},
        },
        {
            "id": "tool-jobs",
            "name": "后台任务工具",
            "description": "让 AI 查看后台任务、读取输出或停止任务。",
            "presets": ["standard", "ptc"],
            "status": "active",
            "tools": _bound(["job_list", "job_output", "job_stop", "job_kill"]),
            "config": {"managedBy": "JobManager"},
        },
        {
            "id": "tool-web",
            "name": "联网检索工具",
            "description": "让 AI 检索网页信息并抓取指定页面内容。",
            "presets": ["standard", "ptc", "creative"],
            "status": "active",
            "tools": _bound(["web_search", "web_fetch"]),
            "config": {
                "searchProvider": web_search_provider,
                "fetchProvider": web_fetch_provider,
            },
        },
        {
            "id": "tool-subagent",
            "name": "子智能体委派",
            "description": "派生隔离上下文的子智能体会话，支持等待、消息续聊与停止。",
            "presets": ["standard", "ptc"],
            "status": "active",
            "tools": _bound(["invoke_subagent", "wait_agent", "send_agent_message", "stop_agent"]),
            "config": {
                "maxDelegationDepth": sub_max_depth,
                "maxParallel": sub_max_parallel,
                "approvalPolicy": "never",
            },
        },
        {
            "id": "agent-team",
            "name": "智能体团队协作",
            "description": "按根会话启用共享任务看板与团队协作提示，子智能体自动继承。",
            "presets": ["standard", "ptc"],
            "status": "active",
            "tools": _bound(["team_task_create", "team_task_update", "team_task_list"]),
            "config": {"defaultEnabled": False, "scope": "root-session"},
        },
        {
            "id": "plan-mode",
            "name": "计划模式工具",
            "description": "进入只读规划态并维护会话 plan.md，经用户确认后再执行修改。",
            "presets": ["standard", "ptc", "creative"],
            "status": "active",
            "tools": _bound(["enter_plan_mode", "exit_plan_mode", "todo_write"]),
            "config": {"planFile": "plan.md"},
        },
        {
            "id": "user-questions",
            "name": "用户交互提问",
            "description": "在需求存在分支时向用户发起结构化选择题并等待回答。",
            "presets": ["standard", "ptc", "minimal", "creative"],
            "status": "active",
            "tools": _bound(["ask_user_question"]),
            "config": {"interactive": True},
        },
        {
            "id": "skill-loader",
            "name": "技能包加载器",
            "description": "按需发现并读取工作区与全局目录下的 SKILL.md 技能说明。",
            "presets": ["standard", "ptc", "creative"],
            "status": "active",
            "tools": _bound(["load_skill"]),
            "config": {"discoveredSkills": skills_count},
        },
        {
            "id": "goal-schedule",
            "name": "目标与定时任务",
            "description": "维护会话目标验收标准并创建延迟或周期执行的自动化任务。",
            "presets": ["standard", "ptc"],
            "status": "active",
            "tools": _bound(["update_goal", "schedule_task"]),
            "config": {"persistent": True},
        },
    ]

    host_plugins = [
        {
            "id": "session-persistence",
            "name": "会话持久化",
            "description": "以 JSONL 日志与摘要缓存持久化会话历史，支持断线续传与导出。",
            "status": "active",
            "tools": [],
            "config": {"format": "session.v4.jsonl", "isolatedHome": True},
        },
        {
            "id": "compaction",
            "name": "上下文自动压缩",
            "description": "监测上下文窗口压力，在触达阈值或溢出时自动摘要折叠历史消息。",
            "status": "active",
            "tools": [],
            "config": {
                "contextLimitTokens": context_limit or "auto",
                "thresholdRatio": 0.8,
                "autoCompact": auto_compact,
            },
        },
        {
            "id": "sandbox-policy",
            "name": "权限与沙箱策略",
            "description": "统一执行仅可查看、工作区内修改与完全权限三档策略与人工审批。",
            "status": "active",
            "tools": [],
            "config": {"defaultPreset": default_perm},
        },
        {
            "id": "workspace-manager",
            "name": "工作区管理",
            "description": "管理本地项目目录、系统原生文件夹选择器与工作区文件浏览。",
            "status": "active",
            "tools": [],
            "config": {"nativePicker": "IFileOpenDialog"},
        },
        {
            "id": "mcp-bridge",
            "name": "MCP 协议桥接",
            "description": "连接外部 stdio 与 HTTP JSON-RPC 2.0 MCP 工具服务器。",
            "status": "active",
            "tools": [],
            "config": {"configuredServers": mcp_count},
        },
    ]

    return {
        "defaultPresetId": "standard",
        "presets": presets,
        "sessionPlugins": session_plugins,
        "hostPlugins": host_plugins,
    }


@router.get("/builtin")
async def list_builtin_plugins(request: Request) -> dict[str, Any]:
    """Return the built-in session and host plugins inventory for Settings -> 内置插件."""
    return _build_builtin_plugins_payload(request)


@router.get("/builtin/config")
async def read_builtin_plugin_config(request: Request) -> dict[str, Any]:
    """Read live built-in plugin configuration, defaults, and available web providers."""
    state = request.app.state.dsh
    return state.builtin_config_view()


@router.put("/builtin/config")
async def update_builtin_plugin_config(request: Request) -> Any:
    """Validate, persist, and hot-apply partial built-in plugin configuration."""
    state = request.app.state.dsh
    try:
        body = await request.json()
    except ValueError as err:
        return JSONResponse(
            status_code=400,
            content={"error": {"code": "INVALID_REQUEST", "message": f"invalid JSON body: {err}"}},
        )
    try:
        return state.update_builtin_config_patch(body)
    except HarnessError as err:
        return JSONResponse(
            status_code=400,
            content={"error": {"code": err.code, "message": err.message}},
        )


@router.get("/connectors")
async def connector_catalog():
    return {"connectors": [dict(id=c.id, name=c.name, package=c.package, description=c.description,
                                url=c.url) for c in CATALOG.values()]}


async def _settle(request, key):
    if key in CATALOG:
        manager = request.app.state.dsh.mcp
        sid = "plugin:" + key
        await manager.drain(sid)
        if any(c.owner == key for c in manager.list_servers()):
            await manager.connect(sid)


@router.post("/connectors/{key}")
async def install_connector(key: str, body: UpdatePluginConfigRequest, request: Request):
    reg = _registry(request)
    try:
        async with reg.mutations:
            plugin = reg.install_connector(key, body.config)
    except (ValueError, HarnessError) as exc:
        return JSONResponse(status_code=400, content={"error": {"message": str(exc)}})
    await _settle(request, key)
    return {"plugin": plugin, "plugins": reg.list()}


@router.post("/reload")
async def reload_plugins(request: Request) -> dict[str, Any]:
    reg = _registry(request)
    async with reg.mutations:
        reg.reload()
    return {"plugins": reg.list(), "pluginsDir": str(reg.plugins_dir)}


@router.post("/install")
async def install_plugin(body: InstallPluginRequest, request: Request) -> Any:
    reg = _registry(request)
    try:
        async with reg.mutations:
            installed = await reg.install(body.path, body.config, body.agentPreset)
    except (HarnessError, ValueError) as err:
        return JSONResponse(status_code=400, content={"error": {"code": "INVALID_PLUGIN", "message": str(err)}})
    except Exception as err:
        return JSONResponse(status_code=500, content={"error": {"code": "INSTALL_FAILED", "message": str(err)}})
    if installed.get("loadError"):
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "PLUGIN_LOAD_FAILED",
                    "message": f'插件已复制，但后端入口加载失败：{installed["loadError"]}',
                },
                "plugin": installed,
                "plugins": reg.list(),
            },
        )
    await _settle(request, installed["id"])
    return {"plugin": installed, "plugins": reg.list()}


@router.put("/{plugin_id}/enabled")
async def set_plugin_enabled(plugin_id: str, body: TogglePluginRequest, request: Request) -> Any:
    reg = _registry(request)
    state = request.app.state.dsh
    try:
        async with reg.mutations:
            updated = reg.set_enabled(plugin_id, body.enabled, state=state)
    except KeyError:
        return JSONResponse(status_code=404, content={"error": {"code": "PLUGIN_NOT_FOUND", "message": f'plugin "{plugin_id}" not found'}})
    await _settle(request, plugin_id)
    return {"plugin": updated}


@router.put("/{plugin_id}/config")
async def update_plugin_config(plugin_id: str, body: UpdatePluginConfigRequest, request: Request) -> Any:
    reg = _registry(request)
    state = request.app.state.dsh
    try:
        async with reg.mutations:
            updated = await reg.configure(plugin_id, body.config)
    except KeyError:
        return JSONResponse(status_code=404, content={"error": {"code": "PLUGIN_NOT_FOUND", "message": f'plugin "{plugin_id}" not found'}})
    except (ValueError, HarnessError) as exc:
        return JSONResponse(status_code=400, content={"error": {"message": str(exc)}})
    await _settle(request, plugin_id)
    return {
        "plugin": updated,
        "applied": bool(updated.get("configApplied", True)),
        "requiresReload": bool(updated.get("requiresReload", False)),
    }


@router.delete("/{plugin_id}")
async def uninstall_plugin(plugin_id: str, request: Request) -> Any:
    reg = _registry(request)
    async with reg.mutations:
        ok = reg.uninstall(plugin_id)
    if not ok:
        return JSONResponse(
            status_code=400,
            content={"error": {"code": "CANNOT_UNINSTALL", "message": f'plugin "{plugin_id}" cannot be uninstalled or was not found'}},
        )
    await _settle(request, plugin_id)
    return {"ok": True, "plugins": reg.list()}


@router.get("/{plugin_id}/ui/{asset_path:path}")
async def serve_plugin_ui_asset(plugin_id: str, asset_path: str, request: Request) -> Any:
    reg = _registry(request)
    rec = reg.get(plugin_id)
    if rec is None or rec.directory is None:
        return JSONResponse(status_code=404, content={"error": {"code": "PLUGIN_ASSET_NOT_FOUND", "message": "plugin has no UI assets"}})
    root = rec.directory.resolve()
    target = (root / asset_path).resolve()
    if root not in target.parents or not target.is_file():
        return JSONResponse(status_code=404, content={"error": {"code": "PLUGIN_ASSET_NOT_FOUND", "message": f'asset "{asset_path}" not found'}})
    return FileResponse(target)
