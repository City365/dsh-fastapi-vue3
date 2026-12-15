"""MCP connector persistence and JSON-RPC 2.0 stdio/HTTP probe client.

Counterpart of ``packages/mcp``: persists external MCP server declarations under
``<home>/mcp_servers.json`` and supports ``initialize`` + ``tools/list`` +
``tools/call`` over stdio subprocess or HTTP JSON-RPC 2.0 transport.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import httpx

from dsh.contracts import (
    ContentBlock,
    HarnessError,
    ImageAttachmentRef,
    ImageBlock,
    TextBlock,
    ToolDefinition,
    ToolRunContext,
)

__all__ = [
    "MAX_PUBLIC_NAME_LENGTH",
    "McpBridgedTool",
    "McpManager",
    "McpServerConfig",
    "McpToolInfo",
    "public_tool_name",
]

McpTransport = Literal["stdio", "http"]

MAX_PUBLIC_NAME_LENGTH = 64
"""DeepSeek function-name wire limit matching 0.2.2-rc.5 ``mcp-client/src/tools.ts``."""

_HASH_LENGTH = 12
_INVALID_NAME_CHARS = re.compile(r"[^A-Za-z0-9_-]")


def public_tool_name(server_name: str, raw_name: str) -> str:
    """Derive the deterministic model-facing ToolRegistry name for an MCP tool.

    1:1 port of ``publicToolName`` in DeepSeek Harness 0.2.2-rc.5 ``mcp-client/src/tools.ts``:
    clean names stay ``mcp__<serverName>__<rawName>`` verbatim; any lossy character
    normalization or truncation above 64 chars appends ``_<12-hex sha256>``.
    """
    joined = f"mcp__{server_name}__{raw_name}"
    normalized = _INVALID_NAME_CHARS.sub("_", joined)
    if normalized == joined and len(normalized) <= MAX_PUBLIC_NAME_LENGTH:
        return normalized
    digest = hashlib.sha256(f"{server_name}\0{raw_name}".encode("utf-8")).hexdigest()[:_HASH_LENGTH]
    prefix_len = MAX_PUBLIC_NAME_LENGTH - _HASH_LENGTH - 1
    return f"{normalized[:prefix_len]}_{digest}"


@dataclass
class McpToolInfo:
    """One tool advertised by an MCP server."""

    name: str
    description: str = ""
    inputSchema: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.inputSchema,
        }


@dataclass
class McpServerConfig:
    """Persisted configuration and last probe status for one MCP server."""

    id: str
    name: str
    transport: McpTransport = "stdio"
    command: str | None = None
    args: list[str] = field(default_factory=list)
    url: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    enabled: bool = True
    status: str = "disconnected"
    lastError: str | None = None
    tools: list[McpToolInfo] = field(default_factory=list)
    updatedAt: int = field(default_factory=lambda: int(time.time() * 1000))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "transport": self.transport,
            "command": self.command,
            "args": list(self.args),
            "url": self.url,
            "env": dict(self.env),
            "enabled": self.enabled,
            "status": self.status,
            "lastError": self.lastError,
            "tools": [t.to_dict() for t in self.tools],
            "updatedAt": self.updatedAt,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> McpServerConfig:
        transport = str(raw.get("transport") or "stdio").strip().lower()
        if transport not in ("stdio", "http"):
            raise HarnessError(
                f'unsupported MCP transport "{transport}"; expected "stdio" or "http"',
                "INVALID_REQUEST",
            )
        server_id = str(raw.get("id") or f"mcp_{uuid.uuid4().hex[:10]}").strip()
        name = str(raw.get("name") or server_id).strip()
        args = [str(item) for item in (raw.get("args") or []) if isinstance(item, (str, int, float))]
        env_raw = raw.get("env") or {}
        env = {str(k): str(v) for k, v in env_raw.items()} if isinstance(env_raw, dict) else {}
        tools_raw = raw.get("tools") or []
        tools: list[McpToolInfo] = []
        for item in tools_raw:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                tools.append(
                    McpToolInfo(
                        name=item["name"],
                        description=str(item.get("description") or ""),
                        inputSchema=dict(item.get("inputSchema") or {}),
                    )
                )
        return cls(
            id=server_id,
            name=name,
            transport=transport,  # type: ignore[arg-type]
            command=str(raw["command"]).strip() if isinstance(raw.get("command"), str) and raw["command"].strip() else None,
            args=args,
            url=str(raw["url"]).strip() if isinstance(raw.get("url"), str) and raw["url"].strip() else None,
            env=env,
            enabled=bool(raw.get("enabled", True)),
            status=str(raw.get("status") or "disconnected"),
            lastError=str(raw["lastError"]) if isinstance(raw.get("lastError"), str) else None,
            tools=tools,
            updatedAt=int(raw.get("updatedAt") or int(time.time() * 1000)),
        )


class McpBridgedTool(ToolDefinition):
    """Bridges one remote MCP server tool into the harness ``ToolRegistry``."""

    def __init__(
        self,
        *,
        manager: McpManager,
        server_id: str,
        server_name: str,
        tool_info: McpToolInfo,
        public_name: str,
    ) -> None:
        self._manager = manager
        self._server_id = server_id
        self._server_name = server_name
        self._raw_name = tool_info.name
        self.name = public_name
        self.description = tool_info.description or f"MCP tool {tool_info.name} from {server_name}"
        schema = dict(tool_info.inputSchema or {})
        if not schema:
            schema = {"type": "object", "properties": {}}
        elif "type" not in schema:
            schema["type"] = "object"
        self.parameters = schema

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        raw_result = await self._manager.call_tool(
            self._server_id,
            self._raw_name,
            payload,
            signal=exec_ctx.signal,
        )
        return self.project_result(raw_result)

    def project_result(self, raw_result: dict[str, Any]) -> dict[str, Any]:
        content_items = raw_result.get("content") if isinstance(raw_result, dict) else None
        if not isinstance(content_items, list):
            content_items = []
        is_error = bool(raw_result.get("isError")) if isinstance(raw_result, dict) else False
        structured = raw_result.get("structuredContent") if isinstance(raw_result, dict) else None

        if is_error:
            err_text = _extract_mcp_text(content_items) or f'MCP tool "{self._raw_name}" returned an error'
            raise HarnessError(err_text, "MCP_TOOL_ERROR")

        rendered_blocks = self._manager._project_mcp_content(content_items, structured, self._raw_name)
        # Never expose base64 or internal render objects as part of the program's JSON value.
        images = iter(b for b in rendered_blocks if isinstance(b, ImageBlock))
        content = [
            {"type": "image", "attachment": next(images).attachment.model_dump(exclude_none=True)}
            if isinstance(item, dict) and item.get("type") == "image" else item
            for item in content_items
        ]
        return {
            "server": self._server_name,
            "tool": self._raw_name,
            "content": content,
            **({"structuredContent": structured} if structured is not None else {}),
            "_renderedBlocks": rendered_blocks,
        }

    def render(self, args: dict[str, Any], value: Any) -> list[ContentBlock]:
        del args
        if isinstance(value, dict) and isinstance(value.get("_renderedBlocks"), list):
            blocks = [b for b in value["_renderedBlocks"] if isinstance(b, (TextBlock, ImageBlock))]
            if blocks:
                return blocks
        return super().render({}, value)


class McpManager:
    """Manages persisted MCP server definitions, tool bridging, and JSON-RPC 2.0 execution."""

    def __init__(self, home: Path, *, attachment_store: Any | None = None) -> None:
        self._home = Path(home)
        self._path = self._home / "mcp_servers.json"
        self._servers: dict[str, McpServerConfig] = {}
        self._attachment_store = attachment_store
        self._disposers: dict[str, dict[str, Callable[[], None]]] = {}
        self._load()

    def set_attachment_store(self, attachment_store: Any | None) -> None:
        """Attach an :class:`AttachmentStore` for persisting MCP image results."""
        self._attachment_store = attachment_store

    def _load(self) -> None:
        if not self._path.is_file():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(raw, list):
            for entry in raw:
                if isinstance(entry, dict):
                    try:
                        cfg = McpServerConfig.from_dict(entry)
                        self._servers[cfg.id] = cfg
                    except HarnessError:
                        continue

    def _save(self) -> None:
        self._home.mkdir(parents=True, exist_ok=True)
        payload = [cfg.to_dict() for cfg in self._servers.values()]
        self._path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    def list_servers(self) -> list[McpServerConfig]:
        return list(self._servers.values())

    def get_server(self, server_id: str) -> McpServerConfig:
        cfg = self._servers.get(server_id)
        if cfg is None:
            raise HarnessError(f'MCP server "{server_id}" not found', "MCP_SERVER_NOT_FOUND")
        return cfg

    def upsert_server(self, raw: dict[str, Any]) -> McpServerConfig:
        cfg = McpServerConfig.from_dict(raw)
        if cfg.transport == "stdio" and not cfg.command:
            raise HarnessError("stdio MCP server requires a command", "INVALID_REQUEST")
        if cfg.transport == "http" and not cfg.url:
            raise HarnessError("http MCP server requires a url", "INVALID_REQUEST")
        cfg.updatedAt = int(time.time() * 1000)
        self._servers[cfg.id] = cfg
        self._save()
        return cfg

    def delete_server(self, server_id: str) -> bool:
        removed = self._servers.pop(server_id, None) is not None
        if removed:
            self._save()
        return removed

    async def test_connection(self, server_id: str, *, timeout_s: float = 8.0) -> dict[str, Any]:
        """Probe one MCP server with ``initialize`` and ``tools/list``."""
        cfg = self.get_server(server_id)
        started = time.perf_counter()
        try:
            if cfg.transport == "http":
                tools = await self._probe_http(cfg, timeout_s=timeout_s)
            else:
                tools = await self._probe_stdio(cfg, timeout_s=timeout_s)
            cfg.status = "connected"
            cfg.lastError = None
            cfg.tools = tools
            cfg.updatedAt = int(time.time() * 1000)
            self._save()
            return {
                "ok": True,
                "server": cfg.to_dict(),
                "latencyMs": int((time.perf_counter() - started) * 1000),
                "tools": [t.to_dict() for t in tools],
            }
        except Exception as error:  # noqa: BLE001 - connection failure is status data
            cfg.status = "error"
            cfg.lastError = str(error) or type(error).__name__
            cfg.updatedAt = int(time.time() * 1000)
            self._save()
            return {
                "ok": False,
                "server": cfg.to_dict(),
                "latencyMs": int((time.perf_counter() - started) * 1000),
                "error": cfg.lastError,
            }

    def unregister_server_tools(self, server_id: str) -> int:
        """Dispose every bridged tool currently registered for ``server_id``."""
        existing = self._disposers.pop(server_id, None) or {}
        for dispose in existing.values():
            try:
                dispose()
            except Exception:  # noqa: BLE001 - teardown continues across all tools
                pass
        return len(existing)

    def sync_tools_into(self, registry: Any, *, server_id: str | None = None) -> dict[str, list[str]]:
        """Two-phase sync of discovered MCP server tools into ``registry``.

        Matches 0.2.2-rc.5 ``syncTools``: builds the full next generation of
        ``McpBridgedTool`` instances first, then swaps disposers atomically and
        rolls back if a registration collision occurs.
        """
        target_ids = [server_id] if server_id is not None else list(self._servers.keys())
        registered_by_server: dict[str, list[str]] = {}

        for sid in target_ids:
            cfg = self._servers.get(sid)
            if cfg is None or not cfg.enabled or not cfg.tools:
                self.unregister_server_tools(sid)
                registered_by_server[sid] = []
                continue

            # Phase 1: build definitions under deterministic public names
            definitions: dict[str, McpBridgedTool] = {}
            for tool_info in cfg.tools:
                pub = public_tool_name(cfg.name or cfg.id, tool_info.name)
                if pub in definitions:
                    raise HarnessError(
                        f'MCP server "{cfg.name}" listed duplicate tool "{tool_info.name}"',
                        "MCP_TOOL_DUPLICATE",
                    )
                definitions[pub] = McpBridgedTool(
                    manager=self,
                    server_id=cfg.id,
                    server_name=cfg.name or cfg.id,
                    tool_info=tool_info,
                    public_name=pub,
                )

            # Phase 2: swap previous generation -> next generation (rollback on collision)
            self.unregister_server_tools(sid)
            new_disposers: dict[str, Callable[[], None]] = {}
            try:
                for pub, tool_def in definitions.items():
                    new_disposers[pub] = registry.register(tool_def)
            except Exception as error:
                for dispose in new_disposers.values():
                    try:
                        dispose()
                    except Exception:  # noqa: BLE001
                        pass
                raise HarnessError(
                    f'MCP tool registration failed for server "{cfg.name}": {error}',
                    "MCP_TOOL_REGISTRATION_FAILED",
                ) from error
            self._disposers[sid] = new_disposers
            registered_by_server[sid] = list(new_disposers.keys())

        return registered_by_server

    def _project_mcp_content(
        self,
        content_items: list[Any],
        structured: Any,
        raw_name: str,
    ) -> list[ContentBlock]:
        blocks: list[ContentBlock] = []
        for item in content_items:
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("type") or "")
            if item_type == "text":
                text = str(item.get("text") or "")
                if text:
                    blocks.append(TextBlock(text=text))
            elif item_type == "image":
                b64 = item.get("data")
                mime = str(item.get("mimeType") or "image/png")
                if not isinstance(b64, str) or not b64:
                    raise HarnessError("Missing MCP image data", "INVALID_IMAGE")
                blocks.append(self._build_image_block(b64, mime, raw_name))
            elif item_type == "resource":
                res = item.get("resource") if isinstance(item.get("resource"), dict) else item
                text = res.get("text") if isinstance(res, dict) else None
                uri = res.get("uri") if isinstance(res, dict) else None
                rendered = str(text) if isinstance(text, str) and text else f"[resource: {uri or 'unknown'}]"
                blocks.append(TextBlock(text=rendered))
        if not blocks:
            if structured is not None:
                blocks.append(TextBlock(text=json.dumps(structured, ensure_ascii=False)))
            else:
                blocks.append(TextBlock(text="(empty MCP tool result)"))
        return blocks

    def _build_image_block(self, b64_data: str, mime: str, raw_name: str) -> ImageBlock:
        from dsh.tools.read_image import parse_image_dimensions, sniff_image_media_type

        try:
            raw = base64.b64decode(b64_data, validate=True)
        except ValueError as exc:
            raise HarnessError("Invalid MCP image data", "INVALID_IMAGE") from exc
        detected = sniff_image_media_type(raw)
        if not detected or detected != mime:
            raise HarnessError("MCP image format mismatch", "INVALID_IMAGE")
        width, height = parse_image_dimensions(raw, detected)
        name = f"{raw_name}.{detected.split('/')[1]}"
        if self._attachment_store is not None:
            key = self._attachment_store.save(raw, name, detected).attachmentId
        else:
            key = f"att_{hashlib.sha256(raw).hexdigest()[:24]}"
        ref = ImageAttachmentRef(attachmentId=key, mediaType=detected, bytes=len(raw),
                                 width=width, height=height, name=name)
        return ImageBlock(attachment=ref, **({"data": b64_data} if self._attachment_store is None else {}))

    async def call_tool(
        self,
        server_id: str,
        raw_name: str,
        arguments: dict[str, Any],
        *,
        timeout_s: float = 30.0,
        signal: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        """Execute ``tools/call`` against a configured HTTP or stdio MCP server."""
        cfg = self.get_server(server_id)
        if not cfg.enabled:
            raise HarnessError(f'MCP server "{cfg.name}" is disabled', "MCP_SERVER_DISABLED")
        if signal is not None and signal.is_set():
            raise asyncio.CancelledError("MCP tool call cancelled before dispatch")
        if cfg.transport == "http":
            return await self._call_http(cfg, raw_name, arguments, timeout_s=timeout_s)
        return await self._call_stdio(cfg, raw_name, arguments, timeout_s=timeout_s, signal=signal)

    async def _call_http(
        self,
        cfg: McpServerConfig,
        raw_name: str,
        arguments: dict[str, Any],
        *,
        timeout_s: float,
    ) -> dict[str, Any]:
        assert cfg.url is not None
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            init_req = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "dsh-py", "version": "0.1.0"},
                },
            }
            init_resp = await client.post(cfg.url, json=init_req)
            init_resp.raise_for_status()
            headers: dict[str, str] = {}
            session_hdr = init_resp.headers.get("mcp-session-id") or init_resp.headers.get("Mcp-Session-Id")
            if session_hdr:
                headers["Mcp-Session-Id"] = session_hdr
            call_req = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": raw_name, "arguments": arguments},
            }
            call_resp = await client.post(cfg.url, json=call_req, headers=headers)
            call_resp.raise_for_status()
            body = call_resp.json()
            return _unwrap_rpc_result(body, raw_name)

    async def _call_stdio(
        self,
        cfg: McpServerConfig,
        raw_name: str,
        arguments: dict[str, Any],
        *,
        timeout_s: float,
        signal: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        assert cfg.command is not None
        env = dict(os.environ)
        env.update(cfg.env)
        proc = await asyncio.create_subprocess_exec(
            cfg.command,
            *cfg.args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            init_line = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "dsh-py", "version": "0.1.0"},
                    },
                }
            ) + "\n"
            proc.stdin.write(init_line.encode("utf-8"))
            await proc.stdin.drain()
            raw_init = await asyncio.wait_for(proc.stdout.readline(), timeout=timeout_s)
            if not raw_init:
                raise HarnessError("MCP stdio process exited before initialize response", "MCP_TRANSPORT_ERROR")

            if signal is not None and signal.is_set():
                raise asyncio.CancelledError("MCP tool call cancelled")

            call_line = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": raw_name, "arguments": arguments},
                }
            ) + "\n"
            proc.stdin.write(call_line.encode("utf-8"))
            await proc.stdin.drain()

            read_task = asyncio.create_task(proc.stdout.readline())
            if signal is None:
                raw_call = await asyncio.wait_for(read_task, timeout=timeout_s)
            else:
                abort_task = asyncio.create_task(signal.wait())
                done, pending = await asyncio.wait(
                    {read_task, abort_task},
                    timeout=timeout_s,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()
                for p in pending:
                    try:
                        await p
                    except asyncio.CancelledError:
                        pass
                if not done:
                    raise asyncio.TimeoutError()
                if abort_task in done and read_task not in done:
                    raise asyncio.CancelledError("MCP tool call cancelled")
                raw_call = read_task.result()

            if not raw_call:
                raise HarnessError("MCP stdio process exited before tools/call response", "MCP_TRANSPORT_ERROR")
            body = json.loads(raw_call.decode("utf-8", errors="replace"))
            return _unwrap_rpc_result(body, raw_name)
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    proc.kill()

    async def _probe_http(self, cfg: McpServerConfig, *, timeout_s: float) -> list[McpToolInfo]:
        assert cfg.url is not None
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            init_req = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "dsh-py", "version": "0.1.0"},
                },
            }
            resp = await client.post(cfg.url, json=init_req)
            resp.raise_for_status()
            headers: dict[str, str] = {}
            session_hdr = resp.headers.get("mcp-session-id") or resp.headers.get("Mcp-Session-Id")
            if session_hdr:
                headers["Mcp-Session-Id"] = session_hdr
            list_req = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
            list_resp = await client.post(cfg.url, json=list_req, headers=headers)
            list_resp.raise_for_status()
            body = list_resp.json()
            return _extract_tools(body)

    async def _probe_stdio(self, cfg: McpServerConfig, *, timeout_s: float) -> list[McpToolInfo]:
        assert cfg.command is not None
        env = dict(os.environ)
        env.update(cfg.env)
        proc = await asyncio.create_subprocess_exec(
            cfg.command,
            *cfg.args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            init_line = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "dsh-py", "version": "0.1.0"},
                    },
                }
            ) + "\n"
            proc.stdin.write(init_line.encode("utf-8"))
            await proc.stdin.drain()
            raw_init = await asyncio.wait_for(proc.stdout.readline(), timeout=timeout_s)
            if not raw_init:
                raise RuntimeError("MCP stdio process exited before initialize response")
            list_line = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n"
            proc.stdin.write(list_line.encode("utf-8"))
            await proc.stdin.drain()
            raw_list = await asyncio.wait_for(proc.stdout.readline(), timeout=timeout_s)
            if not raw_list:
                return []
            body = json.loads(raw_list.decode("utf-8", errors="replace"))
            return _extract_tools(body)
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    proc.kill()


def _unwrap_rpc_result(body: Any, raw_name: str) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise HarnessError(f'MCP tools/call "{raw_name}" returned non-object response', "MCP_PROTOCOL_ERROR")
    err = body.get("error")
    if isinstance(err, dict):
        msg = str(err.get("message") or err.get("code") or "MCP RPC error")
        raise HarnessError(msg, "MCP_RPC_ERROR")
    result = body.get("result")
    if isinstance(result, dict):
        return result
    return body


def _extract_mcp_text(content_items: list[Any]) -> str:
    parts: list[str] = []
    for item in content_items:
        if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
            parts.append(item["text"])
    return "\n".join(parts).strip()


def _extract_tools(body: Any) -> list[McpToolInfo]:
    if not isinstance(body, dict):
        return []
    result = body.get("result")
    raw_tools = result.get("tools") if isinstance(result, dict) else body.get("tools")
    if not isinstance(raw_tools, list):
        return []
    parsed: list[McpToolInfo] = []
    for item in raw_tools:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            parsed.append(
                McpToolInfo(
                    name=item["name"],
                    description=str(item.get("description") or ""),
                    inputSchema=dict(item.get("inputSchema") or {}),
                )
            )
    return parsed
