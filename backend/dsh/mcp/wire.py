"""One JSON-RPC generation. Never replay a request at the transport layer."""
import asyncio
import json
import os

import httpx

from dsh.contracts import HarnessError
from .oauth import Required

LIMIT = 16 << 20
VERSION = "2025-06-18"


class Refused(Exception):
    """HTTP 404 with an established MCP session ID, not an ambiguous I/O error."""


def disconnected():
    return HarnessError("MCP connection lost. Outcome unknown. Check before retrying.", "MCP_SERVER_UNAVAILABLE")


class Wire:
    def __init__(self, config):
        self.cfg = config
        self.account = config.account
        self.reason = None
        self.token = None
        self.proc = self.http = self.reader = None
        self.pending = {}
        self.posts = set()
        self.counter = 0
        self.lost = asyncio.Event()
        self.changed = asyncio.Event()
        self.session = None
        self.version = VERSION
        self.capabilities = {}

    async def open(self):
        if self.cfg.transport == "stdio":
            env = {k: v for k, v in os.environ.items() if k.upper() in {
                "PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "SYSTEMDRIVE", "PATHEXT", "TEMP",
                "TMP", "LOCALAPPDATA", "APPDATA", "LANG", "LC_ALL", "USER", "USERNAME", "PROGRAMFILES",
            }}
            self.proc = await asyncio.create_subprocess_exec(
                self.cfg.command, *self.cfg.args, cwd=self.cfg.cwd, env={**env, **self.cfg.env},
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=LIMIT)
            self.reader = asyncio.create_task(self._read())
        else:
            self.http = httpx.AsyncClient(headers={**self.cfg.headers, "Accept": "application/json, text/event-stream"},
                                          timeout=None, trust_env=False, follow_redirects=False)
        hello = await self.rpc("initialize", dict(protocolVersion=VERSION, capabilities={},
                                                  clientInfo=dict(name="dsh-fastapi", version="1")))
        self.capabilities = hello.get("capabilities", {})
        self.version = hello.get("protocolVersion", VERSION)
        await self.send(dict(jsonrpc="2.0", method="notifications/initialized"))
        if self.http and self.capabilities.get("tools", {}).get("listChanged"):
            self.reader = asyncio.create_task(self._events())
        return hello

    async def _read(self):
        try:
            while line := await self.proc.stdout.readline():
                if line.strip():
                    await self._receive(json.loads(line))
        except (ValueError, OSError, TypeError, EOFError):
            pass
        finally:
            self.fail()

    def fail(self):
        self.lost.set()
        for task in self.posts:
            if task is not asyncio.current_task():
                task.cancel()
        for future in self.pending.values():
            if not future.done():
                future.set_exception(disconnected())

    async def _receive(self, data):
        if not isinstance(data, dict):
            raise ValueError("invalid JSON-RPC frame")
        if self.account or self.cfg.values:
            def scrub(text):
                for secret in sorted(set(self.cfg.values.values()), key=len, reverse=True):
                    text = text.replace(secret, "[redacted]")
                return self.account.clean(text) if self.account else text

            def clean(value):
                if isinstance(value, dict):
                    return {scrub(k): clean(v) for k, v in value.items()}
                if isinstance(value, list):
                    return [clean(v) for v in value]
                return scrub(value) if isinstance(value, str) else value
            data = clean(data)
        method = data.get("method")
        rid = data.get("id")
        if method == "notifications/tools/list_changed":
            self.changed.set()
        elif method and rid is not None:
            reply = {"result": {}} if method == "ping" else {"error": {"code": -32601, "message": "Unsupported"}}
            await self.send(dict(jsonrpc="2.0", id=rid, **reply))
        elif rid is not None:
            future = self.pending.get(rid)
            if future and not future.done():
                future.set_result(data)

    async def _events(self):
        # GET is optional. A server may implement only POST streams.
        try:
            async with self.http.stream("GET", self.cfg.url, headers=await self.request_headers()) as response:
                self.check_auth(response)
                if response.status_code == 404 and self.session:
                    self.fail()
                elif response.status_code == 200 and response.headers.get("content-type", "").startswith("text/event-stream"):
                    await self._sse(response, None)
        except (httpx.HTTPError, ValueError, RuntimeError, HarnessError):
            return

    async def _sse(self, response, expected):
        event = []
        size = 0
        async for line in response.aiter_lines():
            if line.startswith("data:"):
                size += len(line)
                if size > LIMIT:
                    raise ValueError("oversize event")
                event.append(line[5:].lstrip())
            elif not line and event:
                frame = json.loads("\n".join(event))
                await self._receive(frame)
                if expected is not None and frame.get("id") == expected and "method" not in frame:
                    return
                event, size = [], 0
        if expected is not None:
            raise EOFError

    async def request_headers(self):
        if self.account:
            try:
                self.token = await self.account.access()
            except Required as e:
                self.reason = e.reason
                self.fail()
                raise
            except Exception:
                self.fail()
                raise disconnected() from None
        return self.headers()

    def check_auth(self, response):
        if self.account and response.status_code in (401, 403):
            scope = "insufficient_scope" in response.headers.get("www-authenticate", "").lower()
            if response.status_code == 403 and not scope:
                raise HarnessError("MCP forbidden", "MCP_FORBIDDEN")
            try:
                self.account.reject(response.request.headers["Authorization"][7:], "scope" if scope else "rejected")
            except Required as exc:
                self.reason = exc.reason
                self.fail()
                raise

    def headers(self):
        headers = {"MCP-Protocol-Version": self.version}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        return headers

    async def send(self, data):
        if self.lost.is_set():
            raise disconnected()
        if self.proc:
            self.proc.stdin.write(json.dumps(data, allow_nan=False).encode() + b"\n")
            await self.proc.stdin.drain()
            return
        headers = await self.request_headers()
        if self.lost.is_set():
            raise disconnected()
        async with self.http.stream("POST", self.cfg.url, json=data, headers=headers) as response:
            self.check_auth(response)
            if response.status_code == 404 and self.session:
                self.session = None
                raise Refused()
            response.raise_for_status()
            if data.get("method") == "initialize":
                self.session = response.headers.get("Mcp-Session-Id")
            if "id" not in data or "method" not in data:
                return
            if response.headers.get("content-type", "").startswith("text/event-stream"):
                await self._sse(response, data["id"])
                return
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > LIMIT:
                    raise ValueError("oversize message")
            result = json.loads(body)
            if not isinstance(result, dict) or result.get("id") != data["id"]:
                raise ValueError("unexpected response id")
            await self._receive(result)

    async def rpc(self, method, params):
        self.counter += 1
        rid = self.counter
        future = self.pending[rid] = asyncio.get_running_loop().create_future()
        try:
            data = dict(jsonrpc="2.0", id=rid, method=method, params=params)
            if self.http:
                # Session retirement must wake POSTs still waiting for response headers.
                post = asyncio.create_task(self.send(data))
                self.posts.add(post)
                try:
                    await post
                except asyncio.CancelledError:
                    if self.lost.is_set() and not asyncio.current_task().cancelling():
                        raise disconnected() from None
                    raise
                finally:
                    self.posts.discard(post)
            else:
                await self.send(data)
            reply = await future
            if "error" in reply:
                raise HarnessError(f"MCP {method} returned an RPC error", "MCP_RPC_ERROR")
            if not isinstance(reply.get("result"), dict):
                raise ValueError("missing result")
            return reply["result"]
        except asyncio.CancelledError:
            if not self.lost.is_set() and method != "initialize":
                try:
                    async with asyncio.timeout(.4):
                        await self.send(dict(jsonrpc="2.0", method="notifications/cancelled",
                                             params=dict(requestId=rid)))
                except Exception:
                    self.fail()
            raise
        except Refused:
            self.fail()
            raise
        except (OSError, httpx.HTTPError, ValueError, EOFError, RuntimeError, TypeError):
            self.fail()
            raise disconnected() from None
        finally:
            self.pending.pop(rid, None)
            if future.done() and not future.cancelled():
                future.exception()

    async def tools(self):
        if "tools" not in self.capabilities:
            return []
        tools, params, seen = [], {}, set()
        while True:
            page = await self.rpc("tools/list", params)
            if not isinstance(page.get("tools"), list):
                raise ValueError("invalid tools page")
            tools.extend(page["tools"])
            cursor = page.get("nextCursor")
            if cursor is None:
                return tools
            if not isinstance(cursor, str) or cursor in seen:
                raise ValueError("invalid cursor")
            seen.add(cursor)
            params = {"cursor": cursor}

    async def close(self):
        self.fail()
        if self.reader:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
        if self.proc and self.proc.returncode is None:
            self.proc.stdin.close()
            try:
                await asyncio.wait_for(self.proc.communicate(), self.cfg.closeTimeoutMs / 1000)
            except (TimeoutError, OSError, RuntimeError):
                if self.proc.returncode is None:
                    self.proc.kill()
                await self.proc.wait()
        if self.http:
            try:
                if self.session:
                    async with asyncio.timeout(self.cfg.closeTimeoutMs / 1000):
                        await self.http.delete(self.cfg.url, headers=self.headers())
            except (TimeoutError, httpx.HTTPError):
                pass
            finally:
                await self.http.aclose()
