const { chromium } = require('node:module').createRequire(require.resolve('@playwright/mcp'))('playwright')
const { mkdtempSync, rmSync, readFileSync } = require('node:fs')
const { tmpdir } = require('node:os')
const { join } = require('node:path')

const provider = process.env.DSH_BROWSER_PROVIDER || 'playwright-mcp'
const external = process.env.DSH_BROWSER_ENDPOINT
const origins = new Set(JSON.parse(process.env.DSH_BROWSER_ORIGINS || '[]'))
const outputDir = mkdtempSync(join(tmpdir(), 'dsh-browser-'))
let browser, context, closing = false, endpoint
function allowed(url) {
  try {
    const u = new URL(url)
    return ['https:', 'http:'].includes(u.protocol) && !u.username && !u.password && origins.has(u.origin)
  } catch { return false }
}

async function discover(raw) {
  const u = new URL(raw)
  if (u.protocol === 'ws:') return raw
  const reply = await fetch(new URL('/json/version', u), {
    redirect: 'error', signal: AbortSignal.timeout(5000),
  })
  const ws = new URL((await reply.json()).webSocketDebuggerUrl)
  if (ws.protocol !== 'ws:' || ws.host !== u.host || ws.username || ws.password ||
      !/^\/devtools\/browser\/[a-zA-Z0-9-]+$/.test(ws.pathname) || ws.search || ws.hash)
    throw Error('Invalid local debugging server')
  return ws.href
}

function checkPages() {
  if (closing || !browser.isConnected() || browser.contexts().length !== 1 ||
      context.pages().some(p => p.url() !== 'about:blank' && !allowed(p.url())))
    throw Error('Use a dedicated browser containing only approved sites')
}

// Chromium derives unpacked extension IDs from the absolute path (including the
// trailing separator used by Stagehand). Only this extension can originate CDP.
function extensionOrigin() {
  const path = require('node:path')
  const { createHash } = require('node:crypto')
  const dir = require('node:fs').realpathSync(path.join(__dirname, '../node_modules/@browserbasehq/stagehand/dist/extension'))
  const encoding = process.platform === 'win32' ? 'utf16le' : 'utf8'
  const id = createHash('sha256').update(dir + path.sep, encoding).digest('hex').slice(0, 32)
    .replace(/./g, digit => 'abcdefghijklmnop'[parseInt(digit, 16)])
  return 'chrome-extension://' + id
}

async function open() {
  if (external) {
    endpoint = await discover(external)
    browser = await chromium.connectOverCDP(endpoint, { timeout: 10000, noDefaults: true })
    context = browser.contexts()[0]
  } else {
    const profile = join(outputDir, 'profile')
    const sdk = provider === 'stagehand'
    // Never copy the model credential or the host environment into Chromium.
    const env = Object.fromEntries(Object.entries(process.env).filter(([k]) => !k.startsWith('DSH_')))
    const launch = {
      executablePath: process.env.DSH_BROWSER_EXECUTABLE || undefined,
      chromiumSandbox: true, headless: true, env, channel: 'chromium',
      ignoreDefaultArgs: sdk ? ['--disable-extensions'] : [],
      args: ['--disable-background-networking',
        ...(sdk ? ['--enable-unsafe-extension-debugging', '--remote-allow-origins=' + extensionOrigin()] : ['--disable-extensions'])],
    }
    const settings = { acceptDownloads: false, serviceWorkers: 'block', permissions: [] }
    if (provider === 'playwright-mcp') {
      browser = await chromium.launch(launch)
      context = await browser.newContext(settings)
    } else {
      launch.args.push('--remote-debugging-port=0')
      context = await chromium.launchPersistentContext(profile, { ...launch, ...settings })
      browser = context.browser()
      const [port, path] = readFileSync(join(profile, 'DevToolsActivePort'), 'utf8').trim().split(/\r?\n/)
      endpoint = 'ws://127.0.0.1:' + port + path
    }
  }
  checkPages()
  await context.routeWebSocket('**/*', socket => socket.close())
  await context.route('**/*', async route => {
    try {
      if (closing || !allowed(route.request().url())) return await route.abort('blockedbyclient')
      const response = await route.fetch({ maxRedirects: 0, timeout: 15000 })
      try {
        if (response.status() >= 300 && response.status() < 400 && response.headers().location)
          return await route.abort('blockedbyclient')
        await route.fulfill({ response })
      } finally { await response.dispose() }
    } catch { await route.abort().catch(() => {}) }
  })
  return endpoint
}

async function dispose() {
  closing = true
  // Playwright's connectOverCDP closes only its transport, never the external process.
  if (browser) await browser.close()
  rmSync(outputDir, { recursive: true, force: true, maxRetries: 4 })
}

// An extension installed after document_start has no isolated locator world
// in already-loaded tabs. Ask only the pinned Stagehand extension to install
// its own packaged content script. Never reload a signed-in page or a POST.
async function prepareExistingTab(pageId) {
  if (!external) return
  checkPages()
  const worker = context.serviceWorkers().find(w => w.url() === extensionOrigin() + '/service-worker.js')
  if (!worker) throw Error('Stagehand runtime not found')
  await worker.evaluate(async ({ id, origins }) => {
    const target = (await chrome.debugger.getTargets()).find(t => t.id === id && t.type === 'page')
    if (!target?.tabId || !origins.includes(new URL(target.url).origin))
      throw Error('Invalid tab')
    const tab = { tabId: target.tabId }
    const [state] = await chrome.scripting.executeScript({
      target: tab, world: 'ISOLATED', func: () => !!globalThis.__stagehandLocatorScripts,
    })
    if (!state.result)
      await chrome.scripting.executeScript({ target: tab, world: 'ISOLATED', files: ['content-script.js'] })
  }, { id: pageId, origins: [...origins] })
}

module.exports = { prepareExistingTab, provider, external, outputDir, allowed, open, checkPages, dispose,
  extensionOrigin, context: async () => context }
