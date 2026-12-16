// One trusted local package per process. Cordis owns plugin activation and cleanup.
import * as channel from './plugin-channel.mjs'
import { AsyncLocalStorage } from 'node:async_hooks'
import { Context } from '@deepseek-ai/cordis'
import { createInterface } from 'node:readline'
import { pathToFileURL } from 'node:url'

const root = new Context()
const tools = new Map()
const sections = new Map()
const write = process.stdout.write.bind(process.stdout)
console.log = console.info = console.debug = console.error
const running = new Map()
const tasks = new Set()
let ready = false
const calls = new AsyncLocalStorage()
channel.connect(reply, () => calls.getStore()?.signal)
const exportsByName = new Map()
const providers = new Map()
const skills = new Map()

function checkAgent(agent) {
  const activeAgent = calls.getStore()?.agent
  if (!activeAgent || agent !== activeAgent) throw Error('Agent outside current call')
  return activeAgent.session.cwd
}
root.provide('agents', {
  get(id) { const agent = calls.getStore()?.agent; return agent?.id === id ? agent : undefined },
  list() { const agent = calls.getStore()?.agent; return agent ? [agent] : [] },
})
root.provide('workingDirectory', {
  get(session) {
    const activeAgent = calls.getStore()?.agent
    if (!activeAgent || activeAgent.session !== session) throw Error('Session outside current call')
    return checkAgent(activeAgent)
  },
  async ensure(agent, signal) { signal?.throwIfAborted(); return checkAgent(agent) },
})
root.provide('skills', {
  registerProvider(factory) {
    const provider = factory({ invalidate() { skills.clear() } })
    return register(providers, provider)
  },
  async list() { return [...skills.values()].map(s => s.candidate) },
  async get(name, options = {}) {
    const item = skills.get(name)
    if (item) return item.provider.get(item.candidate, { signal: options.signal })
  },
})

function register(table, item) {
  if (ready || !item?.name || table.has(item.name)) throw Error('Invalid or duplicate plugin registration')
  table.set(item.name, item)
  return () => table.delete(item.name)
}

root.provide('tools', {
  get(name) { return tools.get(name) },
  getAll() { return [...tools.values()] },
  register(tool) {
    if (typeof tool.execute !== 'function' || !/^[\w-]{1,64}$/.test(tool.name) || tool.name.startsWith('mcp__'))
      throw Error('Unsupported plugin tool')
    return register(tools, tool)
  },
})
root.provide('systemPrompt', {
  getSectionOrder() { return 0 },
  section(section) {
    if (typeof section.text !== 'string' || section.complete) throw Error('Only additive static prompt sections are supported')
    return register(sections, section)
  },
})

// A tree shares one runtime, so callbacks, receivers and Cordis lifetime tracking
// remain native. Separate packages only receive a bounded method interface.
async function mountTree(bundle, overrides) {
  const inherited = new Set(Object.getOwnPropertySymbols(root.reflect.store))
  const labels = new Map()
  const mounted = []
  const configured = new Set(Object.keys(overrides))
  function walk(parent, rows) {
    for (const row of rows) {
      let ctx = parent
      for (const [name, label] of Object.entries(row.isolate)) {
        if (label === true) ctx = ctx.isolate(name)
        else if (typeof label === 'string') {
          const key = JSON.stringify([name, label])
          if (!labels.has(key)) labels.set(key, Symbol(name))
          ctx = ctx.isolate(name, labels.get(key))
        } else throw Error('Invalid isolation label')
      }
      for (const [name, options] of Object.entries(row.intercept)) ctx = ctx.intercept(name, options)
      if (row.children) { walk(ctx, row.children); continue }
      const mod = bundle.modules[row.index]
      const plugin = typeof mod.apply === 'function' ? mod : mod.default
      let config = row.config
      if (configured.delete(row.path)) config = overrides[row.path]
      const entry = row.inject ? { name: plugin.name, Config: plugin.Config, inject: row.inject,
        apply: (child, cfg) => typeof plugin === 'function' ? plugin(child, cfg) : plugin.apply(child, cfg) } : plugin
      mounted.push({ path:row.path, fiber:ctx.plugin(entry, config) })
    }
  }
  walk(root, bundle.tree)
  if (configured.size) throw Error('Unknown preset row: ' + [...configured].join(', '))
  // A late provider can activate an earlier row, including another provider.
  for (let pass = 0; pass <= mounted.length; pass++) {
    await Promise.all(mounted.map(item => item.fiber.await()))
    if (mounted.every(item => item.fiber.state === 2)) {
      // Match the original preset registry's post-mount service audit, including
      // providers created by nested plugins rather than explicit entry rows.
      for (const key of Object.getOwnPropertySymbols(root.reflect.store)) {
        const impl = root.reflect.store[key]
        if (!inherited.has(key) && root[Context.isolate][impl.name] === key)
          throw Error('Preset service requires isolate: ' + impl.name)
      }
      return
    }
  }
  throw Error('Missing or cyclic dependency: ' + mounted.filter(x => x.fiber.state !== 2).map(x => x.path).join(', '))
}

async function start(config, available, composition) {
  if (Number(process.versions.node.split('.')[0]) < 25 || !process.permission ||
      process.permission.has('child') || process.permission.has('net')) throw Error('Requires Node 25+ with permissions')
  const mod = await import(pathToFileURL(process.argv[2]).href)
  const dependencies = []
  const services = Object.create(null)
  if (composition) {
    await mountTree(mod, config)
  } else {
    const plugin = typeof mod.apply === 'function' ? mod : mod.default
    if (typeof plugin !== 'function' && typeof plugin?.apply !== 'function') throw Error('Missing Cordis apply entry')
    const inject = plugin.inject ?? []
    const required = Array.isArray(inject) ? inject : Object.keys(inject).filter(k => inject[k]?.required !== false)
    for (const name of required) {
      if (['tools', 'systemPrompt', 'workingDirectory', 'agents', 'skills'].includes(name)) continue
      if (!Object.hasOwn(available, name)) throw Error('Unsupported Host service: ' + name)
      dependencies.push(name)
      root.provide(name, channel.remote(name, available[name]))
    }
    await channel.bind(dependencies)
    const fiber = root.plugin(plugin, config)
    await fiber
    for (const { name, value } of fiber.provisions) {
      const methods = channel.methods(value)
      if (!methods.length) throw Error('Expected an object service with callable methods: ' + name)
      services[name] = methods
      exportsByName.set(name, { value, methods })
    }
  }
  for (const provider of providers.values()) {
    const { candidates } = await provider.list({ signal: new AbortController().signal })
    for (const candidate of candidates) {
      if (candidate.invocation?.modelInvocable !== true) continue
      if (!candidate.name || skills.has(candidate.name)) throw Error('Invalid or duplicate skill')
      skills.set(candidate.name, { candidate, provider })
    }
  }
  if (!tools.size && !sections.size && !exportsByName.size && !skills.size)
    throw Error('No supported tool, service, skill or prompt contribution')
  await channel.settle()
  ready = true
  return {
    services, dependencies,
    skills: [...skills.values()].map(({ candidate: c }) => ({ name:c.name, description:c.description })),
    tools: Array.from(tools.values(), t => ({
      name: t.name, description: t.description, parameters: t.parameters, timeout: t.timeoutMs,
    })),
    sections: Array.from(sections.values()).sort((a,b) => a.order - b.order).map(s => s.text),
  }
}

async function invoke(msg) {
  if (msg.op === 'start') return start(msg.config, msg.available, msg.composition)
  if (msg.op === 'grant') return channel.grant(msg)
  if (msg.op === 'service') return channel.serve(msg, exportsByName)
  if (msg.op === 'callback') return channel.notify(msg)
  if (msg.op === 'skill') {
    const skill = await root.skills.get(msg.name, { signal: new AbortController().signal })
    if (!skill || typeof skill.content !== 'string') throw Error('Skill unavailable')
    return { name: msg.name, content: skill.content, provider: skill.provider }
  }
  const tool = tools.get(msg.name)
  if (!tool) throw Error('Tool unavailable')
  const controller = new AbortController()
  running.set(msg.token, controller)
  const activeAgent = Object.freeze({ id: msg.context.sessionId, session: Object.freeze({ id: msg.context.sessionId, cwd: msg.context.cwd }) })
  const scope = {agent:activeAgent, signal:controller.signal}
  let value, blocks
  try {
    const exec = { ...msg.context, agent: activeAgent, signal: controller.signal,
      definition: tool, name: msg.name, arguments: msg.args }
    const execution = calls.run(scope, () => root.waterfall('tools/execute', exec, async () => {
      const canonical = await tool.execute(msg.args, exec)
      const content = tool.output?.render?.(msg.args, canonical) ?? [
        { type: 'text', text: typeof canonical === 'string' ? canonical : JSON.stringify(canonical) },
      ]
      return { isError:false, value:canonical, content }
    }))
    const result = await Promise.race([execution, new Promise((_, reject) => {
      controller.signal.addEventListener('abort', () => reject(Error('Call cancelled')), {once:true})
    })])
    if (result?.isError) throw Error(result.error?.message || 'Tool rejected by plugin')
    if (!result || !Object.hasOwn(result, 'value')) throw Error('Plugin blocked execution')
    value = result.value
    blocks = result.content
  } finally { scope.agent = undefined; running.delete(msg.token) }
  if (blocks && !blocks.every(b => b.type === 'text' && typeof b.text === 'string')) throw Error('Unsupported result format')
  return { value, blocks }
}

function reply(obj) {
  const data = JSON.stringify(obj)
  if (Buffer.byteLength(data) > 1024 * 1024) throw Error('Oversized plugin response')
  write(data + '\n')
}
const input = createInterface({ input: process.stdin })
input.on('line', line => {
  const msg = JSON.parse(line)
  if (msg.op === 'response') return channel.response(msg)
  if (msg.op === 'disconnect') return void channel.disconnect(msg.peer)
  if (msg.op === 'cancel') return running.get(msg.token)?.abort()
  if (msg.op === 'stop') {
    input.close()
    return
  }
  const task = invoke(msg)
    .then(result => reply({ request:msg.request, result }))
    .catch(error => reply({ request:msg.request, error:String(error?.message ?? error).slice(0,500) }))
  tasks.add(task)
  task.finally(() => tasks.delete(task))
})
input.on('close', async () => {
  for (const controller of running.values()) controller.abort()
  channel.shutdown()
  await channel.disconnect()
  await Promise.allSettled(tasks)
  await root.fiber.dispose()
  process.exit(0)
})
