// A dedicated, externally owned Chromium. The harness must only disconnect.
const { createRequire } = require('node:module')
const resolveFrontend = createRequire(require('node:path').resolve(__dirname, '../../frontend/package.json'))
const { chromium } = createRequire(resolveFrontend.resolve('@playwright/mcp'))('playwright')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const { extensionOrigin, dispose } = require('../../frontend/scripts/browser-context.cjs')

async function testBrowser() {
  const [profile, origin] = process.argv.slice(2)
  const ctx = await chromium.launchPersistentContext(profile, {
    executablePath: process.env.DSH_BROWSER_EXECUTABLE,
    chromiumSandbox: true, headless: true, ignoreDefaultArgs: ['--disable-extensions'],
    args: ['--remote-debugging-port=0', '--enable-unsafe-extension-debugging',
      '--remote-allow-origins=' + extensionOrigin()],
    env: Object.fromEntries(Object.entries(process.env).filter(([k]) =>
      ['SYSTEMROOT', 'SYSTEMDRIVE', 'TEMP', 'TMP', 'LOCALAPPDATA', 'HOME', 'USERPROFILE'].includes(k.toUpperCase()))),
  })
  try {
    await ctx.addCookies([{ name: 'fixture', value: 'test-user', url: origin, httpOnly: true }])
    const page = ctx.pages()[0]
    await page.goto(origin + '/account')
    const [port] = readFileSync(join(profile, 'DevToolsActivePort'), 'utf8').split('\n')
    console.log('http://127.0.0.1:' + port.trim())
    for await (const data of process.stdin) {
      if (data.toString().trim() === 'quit') break
      console.log(JSON.stringify({ open: !page.isClosed(), count: ctx.pages().length,
        signedIn: (await ctx.cookies(origin)).some(c => c.name === 'fixture' && c.value === 'test-user') }))
    }
  } finally {
    await ctx.close()
    await dispose()
  }
}
testBrowser().catch(error => { console.error(error); process.exit(1) })
