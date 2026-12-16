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

function register(table, item) {
  if (ready || !item?.name || table.has(item.name)) throw Error('Invalid or duplicate plugin registration')
  table.set(item.name, item)
  return () => table.delete(item.name)
}

root.provide('tools', {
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

async function start(config) {
  if (Number(process.versions.node.split('.')[0]) < 25 || !process.permission ||
      process.permission.has('child') || process.permission.has('net')) throw Error('Requires Node 25+ with permissions')
  const mod = await import(pathToFileURL(process.argv[2]).href)
  const plugin = typeof mod.apply === 'function' ? mod : mod.default
  if (typeof plugin !== 'function' && typeof plugin?.apply !== 'function') throw Error('Missing Cordis apply entry')
  const inject = plugin.inject ?? []
  const required = Array.isArray(inject) ? inject : Object.keys(inject).filter(k => inject[k]?.required !== false)
  for (const service of required) {
    if (!['tools', 'systemPrompt'].includes(service)) throw Error('Unsupported Host service: ' + service)
  }
  await root.plugin(plugin, config)
  if (!tools.size && !sections.size) throw Error('No supported tool or prompt contribution')
  ready = true
  return {
    tools: Array.from(tools.values(), t => ({
      name: t.name, description: t.description, parameters: t.parameters, timeout: t.timeoutMs,
    })),
    sections: Array.from(sections.values()).sort((a,b) => a.order - b.order).map(s => s.text),
  }
}

async function invoke(msg) {
  if (msg.op === 'start') return start(msg.config)
  const tool = tools.get(msg.name)
  if (!tool) throw Error('Tool unavailable')
  controller = new AbortController()
  const value = await tool.execute(msg.args, { ...msg.context, signal: controller.signal, name: msg.name, arguments: msg.args })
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
