// Private transport for one live agent. Only the host can choose origins and Chromium.
const { createConnection } = require('@playwright/mcp')
const { chromium } = require('node:module').createRequire(require.resolve('@playwright/mcp'))('playwright')
const { createInterface } = require('node:readline')
const { mkdtempSync, rmSync } = require('node:fs')
const { tmpdir } = require('node:os')
const { join } = require('node:path')

const exposed = new Set([
  'navigate', 'navigate_back', 'snapshot', 'click', 'type', 'fill_form', 'press_key',
  'select_option', 'hover', 'drag', 'tabs', 'take_screenshot', 'wait_for', 'handle_dialog',
  'resize', 'close',
].map(name => 'browser_' + name))
const origins = new Set(JSON.parse(process.env.DSH_BROWSER_ORIGINS || '[]'))
const outputDir = mkdtempSync(join(tmpdir(), 'dsh-browser-'))
let browser, context, closing = false, server
function allowed(url) {
  try {
    const u = new URL(url)
    return ['https:', 'http:'].includes(u.protocol) && !u.username && !u.password && origins.has(u.origin)
  } catch { return false }
}

async function openContext() {
  if (context) return context
  browser = await chromium.launch({
    headless: true, executablePath: process.env.DSH_BROWSER_EXECUTABLE || undefined,
    chromiumSandbox: true,
    args: ['--disable-background-networking', '--disable-extensions'],
  })
  if (closing) {
    await browser.close()
    throw Error('CLOSED')
  }
  context = await browser.newContext({ acceptDownloads: false, serviceWorkers: 'block', permissions: [] })
  await context.routeWebSocket('**/*', socket => socket.close())
  await context.route('**/*', async route => {
    try {
      if (!allowed(route.request().url())) return await route.abort('blockedbyclient')
      // Playwright routing observes only the first URL in a redirect chain.
      const response = await route.fetch({ maxRedirects: 0, timeout: 15000 })
      try {
        if (response.status() >= 300 && response.status() < 400 && response.headers().location)
          return await route.abort('blockedbyclient')
        await route.fulfill({ response })
      } finally { await response.dispose() }
    } catch { await route.abort().catch(() => {}) }
  })
  return context
}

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
  if (browser) await browser.close().catch(() => {})
  if (server) await server.close().catch(() => {})
  rmSync(outputDir, { recursive: true, force: true, maxRetries: 3 })
}
async function main() {
  server = await createConnection({
    snapshot: { mode: 'none' }, imageResponses: 'allow', outputDir, saveSession: false, allowUnrestrictedFileAccess: false,
    timeouts: { action: 7000, navigation: 15000 },
  }, openContext)
  await server.connect(transport)
  await rpc('initialize', { protocolVersion: '2025-06-18', capabilities: {},
    clientInfo: { name: 'dsh-fastapi', version: '1' } })
  transport.onmessage({ jsonrpc: '2.0', method: 'notifications/initialized' })
  const catalog = (await rpc('tools/list', {})).tools.filter(t => exposed.has(t.name))
  for (const t of catalog) delete t.inputSchema.properties?.filename
  if (process.argv[2] === '--catalog') {
    send(catalog)
    await dispose()
    return
  }
  const lines = createInterface({ input: process.stdin })
  // A pending wait_for can keep the event loop alive long after EOF.
  lines.on('close', () => { void dispose().finally(() => process.exit(0)) })
  for await (const line of lines) {
    if (closing) break
    const { name, args } = JSON.parse(line)
    if (!exposed.has(name) || 'filename' in args || ('url' in args && !allowed(args.url))) {
      send({ error: 'BROWSER_DENIED' })
      continue
    }
    const result = await rpc('tools/call', { name, arguments: args })
    if (!closing) send({ content: result.content, isError: !!result.isError })
  }
}
main().catch(async () => {
  send({ error: 'BROWSER_PROVIDER_FAILURE' })
  await dispose()
  process.exitCode = 1
})
