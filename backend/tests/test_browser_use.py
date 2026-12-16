import asyncio
import json
import os
import re
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from dsh.contracts import HarnessError, ToolRunContext, TurnStartData, TextBlock, create_user_message
from dsh.server.state import build_state
from dsh.tools.browser import BrowserProvider, origins_from


def context(host):
    session = host.create_session(provider="mock", agent_preset="ptc")
    session.append("user/message", create_user_message([TextBlock(text="browse")]))
    session.append("turn/start", TurnStartData(turn=1))
    return ToolRunContext(call_id="call", name="browser", arguments={}, session=session, session_id=session.id)


@pytest.mark.parametrize("raw", ["*", "file:///x", "https://u:p@example.org", "http://x/path", "https://*.example.org"])
def test_invalid_scope(raw):
    with pytest.raises(ValueError):
        origins_from(raw)


async def approve(host, ctx, task, choice="allow_once"):
    async with asyncio.timeout(3):
        while not (pending := host.permissions.list_pending(ctx.session_id)):
            if task.done():
                return await task
            await asyncio.sleep(.01)
    assert pending[0]["toolName"] == "browser.open"
    host.permissions.resolve(ctx.session_id, pending[0]["id"], choice)
    return await task


async def test_disabled_invalid_and_denied(tmp_path, monkeypatch):
    monkeypatch.setenv("DSH_BROWSER_ORIGINS", "*")
    host = build_state(tmp_path / "home")
    try:
        assert not host.browser
        provider = BrowserProvider(host, "https://EXAMPLE.org:443/")
        assert provider.origins == ["https://example.org"]
        ctx = context(host)
        task = asyncio.create_task(provider.call("browser_snapshot", {}, ctx))
        with pytest.raises(HarnessError, match="approval denied"):
            await approve(host, ctx, task, "deny")
        ctx.signal.set()
        with pytest.raises(HarnessError, match="unavailable"):
            await provider.call("browser_snapshot", {}, ctx)
        assert not provider.connections
    finally:
        await host.close_async()


@pytest.fixture
def site():
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{self.server.server_port}/escape")
            else:
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
            self.end_headers()
            if self.path == "/diagnostics":
                self.wfile.write(b"""<title>Debug</title><script>
                    console.warn('QA-WARNING-162');
                    console.error('Authorization: Bearer DO_NOT_COPY');
                    fetch('/meta?trace=PRIVATE_QUERY');
                    </script>""")
                return
            if self.path == "/account":
                title = "Signed in QA42" if "fixture=test-user" in self.headers.get("Cookie", "") else "Guest"
                self.wfile.write(f"""<title>{title}</title><h1>{title}</h1>
                    <form action="/sent"><button>Submit</button></form>""".encode())
                return
            self.wfile.write(b"""<title>Browser check</title><input aria-label="Code">
                <button onclick="location.href='/sent'">Submit</button>
                <script>document.querySelector('input').value=localStorage.code||'';
                document.querySelector('input').oninput=e=>localStorage.code=e.target.value</script>""")

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", hits
        finally:
            server.shutdown()
            thread.join()


async def test_live_control_isolation_and_interrupt(tmp_path, monkeypatch, site):
    if not os.getenv("DSH_BROWSER_EXECUTABLE"):
        pytest.skip("set DSH_BROWSER_EXECUTABLE to run real Playwright MCP")
    assert Path(os.environ["DSH_BROWSER_EXECUTABLE"]).is_file()
    origin, hits = site
    monkeypatch.setenv("DSH_BROWSER_ORIGINS", origin)
    host = build_state(tmp_path / "home")
    try:
        assert host.browser
        one, two = context(host), context(host)

        async def call(ctx, name, **args):
            tool = host.registry.resolve("mcp__playwright-mcp__browser_" + name)
            value = await tool.execute(args, ctx)
            return json.dumps(value["content"])

        async def open_page(ctx):
            task = asyncio.create_task(call(ctx, "navigate", url=origin))
            await approve(host, ctx, task)
            return await call(ctx, "snapshot")

        first = await open_page(one)
        field = re.search(r'textbox.*?ref=([a-z0-9]*e\d+)', first)[1]
        await call(one, "type", target=field, text="Sample42")
        assert "Sample42" in await call(one, "snapshot")
        assert "Sample42" not in await open_page(two)
        with pytest.raises(HarnessError):
            await call(two, "snapshot", filename="outside.yml")
        with pytest.raises(HarnessError):
            await call(two, "tabs", action="new", url="file:///not-permitted")
        assert "Browser check" in await call(one, "tabs", action="list")
        image = await call(one, "take_screenshot")
        assert "attachment" in image and len(image) < 4096
        with pytest.raises(HarnessError):
            await call(two, "navigate", url=origin.replace("127.0.0.1", "localhost") + "/escape")
        with pytest.raises(HarnessError):
            await call(two, "navigate", url=origin + "/redirect")
        assert "/escape" not in hits
        assert not host.registry.resolve("mcp__playwright-mcp__browser_evaluate")
        button = re.search(r'button.*?ref=([a-z0-9]*e\d+)', await call(one, "snapshot"))[1]
        await call(one, "click", target=button)
        assert hits.count("/sent") == 1
        button = re.search(r'button.*?ref=([a-z0-9]*e\d+)', await call(one, "snapshot"))[1]
        waiting = asyncio.create_task(call(one, "wait_for", time=25))
        await asyncio.sleep(.3)
        assert not waiting.done()
        queued = asyncio.create_task(call(one, "click", target=button))
        await asyncio.sleep(.05)
        one.signal.set()
        async with asyncio.timeout(3):
            for task in (waiting, queued):
                with pytest.raises(HarnessError):
                    await task
        assert one.session_id not in host.browser.connections
        assert two.session_id in host.browser.connections
        await call(two, "close")
        assert not host.browser.connections
        one.signal.clear()
        assert "Sample42" not in await open_page(one)
        assert hits.count("/sent") == 1
        active = asyncio.create_task(call(one, "wait_for", time=20))
        await asyncio.sleep(.2)
        host.browser.release(one.session_id)
        with pytest.raises(HarnessError):
            await asyncio.wait_for(active, 3)
        await open_page(one)
        host.delete_session(one.session_id)
        assert not host.browser.connections
    finally:
        await host.close_async()


async def test_no_approval_leaks_on_cancel_plan_or_stale_session(tmp_path, monkeypatch):
    monkeypatch.delenv("DSH_BROWSER_ORIGINS", raising=False)
    host = build_state(tmp_path / "home")
    try:
        assert host.browser is None
        host.browser = BrowserProvider(host, "https://example.org")
        ctx = context(host)
        sid = ctx.session_id
        with monkeypatch.context() as m:
            m.setattr(host.plan_manager, "get_state", lambda _: {"active": True})
            with pytest.raises(HarnessError):
                await host.browser.call("browser_snapshot", {}, ctx)
        with monkeypatch.context() as m:
            m.setattr(host, "_is_subagent_session", lambda _: True)
            with pytest.raises(HarnessError):
                await host.browser.call("browser_snapshot", {}, ctx)
        assert not host.permissions.list_pending(sid)
        work = asyncio.create_task(host.browser.call("browser_snapshot", {}, ctx))
        async with asyncio.timeout(3):
            while not host.permissions.list_pending(sid):
                await asyncio.sleep(.01)
        host.interrupt(sid)
        with pytest.raises(HarnessError):
            await work
        assert not host.permissions.list_pending(sid)
        assert not host.browser.connections
        host.delete_session(sid)
        with pytest.raises(HarnessError):
            await host.browser.call("browser_snapshot", {}, ctx)
    finally:
        await host.close_async()


@pytest.mark.parametrize("endpoint", ["http://example.org:9000", "ws://localhost:1234/devtools/page/id",
                                     "http://u@127.0.0.1:1234", "http://127.0.0.1:0", "file:///x"])
def test_only_local_browser_endpoints(endpoint):
    from dsh.tools.browser import endpoint_from
    assert endpoint_from("ws://localhost:1234/devtools/browser/abcd")
    with pytest.raises(ValueError):
        endpoint_from(endpoint)


@pytest.fixture
async def external_browser(tmp_path, site):
    if not os.getenv("DSH_BROWSER_EXECUTABLE"):
        pytest.skip("Requires dedicated Chromium")
    proc = await asyncio.create_subprocess_exec(
        shutil.which("node"), str(Path(__file__).with_name("browser_fixture.cjs")),
        str(tmp_path / "profile"), site[0], stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    try:
        endpoint = (await asyncio.wait_for(proc.stdout.readline(), 20)).decode().strip()
        assert endpoint.startswith("http://127.0.0.1:")
        yield proc, endpoint
    finally:
        if proc.returncode is None:
            proc.stdin.close()
            await asyncio.wait_for(proc.wait(), 12)


@pytest.mark.parametrize("provider,method", [
    ("playwright-mcp", "mcp__playwright-mcp__browser_snapshot"),
    ("chrome-devtools-mcp", "mcp__chrome-devtools-mcp__take_snapshot"),
    ("stagehand", "stagehand_tabs"),
])
async def test_attach_login_lease_release_and_reconnect(tmp_path, site, external_browser, monkeypatch,
                                                         provider, method):
    proc, endpoint = external_browser
    monkeypatch.setenv("DSH_BROWSER_PROVIDER", provider)
    monkeypatch.setenv("DSH_BROWSER_MODE", "attach")
    monkeypatch.setenv("DSH_BROWSER_ENDPOINT", endpoint)
    monkeypatch.setenv("DSH_BROWSER_ORIGINS", site[0])
    monkeypatch.setenv("DSH_STAGEHAND_MODEL", "deepseek/deepseek-flash")
    monkeypatch.setenv("DSH_STAGEHAND_MODEL_API_KEY", "test-only-no-inference")
    host = build_state(tmp_path / "home")
    try:
        tool = host.registry.resolve(method)
        assert tool
        one, two = context(host), context(host)
        args = dict(action="list") if provider == "stagehand" else {}

        async def attach(ctx):
            value = await approve(host, ctx, asyncio.create_task(tool.execute(args, ctx)))
            assert "Signed in QA42" in str(value["content"])

        await attach(one)
        if provider != "stagehand":
            listing = host.registry.resolve("list_mcp_resources")
            assert not host._filter_session_tools(two.session, [listing, tool])
            assert not host.browser.prompt(two.session)
            with pytest.raises(HarnessError, match="reserved"):
                await listing.execute(dict(server=provider), two)
        with pytest.raises(HarnessError, match="reserved"):
            await tool.execute(args, two)
        assert not host.permissions.list_pending(two.session_id)
        with pytest.raises(HarnessError):
            await tool.execute(dict(**args, endpoint="http://localhost:1"), one)
        if provider == "chrome-devtools-mcp":
            wait = host.registry.resolve("mcp__chrome-devtools-mcp__wait_for")
            pending = asyncio.create_task(wait.execute(dict(text=["never matches"], timeout=30000), one))
            await asyncio.sleep(.3)
            assert not pending.done()
            host.interrupt(one.session_id)
            with pytest.raises(HarnessError):
                await asyncio.wait_for(pending, 3)
        else:
            host.browser.release(one.session_id)
        if host.browser.closing:
            await asyncio.wait_for(asyncio.gather(*host.browser.closing), 8)
        proc.stdin.write(b"check\n")
        assert json.loads(await asyncio.wait_for(proc.stdout.readline(), 5)) == dict(
            open=True, signedIn=True, count=1)
        await attach(two)
    finally:
        await host.close_async()


@pytest.mark.parametrize("provider", ["stagehand", "chrome-devtools-mcp"])
async def test_launch_native_browser_methods(tmp_path, monkeypatch, site, provider):
    if not os.getenv("DSH_BROWSER_EXECUTABLE"):
        pytest.skip("Requires dedicated Chromium with extension support")
    monkeypatch.setenv("DSH_BROWSER_ORIGINS", site[0])
    monkeypatch.setenv("DSH_BROWSER_PROVIDER", provider)
    monkeypatch.setenv("DSH_STAGEHAND_MODEL", "deepseek/deepseek-flash")
    monkeypatch.setenv("DSH_STAGEHAND_MODEL_API_KEY", "test-only-no-inference")
    host = build_state(tmp_path / "home")
    try:
        ctx = context(host)
        native = provider == "stagehand"

        async def call(method, **args):
            tool = host.registry.resolve(("stagehand_" if native else "mcp__chrome-devtools-mcp__") + method)
            assert tool
            return (await tool.execute(args, ctx))["content"]

        nav = "navigate" if native else "navigate_page"
        first = asyncio.create_task(call(nav, url=site[0] + "/account"))
        assert "Guest" in str(await approve(host, ctx, first))
        with pytest.raises(HarnessError, match="BROWSER_DENIED"):
            await call(nav, url="https://other.invalid/")
        with pytest.raises(HarnessError, match="BROWSER_DENIED"):
            await call(nav, url=site[0], initScript="invalid")
        image = await call("screenshot" if native else "take_screenshot")
        assert any("attachment" in item and "data" not in item for item in image)
        if native:
            with pytest.raises(HarnessError, match="STAGEHAND_TAB_NOT_FOUND"):
                await call("screenshot", pageId="missing")
            for method in ["act", "observe", "extract"]:
                with pytest.raises(HarnessError, match="INVALID_ARGS"):
                    await call(method, instruction="")
        else:
            assert "Guest" in str(await call("take_snapshot"))
            assert not host.registry.resolve("mcp__chrome-devtools-mcp__evaluate_script")
    finally:
        await host.close_async()


def test_no_implicit_attach_or_model(monkeypatch):
    monkeypatch.setenv("DSH_BROWSER_MODE", "attach")
    monkeypatch.delenv("DSH_BROWSER_ENDPOINT", raising=False)
    with pytest.raises(ValueError):
        BrowserProvider(None, "https://example.org")
    monkeypatch.setenv("DSH_BROWSER_MODE", "launch")
    monkeypatch.setenv("DSH_BROWSER_PROVIDER", "stagehand")
    monkeypatch.delenv("DSH_STAGEHAND_MODEL_API_KEY", raising=False)
    with pytest.raises(ValueError, match="explicit model"):
        BrowserProvider(None, "https://example.org")


async def test_stagehand_act_on_existing_document_without_refresh(tmp_path, site, external_browser, monkeypatch):
    _, endpoint = external_browser
    monkeypatch.setenv("DSH_BROWSER_PROVIDER", "stagehand")
    monkeypatch.setenv("DSH_BROWSER_MODE", "attach")
    monkeypatch.setenv("DSH_BROWSER_ENDPOINT", endpoint)
    monkeypatch.setenv("DSH_BROWSER_ORIGINS", site[0])
    monkeypatch.setenv("DSH_STAGEHAND_MODEL", "deepseek/deepseek-flash")
    monkeypatch.setenv("DSH_STAGEHAND_MODEL_API_KEY", "test-only")
    host = build_state(tmp_path / "home")
    try:
        host.browser.command[1] = str(Path(__file__).with_name("stagehand_action.cjs"))
        ctx = context(host)
        task = asyncio.create_task(host.registry.resolve("stagehand_act").execute(
            {"instruction": "Click Submit once"}, ctx))
        await approve(host, ctx, task)
        # A completed click can precede the HTTP handler on the fixture thread.
        # Wait for the original navigation only. Never issue a second action.
        async with asyncio.timeout(3):
            while not any(path.startswith("/sent") for path in site[1]):
                await asyncio.sleep(.01)
    finally:
        await host.close_async()
    assert site[1].count("/account") == 1
    assert sum(1 for path in site[1] if path.startswith("/sent")) == 1
