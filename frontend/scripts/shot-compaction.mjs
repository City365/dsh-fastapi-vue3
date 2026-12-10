// Capture the compaction card in a real browser while the backend cannot yet
// produce a compaction transaction (POST /compact and the /context,/usage routes
// are still landing). Playwright intercepts the snapshot endpoint and serves a
// contract-shaped fixture, so the screenshots show the actual components with
// docs/05 §4-§5 data — not a mockup.
//
// Usage: node scripts/shot-compaction.mjs [outDir]
import { chromium } from 'playwright'
import { mkdirSync, readFileSync } from 'node:fs'
import { resolve } from 'node:path'

const outDir = resolve(process.argv[2] ?? 'shots')
mkdirSync(outDir, { recursive: true })

const read = (name) => {
  const raw = readFileSync(new URL(`./fixtures/${name}`, import.meta.url), 'utf8')
  return JSON.parse(raw.charCodeAt(0) === 0xfeff ? raw.slice(1) : raw)
}
const { events } = read('compaction-events.json')
const context = read('context-report.json')
const usage = read('usage-report.json')

const sessionId = 'cmp-demo'
const now = Date.now()
const snapshot = {
  header: { version: 4, id: sessionId, createdAt: now - 60000, cwd: 'D:\\notebook\\AIGC\\dsh-fastapi-vue3', title: '压缩卡片演示' },
  events,
  messages: [],
  status: { turn: 1, step: 2, state: 'idle' },
  model: { provider: 'deepseek', model: 'deepseek-chat' },
}
const summary = {
  id: sessionId,
  title: '压缩卡片演示',
  createdAt: now - 60000,
  updatedAt: now,
  cwd: 'D:\\notebook\\AIGC\\dsh-fastapi-vue3',
  turnCount: 1,
  eventCount: events.length,
  model: 'deepseek-chat',
  origin: null,
}

const browser = await chromium.launch()
const errors = []

async function capture(colorScheme, suffix) {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme })
  page.on('pageerror', (error) => errors.push(String(error)))
  page.on('console', (message) => {
    if (message.type() === 'error') errors.push(message.text())
  })

  // The real socket would answer `session not found` for a fixture-only id and
  // paint an error banner; a stub that never opens keeps the capture honest
  // about the transcript while avoiding a frame-level error unrelated to it.
  await page.addInitScript(() => {
    class StubSocket {
      readyState = 0
      constructor(url) {
        this.url = url
      }
      addEventListener() {}
      removeEventListener() {}
      send() {}
      close() {}
    }
    window.WebSocket = StubSocket
  })

  await page.route('**/api/**', async (route) => {
    const url = new URL(route.request().url())
    const path = url.pathname
    const json = (body, status = 200) =>
      route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })

    if (path === '/api/sessions' || path.endsWith('/sessions')) return json({ sessions: [summary] })
    if (path.endsWith('/context')) return json(context)
    if (path.endsWith('/usage')) return json(usage)
    if (path.endsWith('/settings')) return json({ provider: 'deepseek', model: 'deepseek-chat', cwd: summary.cwd })
    if (path.endsWith('/catalog')) return json({ providers: [{ id: 'deepseek', name: 'DeepSeek' }], models: [{ provider: 'deepseek', id: 'deepseek-chat', name: 'DeepSeek Chat' }], tools: [] })
    if (path.endsWith('/stream')) return route.abort()
    if (path.includes('/api/sessions/')) return json(snapshot)
    return json({ ok: true })
  })

  await page.goto('http://127.0.0.1:8770', { waitUntil: 'domcontentloaded' })
  await page.waitForTimeout(1200)
  await page.locator(`[data-session-id="${sessionId}"]`).click()
  await page.waitForTimeout(1500)
  await page.evaluate(() => {
    const el = document.querySelector('.flow__scroll')
    if (el) el.scrollTop = 0
  })
  await page.waitForTimeout(400)
  await page.screenshot({ path: `${outDir}/05-compaction-collapsed${suffix}.png` })

  const head = page.locator('.compaction__head').first()
  if (await head.count()) {
    await head.click()
    await page.waitForTimeout(500)
    await page.evaluate(() => {
      const el = document.querySelector('.flow__scroll')
      if (el) el.scrollTop = 0
    })
    await page.waitForTimeout(300)
    await page.screenshot({ path: `${outDir}/06-compaction-expanded${suffix}.png` })
  } else {
    errors.push(`compaction card missing (${colorScheme})`)
  }
  await page.close()
}

await capture('light', '')
await capture('dark', '-dark')
await browser.close()
console.log('compaction shots written to', outDir)
console.log(errors.length ? errors.slice(0, 6) : 'no console errors')
