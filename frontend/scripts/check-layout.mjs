// 响应式布局回归检查：三列轨道永不超过视口、工作台不被挤出窗口、
// 指南卡片不越界、壳内不出现横向滚动条。
//
// 用法：node scripts/check-layout.mjs [baseUrl] [outDir]
// 需要先起后端（127.0.0.1:8770）与前端（127.0.0.1:5273）。
import { chromium } from 'playwright'
import { mkdirSync } from 'node:fs'
import { resolve } from 'node:path'

const base = process.argv[2] ?? process.env.LAYOUT_BASE ?? 'http://127.0.0.1:5273'
const outDir = resolve(process.argv[3] ?? 'shots/layout-check')
mkdirSync(outDir, { recursive: true })

// 每种宽度都打开右侧工作台；left/right 是 localStorage 里记忆的列宽偏好。
const CASES = [
  { name: 'w1920-right960', width: 1920, height: 1000, left: 420, right: 960 },
  { name: 'w1500-right960', width: 1500, height: 900, left: 334, right: 960 },
  { name: 'w1500-default', width: 1500, height: 900, left: 280, right: 460 },
  { name: 'w1280-default', width: 1280, height: 860, left: 280, right: 460 },
  { name: 'w1100-default', width: 1100, height: 800, left: 280, right: 460 },
  { name: 'w1000-default', width: 1000, height: 780, left: 280, right: 460 },
  { name: 'w900-narrow-dock', width: 900, height: 760, left: 280, right: 460 },
  { name: 'w820-narrow-dock', width: 820, height: 740, left: 280, right: 460 },
  { name: 'w700-mobile', width: 700, height: 800, left: 280, right: 460 },
]

const browser = await chromium.launch()
const failures = []

for (const testCase of CASES) {
  const context = await browser.newContext({
    viewport: { width: testCase.width, height: testCase.height },
    deviceScaleFactor: 1,
  })
  await context.addInitScript(
    ([left, right]) => {
      window.localStorage.setItem('dsh.layout.leftWidth', String(left))
      window.localStorage.setItem('dsh.layout.rightWidth', String(right))
      window.localStorage.setItem('dsh.onboarding.done', '1')
    },
    [testCase.left, testCase.right],
  )
  const page = await context.newPage()
  await page.goto(base, { waitUntil: 'networkidle' })
  await page.waitForTimeout(900)
  await page.keyboard.press('Control+j')
  await page.waitForTimeout(700)

  const metrics = await page.evaluate(() => {
    const box = (selector) => {
      const el = document.querySelector(selector)
      if (!el) return null
      const b = el.getBoundingClientRect()
      return { left: Math.round(b.left), right: Math.round(b.right), width: Math.round(b.width) }
    }
    const shell = document.querySelector('.shell')
    const cards = [...document.querySelectorAll('.dock-guide__card')].map((card) => {
      const b = card.getBoundingClientRect()
      return { left: Math.round(b.left), right: Math.round(b.right), width: Math.round(b.width) }
    })
    const hScrollbars = [...document.querySelectorAll('*')]
      .filter((el) => {
        const style = getComputedStyle(el)
        return /auto|scroll/.test(style.overflowX) && el.scrollWidth - el.clientWidth > 1
      })
      .map((el) => `${el.tagName.toLowerCase()}.${(el.className || '').toString().trim()}`)
    return {
      innerWidth: window.innerWidth,
      grid: getComputedStyle(shell).gridTemplateColumns,
      dock: box('.shell__dock'),
      cards,
      shellScrollWidth: shell.scrollWidth,
      docScrollWidth: document.documentElement.scrollWidth,
      hScrollbars,
    }
  })

  const problems = []
  const overflow = metrics.docScrollWidth - metrics.innerWidth
  if (overflow > 0) problems.push(`文档横向溢出 ${overflow}px`)
  if (metrics.dock && metrics.dock.right > metrics.innerWidth) {
    problems.push(`工作台右边缘越界 ${metrics.dock.right - metrics.innerWidth}px`)
  }
  const clipped = metrics.cards.filter((c) => c.right > metrics.innerWidth || c.left < 0)
  if (clipped.length > 0) problems.push(`${clipped.length} 张指南卡片越界`)
  if (metrics.hScrollbars.length > 0) {
    problems.push(`横向滚动条：${metrics.hScrollbars.join(', ')}`)
  }

  const tag = problems.length === 0 ? 'PASS' : 'FAIL'
  if (problems.length > 0) failures.push({ case: testCase.name, problems })
  console.log(
    `${tag} ${testCase.name}: grid=[${metrics.grid}] dock=${metrics.dock ? `${metrics.dock.left}..${metrics.dock.right}` : '—'} cards=${metrics.cards[0]?.width ?? 0}px ${problems.join(' / ')}`,
  )
  await page.screenshot({ path: `${outDir}/${testCase.name}.png` })
  await context.close()
}

await browser.close()

if (failures.length > 0) {
  console.error(`\n布局回归失败 ${failures.length} 例；截图见 ${outDir}`)
  process.exitCode = 1
} else {
  console.log(`\n全部通过；截图见 ${outDir}`)
}
