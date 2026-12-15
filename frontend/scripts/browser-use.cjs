// Private transport for one live agent. Only the host can choose origins and Chromium.
const mcp = require('./browser-mcp.cjs')
const life = require('./browser-context.cjs')
const { createInterface } = require('node:readline')
const devtools = life.provider === 'chrome-devtools-mcp'
const native = life.provider === 'stagehand'
const catalogOnly = process.argv[2] === '--catalog'
let server, closing = false, stage, hello

const exposed = new Set([
  'navigate', 'navigate_back', 'snapshot', 'click', 'type', 'fill_form', 'press_key',
  'select_option', 'hover', 'drag', 'tabs', 'take_screenshot', 'wait_for', 'handle_dialog',
  'resize', 'close',
].map(name => 'browser_' + name))

if (devtools) {
  exposed.clear()
  for (const name of ['navigate_page', 'list_pages', 'select_page', 'new_page', 'close_page',
    'take_snapshot', 'take_screenshot', 'click', 'hover', 'fill', 'fill_form', 'press_key',
    'type_text', 'drag', 'handle_dialog', 'resize_page', 'wait_for']) exposed.add(name)
}

for (const name of mcp.debugNames(devtools, life.external)) exposed.add(name)

let serial = 0
const responses = new Map()
const transport = {
  async start() {}, async close() {},
  async send(message) {
    const complete = responses.get(message.id)
    if (!complete) return
    responses.delete(message.id)
    complete(message)
  },
}
async function rpc(method, params) {
  const id = ++serial
  const reply = await new Promise(resolve => {
    responses.set(id, resolve)
    transport.onmessage({ jsonrpc: '2.0', method, params, id })
  })
  if (reply.error) throw Error(reply.error.message)
  return reply.result
}
const send = reply => process.stdout.write(JSON.stringify(reply) + '\n')
async function dispose() {
  if (closing) return
  closing = true
  try {
    if (stage) await stage.close()
    if (server) await server.close()
  } finally { await life.dispose() }
}

async function initialize(endpoint) {
  if (native) {
    stage = await require('./browser-stagehand.cjs').initialize(endpoint)
    return stage.catalog
  }
  if (devtools) {
    const { McpServer } = await import('chrome-devtools-mcp')
    server = await McpServer.from({ wsEndpoint: endpoint, usageStatistics: false, performanceCrux: false,
      categoryNetwork: true, categoryPerformance: true, categoryInput: true, categoryNavigation: true, categoryEmulation: true, categoryDebugging: true })
  } else {
    server = await require('@playwright/mcp').createConnection({
      snapshot: { mode: 'none' }, imageResponses: 'allow', outputDir: life.outputDir,
      saveSession: false, allowUnrestrictedFileAccess: false,
      timeouts: { action: 7000, navigation: 15000 },
    }, life.context)
  }
  await server.connect(transport)
  hello = await rpc('initialize', { protocolVersion: '2025-06-18', capabilities: {},
    clientInfo: { name: 'dsh-fastapi', version: '1' } })
  transport.onmessage({ jsonrpc: '2.0', method: 'notifications/initialized' })
  const catalog = (await rpc('tools/list', {})).tools.filter(t => exposed.has(t.name))
  const instructions = hello.instructions?.trim()
  if (instructions && Buffer.byteLength('### MCP server: ' + life.provider + '\n\n' + instructions) > 32768)
    throw Error('MCP_INSTRUCTIONS_TOO_LARGE')
  for (const t of catalog) mcp.restrict(t)
  return catalog
}

async function execute(name, args, catalog) {
  if (!native && mcp.methods.has(name)) {
    life.checkPages()
    const value = await mcp.resource(name, args, hello.capabilities, rpc)
    life.checkPages()
    return value
  }
  const tool = catalog.find(t => t.name === name)
  if (!tool || !args || typeof args !== 'object' ||
      Object.keys(args).some(k => !Object.hasOwn(tool.inputSchema.properties, k)) ||
      ('url' in args && !life.allowed(args.url))) return { error: 'BROWSER_DENIED' }
  if (name === 'browser_close')
    return { content: [{ type: 'text', text: 'Disconnecting browser.' }] }
  life.checkPages()
  const result = native ? await stage.execute(name, args) : mcp.project(name,
    await rpc('tools/call', { name, arguments: mcp.parameters(name, args) }), life.allowed)
  life.checkPages()
  if (result.error) return result
  return { content: result.content, isError: !!result.isError }
}

// Bind EOF before startup so a cancelled launch cannot accept a queued action.
async function main() {
  if (catalogOnly) {
    const tools = await initialize()
    send({tools, instructions: hello?.instructions, resources: !!hello?.capabilities?.resources})
    await dispose()
    return
  }
  const lines = createInterface({ input: process.stdin })
  lines.on('close', () => { void dispose().then(() => process.exit(0), () => process.exit(1)) })
  let catalog
  for await (const line of lines) {
    if (closing) break
    const { name, args } = JSON.parse(line)
    const first = !catalog
    catalog ??= await initialize(await life.open())
    if (closing) break
    const reply = await execute(name, args, catalog)
    if (first && hello?.instructions) reply.instructions = hello.instructions
    if (!closing) send(reply)
  }
}
main().catch(async () => {
  send({ error: 'BROWSER_PROVIDER_FAILURE', fatal: true })
  await dispose().catch(() => {})
  process.exitCode = 1
})
