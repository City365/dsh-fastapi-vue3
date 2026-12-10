// Capture the running GUI with Playwright so UI review is visual, not guessed.
//
// Usage: node scripts/shot.mjs [baseUrl] [outDir]
//
// Every request goes to the live server: `/context` and `/usage` are served by
// the backend, so the pressure bar and the usage panel show real numbers. Set
// `SHOT_SESSION` to a session id to capture that exact conversation, which is
// how a real compaction checkpoint gets onto screen.
import { chromium } from 'playwright'
import { mkdirSync } from 'node:fs'
import { resolve } from 'node:path'

const base = process.argv[2] ?? 'http://127.0.0.1:8770'
const outDir = resolve(process.argv[3] ?? 'shots')
const wantedSession = process.env.SHOT_SESSION ?? ''
mkdirSync(outDir, { recursive: true })

const browser = await chromium.launch()
const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 })

const errors = []
page.on('console', (message) => {
  if (message.type() === 'error') errors.push(message.text())
})
page.on('pageerror', (error) => errors.push(String(error)))

await page.goto(base, { waitUntil: 'networkidle' })
await page.waitForTimeout(1200)
await page.screenshot({ path: `${outDir}/01-shell.png`, fullPage: false })

/** Scroll the transcript column; the flow owns its own scrollport. */
async function scrollTranscript(to) {
  await page.evaluate((target) => {
    const el = document.querySelector('.flow__scroll')
    if (!el) return
    el.scrollTop = target === 'top' ? 0 : el.scrollHeight
  }, to)
  await page.waitForTimeout(600)
}

// Prefer the requested session, then one that ran tools, so the chat shots
// show tool rows rather than an empty transcript.
const rows = page.locator('[data-session-id]')
const count = await rows.count()
let picked = false
if (wantedSession) {
  const target = page.locator(`[data-session-id="${wantedSession}"]`)
  if (await target.count()) {
    await target.scrollIntoViewIfNeeded()
    await target.click()
    await page.waitForTimeout(2500)
    picked = true
  } else {
    console.log(`session ${wantedSession} is not in the sidebar list`)
  }
}
for (let index = 0; !picked && index < count; index += 1) {
  const row = rows.nth(index)
  const text = (await row.textContent()) ?? ''
  if (!text.includes('mock-echo')) continue
  await row.click()
  await page.waitForTimeout(2500)
  picked = true
}
if (!picked) {
  const first = rows.first()
  if (await first.count()) {
    await first.click()
    await page.waitForTimeout(2500)
  }
}

// 02: the top of the conversation — user row, turn header, first steps.
await scrollTranscript('top')
await page.screenshot({ path: `${outDir}/02-chat.png`, fullPage: false })

// 03: the tail — tool rows with their result chips and the composer.
await scrollTranscript('bottom')
await page.mouse.wheel(0, 4000)
await page.waitForTimeout(800)
await page.screenshot({ path: `${outDir}/03-chat-bottom.png`, fullPage: false })

// 04: usage tab of the right panel (four buckets, cost, per-turn table, savings).
await page.locator('.main__bar-actions .icon-btn').first().click().catch(() => {})
await page.waitForTimeout(600)
await page.locator('.aside__tab', { hasText: '用量' }).click().catch(() => {})
await page.waitForTimeout(700)
await page.screenshot({ path: `${outDir}/04-usage.png`, fullPage: false })

await page.click('text=设置').catch(() => {})
await page.waitForTimeout(1200)
await page.screenshot({ path: `${outDir}/04-settings.png`, fullPage: false })

console.log('shots written to', outDir)
if (errors.length) {
  console.log('console errors:')
  for (const error of errors.slice(0, 12)) console.log('  -', error)
} else {
  console.log('no console errors')
}
await browser.close()
