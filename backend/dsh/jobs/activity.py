"""Read-only projections of workflow intervals and explicit session deliverables."""

from pathlib import Path

from dsh.contracts import HarnessError, ToolDefinition, ToolRunContext


def workspace_file(root: str, name: str) -> Path:
    base = Path(root).resolve()
    entry = base / name
    try:
        path = entry.resolve(strict=True)
        if entry.is_symlink() or not path.is_relative_to(base) or not path.is_file():
            raise HarnessError("交付物必须是工作区内的普通文件", "FS_NOT_REGULAR_FILE")
        return path
    except (OSError, RuntimeError, ValueError) as error:
        raise HarnessError("交付文件不存在或不可读", "FS_NOT_FOUND") from error


class PresentTool(ToolDefinition):
    name = "present"
    description = ("Declare 1-4 existing workspace files as final deliverables. Use files: "
                   "[{path,description}]. The user opens current files, not copies.")
    parameters = {"type": "object", "required": ["files"], "properties": {
        "files": {"type": "array", "items": {"type": "object", "required": ["path"],
                  "properties": {"path": {"type": "string"}, "description": {"type": "string"}}}},
    }}

    async def execute(self, args, exec_ctx: ToolRunContext):
        session = exec_ctx.session
        boundary = next((e for e in reversed(session.events) if e.type in ("turn/start", "turn/end")), None) if session else None
        if not boundary or boundary.type != "turn/start":
            raise HarnessError("present requires an open turn", "TOOL_CONTEXT_UNAVAILABLE")
        if not 1 <= len(args["files"]) <= 4:
            raise HarnessError("present requires 1-4 files", "INVALID_ARGS")
        files = {}
        for item in args["files"]:
            path = workspace_file(exec_ctx.cwd, item["path"])
            access = getattr(exec_ctx.sandbox_policy, "directory_access", None)
            if access:
                access.check(path)
            files[path] = {"path": str(path), "description": item.get("description", "")}
        data = {"turn": boundary.data.turn, "files": list(files.values())}
        if not exec_ctx.aborted:
            session.append("deliverables/presented", {**data, "callId": exec_ctx.call_id}, ignorable=True)
        return data


def activity(host, sid):
    session = host.session(sid)
    active = getattr(host.registry.resolve("workflow"), "active", set())
    runs, files, ended = {}, {}, set()
    for event in session.events:
        d = event.data
        if event.type == "turn/end":
            ended.add(d.turn)
        elif event.type == "deliverables/presented":
            for item in d.get("files", []):
                if isinstance(item, dict) and isinstance(item.get("path"), str):
                    files[(d.get("turn"), item["path"])] = item
        elif event.type.startswith("tool-workflow/"):
            rid = d.get("runId")
            if not isinstance(rid, str):
                continue
            if event.type == "tool-workflow/run-start":
                runs[rid] = {"id": rid, "name": d.get("name"), "members": {},
                             "status": "running" if rid in active else "interrupted"}
            elif rid in runs:
                run = runs[rid]
                seq = d.get("seq")
                if event.type == "tool-workflow/run-end":
                    run["status"] = d.get("stopReason")
                elif event.type == "tool-workflow/agent-start":
                    run["members"][seq] = {**d, "status": run["status"]}
                elif seq in run["members"]:
                    run["members"][seq]["status"] = d.get("outcome")
    for run in runs.values():
        run["members"] = list(run["members"].values())
    outputs = []
    for (turn, path), item in files.items():
        if turn not in ended:
            continue
        try:
            target = workspace_file(session.header.cwd, path)
            relative = target.relative_to(Path(session.header.cwd).resolve()).as_posix()
        except HarnessError:
            relative = None
        outputs.append({"turn": turn, "name": Path(path).name, "path": relative,
                        "description": item.get("description")})
    return {"runs": list(runs.values()), "files": outputs}
