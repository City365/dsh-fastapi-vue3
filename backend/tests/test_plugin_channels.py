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


@pytest.mark.parametrize("operation", ["abort", "uninstall", "crash"])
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
        if operation == "abort":
            ctx.signal.set()
        else:
            assert host.plugins.uninstall('client--ptc')
        with pytest.raises(asyncio.CancelledError if operation == 'abort' else HarnessError):
            await asyncio.wait_for(task, 3)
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
