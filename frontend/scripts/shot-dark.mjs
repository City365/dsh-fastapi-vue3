// Every request goes to the live server: the compaction report endpoints answer
// real numbers, so the dark capture reviews the same data the light one does.
// Set `SHOT_SESSION` to capture one exact conversation.
import { chromium } from 'playwright'
import { mkdirSync } from 'node:fs'
const outDir = 'shots-dark'
const wantedSession = process.env.SHOT_SESSION ?? ''
mkdirSync(outDir, { recursive: true })
const browser = await chromium.launch()
const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: 'dark' })
const errors = []
page.on('pageerror', (e) => errors.push(String(e)))
page.on('console', (m) => { if (m.type() === 'error') errors.push(m.text()) })

await page.goto('http://127.0.0.1:8770', { waitUntil: 'networkidle' })
await page.waitForTimeout(1500)
await page.screenshot({ path: `${outDir}/01-shell-dark.png` })
if (wantedSession) {
  await page.locator(`[data-session-id="${wantedSession}"]`).first().click().catch(() => {})
} else {
  await page.locator('[data-session-id], .session-item, li button').first().click().catch(() => {})
}
await page.waitForTimeout(2500)
await page.screenshot({ path: `${outDir}/02-chat-dark.png` })
await page.mouse.wheel(0, 6000)
await page.waitForTimeout(900)
await page.screenshot({ path: `${outDir}/03-chat-dark-bottom.png` })
// Usage tab, so the panel's materials are reviewed in the dark theme too.
await page.locator('.main__bar-actions .icon-btn').first().click().catch(() => {})
await page.waitForTimeout(600)
await page.locator('.aside__tab', { hasText: '用量' }).click().catch(() => {})
await page.waitForTimeout(700)
await page.screenshot({ path: `${outDir}/04-usage-dark.png` })

console.log('dark shots ok', errors.length ? errors.slice(0, 5) : 'no errors')
await browser.close()
