"""Native Python adapter for the ``dsh-context`` (v0.81.0) plugin.

Computes cross-session context insights (KPIs, 7-day token/cost chart, 8-week
activity heatmap, composition breakdown, top tools/commands/skills, session
cards) and per-session deep context telemetry (stats, timing, current window
composition, per-step trend, live context browser, context events, file
activity, command executions, and agent fleet summary) directly from durable
DSH v4 JSONL session logs.
"""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dsh.contracts import HarnessError

__all__ = [
    "DEFAULT_CONTEXT_CONFIG",
    "apply_context_prompt_sections",
    "build_context_overview",
    "build_session_context_detail",
    "load_context_config",
    "save_context_config",
]

CONFIG_FILENAME = "dsh-context.json"

DEFAULT_CONTEXT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "defaultOverviewRange": "7d",
    "promptPrefix": "",
    "promptSuffix": "",
}

# Approximate per-1M-token USD pricing matching DeepSeek & common models.
_MODEL_PRICING_USD: dict[str, tuple[float, float, float]] = {
    # (input_per_m, cache_read_per_m, output_per_m)
    "deepseek-chat": (0.27, 0.07, 1.10),
    "deepseek-flash": (0.14, 0.035, 0.28),
    "deepseek-v4.1-flash": (0.14, 0.035, 0.28),
    "deepseek-reasoner": (0.55, 0.14, 2.19),
    "default": (0.27, 0.07, 1.10),
}

_FILE_READ_TOOLS = frozenset({"read", "read_file", "view_file", "cat", "read_image"})
_FILE_WRITE_TOOLS = frozenset({"write", "edit", "apply_patch", "write_file", "edit_file", "patch_file", "str_replace_editor"})
_FILE_SEARCH_TOOLS = frozenset({"glob", "grep", "find_files", "search_files"})
_SHELL_TOOLS = frozenset({"bash", "shell", "terminal_write", "run_command"})


def load_context_config(home: Path) -> dict[str, Any]:
    """Load persisted ``dsh-context`` preferences from ``<home>/dsh-context.json``."""
    cfg = dict(DEFAULT_CONTEXT_CONFIG)
    path = Path(home) / CONFIG_FILENAME
    if not path.is_file():
        return cfg
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return cfg
    if isinstance(raw, dict):
        if isinstance(raw.get("enabled"), bool):
            cfg["enabled"] = raw["enabled"]
        if raw.get("defaultOverviewRange") in ("today", "7d", "30d", "all"):
            cfg["defaultOverviewRange"] = raw["defaultOverviewRange"]
        if isinstance(raw.get("promptPrefix"), str):
            cfg["promptPrefix"] = raw["promptPrefix"]
        if isinstance(raw.get("promptSuffix"), str):
            cfg["promptSuffix"] = raw["promptSuffix"]
    return cfg


def save_context_config(home: Path, patch: dict[str, Any]) -> dict[str, Any]:
    """Merge and atomically persist ``dsh-context`` preferences."""
    cfg = load_context_config(home)
    if isinstance(patch.get("enabled"), bool):
        cfg["enabled"] = patch["enabled"]
    if patch.get("defaultOverviewRange") in ("today", "7d", "30d", "all"):
        cfg["defaultOverviewRange"] = patch["defaultOverviewRange"]
    if isinstance(patch.get("promptPrefix"), str):
        cfg["promptPrefix"] = patch["promptPrefix"]
    if isinstance(patch.get("promptSuffix"), str):
        cfg["promptSuffix"] = patch["promptSuffix"]

    path = Path(home) / CONFIG_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return cfg


def apply_context_prompt_sections(state: Any) -> None:
    """Sync ``dsh-context`` promptPrefix / promptSuffix into ``state.prompt.sections``."""
    prompt = getattr(state, "prompt", None)
    home = getattr(state, "home", None)
    if prompt is None or home is None or not hasattr(prompt, "sections"):
        return
    from dsh.core.system_prompt import PromptSection

    cfg = load_context_config(Path(home))
    kept = [s for s in list(prompt.sections) if s.name not in ("dsh-context:prefix", "dsh-context:suffix")]
    if cfg.get("enabled"):
        prefix = str(cfg.get("promptPrefix") or "").strip()
        suffix = str(cfg.get("promptSuffix") or "").strip()
        if prefix:
            kept.append(PromptSection("dsh-context:prefix", -2000, prefix))
        if suffix:
            kept.append(PromptSection("dsh-context:suffix", 2000, suffix))
    prompt.sections = tuple(kept)


def _estimate_tokens(text: Any) -> int:
    """Fast CJK-aware token count estimate matching DSH heuristics."""
    if text is None:
        return 0
    if not isinstance(text, str):
        try:
            text = json.dumps(text, ensure_ascii=False)
        except TypeError:
            text = str(text)
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return max(1, int(math.ceil(cjk / 1.5 + other / 4.0)))


def _estimate_cost_usd(
    model: str | None,
    input_tokens: int,
    cache_read_tokens: int,
    output_tokens: int,
) -> float:
    key = (model or "").strip().lower()
    in_price, cache_price, out_price = _MODEL_PRICING_USD["default"]
    for prefix, rates in _MODEL_PRICING_USD.items():
        if prefix != "default" and prefix in key:
            in_price, cache_price, out_price = rates
            break
    non_cached_in = max(0, input_tokens - cache_read_tokens)
    cost = (
        (non_cached_in * in_price)
        + (cache_read_tokens * cache_price)
        + (output_tokens * out_price)
    ) / 1_000_000.0
    return round(cost, 6)


def _extract_message_text(message: dict[str, Any] | None) -> str:
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if isinstance(block.get("text"), str):
                    parts.append(block["text"])
                elif isinstance(block.get("thinking"), str):
                    parts.append(block["thinking"])
                elif block.get("type") in ("tool_use", "tool-call"):
                    parts.append(json.dumps(block.get("input", block.get("arguments", {})), ensure_ascii=False))
                elif block.get("type") == "image":
                    parts.append("[image]")
        return "\n".join(parts)
    return ""


def _extract_reasoning(message: dict[str, Any] | None) -> str:
    if not isinstance(message, dict):
        return ""
    parts: list[str] = []
    if isinstance(message.get("reasoning"), str) and message["reasoning"]:
        parts.append(message["reasoning"])
    content = message.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") in ("reasoning", "thinking"):
                txt = block.get("text") or block.get("thinking") or ""
                if isinstance(txt, str) and txt:
                    parts.append(txt)
    return "\n".join(parts)


def _extract_answer(message: dict[str, Any] | None) -> str:
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                txt = block.get("text")
                if isinstance(txt, str) and txt:
                    parts.append(txt)
        return "\n".join(parts)
    return ""


def _extract_program(command: str) -> str:
    """Extract the leading executable name from a shell command string."""
    cleaned = command.strip()
    if not cleaned:
        return "shell"
    # Skip leading PowerShell variable assignments or env prefixes.
    first_stmt = re.split(r"[|;&\n]", cleaned, maxsplit=1)[0].strip()
    if not first_stmt:
        return "shell"
    try:
        tokens = shlex.split(first_stmt, posix=False)
    except ValueError:
        tokens = first_stmt.split()
    for tok in tokens:
        t = tok.strip("\"'")
        if not t or t in ("&", "sudo", "env") or "=" in t or t.startswith("$"):
            continue
        base = Path(t.replace("\\", "/")).name
        return base.lower().removesuffix(".exe") or "shell"
    return "shell"


def _date_key(ts_ms: int | float | None) -> str:
    if not ts_ms:
        dt = datetime.now(timezone.utc).astimezone()
    else:
        dt = datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=timezone.utc).astimezone()
    return dt.strftime("%Y-%m-%d")


def _tool_source_tag(tool_name: str) -> str:
    if tool_name.startswith("mcp:") or "__" in tool_name:
        return f"mcp:{tool_name.split('__', 1)[0]}"
    if tool_name in _FILE_READ_TOOLS or tool_name in _FILE_WRITE_TOOLS or tool_name in _FILE_SEARCH_TOOLS:
        return "dsh-fs"
    if tool_name in _SHELL_TOOLS or tool_name.startswith("terminal_") or tool_name.endswith("_job"):
        return "dsh-shell"
    if tool_name.startswith("web_"):
        return "dsh-web"
    if tool_name.startswith("plan_"):
        return "dsh-plan"
    if tool_name in ("schedule_task",):
        return "dsh-schedule"
    if tool_name in ("spawn_subagent", "team_board", "goal_set", "todo_write", "ask_user"):
        return "dsh-agent"
    return "dsh-builtin"


def _serialize_tools(state: Any) -> list[dict[str, Any]]:
    tools_out: list[dict[str, Any]] = []
    registry = getattr(state, "registry", None) or getattr(state, "tools", None)
    raw_tools: list[Any] = []
    if registry is not None:
        if hasattr(registry, "list"):
            raw_tools = list(registry.list())
        elif hasattr(registry, "all"):
            raw_tools = list(registry.all())
        elif isinstance(registry, dict):
            raw_tools = list(registry.values())
    for tool in raw_tools:
        name = getattr(tool, "name", None) or (tool.get("name") if isinstance(tool, dict) else None)
        if not name:
            continue
        desc = getattr(tool, "description", "") or (tool.get("description", "") if isinstance(tool, dict) else "")
        params = getattr(tool, "parameters", None) or (tool.get("parameters") if isinstance(tool, dict) else {})
        schema_obj = {"name": name, "description": desc, "parameters": params}
        schema_json = json.dumps(schema_obj, ensure_ascii=False, indent=2)
        tools_out.append(
            {
                "id": f"tool:{name}",
                "name": str(name),
                "source": _tool_source_tag(str(name)),
                "tokens": _estimate_tokens(schema_json),
                "schemaJson": schema_json,
            }
        )
    tools_out.sort(key=lambda t: t["tokens"], reverse=True)
    return tools_out


def _dump_event(ev: Any) -> dict[str, Any]:
    if isinstance(ev, dict):
        return ev
    if hasattr(ev, "to_dict"):
        return ev.to_dict()
    if hasattr(ev, "model_dump"):
        return ev.model_dump(mode="json")
    return {
        "type": getattr(ev, "type", ""),
        "seq": getattr(ev, "seq", 0),
        "time": getattr(ev, "time", 0),
        "data": getattr(ev, "data", {}),
    }


def _analyze_events(
    session_id: str,
    header: dict[str, Any],
    events: list[dict[str, Any]],
    tool_defs: list[dict[str, Any]],
    context_limit: int,
) -> dict[str, Any]:
    """Deep single-session context analysis shared by both overview and detail."""
    tool_defs_tokens = sum(t["tokens"] for t in tool_defs)
    model = header.get("model") or ""
    provider = header.get("provider") or ""

    system_items: list[dict[str, Any]] = []
    user_items: list[dict[str, Any]] = []
    injected_items: list[dict[str, Any]] = []
    assistant_items: list[dict[str, Any]] = []
    tool_result_items: list[dict[str, Any]] = []
    context_events: list[dict[str, Any]] = []

    file_map: dict[str, dict[str, Any]] = {}
    command_runs: list[dict[str, Any]] = []
    program_counts: dict[str, int] = defaultdict(int)
    tool_counts: dict[str, int] = defaultdict(int)
    skill_counts: dict[str, int] = defaultdict(int)

    call_by_id: dict[str, dict[str, Any]] = {}
    trend: list[dict[str, Any]] = []
    daily_tokens: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"tokens": 0, "inputTokens": 0, "outputTokens": 0, "cacheReadTokens": 0, "steps": 0}
    )

    total_input = 0
    total_output = 0
    total_cache_read = 0
    turns = 0
    steps = 0
    user_inputs = 0
    model_ms = 0
    tool_ms = 0
    first_ts: int | None = None
    last_ts: int | None = None
    step_start_ts: int | None = None
    last_user_preview = ""

    # Running cumulative category estimates for trend chart
    cum_sys = 0
    cum_user = 0
    cum_injected = 0
    cum_skill = 0
    cum_assistant = 0
    cum_reasoning = 0
    cum_tool = 0
    prev_total_ctx = tool_defs_tokens
    cur_turn = 0
    cur_step = 0
    step_in_notes: list[str] = []
    step_compacted = False
    last_message_preview = ""
    thinking_calls = 0
    reply_calls = 0
    tool_arg_calls = 0
    model_wait_ms = 0
    model_thinking_ms = 0
    model_reply_ms = 0
    tool_args_ms = 0

    def _touch_file(path: str, kind: str, tool: str, seq: int, added: int = 0, removed: int = 0) -> None:
        clean = path.strip()
        if not clean:
            return
        entry = file_map.get(clean)
        if entry is None:
            entry = {
                "path": clean,
                "readCount": 0,
                "writeCount": 0,
                "searchCount": 0,
                "imageCount": 0,
                "addedLines": 0,
                "removedLines": 0,
                "ops": [],
            }
            file_map[clean] = entry
        if kind == "read":
            entry["readCount"] += 1
        elif kind == "write":
            entry["writeCount"] += 1
            entry["addedLines"] += added
            entry["removedLines"] += removed
        elif kind == "search":
            entry["searchCount"] += 1
        elif kind == "image":
            entry["imageCount"] += 1
        entry["ops"].append({"seq": seq, "kind": kind, "tool": tool, "step": cur_step, "turn": cur_turn})

    for raw in events:
        ev = _dump_event(raw)
        etype = str(ev.get("type") or "")
        seq = int(ev.get("seq") or 0)
        ts = int(ev.get("time") or 0)
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}

        if ts:
            if first_ts is None:
                first_ts = ts
            last_ts = ts

        if etype == "turn/start":
            turns += 1
            cur_turn = int(data.get("turn") or turns)
            continue

        if etype == "step/start":
            steps += 1
            cur_step = int(data.get("step") or steps)
            step_start_ts = ts or step_start_ts
            continue

        if etype in ("request/context", "request/header"):
            hdr_cfg = data.get("header", {}).get("config", {}) if isinstance(data.get("header"), dict) else {}
            new_model = str(data.get("model") or hdr_cfg.get("model") or "")
            new_provider = str(data.get("provider") or hdr_cfg.get("provider") or "")
            if new_model and model and new_model != model:
                context_events.append(
                    {
                        "seq": seq,
                        "kind": "switch",
                        "label": "模型切换",
                        "detail": f"{model} → {new_model}",
                        "deltaTokens": 0,
                        "turn": cur_turn,
                        "step": cur_step,
                        "time": ts,
                    }
                )
            if new_model:
                model = new_model
            if new_provider:
                provider = new_provider
            continue

        if etype in ("system/message", "developer/message"):
            msg = data.get("message") if isinstance(data.get("message"), dict) else data
            txt = _extract_message_text(msg)
            toks = _estimate_tokens(txt)
            src = msg.get("source") if isinstance(msg.get("source"), dict) else {}
            kind = str(src.get("kind") or ("system-prompt" if etype == "system/message" else "injected"))
            if etype == "system/message":
                cum_sys += toks
                system_items.append(
                    {
                        "id": f"sys:{seq}",
                        "seq": seq,
                        "title": kind,
                        "tokens": toks,
                        "content": txt,
                    }
                )
            else:
                is_skill_inj = "skill" in kind.lower() or "skill.md" in txt.lower()
                if is_skill_inj:
                    cum_skill += toks
                else:
                    cum_injected += toks
                injected_items.append(
                    {
                        "id": f"inj:{seq}",
                        "seq": seq,
                        "source": kind,
                        "tokens": toks,
                        "content": txt,
                    }
                )
                context_events.append(
                    {
                        "seq": seq,
                        "kind": "inject",
                        "label": "技能注入" if is_skill_inj else "上下文注入",
                        "detail": kind,
                        "deltaTokens": toks,
                        "turn": cur_turn,
                        "step": cur_step,
                        "time": ts,
                    }
                )
            if etype != "system/message" and "skill" in kind.lower() and kind not in ("skill-catalog",):
                skill_counts[kind] += 1
            continue

        if etype == "user/message":
            msg = data.get("message") if isinstance(data.get("message"), dict) else data
            txt = _extract_message_text(msg)
            toks = _estimate_tokens(txt)
            src = msg.get("source") if isinstance(msg.get("source"), dict) else {}
            src_kind = str(src.get("kind") or "user")
            if src_kind != "user":
                if src_kind in ("skill-catalog", "skill-invocation"):
                    cum_skill += toks
                else:
                    cum_injected += toks
                injected_items.append({
                    "id": f"inj:{seq}", "seq": seq, "source": src_kind, "tokens": toks, "content": txt,
                })
                context_events.append({
                    "seq": seq, "kind": "inject", "label": "上下文注入", "detail": src_kind,
                    "deltaTokens": toks, "turn": cur_turn, "step": cur_step, "time": ts,
                })
                continue
            user_inputs += 1
            cum_user += toks
            preview = txt.strip().replace("\n", " ")[:120]
            last_user_preview = preview
            if preview:
                last_message_preview = preview
            step_in_notes.append(f"用户消息 ({toks} tok)")
            user_items.append(
                {
                    "id": f"usr:{seq}",
                    "seq": seq,
                    "turn": cur_turn,
                    "time": ts,
                    "tokens": toks,
                    "preview": preview or "(空消息)",
                    "content": txt,
                }
            )
            continue

        if etype == "tool/call":
            call_id = str(data.get("callId") or data.get("id") or f"call_{seq}")
            tname = str(data.get("name") or data.get("tool") or "tool")
            args = data.get("arguments") or data.get("args") or {}
            if isinstance(args, str):
                try:
                    parsed_args = json.loads(args)
                except json.JSONDecodeError:
                    parsed_args = {"raw": args}
            elif isinstance(args, dict):
                parsed_args = args
            else:
                parsed_args = {}

            tool_counts[tname] += 1
            call_by_id[call_id] = {
                "seq": seq,
                "name": tname,
                "args": parsed_args,
                "time": ts,
                "turn": cur_turn,
                "step": cur_step,
            }

            # Track file activity
            fpath = (
                parsed_args.get("path")
                or parsed_args.get("file_path")
                or parsed_args.get("filePath")
                or parsed_args.get("Path")
                or ""
            )
            if isinstance(fpath, str) and fpath:
                if tname == "read_image":
                    _touch_file(fpath, "image", tname, seq)
                elif tname in _FILE_READ_TOOLS:
                    _touch_file(fpath, "read", tname, seq)
                elif tname in _FILE_WRITE_TOOLS:
                    content_str = str(parsed_args.get("content") or parsed_args.get("replacement") or "")
                    old_str = str(parsed_args.get("old_string") or parsed_args.get("target") or "")
                    added = len(content_str.splitlines()) if content_str else 0
                    removed = len(old_str.splitlines()) if old_str else 0
                    _touch_file(fpath, "write", tname, seq, added=added, removed=removed)
                elif tname in _FILE_SEARCH_TOOLS:
                    _touch_file(fpath, "search", tname, seq)
            elif tname in _FILE_SEARCH_TOOLS:
                pat = str(parsed_args.get("pattern") or parsed_args.get("query") or "")
                if pat:
                    _touch_file(pat, "search", tname, seq)

            if tname == "skill" or tname == "load_skill":
                sname = str(parsed_args.get("name") or parsed_args.get("skill") or "skill")
                skill_counts[sname] += 1
            continue

        if etype == "tool/result":
            msg = data.get("message") if isinstance(data.get("message"), dict) else data
            call_id = str(
                msg.get("toolCallId")
                or data.get("callId")
                or (msg.get("source", {}).get("callId") if isinstance(msg.get("source"), dict) else "")
                or f"res_{seq}"
            )
            call_info = call_by_id.get(call_id, {})
            tname = str(call_info.get("name") or msg.get("toolName") or data.get("name") or "tool")
            out_txt = _extract_message_text(msg)
            toks = _estimate_tokens(out_txt)
            is_err = bool(msg.get("isError") or data.get("isError") or data.get("error"))
            dur_ms = int(data.get("durationMs") or (ts - int(call_info.get("time") or ts) if ts else 0))
            if dur_ms > 0:
                tool_ms += dur_ms
            cum_tool += toks
            step_in_notes.append(f"{tname} 结果 ({toks} tok)")

            tool_result_items.append(
                {
                    "id": f"tr:{seq}",
                    "seq": seq,
                    "turn": cur_turn,
                    "step": cur_step,
                    "toolName": tname,
                    "callId": call_id,
                    "ok": not is_err,
                    "tokens": toks,
                    "args": call_info.get("args", {}),
                    "output": out_txt,
                    "lines": len(out_txt.splitlines()) if out_txt else 0,
                }
            )

            if tname in _SHELL_TOOLS:
                cmd_str = str(
                    call_info.get("args", {}).get("command")
                    or call_info.get("args", {}).get("cmd")
                    or call_info.get("args", {}).get("raw")
                    or ""
                )
                prog = _extract_program(cmd_str)
                program_counts[prog] += 1
                exit_code = data.get("exitCode")
                if exit_code is None and isinstance(data.get("meta"), dict):
                    exit_code = data["meta"].get("exitCode")
                if exit_code is None and isinstance(msg.get("meta"), dict):
                    exit_code = msg["meta"].get("exitCode")
                command_runs.append(
                    {
                        "seq": seq,
                        "turn": cur_turn,
                        "step": cur_step,
                        "command": cmd_str or f"({tname})",
                        "program": prog,
                        "exitCode": exit_code if exit_code is not None else (1 if is_err else 0),
                        "ok": not is_err and (exit_code in (None, 0)),
                        "durationMs": max(0, dur_ms),
                        "outputLines": len(out_txt.splitlines()) if out_txt else 0,
                        "time": ts,
                    }
                )
            continue

        if etype == "assistant/message":
            msg = data.get("message") if isinstance(data.get("message"), dict) else data
            msg_src = msg.get("source") if isinstance(msg.get("source"), dict) else {}
            if not model and msg_src.get("model"):
                model = str(msg_src["model"])
            if not provider and msg_src.get("provider"):
                provider = str(msg_src["provider"])

            reasoning = _extract_reasoning(msg)
            answer = _extract_answer(msg)
            raw_calls = msg.get("toolCalls") or msg.get("tool_calls") or []
            if not isinstance(raw_calls, list):
                raw_calls = []
            if not raw_calls and isinstance(msg.get("content"), list):
                raw_calls = [
                    b for b in msg["content"]
                    if isinstance(b, dict) and b.get("type") in ("tool-call", "tool_use")
                ]

            r_toks = _estimate_tokens(reasoning)
            a_toks = _estimate_tokens(answer)
            c_toks = _estimate_tokens(raw_calls) if raw_calls else 0
            cum_reasoning += r_toks
            cum_assistant += a_toks
            cum_tool += c_toks

            usage = data.get("usage") or msg.get("usage") or {}
            raw_in = int(usage.get("inputTokens") or usage.get("promptTokens") or usage.get("input_tokens") or 0)
            out_tok = int(usage.get("outputTokens") or usage.get("completionTokens") or usage.get("output_tokens") or 0)
            cache_tok = int(usage.get("cacheReadTokens") or usage.get("cache_read_input_tokens") or 0)
            total_usage = int(usage.get("totalTokens") or 0)

            # In DSH v4, inputTokens may represent non-cached input (so totalTokens == inputTokens + cacheReadTokens + outputTokens).
            if total_usage > 0 and raw_in + cache_tok + out_tok == total_usage:
                in_tok = raw_in + cache_tok
            elif cache_tok > raw_in:
                in_tok = raw_in + cache_tok
            else:
                in_tok = raw_in

            est_total = cum_sys + tool_defs_tokens + cum_user + cum_injected + cum_assistant + cum_reasoning + cum_tool
            if in_tok == 0:
                in_tok = est_total
            if out_tok == 0:
                out_tok = a_toks + r_toks + c_toks

            total_input += in_tok
            total_output += out_tok
            total_cache_read += cache_tok

            dkey = _date_key(ts)
            daily_tokens[dkey]["tokens"] += in_tok + out_tok
            daily_tokens[dkey]["inputTokens"] += in_tok
            daily_tokens[dkey]["outputTokens"] += out_tok
            daily_tokens[dkey]["cacheReadTokens"] += cache_tok
            daily_tokens[dkey]["steps"] += 1

            step_model_ms = 0
            if step_start_ts and ts and ts >= step_start_ts:
                step_model_ms = ts - step_start_ts
                model_ms += step_model_ms
                step_start_ts = None

            if reasoning.strip():
                thinking_calls += 1
            if answer.strip():
                reply_calls += 1
                last_message_preview = answer.strip().replace("\n", " ")[:120]
            if raw_calls:
                tool_arg_calls += len(raw_calls)

            if step_model_ms > 0:
                # Decompose step model duration into wait (TTFT) + thinking + reply + tool-args
                wait_share = min(int(step_model_ms * 0.25), 1800)
                gen_ms = max(0, step_model_ms - wait_share)
                model_wait_ms += wait_share
                gen_tokens = r_toks + a_toks + c_toks
                if gen_tokens > 0:
                    t_think = int(round(gen_ms * (r_toks / gen_tokens)))
                    t_args = int(round(gen_ms * (c_toks / gen_tokens)))
                    t_reply = max(0, gen_ms - t_think - t_args)
                    model_thinking_ms += t_think
                    tool_args_ms += t_args
                    model_reply_ms += t_reply
                else:
                    model_reply_ms += gen_ms

            call_names = [
                str(c.get("name") or c.get("function", {}).get("name") or "tool")
                for c in raw_calls
                if isinstance(c, dict)
            ]
            assistant_items.append(
                {
                    "id": f"ast:{seq}",
                    "seq": seq,
                    "turn": cur_turn,
                    "step": cur_step,
                    "time": ts,
                    "tokens": a_toks + r_toks + c_toks,
                    "hasThinking": bool(reasoning.strip()),
                    "hasTools": len(call_names) > 0,
                    "hasAnswer": bool(answer.strip()),
                    "reasoning": reasoning,
                    "answer": answer,
                    "toolCalls": call_names,
                }
            )

            resp_parts: list[str] = []
            if answer.strip():
                resp_parts.append(answer.strip().replace("\n", " ")[:90])
            if call_names:
                resp_parts.append(f"调用工具: {', '.join(call_names[:4])}")
            trend_total = in_tok if in_tok > 0 else est_total
            delta = trend_total - prev_total_ctx
            prev_total_ctx = trend_total
            trend.append(
                {
                    "stepIndex": len(trend) + 1,
                    "turn": cur_turn or 1,
                    "step": cur_step or (len(trend) + 1),
                    "time": ts,
                    "totalTokens": trend_total,
                    "deltaTokens": delta,
                    "actualPrompt": in_tok,
                    "actualOutput": out_tok,
                    "actualCache": cache_tok,
                    "compacted": step_compacted,
                    "categories": {
                        "systemPrompt": cum_sys,
                        "toolDefinitions": tool_defs_tokens,
                        "userMessages": cum_user,
                        "injectedContext": cum_injected,
                        "assistant": cum_assistant + cum_reasoning,
                        "toolResults": cum_tool,
                    },
                    "brief": {
                        "user": last_user_preview or "—",
                        "input": " · ".join(step_in_notes[-3:]) if step_in_notes else "初始上下文",
                        "response": " · ".join(resp_parts) if resp_parts else "模型输出",
                    },
                }
            )
            step_in_notes = []
            step_compacted = False
            continue

        if etype in ("compaction/summary", "compaction/prune"):
            shadowed = int(data.get("shadowedTokens") or data.get("prunedTokens") or 0)
            summary_tok = int(data.get("summaryTokens") or _estimate_tokens(data.get("summary") or ""))
            saved = max(0, shadowed - summary_tok)
            step_compacted = True
            context_events.append(
                {
                    "seq": seq,
                    "kind": "compact" if etype == "compaction/summary" else "prune",
                    "label": "上下文压缩" if etype == "compaction/summary" else "上下文清理",
                    "detail": f"回收约 {saved} tok",
                    "deltaTokens": -saved,
                    "turn": cur_turn,
                    "step": cur_step,
                    "time": ts,
                }
            )
            continue

        if etype in ("plan/entered", "plan/exited"):
            context_events.append(
                {
                    "seq": seq,
                    "kind": "mode",
                    "label": "计划模式",
                    "detail": "进入计划模式" if etype == "plan/entered" else "退出计划模式",
                    "deltaTokens": 0,
                    "turn": cur_turn,
                    "step": cur_step,
                    "time": ts,
                }
            )
            continue

    # Current window composition
    live_total = cum_sys + tool_defs_tokens + cum_user + cum_injected + cum_skill + cum_assistant + cum_reasoning + cum_tool
    reserve_tokens = min(8192, max(2048, int(context_limit * 0.08)))
    occupancy_pct = round(min(100.0, (live_total / max(1, context_limit)) * 100.0), 1)
    billed_tokens = total_input + total_output
    cache_hit_rate = round((total_cache_read / total_input) * 100.0, 2) if total_input > 0 else 0.0
    cost_usd = _estimate_cost_usd(model, total_input, total_cache_read, total_output)
    cost_cny = round(cost_usd * 7.25, 4)

    wall_ms = max(0, (last_ts - first_ts) if (first_ts and last_ts and last_ts >= first_ts) else 0)
    active_ms = model_ms + tool_ms
    overhead_ms = max(0, min(wall_ms - active_ms, int(active_ms * 0.15))) if active_ms > 0 else 0
    total_timing_ms = active_ms + overhead_ms

    cat_denom = max(1, live_total)
    categories = [
        {"id": "systemPrompt", "label": "系统提示词", "tokens": cum_sys, "ratio": round(cum_sys / cat_denom * 100, 1), "color": "#3b82f6"},
        {"id": "toolDefinitions", "label": "工具定义", "tokens": tool_defs_tokens, "ratio": round(tool_defs_tokens / cat_denom * 100, 1), "color": "#eab308"},
        {"id": "userMessages", "label": "用户消息", "tokens": cum_user, "ratio": round(cum_user / cat_denom * 100, 1), "color": "#22c55e"},
        {"id": "injectedContext", "label": "注入内容", "tokens": cum_injected, "ratio": round(cum_injected / cat_denom * 100, 1), "color": "#a855f7"},
        {"id": "skillInjection", "label": "技能注入", "tokens": cum_skill, "ratio": round(cum_skill / cat_denom * 100, 1), "color": "#06b6d4"},
        {"id": "toolResults", "label": "工具调用", "tokens": cum_tool, "ratio": round(cum_tool / cat_denom * 100, 1), "color": "#10b981"},
        {"id": "reasoning", "label": "模型思考", "tokens": cum_reasoning, "ratio": round(cum_reasoning / cat_denom * 100, 1), "color": "#6366f1"},
        {"id": "assistant", "label": "模型回复", "tokens": cum_assistant, "ratio": round(cum_assistant / cat_denom * 100, 1), "color": "#ec4899"},
    ]

    cwd_str = header.get("cwd") or ""
    cwd_parts = [p for p in cwd_str.replace("\\", "/").split("/") if p]
    workspace_name = cwd_parts[-1] if cwd_parts else "默认工作区"

    return {
        "sessionId": session_id,
        "title": header.get("title") or "未命名会话",
        "cwd": cwd_str,
        "workspaceName": workspace_name,
        "archived": bool(header.get("archived") or header.get("archivedAt")),
        "createdAt": header.get("createdAt") or first_ts or int(time.time() * 1000),
        "lastMessage": last_message_preview or last_user_preview or "",
        "model": model or "deepseek-flash",
        "provider": provider or "deepseek",
        "updatedAt": last_ts or header.get("updatedAt") or header.get("createdAt") or int(time.time() * 1000),
        "contextLimit": context_limit,
        "liveTotal": live_total,
        "reserveTokens": reserve_tokens,
        "occupancyPct": occupancy_pct,
        "turns": turns,
        "steps": steps,
        "userInputs": user_inputs,
        "toolCallCount": sum(tool_counts.values()),
        "billedTokens": billed_tokens,
        "inputTokens": total_input,
        "outputTokens": total_output,
        "cacheReadTokens": total_cache_read,
        "cacheHitRate": cache_hit_rate,
        "estimatedCostUsd": cost_usd,
        "estimatedCostCny": cost_cny,
        "timing": {
            "totalMs": total_timing_ms,
            "modelMs": model_ms,
            "toolMs": tool_ms,
            "overheadMs": overhead_ms,
            "modelWaitMs": model_wait_ms,
            "modelThinkingMs": model_thinking_ms,
            "modelReplyMs": model_reply_ms,
            "toolArgsMs": tool_args_ms,
            "modelCalls": steps,
            "thinkingCalls": thinking_calls,
            "replyCalls": reply_calls,
            "toolArgCalls": tool_arg_calls,
            "toolExecCalls": sum(tool_counts.values()),
        },
        "categories": categories,
        "compositionTokens": {
            "systemPrompt": cum_sys,
            "toolDefinitions": tool_defs_tokens,
            "userMessages": cum_user,
            "injectedContext": cum_injected,
            "skillInjection": cum_skill,
            "assistantAnswers": cum_assistant,
            "reasoning": cum_reasoning,
            "toolCalls": cum_tool,
        },
        "trend": trend,
        "browser": {
            "systemPrompt": system_items,
            "toolDefinitions": tool_defs,
            "userMessages": user_items,
            "injectedContext": injected_items,
            "assistantMessages": assistant_items,
            "toolResults": tool_result_items,
        },
        "events": context_events,
        "fileActivity": sorted(
            file_map.values(),
            key=lambda f: (f["writeCount"] + f["readCount"] + f["searchCount"] + f["imageCount"]),
            reverse=True,
        ),
        "commands": {
            "total": len(command_runs),
            "okCount": sum(1 for r in command_runs if r["ok"]),
            "failedCount": sum(1 for r in command_runs if not r["ok"]),
            "topPrograms": [
                {"program": p, "count": c}
                for p, c in sorted(program_counts.items(), key=lambda kv: kv[1], reverse=True)
            ],
            "runs": command_runs,
        },
        "toolCounts": dict(tool_counts),
        "programCounts": dict(program_counts),
        "skillCounts": dict(skill_counts),
        "dailyTokens": dict(daily_tokens),
    }


def _cutoff_ms(range_key: str) -> int | None:
    now = datetime.now(timezone.utc).astimezone()
    if range_key == "today":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return int(start.timestamp() * 1000)
    if range_key == "7d":
        return int((now - timedelta(days=7)).timestamp() * 1000)
    if range_key == "30d":
        return int((now - timedelta(days=30)).timestamp() * 1000)
    return None


def build_context_overview(state: Any, range_key: str = "7d") -> dict[str, Any]:
    """Compute cross-session ``dsh-context`` overview dashboard payload."""
    if range_key not in ("today", "7d", "30d", "all"):
        range_key = "7d"
    cutoff = _cutoff_ms(range_key)
    tool_defs = _serialize_tools(state)
    context_limit = int(getattr(state.settings, "contextLimitTokens", 131072) or 131072)

    summaries = state.list_sessions(limit=200, offset=0)
    now_local = datetime.now(timezone.utc).astimezone()

    # Pre-seed 7-day chart and Monday-aligned 10-week (70-day) heatmap calendars
    last_7_days = [
        (now_local - timedelta(days=offset)).strftime("%Y-%m-%d")
        for offset in range(6, -1, -1)
    ]
    daily_chart: dict[str, dict[str, Any]] = {
        d: {
            "date": d,
            "tokens": 0,
            "inputTokens": 0,
            "outputTokens": 0,
            "costUsd": 0.0,
            "costCny": 0.0,
            "sessions": 0,
        }
        for d in last_7_days
    }
    # Align heatmap to Monday so rows strictly correspond to 星期一..星期日
    days_since_monday = now_local.weekday()
    end_of_grid = now_local + timedelta(days=(6 - days_since_monday))
    heatmap_days = [
        (end_of_grid - timedelta(days=offset)).strftime("%Y-%m-%d")
        for offset in range(69, -1, -1)
    ]
    today_str = now_local.strftime("%Y-%m-%d")
    heatmap_map: dict[str, dict[str, Any]] = {
        d: {"date": d, "tokens": 0, "sessions": 0, "future": d > today_str}
        for d in heatmap_days
    }

    agg_tools: dict[str, dict[str, Any]] = {}
    agg_cmds: dict[str, dict[str, Any]] = {}
    agg_skills: dict[str, dict[str, Any]] = {}
    agg_comp = defaultdict(int)

    kpi_input = 0
    kpi_output = 0
    kpi_cache = 0
    kpi_cost = 0.0
    kpi_turns = 0
    kpi_steps = 0
    kpi_tool_calls = 0
    kpi_active_ms = 0
    kpi_tool_ms = 0
    kpi_model_ms = 0
    kpi_archived = 0
    kpi_priced_sessions = 0

    agg_timing = {
        "modelWaitMs": 0,
        "modelThinkingMs": 0,
        "modelReplyMs": 0,
        "toolArgsMs": 0,
        "toolExecMs": 0,
        "overheadMs": 0,
        "modelCalls": 0,
        "thinkingCalls": 0,
        "replyCalls": 0,
        "toolArgCalls": 0,
        "toolExecCalls": 0,
    }
    session_cards: list[dict[str, Any]] = []

    for item in summaries:
        sid = str(
            (item.get("id") or item.get("sessionId") or "")
            if isinstance(item, dict)
            else (getattr(item, "id", None) or getattr(item, "sessionId", None) or "")
        )
        if not sid:
            continue
        try:
            snap = state.snapshot(sid)
        except Exception:
            continue
        header = snap.get("header") if isinstance(snap, dict) else getattr(snap, "header", {})
        header_dict = header if isinstance(header, dict) else (header.to_dict() if hasattr(header, "to_dict") else {})
        events = snap.get("events") if isinstance(snap, dict) else getattr(snap, "events", [])
        analyzed = _analyze_events(sid, header_dict, list(events or []), tool_defs, context_limit)

        # Populate 10-week heatmap and 7-day chart across all sessions regardless of filter
        for dkey, dinfo in analyzed["dailyTokens"].items():
            if dkey in heatmap_map:
                heatmap_map[dkey]["tokens"] += dinfo["tokens"]
                heatmap_map[dkey]["sessions"] += 1
            if dkey in daily_chart:
                daily_chart[dkey]["tokens"] += dinfo["tokens"]
                daily_chart[dkey]["inputTokens"] += dinfo["inputTokens"]
                daily_chart[dkey]["outputTokens"] += dinfo["outputTokens"]
                day_usd = _estimate_cost_usd(
                    analyzed["model"],
                    dinfo["inputTokens"],
                    dinfo["cacheReadTokens"],
                    dinfo["outputTokens"],
                )
                daily_chart[dkey]["costUsd"] = round(daily_chart[dkey]["costUsd"] + day_usd, 6)
                daily_chart[dkey]["costCny"] = round(daily_chart[dkey]["costUsd"] * 7.25, 4)
                daily_chart[dkey]["sessions"] += 1

        if cutoff is not None and int(analyzed["updatedAt"] or 0) < cutoff:
            continue

        kpi_input += analyzed["inputTokens"]
        kpi_output += analyzed["outputTokens"]
        kpi_cache += analyzed["cacheReadTokens"]
        kpi_cost += analyzed["estimatedCostUsd"]
        kpi_turns += analyzed["turns"]
        kpi_steps += analyzed["steps"]
        kpi_tool_calls += analyzed["toolCallCount"]
        kpi_active_ms += analyzed["timing"]["totalMs"]
        kpi_tool_ms += analyzed["timing"]["toolMs"]
        kpi_model_ms += analyzed["timing"]["modelMs"]
        if analyzed.get("archived"):
            kpi_archived += 1
        if analyzed["model"]:
            kpi_priced_sessions += 1

        t_info = analyzed["timing"]
        agg_timing["modelWaitMs"] += int(t_info.get("modelWaitMs", 0))
        agg_timing["modelThinkingMs"] += int(t_info.get("modelThinkingMs", 0))
        agg_timing["modelReplyMs"] += int(t_info.get("modelReplyMs", 0))
        agg_timing["toolArgsMs"] += int(t_info.get("toolArgsMs", 0))
        agg_timing["toolExecMs"] += int(t_info.get("toolMs", 0))
        agg_timing["overheadMs"] += int(t_info.get("overheadMs", 0))
        agg_timing["modelCalls"] += int(t_info.get("modelCalls", 0))
        agg_timing["thinkingCalls"] += int(t_info.get("thinkingCalls", 0))
        agg_timing["replyCalls"] += int(t_info.get("replyCalls", 0))
        agg_timing["toolArgCalls"] += int(t_info.get("toolArgCalls", 0))
        agg_timing["toolExecCalls"] += int(t_info.get("toolExecCalls", 0))

        for k, v in analyzed["compositionTokens"].items():
            agg_comp[k] += v

        for tname, cnt in analyzed["toolCounts"].items():
            rec = agg_tools.setdefault(tname, {"name": tname, "count": 0, "lastUsedAt": 0, "sessionIds": []})
            rec["count"] += cnt
            rec["lastUsedAt"] = max(rec["lastUsedAt"], analyzed["updatedAt"])
            if sid not in rec["sessionIds"]:
                rec["sessionIds"].append(sid)

        for prog, cnt in analyzed["programCounts"].items():
            rec = agg_cmds.setdefault(prog, {"program": prog, "count": 0, "lastUsedAt": 0, "sessionIds": []})
            rec["count"] += cnt
            rec["lastUsedAt"] = max(rec["lastUsedAt"], analyzed["updatedAt"])
            if sid not in rec["sessionIds"]:
                rec["sessionIds"].append(sid)

        for sname, cnt in analyzed["skillCounts"].items():
            rec = agg_skills.setdefault(sname, {"name": sname, "count": 0, "lastUsedAt": 0, "sessionIds": []})
            rec["count"] += cnt
            rec["lastUsedAt"] = max(rec["lastUsedAt"], analyzed["updatedAt"])
            if sid not in rec["sessionIds"]:
                rec["sessionIds"].append(sid)

        session_cards.append(
            {
                "id": sid,
                "title": analyzed["title"],
                "cwd": analyzed["cwd"],
                "workspaceName": analyzed["workspaceName"],
                "archived": analyzed["archived"],
                "createdAt": analyzed["createdAt"],
                "lastMessage": analyzed["lastMessage"],
                "model": analyzed["model"],
                "updatedAt": analyzed["updatedAt"],
                "turns": analyzed["turns"],
                "steps": analyzed["steps"],
                "billedTokens": analyzed["billedTokens"],
                "contextTokens": analyzed["liveTotal"],
                "contextLimit": context_limit,
                "occupancyPct": analyzed["occupancyPct"],
                "cacheHitRate": analyzed["cacheHitRate"],
                "estimatedCostUsd": analyzed["estimatedCostUsd"],
                "estimatedCostCny": analyzed["estimatedCostCny"],
                "categories": analyzed["categories"],
                "activeDates": sorted(analyzed["dailyTokens"].keys()),
                "toolsUsed": sorted(analyzed["toolCounts"].keys()),
                "commandsUsed": sorted(analyzed["programCounts"].keys()),
                "skillsUsed": sorted(analyzed["skillCounts"].keys()),
            }
        )

    max_heat_tok = max((cell["tokens"] for cell in heatmap_map.values()), default=0)
    max_heat_sess = max((cell["sessions"] for cell in heatmap_map.values()), default=0)
    heatmap_list: list[dict[str, Any]] = []
    for d in heatmap_days:
        cell = heatmap_map[d]
        tok = cell["tokens"]
        sess_n = cell["sessions"]
        if tok <= 0 or max_heat_tok <= 0:
            level = 0
        else:
            ratio = tok / max_heat_tok
            level = 1 if ratio < 0.25 else 2 if ratio < 0.5 else 3 if ratio < 0.75 else 4
        if sess_n <= 0 or max_heat_sess <= 0:
            s_level = 0
        else:
            s_ratio = sess_n / max_heat_sess
            s_level = 1 if s_ratio < 0.25 else 2 if s_ratio < 0.5 else 3 if s_ratio < 0.75 else 4
        heatmap_list.append({**cell, "level": level, "sessionLevel": s_level})

    comp_total = max(1, sum(agg_comp.values()))
    composition_summary = [
        {"id": "systemPrompt", "label": "系统提示词", "tokens": agg_comp["systemPrompt"], "ratio": round(agg_comp["systemPrompt"] / comp_total * 100, 1), "color": "#3b82f6"},
        {"id": "toolDefinitions", "label": "工具定义", "tokens": agg_comp["toolDefinitions"], "ratio": round(agg_comp["toolDefinitions"] / comp_total * 100, 1), "color": "#eab308"},
        {"id": "userMessages", "label": "用户消息", "tokens": agg_comp["userMessages"], "ratio": round(agg_comp["userMessages"] / comp_total * 100, 1), "color": "#22c55e"},
        {"id": "injectedContext", "label": "注入内容", "tokens": agg_comp["injectedContext"], "ratio": round(agg_comp["injectedContext"] / comp_total * 100, 1), "color": "#a855f7"},
        {"id": "skillInjection", "label": "技能注入", "tokens": agg_comp["skillInjection"], "ratio": round(agg_comp["skillInjection"] / comp_total * 100, 1), "color": "#06b6d4"},
        {"id": "toolCalls", "label": "工具调用", "tokens": agg_comp["toolCalls"], "ratio": round(agg_comp["toolCalls"] / comp_total * 100, 1), "color": "#10b981"},
        {"id": "reasoning", "label": "模型思考", "tokens": agg_comp["reasoning"], "ratio": round(agg_comp["reasoning"] / comp_total * 100, 1), "color": "#6366f1"},
        {"id": "assistantAnswers", "label": "模型回复", "tokens": agg_comp["assistantAnswers"], "ratio": round(agg_comp["assistantAnswers"] / comp_total * 100, 1), "color": "#ec4899"},
    ]

    timing_denom = max(1, kpi_active_ms)
    timing_slices = [
        {
            "id": "modelWait",
            "label": "模型等待",
            "ms": agg_timing["modelWaitMs"],
            "calls": agg_timing["modelCalls"],
            "ratio": round(agg_timing["modelWaitMs"] / timing_denom * 100, 1) if kpi_active_ms else 0.0,
            "color": "#3b82f6",
        },
        {
            "id": "modelThinking",
            "label": "模型思考",
            "ms": agg_timing["modelThinkingMs"],
            "calls": agg_timing["thinkingCalls"] or agg_timing["modelCalls"],
            "ratio": round(agg_timing["modelThinkingMs"] / timing_denom * 100, 1) if kpi_active_ms else 0.0,
            "color": "#6366f1",
        },
        {
            "id": "modelReply",
            "label": "模型回复",
            "ms": agg_timing["modelReplyMs"],
            "calls": agg_timing["replyCalls"] or agg_timing["modelCalls"],
            "ratio": round(agg_timing["modelReplyMs"] / timing_denom * 100, 1) if kpi_active_ms else 0.0,
            "color": "#ec4899",
        },
        {
            "id": "toolArgs",
            "label": "工具参数",
            "ms": agg_timing["toolArgsMs"],
            "calls": agg_timing["toolArgCalls"],
            "ratio": round(agg_timing["toolArgsMs"] / timing_denom * 100, 1) if kpi_active_ms else 0.0,
            "color": "#f59e0b",
        },
        {
            "id": "toolExec",
            "label": "工具执行",
            "ms": agg_timing["toolExecMs"],
            "calls": agg_timing["toolExecCalls"],
            "ratio": round(agg_timing["toolExecMs"] / timing_denom * 100, 1) if kpi_active_ms else 0.0,
            "color": "#10b981",
        },
        {
            "id": "overhead",
            "label": "其他开销",
            "ms": agg_timing["overheadMs"],
            "calls": 0,
            "ratio": round(agg_timing["overheadMs"] / timing_denom * 100, 1) if kpi_active_ms else 0.0,
            "color": "#94a3b8",
        },
    ]

    output_speed = (
        round(kpi_output / (kpi_model_ms / 1000.0))
        if kpi_model_ms > 0 and kpi_output > 0
        else 0
    )

    if range_key == "today":
        range_start = today_str
    elif range_key == "7d":
        range_start = (now_local - timedelta(days=6)).strftime("%Y-%m-%d")
    elif range_key == "30d":
        range_start = (now_local - timedelta(days=29)).strftime("%Y-%m-%d")
    else:
        earliest_ts = min((int(s["createdAt"]) for s in session_cards if s.get("createdAt")), default=0)
        range_start = _date_key(earliest_ts) if earliest_ts else today_str

    return {
        "plugin": {"name": "dsh-context", "version": "0.81.0"},
        "range": range_key,
        "dateRange": {"start": range_start, "end": today_str},
        "generatedAt": int(time.time() * 1000),
        "kpi": {
            "sessionCount": len(session_cards),
            "archivedCount": kpi_archived,
            "billedTokens": kpi_input + kpi_output,
            "inputTokens": kpi_input,
            "outputTokens": kpi_output,
            "cacheReadTokens": kpi_cache,
            "cacheHitRate": round((kpi_cache / kpi_input) * 100.0, 2) if kpi_input > 0 else 0.0,
            "estimatedCostUsd": round(kpi_cost, 6),
            "estimatedCostCny": round(kpi_cost * 7.25, 4),
            "pricedSessionCount": kpi_priced_sessions,
            "turns": kpi_turns,
            "modelCalls": kpi_steps,
            "toolCalls": kpi_tool_calls,
            "toolDurationMs": kpi_tool_ms,
            "activeDurationMs": kpi_active_ms,
            "outputSpeedTokPerSec": output_speed,
        },
        "timing": {
            "totalMs": kpi_active_ms,
            "outputSpeedTokPerSec": output_speed,
            "slices": timing_slices,
        },
        "dailyUsage": [daily_chart[d] for d in last_7_days],
        "heatmap": heatmap_list,
        "composition": composition_summary,
        "topTools": sorted(agg_tools.values(), key=lambda x: x["count"], reverse=True)[:12],
        "topCommands": sorted(agg_cmds.values(), key=lambda x: x["count"], reverse=True)[:12],
        "topSkills": sorted(agg_skills.values(), key=lambda x: x["count"], reverse=True)[:12],
        "sessions": sorted(session_cards, key=lambda s: s["updatedAt"], reverse=True),
    }


def build_session_context_detail(state: Any, session_id: str) -> dict[str, Any]:
    """Compute deep per-session ``dsh-context`` dashboard & Fleet payload."""
    try:
        snap = state.snapshot(session_id)
    except HarnessError:
        raise
    except Exception as err:
        raise HarnessError(f'session "{session_id}" not found: {err}', "SESSION_NOT_FOUND") from err

    header = snap.get("header") if isinstance(snap, dict) else getattr(snap, "header", {})
    header_dict = header if isinstance(header, dict) else (header.to_dict() if hasattr(header, "to_dict") else {})
    events = snap.get("events") if isinstance(snap, dict) else getattr(snap, "events", [])
    tool_defs = _serialize_tools(state)
    context_limit = int(getattr(state.settings, "contextLimitTokens", 131072) or 131072)

    analyzed = _analyze_events(session_id, header_dict, list(events or []), tool_defs, context_limit)

    # Collect Fleet (live + persisted subagents + team tasks)
    subagents: list[dict[str, Any]] = []
    raw_subagents: list[dict[str, Any]] = []
    if hasattr(state, "list_subagents"):
        raw_subagents = list(state.list_subagents(session_id))
    else:
        sub_mgr = getattr(state, "subagents", None)
        if sub_mgr is not None and hasattr(sub_mgr, "list"):
            for item in sub_mgr.list(session_id):
                raw_subagents.append(item.to_dict() if hasattr(item, "to_dict") else dict(item))

    sub_tokens_total = 0
    sub_cost_total = 0.0
    for item in raw_subagents:
        entry = dict(item)
        in_t = int(entry.get("inputTokens") or 0)
        cache_t = int(entry.get("cacheReadTokens") or 0)
        out_t = int(entry.get("outputTokens") or 0)
        tot_t = int(entry.get("totalTokens") or (in_t + cache_t + out_t))
        sub_cost = _estimate_cost_usd(
            str(entry.get("model") or analyzed["model"] or ""),
            in_t,
            cache_t,
            out_t,
        )
        entry["totalTokens"] = tot_t
        entry["estimatedCostUsd"] = round(sub_cost, 6)
        sub_tokens_total += tot_t
        sub_cost_total += sub_cost
        subagents.append(entry)

    tasks: list[dict[str, Any]] = []
    team_mgr = getattr(state, "team", None)
    team_list_fn = getattr(team_mgr, "list_tasks", None) or getattr(team_mgr, "list", None)
    if callable(team_list_fn):
        for item in team_list_fn(session_id):
            tasks.append(item.to_dict() if hasattr(item, "to_dict") else dict(item))

    return {
        "plugin": {"name": "dsh-context", "version": "0.81.0"},
        "session": {
            "id": analyzed["sessionId"],
            "title": analyzed["title"],
            "cwd": analyzed["cwd"],
            "model": analyzed["model"],
            "provider": analyzed["provider"],
            "contextLimit": analyzed["contextLimit"],
            "occupancyPct": analyzed["occupancyPct"],
        },
        "stats": {
            "turns": analyzed["turns"],
            "steps": analyzed["steps"],
            "userInputs": analyzed["userInputs"],
            "toolCalls": analyzed["toolCallCount"],
            "billedTokens": analyzed["billedTokens"],
            "inputTokens": analyzed["inputTokens"],
            "outputTokens": analyzed["outputTokens"],
            "cacheReadTokens": analyzed["cacheReadTokens"],
            "cacheHitRate": analyzed["cacheHitRate"],
            "estimatedCostUsd": analyzed["estimatedCostUsd"],
        },
        "timing": analyzed["timing"],
        "currentContext": {
            "totalTokens": analyzed["liveTotal"],
            "contextLimit": analyzed["contextLimit"],
            "reserveTokens": analyzed["reserveTokens"],
            "occupancyPct": analyzed["occupancyPct"],
            "categories": analyzed["categories"],
        },
        "trend": analyzed["trend"],
        "browser": analyzed["browser"],
        "events": analyzed["events"],
        "fileActivity": analyzed["fileActivity"],
        "commands": analyzed["commands"],
        "fleet": {
            "current": {
                "id": analyzed["sessionId"],
                "title": analyzed["title"],
                "role": "主控 Agent",
                "model": analyzed["model"],
                "steps": analyzed["steps"],
                "contextTokens": analyzed["liveTotal"],
                "occupancyPct": analyzed["occupancyPct"],
                "estimatedCostUsd": analyzed["estimatedCostUsd"],
            },
            "subagents": subagents,
            "tasks": tasks,
            "totals": {
                "totalTokens": analyzed["billedTokens"] + sub_tokens_total,
                "subagentTokens": sub_tokens_total,
                "estimatedCostUsd": round(analyzed["estimatedCostUsd"] + sub_cost_total, 6),
                "subagentCostUsd": round(sub_cost_total, 6),
            },
        },
    }
