"""Process-boundary tests using real Cordis workers and no external credentials."""
import asyncio

import pytest

from dsh.contracts import HarnessError
from test_external_plugins import context, lab, package

pytestmark = pytest.mark.asyncio

SOURCE = """
export function apply(ctx, cfg) {
  const watchers = new Set()
  let streams = 0, closed = 0, released = 0
  class Counter {
    value = 0
    #label = cfg.label
    read() { return this.#label + '-' + this.value }
  }
  const counter = new Counter()
  ctx.provide('feed', {
    counter() { return counter },
    matches(other) { return other === counter },
    subscribe(fn) {
      watchers.add(fn)
      return () => { if(watchers.delete(fn)) released++ }
    },
    schedule() {
      setTimeout(() => {
        counter.value++
        for(const fn of watchers) fn(counter.value)
      }, 80)
      return 'scheduled'
    },
    stats() { return {watchers:watchers.size, streams, closed, released} },
    async *watch(signal, hold) {
      streams++
      try {
        yield cfg.label + '-start'
        if(hold) await new Promise(resolve => signal.addEventListener('abort',resolve,{once:true}))
        if(!signal.aborted) yield cfg.label + '-end'
      } finally { streams--; closed++ }
    },
  })
  ctx.tools.register({ name:'feed_status',description:'Inspect subscription counts',
    parameters:{type:'object'},execute:()=>({watchers:watchers.size,streams,closed,released}) })
}
"""

CLIENT = """
export const inject = ['feed','tools']
export async function apply(ctx) {
  const ref = await ctx.feed.counter()
  const events = []
  let observed = -1
  const stop = ctx.feed.subscribe(value => { observed = ref.value; events.push(value) })
  ctx.effect(() => stop)
  ctx.tools.register({ name:'feed_probe',description:'Read remote events or consume a stream',
    parameters:{type:'object',properties:{action:{type:'string'}}},
    async execute({action},exec) {
      if(action === 'schedule') return ctx.feed.schedule()
      if(action === 'stop') { await stop(); await stop(); return ctx.feed.stats() }
      if(action === 'exit') process.exit(9)
      if(action === 'hold' || action === 'stream' || action === 'break') {
        const chunks = []
        for await(const chunk of ctx.feed.watch(exec.signal,action==='hold')){
          chunks.push(chunk)
          if(action==='break') break
        }
        return chunks
      }
      const value = ref.value
      if(!await ctx.feed.matches(ref)) throw Error('Reference lost')
      let readonly = false
      try { ref.value = 800 } catch { readonly = true }
      return {events, observed, value, readonly, same: ref === await ctx.feed.counter(), marker: await ref.read()}
    },
  })
}
"""


async def setup(host, src):
    server = package(src, 'source', SOURCE)
    client = package(src, 'client', CLIENT)
    await host.plugins.install(server, {"label": "SUN"}, 'ptc')
    await host.plugins.install(client, {}, 'ptc')
    registry = host.plugins.plane('ptc').registry
    ctx = context(host)
    return registry.resolve('feed_probe'), registry.resolve('feed_status'), ctx


async def test_idle_delivery_reference_identity_and_unsubscribe(lab):
    host, src, _ = lab
    tool, stats, ctx = await setup(host, src)
    assert (await stats.execute({}, ctx))["watchers"] == 1
    assert await tool.execute({"action":"schedule"}, ctx) == "scheduled"
    await asyncio.sleep(.25)
    assert await tool.execute({}, ctx) == dict(events=[1], observed=1, value=1, readonly=True,
                                              same=True, marker="SUN-1")
    result = await tool.execute({"action":"stop"}, ctx)
    assert result["released"] == 1 and result["watchers"] == 0
    await tool.execute({"action":"schedule"}, ctx)
    await asyncio.sleep(.25)
    assert (await tool.execute({}, ctx))["events"] == [1]


async def test_stream_completion_and_early_return(lab):
    host, src, _ = lab
    tool, stats, ctx = await setup(host, src)
    assert await tool.execute({"action":"stream"}, ctx) == ["SUN-start", "SUN-end"]
    assert await tool.execute({"action":"break"}, ctx) == ["SUN-start"]
    result = await stats.execute({}, ctx)
    assert result["closed"] == 2 and result["streams"] == 0


@pytest.mark.parametrize("operation", ["abort", "cancel", "uninstall", "crash"])
async def test_disconnect_releases_owned_resources(lab, operation):
    host, src, _ = lab
    tool, stats, ctx = await setup(host, src)
    check = context(host)
    if operation == 'crash':
        with pytest.raises(HarnessError):
            await tool.execute({"action":"exit"}, ctx)
    else:
        task = asyncio.create_task(tool.execute({"action":"hold"}, ctx))
        async with asyncio.timeout(3):
            while not (await stats.execute({}, check))["streams"]:
                await asyncio.sleep(.03)
        if operation in ("abort", "cancel"):
            sibling = asyncio.create_task(tool.execute({"action":"hold"}, check))
            async with asyncio.timeout(3):
                while (await stats.execute({}, check))["streams"] != 2:
                    await asyncio.sleep(.03)
            if operation == "abort":
                ctx.signal.set()
            else:
                task.cancel()
        else:
            assert host.plugins.uninstall('client--ptc')
        with pytest.raises(asyncio.CancelledError if operation != 'uninstall' else HarnessError):
            await asyncio.wait_for(task, 3)
    if operation in ("abort", "cancel"):
        async with asyncio.timeout(3):
            while (await stats.execute({}, check))["streams"] != 1:
                await asyncio.sleep(.03)
        assert not sibling.done()
        check.signal.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(sibling, 3)
        fresh = context(host)
        await tool.execute({"action":"schedule"}, fresh)
        await asyncio.sleep(.25)
        assert (await tool.execute({}, fresh))["events"] == [1]
        assert await stats.execute({}, fresh) == dict(streams=0, closed=2, watchers=1, released=0)
        return
    async with asyncio.timeout(3):
        while (result := await stats.execute({}, check))["watchers"] or result["streams"]:
            await asyncio.sleep(.03)
    assert result["released"] == 1 and result["closed"] == int(operation != "crash")
    assert not stats.worker.closed
    assert not host.registry.resolve('feed_probe')
    assert not host.plugins.plane("standard").registry.resolve('feed_probe')

async def test_separate_consumers_have_independent_leases(lab):
    host, src, _ = lab
    first, stats, ctx = await setup(host, src)
    other = package(src, "other", CLIENT.replace("feed_probe", "sibling_probe"))
    await host.plugins.install(other, {}, "ptc")
    second = host.plugins.plane("ptc").registry.resolve("sibling_probe")
    assert (await stats.execute({}, ctx))["watchers"] == 2
    await first.execute({"action":"schedule"}, ctx)
    await asyncio.sleep(.22)
    assert (await first.execute({}, ctx))["events"] == [1]
    assert (await second.execute({}, ctx))["events"] == [1]
    assert host.plugins.uninstall("client--ptc")
    await second.execute({"action":"schedule"}, ctx)
    await asyncio.sleep(.22)
    assert (await second.execute({}, ctx))["events"] == [1, 2]
    assert (await stats.execute({}, ctx))["watchers"] == 1
    assert host.plugins.uninstall("source--ptc")
    assert second.worker.closed and not host.plugins.plane("ptc").registry.resolve("sibling_probe")


async def test_background_callback_has_no_foreign_agent_authority(lab):
    host, src, _ = lab
    await host.plugins.install(package(src, "source", SOURCE), {"label":"x"}, "ptc")
    consumer = """
export const inject = ['agents','feed','tools']
export function apply(ctx) {
  let seen = -1
  ctx.effect(() => ctx.feed.subscribe(() => { seen = ctx.agents.list().length }))
  ctx.tools.register({name:'inspect_scope', async execute() {
    await ctx.feed.schedule()
    await new Promise(resolve => setTimeout(resolve,250))
    return [seen,ctx.agents.list().length]
  }})
}
"""
    await host.plugins.install(package(src, "observer", consumer), {}, "ptc")
    tool = host.plugins.plane("ptc").registry.resolve("inspect_scope")
    assert await tool.execute({}, context(host)) == [0, 1]

LIVE_SOURCE = SOURCE.replace("value = 0", """
    value = 0
    graph = {nodes:[{state:{text:'cold'}}]}
    constructor() {
      this.graph.self = this.graph
      this.graph.alias = this.graph.nodes[0]
    }
    get [Symbol.toStringTag]() { return 'Counter' }
    get label() { return this.#label + ':' + this.graph.alias.state.text }
    set label(text) { this.graph.alias.state.text = text }
    get hidden() { this.value++; return 'secret' }
    warm() { setTimeout(() => { this.graph.alias.state.text = 'warm' }, 100); return true }
""").replace("const counter =", """
  Counter.prototype[Symbol.for('dsh.remote.accessors')] = ['label']
  const counter =""")

RELAY = """
export const inject = ['feed']
export function apply(ctx) {
  ctx.provide('relay',{
    async inspect(ref) {
      return {same:ref === await ctx.feed.counter(), label:ref.label, marker:await ref.read()}
    }
  })
}
"""

LIVE_CLIENT = CLIENT.replace("['feed','tools']", "['feed','tools','relay']").replace(
    "const events = []", "const leaf = ref.graph.nodes[0].state; const events = []").replace(
    "if(action === 'schedule')", """
      if(action === 'warm') return ref.warm()
      if(action === 'inspect') return {
        text:leaf.text, label:ref.label, same:leaf === ref.graph.alias.state,
        cycle:ref.graph.self === ref.graph, hidden:ref.hidden ?? null, value:ref.value,
        array:Array.isArray(ref.graph.nodes), keys:Object.keys(leaf)
      }
      if(action === 'edit') {
        await ref.$set('label','edited')
        return await ref.$get('label')
      }
      if(action === 'deny') return ref.$get('hidden')
      if(action === 'write') leaf.text = 'bad'
      if(action === 'relay') return ctx.relay.inspect(ref)
      if(action === 'schedule')""")


@pytest.mark.parametrize('authorized', [True, False])
async def test_live_graph_and_scoped_transfer(lab, authorized):
    host, src, _ = lab
    await host.plugins.install(package(src, 'source', LIVE_SOURCE), {'label':'SUN'}, 'ptc')
    relay = RELAY if authorized else RELAY.replace("['feed']", "[]").replace(
        "ref === await ctx.feed.counter()", "false")
    await host.plugins.install(package(src, 'relay', relay), {}, 'ptc')
    await host.plugins.install(package(src, 'client', LIVE_CLIENT), {}, 'ptc')
    tool = host.plugins.plane('ptc').registry.resolve('feed_probe')
    ctx = context(host)

    async def run(action):
        return await tool.execute({'action':action}, ctx)

    if not authorized:
        with pytest.raises(HarnessError, match='endpoint unavailable'):
            await run('relay')
        return
    assert (await run('inspect'))['text'] == 'cold'
    await run('warm')
    async with asyncio.timeout(3):
        while (snapshot := await run('inspect'))['text'] != 'warm':
            await asyncio.sleep(.05)
    assert snapshot == dict(text='warm', label='SUN:warm', same=True, cycle=True,
                            hidden=None, value=0, array=True, keys=['text'])
    with pytest.raises(HarnessError, match='Accessor unavailable'):
        await run('deny')
    with pytest.raises(HarnessError, match='Read-only'):
        await run('write')
    assert await run('edit') == 'SUN:edited'
    assert await run('relay') == dict(same=True, label='SUN:edited', marker='SUN-0')
    assert await run('relay') == dict(same=True, label='SUN:edited', marker='SUN-0')
    assert host.plugins.uninstall('source--ptc')
    assert tool.worker.closed

async def test_timeout_fences_late_service_calls_without_killing_worker(lab):
    host, src, _ = lab
    code = CLIENT.replace("if(action === 'schedule')", """
      if(action === 'slow') {
        await new Promise(resolve => setTimeout(resolve, 500))
        return ctx.feed.schedule()
      }
      if(action === 'schedule')""")
    await host.plugins.install(package(src, 'source', SOURCE), {'label':'SUN'}, 'ptc')
    await host.plugins.install(package(src, 'client', code), {}, 'ptc')
    tool = host.plugins.plane('ptc').registry.resolve('feed_probe')
    tool.timeout_ms = 150
    with pytest.raises(HarnessError, match='超时'):
        await tool.execute({'action':'slow'}, context(host))
    tool.timeout_ms = 3000
    await asyncio.sleep(.7)
    assert (await tool.execute({}, context(host)))['events'] == []
    assert await tool.execute({'action':'schedule'}, context(host)) == 'scheduled'
    await asyncio.sleep(.25)
    assert (await tool.execute({}, context(host)))['events'] == [1]

async def test_abort_during_reference_transfer_does_not_dispatch_late(lab, monkeypatch):
    from concurrent.futures import Future

    host, src, _ = lab
    await host.plugins.install(package(src, 'source', LIVE_SOURCE), {'label':'SUN'}, 'ptc')
    await host.plugins.install(package(src, 'relay', RELAY), {}, 'ptc')
    await host.plugins.install(package(src, 'client', LIVE_CLIENT), {}, 'ptc')
    tool = host.plugins.plane('ptc').registry.resolve('feed_probe')
    source = tool.worker.dependencies['feed'].channel
    relay = tool.worker.dependencies['relay'].channel
    begin_source, begin_relay = source.begin, relay.begin
    captured, delayed = Future(), Future()
    dispatched = []

    def intercept(msg, sender=None):
        if msg['op'] == 'grant' and not captured.done():
            captured.set_result(begin_source(msg, sender))
            return delayed
        return begin_source(msg, sender)

    def observe(msg, sender=None):
        if msg['op'] == 'service':
            dispatched.append(msg['data']['op'])
        return begin_relay(msg, sender)

    monkeypatch.setattr(source, 'begin', intercept)
    monkeypatch.setattr(relay, 'begin', observe)
    ctx = context(host)
    task = asyncio.create_task(tool.execute({'action':'relay'}, ctx))
    async with asyncio.timeout(4):
        grant = await asyncio.wrap_future(await asyncio.wrap_future(captured))
        ctx.signal.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        delayed.set_result(grant)
        assert not dispatched
        assert (await tool.execute({'action':'relay'}, context(host)))['same']
        assert dispatched == ['call']
