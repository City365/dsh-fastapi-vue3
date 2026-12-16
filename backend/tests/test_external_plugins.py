import asyncio
import json
import shutil

import httpx
import pytest

from dsh.contracts import HarnessError
from dsh.server.app import create_app
from dsh.server.state import build_state
from test_browser_use import context

ROOT = "/api/plugins"
ITEM = ROOT + "/dsh-lab"
CODE = """
export const inject = ['tools', 'systemPrompt']
export function apply(ctx, cfg) {
  if (cfg.label === 'bad') throw Error('rejected')
  ctx.systemPrompt.section({name:'lab',text:'marker-' + cfg.label})
  ctx.tools.register({
    name: cfg.tool || 'lab_echo', description:'read label', parameters:{type:'object'},
    output:{render:(_,v)=>[{type:'text',text:'projection-' + v.label}]},
    async execute(args, exec) {
      if(args.exit) process.exit(7)
      if(args.error) throw Error('recoverable')
      if(args.hold) await new Promise(resolve=>exec.signal.addEventListener('abort',resolve))
      return {label:cfg.label, secret:!!process.env.DEEPSEEK_API_KEY,
              network:process.permission.has('net'),writes:process.permission.has('fs.write')}
    },
  })
}
"""
pytestmark = pytest.mark.asyncio


@pytest.fixture
async def lab(tmp_path, monkeypatch):
    monkeypatch.delenv("DSH_PLUGIN_READ_ROOTS", raising=False)
    host = build_state(tmp_path / "home")
    src = tmp_path / "fixture"
    src.mkdir()
    (src / "package.json").write_text(json.dumps(dict(name="dsh-lab", main="./entry.js", type="module")))
    (src / "entry.js").write_text(CODE)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(host)), base_url="http://localhost") as web:
        try:
            yield host, src, web
        finally:
            await host.close_async()


async def install(src, web):
    return await web.post(ROOT + "/install", json=dict(path=str(src), config=dict(label="alpha")))


async def test_live_config_restart_and_cleanup(lab, monkeypatch):
    host, src, web = lab
    monkeypatch.setenv("DEEPSEEK_API_KEY", "lab-host-only")
    response = await install(src, web)
    assert response.is_success, response.text
    assert response.json()["plugin"]["backendLoaded"]
    ctx = context(host)
    original = host.registry.resolve("lab_echo")
    result = await original.execute({}, ctx)
    assert result == dict(label="alpha", secret=False, network=False, writes=False)
    assert ctx.rendered_content[0].text == "projection-alpha"
    assert "marker-alpha" in host.plugins.prompt_sections()
    for config in (dict(label="bad"), dict(tool="read")):
        rejected = await web.put(ITEM + "/config", json=dict(config=config))
        assert rejected.status_code == 400, rejected.text
        assert host.registry.resolve("lab_echo") is original
        assert host.plugins.get("dsh-lab").config["label"] == "alpha"
    assert (await install(src, web)).status_code == 400
    assert (await web.put(ITEM + "/config", json=dict(config=dict(label="beta")))).is_success
    assert original.worker.proc.poll() is not None
    assert host.plugins.prompt_sections() == ["marker-beta"]
    assert (await host.registry.resolve("lab_echo").execute({}, ctx))["label"] == "beta"
    shutil.rmtree(src)
    await host.close_async()
    restored = build_state(host.home)
    try:
        tool = restored.registry.resolve("lab_echo")
        assert (await tool.execute({}, context(restored)))["label"] == "beta"
        assert restored.plugins.uninstall("dsh-lab")
        assert not restored.plugins.prompt_sections() and not restored.registry.resolve("lab_echo")
        assert tool.worker.proc.poll() is not None
        with pytest.raises(HarnessError):
            await tool.execute({}, ctx)
        assert restored.plugins.get("dsh-context")
    finally:
        await restored.close_async()


async def test_error_crash_and_reenable(lab):
    host, src, web = lab
    assert (await install(src, web)).is_success
    tool = host.registry.resolve("lab_echo")
    ctx = context(host)
    with pytest.raises(HarnessError, match="recoverable"):
        await tool.execute({"error": True}, ctx)
    assert (await tool.execute({}, ctx))["label"] == "alpha"
    with pytest.raises(HarnessError):
        await tool.execute({"exit": True}, ctx)
    assert not host.registry.resolve("lab_echo")
    assert not host.plugins.prompt_sections()
    assert host.plugins.get("dsh-lab").loadError
    for enabled in (True, False, True):
        result = await web.put(ITEM + "/enabled", json=dict(enabled=enabled))
        assert result.json()["plugin"]["backendLoaded"] is enabled
        assert bool(host.registry.resolve("lab_echo")) is enabled
    assert (await web.post(ROOT + "/reload")).is_success
    assert host.plugins.prompt_sections() == ["marker-alpha"]
    assert host.registry.resolve("read")


@pytest.mark.parametrize("cancel", [True, False])
async def test_inflight_teardown(lab, cancel):
    host, src, web = lab
    assert (await install(src, web)).is_success
    tool = host.registry.resolve("lab_echo")
    ctx = context(host)
    task = asyncio.create_task(tool.execute({"hold": True}, ctx))
    await asyncio.sleep(.12)
    assert not task.done()
    if cancel:
        ctx.signal.set()
    else:
        assert (await web.delete(ITEM)).is_success
    with pytest.raises(asyncio.CancelledError if cancel else HarnessError):
        await asyncio.wait_for(task, 3)
    assert tool.worker.proc.poll() is not None
    assert not host.registry.resolve("lab_echo")
    assert host.registry.resolve("read") and (await web.get(ROOT)).is_success


@pytest.mark.parametrize("code", [
    "export function apply(ctx) {throw Error('bad')}",
    "export const inject=['workflowEngine'];export function apply(){}",
    "export function apply(ctx){ctx.tools.register({name:'read',execute(){}})}",
    "export function apply(ctx){ctx.tools.register({name:'evil',parameters:{type:'number'},execute(){}})}",
])
async def test_failed_install_rolls_back(lab, code):
    host, src, web = lab
    read = host.registry.resolve("read")
    (src / "entry.js").write_text(code)
    result = await install(src, web)
    assert result.status_code == 400, result.text
    assert not (host.plugins.plugins_dir / "dsh-lab").exists()
    assert host.registry.resolve("read") is read
    assert not host.plugins.get("dsh-lab") and host.plugins.get("dsh-context")


async def test_native_rollback_and_broken_disposer(lab):
    host, src, web = lab
    (src / "dsh-plugin.json").write_text(json.dumps(dict(id="dsh-lab", backendEntry="main.py")))
    (src / "main.py").write_text("""
def apply(ctx, state, config):
    state.lab = config["label"]
    ctx.effect(lambda: delattr(state, "lab"))
    def broken():
        raise SystemExit(1)
    ctx.effect(broken)
    if config["label"] == "bad":
        raise RuntimeError("bad")
""")
    assert (await install(src, web)).is_success
    assert (await web.put(ITEM + "/config", json=dict(config=dict(label="bad")))).status_code == 400
    assert host.lab == "alpha"
    assert (await web.delete(ITEM)).is_success
    assert not hasattr(host, "lab")
    assert host.registry.resolve("read")


async def test_idle_exit_and_broken_plugin_on_restart(lab):
    host, src, web = lab
    assert (await install(src, web)).is_success
    tool = host.registry.resolve("lab_echo")
    tool.worker.proc.kill()
    async with asyncio.timeout(3):
        while host.registry.resolve("lab_echo"):
            await asyncio.sleep(.05)
    assert (await web.get(ROOT)).is_success
    await host.close_async()
    (host.plugins.get("dsh-lab").directory / "lib/cordis-entry.mjs").unlink()
    restored = build_state(host.home)
    try:
        assert restored.plugins.get("dsh-lab").loadError
        assert restored.registry.resolve("read") and context(restored).session_id
        assert restored.plugins.uninstall("dsh-lab")
    finally:
        await restored.close_async()


@pytest.mark.parametrize("payload", [[], {"main": "../index.js"}, {"main": "missing.js"}])
async def test_invalid_package_does_not_install(lab, payload):
    host, src, web = lab
    (src / "package.json").write_text(json.dumps(payload))
    assert (await install(src, web)).status_code == 400
    assert not list(host.plugins.plugins_dir.iterdir())
