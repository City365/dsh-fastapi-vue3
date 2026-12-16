import json
import shutil

import pytest

from dsh.contracts import HarnessError, ToolRunContext
from dsh.server.state import build_state
from test_external_plugins import lab

pytestmark = pytest.mark.asyncio

PATCH = """- insert:
    - id: preset-orbit
      name: '@deepseek-ai/dsh-agent-preset'
      config:
        id: orbit
        name: Orbit Lab
        plugins:
          - id: inactive
            name: ./missing.js
            disabled: true
          - id: nested
            name: cordis:group
            group: true
            isolate: {meter: true}
            config:
              - id: components
                name: cordis:include
                config: {path: ./parts.yml}
"""

ROWS = """- id: consumer
  name: ./consumer.js
- id: provider
  name: ./provider.js
  config: {label: CEDAR}
"""

PROVIDER = """
export async function apply(ctx, cfg) {
  class Meter {
    #count = 0
    async sample(cb) {
      const value = await cb(++this.#count)
      return cfg.label + '-' + value
    }
  }
  await Promise.resolve()
  ctx.provide('meter', new Meter())
  ctx.on('orbit:adjust', async (obj, next) => {
    obj.n += 10
    return (await next()) + 3
  })
  ctx.on('tools/execute', async (exec, next) => {
    if(exec.arguments.block) throw Error('blocked')
    const result = await next()
    if (result.isError !== false || !result.content.length) throw Error('invalid execution result')
    return result
  })
}
"""

CONSUMER = """
export const inject = ['tools','meter','systemPrompt']
export function apply(ctx) {
  ctx.on('orbit:notify', async obj => { obj.n += 2 })
  ctx.on('orbit:check', async () => 'checked')
  ctx.systemPrompt.section({name:'orbit',text:'Use orbit_sample to read an orbit marker.'})
  ctx.effect(() => ctx.tools.register({
    name:'orbit_sample', description:'Return current orbit marker',
    parameters:{type:'object',properties:{block:{type:'boolean'}}},
    async execute(){
      return ctx.meter.sample(async n => {
        const obj = {n}
        await ctx.parallel('orbit:notify',obj)
        if(await ctx.serial('orbit:check') !== 'checked') throw Error('event not delivered')
        return ctx.waterfall('orbit:adjust',obj,async () => obj.n)
      })
    }
  }))
}
"""


def fixture_bundle(path):
    path.mkdir(exist_ok=True)
    (path / "package.json").write_text(json.dumps({
        "name": "orbit-lab", "dsh": {"bundle": {"patch": "./cordis.patch.yml"}}
    }))
    for file, data in (("cordis.patch.yml", PATCH), ("parts.yml", ROWS),
                       ("provider.js", PROVIDER), ("consumer.js", CONSUMER)):
        (path / file).write_text(data)
    return str(path)


async def test_tree_lifetime(lab):
    state, src, web = lab
    info = await state.plugins.install(fixture_bundle(src), {})
    assert info["agentPreset"] == "orbit"
    assert "nested/components/consumer" in info["composition"]
    session = state.create_session(provider="mock", agent_preset="orbit")
    registry, _ = state._build_preset_tool_scope(session)
    assert state.presets.get("orbit").allowedTools == ("orbit_sample",)
    assert not state.registry.resolve("orbit_sample")
    assert not state.plugins.prompt_sections(state.create_session(provider="mock", agent_preset="ptc"))
    assert state.plugins.prompt_sections(session)
    ctx = ToolRunContext(name="orbit_sample", arguments={}, session=session, session_id=session.id, call_id="t")
    original = registry.resolve("orbit_sample")
    assert await original.execute({}, ctx) == "CEDAR-16"
    with pytest.raises(HarnessError, match="blocked"):
        await original.execute({"block": True}, ctx)
    with pytest.raises(HarnessError):
        await state.plugins.configure("orbit-lab", {"bad/path": {}})
    assert await original.execute({}, ctx) == "CEDAR-17"
    await state.plugins.configure("orbit-lab", {"nested/components/provider": {"label": "OAK"}})
    assert original.worker.closed
    assert await registry.resolve("orbit_sample").execute({}, ctx) == "OAK-16"
    shutil.rmtree(src)
    await state.close_async()
    restored = build_state(state.home)
    try:
        reg = restored.plugins
        assert restored.presets.get("orbit")
        old = restored.session(session.id)
        current = reg.plane("orbit").registry.resolve("orbit_sample")
        assert await current.execute({}, ctx) == "OAK-16"
        assert reg.uninstall("orbit-lab")
        assert current.worker.closed and not reg.prompt_sections(old)
        assert not restored._filter_session_tools(old, restored.registry.list())
        with pytest.raises(HarnessError):
            restored.presets.get("orbit")
        assert restored.registry.resolve("read")
    finally:
        await restored.close_async()


@pytest.mark.parametrize("case", ["cycle", "missing", "escape", "builtin", "expression", "leak"])
async def test_invalid_tree_is_atomic(lab, case):
    host, src, web = lab
    fixture_bundle(src)
    if case == "cycle":
        (src / 'parts.yml').write_text("- {id: loop, name: 'cordis:include', config: {path: ./parts.yml}}")
    if case == "missing":
        (src / 'provider.js').write_text("export function apply(){}")
    if case == "escape":
        (src.parent / 'other.js').write_text(PROVIDER)
        (src / 'parts.yml').write_text(ROWS.replace('./provider.js', '../other.js'))
    if case == "builtin":
        (src / 'cordis.patch.yml').write_text(PATCH.replace('id: orbit', 'id: standard'))
    if case == "leak":
        (src / "cordis.patch.yml").write_text(PATCH.replace("isolate: {meter: true}", "isolate: {}"))
    if case == "expression":
        (src / 'cordis.patch.yml').write_text(PATCH.replace('disabled: true','disabled: !!js true'))
    response = await web.post("/api/plugins/install", json={"path":str(src)})
    assert response.status_code == 400, response.text
    assert host.presets.get("standard").builtin
    assert not host.plugins.get("orbit-lab")
    assert not host.registry.resolve("orbit_sample")
    assert not host.plugins.plane("standard").registry.resolve("orbit_sample")

async def test_cross_process_class_and_callbacks(lab):
    from test_external_plugins import package, context
    state, src, web = lab
    provider = package(src, "service", PROVIDER)
    caller = package(src, "caller", """
export const inject=['meter','tools']
export function apply(ctx) {
  ctx.tools.register({name:'proxy_test', async execute(args) {
    return ctx.meter.sample(async n => {
      if(args.fail) throw Error('callback failed')
      return n + 5
    })
  }})
}
""")
    await state.plugins.install(provider, {"label": "A"}, "ptc")
    await state.plugins.install(caller, {}, "ptc")
    tool = state.plugins.plane("ptc").registry.resolve("proxy_test")
    ctx = context(state)
    assert await tool.execute({}, ctx) == "A-6"
    with pytest.raises(HarnessError, match="callback failed"):
        await tool.execute({"fail": True}, ctx)
    assert await tool.execute({}, ctx) == "A-8"
    assert state.plugins.uninstall("service--ptc")
    assert tool.worker.closed and not state.plugins.plane("ptc").registry.resolve("proxy_test")

async def test_sibling_service_realms_and_disable(lab):
    state, src, web = lab
    fixture_bundle(src)
    first = PATCH[:PATCH.index("          - id: inactive")]
    group = PATCH[PATCH.index("          - id: nested"):]
    (src / "cordis.patch.yml").write_text(first + group + group.replace("nested", "second").replace("parts.yml", "second.yml"))
    (src / "second.yml").write_text(ROWS.replace("CEDAR", "BIRCH").replace("./consumer.js", "./other.js"))
    (src / "other.js").write_text(CONSUMER.replace("orbit_sample", "other_sample").replace("name:'orbit'", "name:'other'"))
    reg = state.plugins
    await reg.install(str(src), {})
    session = state.create_session(provider="mock", agent_preset="orbit")
    tools, _ = state._build_preset_tool_scope(session)
    ctx = ToolRunContext(name="orbit_sample", arguments={}, session=session, session_id=session.id, call_id="t")
    assert set(tools.names()) == {"orbit_sample", "other_sample"}
    assert (await tools.resolve("orbit_sample").execute({}, ctx)).startswith("CEDAR-")
    assert (await tools.resolve("other_sample").execute({}, ctx)).startswith("BIRCH-")
    reg.set_enabled("orbit-lab", False)
    assert not tools.names() and not reg.prompt_sections(session)
    reg.set_enabled("orbit-lab", True)
    assert set(tools.names()) == {"orbit_sample", "other_sample"}
    assert reg.uninstall("orbit-lab")
    assert not tools.names()
    assert state.registry.resolve("read")


async def test_sibling_cannot_fall_back_to_parent_provider(lab):
    host, src, web = lab
    fixture_bundle(src)
    (src / "parts.yml").write_text(ROWS.split("- id: provider")[0])
    (src / "cordis.patch.yml").write_text(PATCH + "          - id: outer\n            name: ./provider.js\n")
    result = await web.post("/api/plugins/install", json={"path":str(src)})
    assert result.status_code == 400
    assert "dependency" in result.text
    assert not host.plugins.get("orbit-lab")
