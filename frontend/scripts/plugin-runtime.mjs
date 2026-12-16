// One trusted local package per process. Cordis owns plugin activation and cleanup.
import { Context } from '@deepseek-ai/cordis'
import { createInterface } from 'node:readline'
import { pathToFileURL } from 'node:url'

const root = new Context()
const tools = new Map()
const sections = new Map()
const write = process.stdout.write.bind(process.stdout)
console.log = console.info = console.debug = console.error
let controller, current, ready = false
let activeAgent, sequence = 0
const pending = new Map()
const exportsByName = new Map()
const providers = new Map()
const skills = new Map()

function checkAgent(agent) {
  if (!activeAgent || agent !== activeAgent) throw Error('Agent outside current call')
  return activeAgent.session.cwd
}
root.provide('agents', {
  get(id) { return activeAgent?.id === id ? activeAgent : undefined },
  list() { return activeAgent ? [activeAgent] : [] },
})
root.provide('workingDirectory', {
  get(session) {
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

function serviceCall(service, method, args) {
  return new Promise((resolve, reject) => {
    const id = ++sequence
    reply({ rpc: { id, service, method, args } })
    pending.set(id, { resolve, reject })
  })
}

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

async function start(config, available) {
  if (Number(process.versions.node.split('.')[0]) < 25 || !process.permission ||
      process.permission.has('child') || process.permission.has('net')) throw Error('Requires Node 25+ with permissions')
  const mod = await import(pathToFileURL(process.argv[2]).href)
  const plugin = typeof mod.apply === 'function' ? mod : mod.default
  if (typeof plugin !== 'function' && typeof plugin?.apply !== 'function') throw Error('Missing Cordis apply entry')
  const inject = plugin.inject ?? []
  const required = Array.isArray(inject) ? inject : Object.keys(inject).filter(k => inject[k]?.required !== false)
  const dependencies = []
  for (const name of required) {
    if (['tools', 'systemPrompt', 'workingDirectory', 'agents', 'skills'].includes(name)) continue
    if (!Object.hasOwn(available, name)) throw Error('Unsupported Host service: ' + name)
    dependencies.push(name)
    root.provide(name, Object.fromEntries(available[name].map(method =>
      [method, (...args) => serviceCall(name, method, args)])))
  }
  const fiber = root.plugin(plugin, config)
  await fiber
  const services = Object.create(null)
  for (const { name, value } of fiber.provisions) {
    const methods = Object.keys(value).filter(key => typeof value[key] === 'function' && key !== 'then')
    if (!methods.length) throw Error('Expected an object service with callable methods: ' + name)
    services[name] = methods
    exportsByName.set(name, { value, methods })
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
  if (msg.op === 'start') return start(msg.config, msg.available)
  if (msg.op === 'service') {
    const item = exportsByName.get(msg.service)
    if (!item?.methods.includes(msg.method)) throw Error('Service method unavailable')
    return await item.value[msg.method](...msg.args) ?? null
  }
  if (msg.op === 'skill') {
    const skill = await root.skills.get(msg.name, { signal: new AbortController().signal })
    if (!skill || typeof skill.content !== 'string') throw Error('Skill unavailable')
    return { name: msg.name, content: skill.content, provider: skill.provider }
  }
  const tool = tools.get(msg.name)
  if (!tool) throw Error('Tool unavailable')
  controller = new AbortController()
  activeAgent = Object.freeze({ id: msg.context.sessionId, session: Object.freeze({ id: msg.context.sessionId, cwd: msg.context.cwd }) })
  let value
  try {
    value = await tool.execute(msg.args, { ...msg.context, agent: activeAgent, signal: controller.signal,
      name: msg.name, arguments: msg.args })
  } finally { activeAgent = undefined }
  const blocks = tool.output?.render?.(msg.args, value)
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
  if (msg.op === 'response') {
    const request = pending.get(msg.id)
    pending.delete(msg.id)
    if (msg.error) request?.reject(Error(msg.error))
    else request?.resolve(msg.value)
    return
  }
  if (msg.op === 'stop') {
    controller?.abort()
    input.close()
    return
  }
  current = invoke(msg).then(result => reply({ result }))
    .catch(error => reply({ error: String(error?.message ?? error).slice(0, 500) }))
})
input.on('close', async () => {
  controller?.abort()
  await current
  await root.fiber.dispose()
  process.exit(0)
})
