"""One supervisor per configured ordinary MCP server."""
import asyncio
import time

from dsh.contracts import HarnessError
from dsh.tools.browser_mcp import attributed
from .wire import Wire, Refused, disconnected


class Connection:
    def __init__(self, cfg, publish, exhausted):
        self.cfg = cfg
        self.publish = publish
        self.exhausted = exhausted
        self.task = None
        self.wire = None
        self.ready = asyncio.Event()
        self.next_ready = asyncio.Event()
        self.instructions = ""
        self.stopped = False

    def stop(self):
        self.stopped = True
        self.instructions = ""
        self.ready.set()
        self.next_ready.set()
        if self.wire:
            self.wire.fail()
        if self.task and not self.task.done():
            self.task.cancel()

    async def run(self, prior):
        cfg, policy = self.cfg, self.cfg.reconnect
        try:
            if prior:
                await asyncio.shield(prior)
            while not self.stopped:
                cfg.status = "connecting"
                wire = self.wire = Wire(cfg.runtime or cfg)
                opened = None
                try:
                    async with asyncio.timeout(cfg.startupTimeoutMs / 1000):
                        hello = await wire.open()
                        instructions = attributed(cfg.name, hello.get("instructions"), cfg.maxInstructionBytes)
                        tools = await wire.tools()
                    if self.stopped:
                        return
                    self.publish(cfg, tools)
                    self.instructions = instructions
                    cfg.status, cfg.lastError = "connected", None
                    opened = time.monotonic()
                    self.ready.set()
                    await self.monitor(wire)
                except Exception as error:
                    cfg.lastError = error.code if isinstance(error, HarnessError) else type(error).__name__
                finally:
                    self.instructions = ""
                    self.wire = None
                    if opened is not None and (time.monotonic() - opened) * 1000 >= policy["maxDelayMs"]:
                        cfg.attempt = 0
                    if not self.stopped and wire.reason:
                        cfg.status, cfg.lastError = "waiting-authorization", wire.reason
                        self.exhausted(cfg)
                        self.ready.set()
                        self.next_ready.set()
                    elif not self.stopped:
                        cfg.status = "disconnected"
                        cfg.lastError = cfg.lastError or "MCP_SERVER_UNAVAILABLE"
                        if opened is None:
                            self.ready.set()
                        self.ready = self.next_ready
                        self.next_ready = asyncio.Event()
                    cleanup = asyncio.create_task(wire.close())
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        await cleanup
                        raise
                if wire.reason or self.stopped or not policy["enabled"]:
                    break
                if cfg.attempt >= policy["maxAttempts"]:
                    cfg.status = "error"
                    self.exhausted(cfg)
                    break
                cfg.status = "reconnecting"
                delay = min(policy["maxDelayMs"], policy["initialDelayMs"] * 2 ** min(cfg.attempt, 32))
                cfg.attempt += 1
                await asyncio.sleep(delay / 1000)
        finally:
            self.ready.set()

    async def monitor(self, wire):
        while not wire.lost.is_set():
            lost = asyncio.create_task(wire.lost.wait())
            changed = asyncio.create_task(wire.changed.wait())
            try:
                await asyncio.wait([lost, changed], return_when=asyncio.FIRST_COMPLETED)
            finally:
                lost.cancel()
                changed.cancel()
            if wire.lost.is_set():
                return
            wire.changed.clear()
            try:
                async with asyncio.timeout(self.cfg.toolCallTimeoutMs / 1000):
                    tools = await wire.tools()
                if not self.stopped:
                    self.publish(self.cfg, tools)
            except (HarnessError, ValueError, TimeoutError):
                self.cfg.lastError = "MCP_REFRESH_FAILED"
                continue
            self.cfg.lastError = None

    async def request(self, method, params, timeout, signal):
        if signal and signal.is_set():
            raise asyncio.CancelledError
        work = asyncio.create_task(self._dispatch(method, params))
        stop = asyncio.create_task(signal.wait()) if signal else None
        tasks = [work, stop] if stop else [work]
        try:
            async with asyncio.timeout(timeout):
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                if stop and stop.done():
                    raise asyncio.CancelledError
                return work.result()
        except TimeoutError:
            raise HarnessError("MCP timeout. Check outcome before retrying.", "MCP_TIMEOUT") from None
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _dispatch(self, method, params):
        for attempt in range(2):
            wire = self.wire
            if self.stopped or not wire or self.cfg.status != "connected" or wire.lost.is_set():
                raise disconnected()
            if method in ("resources/list", "resources/templates/list") and "resources" not in wire.capabilities:
                return {"resources" if method == "resources/list" else "resourceTemplates": []}
            replacement = self.next_ready
            try:
                value = await wire.rpc(method, params)
                if self.stopped or self.wire is not wire:
                    raise disconnected()
                return value
            except Refused:
                if attempt or not self.cfg.reconnect["enabled"]:
                    raise disconnected() from None
                await replacement.wait()
                if self.ready is not replacement:
                    raise disconnected()
                if method == "tools/call" and not any(t.name == params["name"] for t in self.cfg.tools):
                    raise disconnected()
        raise disconnected()
