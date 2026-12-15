import asyncio
import json
from ctypes.wintypes import RECT

import pytest

from dsh.contracts import HarnessError, ToolRunContext, TurnStartData, TextBlock, create_user_message
from dsh.server.state import build_state
from dsh.tools.desktop import DesktopTool
from dsh.tools.windows_worker import complete, intersection

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="


def test_mixed_monitors_use_physical_pixels_and_reject_missing_region():
    window = RECT(-200, -120, 400, 160)
    screens = [RECT(-1920, -200, 0, 880), RECT(0, -120, 2560, 1320)]
    parts = [intersection(window, screen, i) for i, screen in enumerate(screens)]
    assert parts == [dict(id="0", x=0, y=0, width=200, height=280),
                     dict(id="1", x=200, y=0, width=400, height=280)]
    assert complete(dict(width=600, height=280), parts)
    assert not complete(dict(width=600, height=280), parts[:1])
    assert intersection(window, RECT(400, 0, 1920, 1080), 3) is None


async def driver(request):
    bounds = dict(x=-1, y=0, width=1, height=1)
    if request.get("discover"):
        return [None]
    if request.get("statusOnly"):
        return True
    if "token" in request:
        assert request["token"] == [1, 2, 3, 4]
        return dict(bounds=bounds, dpi=144, data=PNG)
    return [dict(token=[1, 2, 3, 4], title="fixture", bounds=bounds, isOnScreen=True, onCurrentSpace=None)]


def context(host):
    session = host.create_session(provider="mock", agent_preset="ptc")
    session.append("user/message", create_user_message([TextBlock(text="observe")]))
    session.append("turn/start", TurnStartData(turn=1))
    return ToolRunContext(call_id="call", name="cua", arguments={}, session=session, session_id=session.id)


@pytest.fixture
async def desktop(tmp_path):
    host = build_state(tmp_path / "home")
    app = tmp_path / "Sample.exe"
    app.touch()
    try:
        yield DesktopTool(host, [str(app)], driver), context(host)
    finally:
        await host.close_async()


async def invoke(tool, ctx, method, **params):
    return await tool.execute(dict(method=method, params=params), ctx)


async def grant(tool, ctx, choice="allow_session"):
    task = asyncio.create_task(invoke(tool, ctx, "getApp", selector="Sample"))
    permissions = tool.host.permissions
    async with asyncio.timeout(2):
        while not (pending := permissions.list_pending(ctx.session_id)):
            if task.done():
                return await task
            await asyncio.sleep(.01)
    assert pending[0]["toolName"] == "cua.getApp"
    permissions.resolve(ctx.session_id, pending[0]["id"], choice)
    return await task


@pytest.mark.parametrize("choice", ["deny", "allow_once"])
async def test_no_implicit_desktop_access(desktop, choice):
    tool, ctx = desktop
    with pytest.raises(HarnessError):
        await invoke(tool, ctx, "getApp", selector="Other")
    with pytest.raises(HarnessError):
        await grant(tool, ctx, choice)
    assert not tool.grants


@pytest.mark.parametrize("choice", ["allow_session", "allow_profile"])
async def test_reload_isolation_and_revocation(desktop, choice):
    tool, ctx = desktop
    app = await grant(tool, ctx, choice)
    other = context(tool.host)
    with pytest.raises(HarnessError):
        await invoke(tool, other, "listWindows", **app)
    restored = DesktopTool(tool.host, tool.apps.values(), driver)
    assert bool(restored.visible(other.session_id)) == (choice == "allow_profile")
    with pytest.raises(HarnessError):
        await invoke(restored, ctx, "listWindows", **app)
    new = await invoke(restored, ctx, "getApp", selector="sample")
    restored.revoke(ctx.session_id, restored.visible(ctx.session_id)[0]["id"])
    with pytest.raises(HarnessError):
        await invoke(restored, ctx, "listWindows", **new)
    assert not DesktopTool(tool.host, tool.apps.values(), driver).grants

async def test_only_current_window_and_attachment_reference(desktop):
    tool, ctx = desktop
    app = await grant(tool, ctx)
    first, = await invoke(tool, ctx, "listWindows", **app)
    second, = await invoke(tool, ctx, "listWindows", **app)
    assert "token" not in first and first["windowId"] == second["windowId"]
    with pytest.raises(HarnessError):
        await invoke(tool, ctx, "screenshot", **app, windowId="1")
    shot = await invoke(tool, ctx, "screenshot", **app, windowId=second["windowId"])
    assert shot["pixelWidth"] == 1 and shot["dpi"] == 144
    assert PNG not in json.dumps(shot)
    assert tool.render({}, shot)[1].attachment.attachmentId == shot["attachment"]["attachmentId"]


@pytest.mark.parametrize("stop", ["signal", "revoke", "cancel"])
async def test_interrupt_discards_capture(desktop, stop):
    tool, ctx = desktop
    app = await grant(tool, ctx)
    window, = await invoke(tool, ctx, "listWindows", **app)
    started, closed = asyncio.Event(), asyncio.Event()

    async def slow(request):
        started.set()
        try:
            await asyncio.sleep(20)
        finally:
            closed.set()

    tool.driver = slow
    task = asyncio.create_task(invoke(tool, ctx, "screenshot", **app, windowId=window["windowId"]))
    await asyncio.wait_for(started.wait(), 2)
    if stop == "signal":
        ctx.signal.set()
    elif stop == "revoke":
        tool.revoke(ctx.session_id, tool.visible(ctx.session_id)[0]["id"])
    else:
        task.cancel()
    with pytest.raises((HarnessError, asyncio.CancelledError)):
        await asyncio.wait_for(task, 2)
    assert closed.is_set() and not tool.running

async def test_discovery_limits_and_no_window_data_before_approval(desktop):
    tool, ctx = desktop
    row, = await invoke(tool, ctx, "listApps")
    assert row == dict(id=tool.apps["sample"], identity=None, isRunning=True, name="Sample", appUserModelIds=[])
    assert not tool.grants
    assert not await invoke(tool, ctx, "findApps", query="missing")
    assert (await invoke(tool, ctx, "findApps", query=None))[0]["displayName"] == "Sample"
    await grant(tool, ctx)
    assert (await invoke(tool, ctx, "getApp", selector=row["id"]))["running"]


async def test_recycled_hwnd_loses_old_id(desktop):
    tool, ctx = desktop
    app = await grant(tool, ctx)
    old, = await invoke(tool, ctx, "listWindows", **app)

    async def recycled(request):
        rows = await driver(request)
        rows[0]["token"][-1] += 1
        return rows

    tool.driver = recycled
    new, = await invoke(tool, ctx, "listWindows", **app)
    assert old["windowId"] != new["windowId"]
    with pytest.raises(HarnessError):
        await invoke(tool, ctx, "screenshot", **app, windowId=old["windowId"])


async def test_automatic_delivery_cannot_consume_profile_grant(desktop):
    tool, ctx = desktop
    app = await grant(tool, ctx, "allow_profile")
    ctx.session.append("user/message", create_user_message(
        [TextBlock(text="automatic")], source={"kind": "schedule", "scheduleId": "s"}))
    with pytest.raises(HarnessError):
        await invoke(tool, ctx, "listWindows", **app)


async def test_non_desktop_approval_rejects_persistent_choices(desktop):
    tool, ctx = desktop
    permissions = tool.host.permissions
    task = asyncio.create_task(permissions.request_approval(ctx.session_id, "normal", "write", session=ctx.session))
    await asyncio.sleep(0)
    item, = permissions.list_pending(ctx.session_id)
    with pytest.raises(HarnessError):
        permissions.resolve(ctx.session_id, item["id"], "allow_profile")
    permissions.resolve(ctx.session_id, item["id"], "deny")
    assert not (await task).allowed

class ControlDriver:
    def __init__(self):
        self.running = False
        self.calls = []
        self.foreground = True

    async def __call__(self, request):
        self.calls.append(request)
        if request.get("launch"):
            self.running = True
            return True
        if request.get("statusOnly"):
            return self.running
        if request.get("discover"):
            return ["Case.Sample"] if self.running else []
        if request.get("method") == "getState":
            return dict(tree="[1] Edit", truncated=False, foreground=self.foreground,
                        elements={"1": dict(role="Edit", focused=True, enabled=True, runtime=[4])},
                        geometry=dict(bounds=dict(x=-5, y=1, width=200, height=100)))
        if request.get("method"):
            return dict(dispatched=True)
        return await driver(request)


@pytest.fixture
async def control(desktop):
    base, ctx = desktop
    paths = list(base.apps.values())
    tool = DesktopTool(base.host, paths, ControlDriver(), controls=paths)
    app = await grant(tool, ctx)
    window, = await invoke(tool, ctx, "listWindows", **app)
    return tool, ctx, dict(appHandle=app["appHandle"], windowId=window["windowId"])


async def test_one_launch_and_exact_aumid(control):
    tool, ctx, p = control
    assert (await invoke(tool, ctx, "getApp", selector="Case.Sample"))["appHandle"] == p["appHandle"]
    assert (await invoke(tool, ctx, "findApps", query="Case.Sample"))[0]["appUserModelIds"] == ["Case.Sample"]
    with pytest.raises(HarnessError):
        await invoke(tool, ctx, "getApp", selector="case.sample")
    assert not (await invoke(tool, ctx, "launchApp", **p))["dispatched"]
    assert sum(bool(c.get("launch")) for c in tool.driver.calls) == 1


async def test_observation_permission_does_not_upgrade(desktop):
    base, ctx = desktop
    app = await grant(base, ctx)
    with pytest.raises(HarnessError):
        await invoke(base, ctx, "launchApp", **app)
    paths = list(base.apps.values())
    tool = DesktopTool(base.host, paths, ControlDriver(), controls=paths)
    with pytest.raises(HarnessError):
        await grant(tool, ctx, "deny")
    assert not tool.driver.calls


async def test_snapshot_replaced_and_consumed(control):
    tool, ctx, p = control
    stale = await invoke(tool, ctx, "getState", **p, maxDepth=1)
    await invoke(tool, ctx, "getState", **p)
    with pytest.raises(HarnessError):
        await invoke(tool, ctx, "invoke", **p, elementId="1", snapshotId=stale["snapshotId"])
    state = await invoke(tool, ctx, "getState", **p)
    assert "elements" not in state
    params = dict(**p, snapshotId=state["snapshotId"], elementId="1", value="tested")
    assert (await invoke(tool, ctx, "setValue", **params))["dispatched"]
    with pytest.raises(HarnessError):
        await invoke(tool, ctx, "setValue", **params)
    assert sum(c.get("method") == "setValue" for c in tool.driver.calls) == 1


@pytest.mark.parametrize("method,args", [
    ("click", dict(x=1000, y=0, relative=True)),
    ("click", dict(x=0, y=0)),
    ("scroll", dict(x=2, y=1, relative=True, deltaLinesY=11, deltaLinesX=0)),
    ("mouseMove", dict(x=-1, y=0, relative=True)),
    ("pressKey", dict(key="Enter", modifiers=["ctrl"])),
    ("typeText", dict(text="a\nb")),
])
async def test_unsafe_input_rejected(control, method, args):
    tool, ctx, p = control
    await invoke(tool, ctx, "getState", **p)
    with pytest.raises(HarnessError):
        await invoke(tool, ctx, method, **p, **args)
    assert tool.driver.calls[-1]["method"] == "getState"


async def test_input_focus_and_cancelled_observation(control):
    tool, ctx, p = control
    tool.driver.foreground = False
    await invoke(tool, ctx, "getState", **p)
    with pytest.raises(HarnessError):
        await invoke(tool, ctx, "typeText", **p, text="K4")
    tool.driver.foreground = True
    await invoke(tool, ctx, "getState", **p)
    ctx.signal.set()
    ctx.signal = asyncio.Event()
    with pytest.raises(HarnessError):
        await invoke(tool, ctx, "pressKey", **p, key="Backspace")
    for method, args in [("pressKey", dict(key="Home")), ("typeText", dict(text="K4")),
                         ("click", dict(relative=True, x=999, y=0))]:
        await invoke(tool, ctx, "getState", **p)
        assert (await invoke(tool, ctx, method, **p, **args))["dispatched"]
    assert tool.driver.calls[-1]["x"] == 199


async def test_no_automatic_replay_after_cancelled_launch(desktop):
    base, ctx = desktop
    paths = list(base.apps.values())
    started = asyncio.Event()
    attempts = []

    async def hang(request):
        if request.get("launch"):
            attempts.append(request)
            started.set()
            await asyncio.sleep(20)
        return False

    tool = DesktopTool(base.host, paths, hang, controls=paths)
    task = asyncio.create_task(grant(tool, ctx))
    await asyncio.wait_for(started.wait(), 2)
    ctx.signal.set()
    with pytest.raises(HarnessError):
        await task
    ctx.signal = asyncio.Event()
    with pytest.raises(HarnessError) as error:
        await invoke(tool, ctx, "getApp", selector="Sample")
    assert error.value.code == "CUA_LAUNCH_UNKNOWN"
    assert len(attempts) == 1 and not tool.running


async def test_changed_binary_loses_control(control):
    tool, ctx, p = control
    await invoke(tool, ctx, "getState", **p)
    from pathlib import Path
    Path(tool.apps["sample"]).write_bytes(b"replacement")
    with pytest.raises(HarnessError):
        await invoke(tool, ctx, "typeText", **p, text="K4")
    assert tool.driver.calls[-1]["method"] == "getState"

async def test_system_input_needs_explicit_new_grant(control):
    old, ctx, p = control
    paths = list(old.apps.values())
    await invoke(old, ctx, "getState", **p)
    with pytest.raises(HarnessError):
        await invoke(old, ctx, "paste", **p, text="TEST")
    tool = DesktopTool(old.host, paths, ControlDriver(), controls=paths, system_apps=paths)
    with pytest.raises(HarnessError):
        await grant(tool, ctx, "deny")
    assert not tool.driver.calls
    app = await grant(tool, ctx)
    window, = await invoke(tool, ctx, "listWindows", **app)
    params = dict(appHandle=app["appHandle"], windowId=window["windowId"])
    await invoke(tool, ctx, "getState", **params)
    assert (await invoke(tool, ctx, "paste", **params, text="TEST"))["dispatched"]
    assert tool.driver.calls[-1]["system"]
    assert not tool.system_active
