// Stagehand v4 native methods. A model belongs to the host, never the tool arguments.
const { z } = require('zod')
const pageId = z.string().min(1)
const page = { pageId: pageId.optional() }
const instruction = z.string().min(1)
const inputs = {
  navigate: z.strictObject({ ...page, url: z.url() }),
  tabs: z.strictObject({ action: z.enum(['list', 'new', 'select', 'close']), ...page, url: z.url().optional() }),
  screenshot: z.strictObject({ ...page, fullPage: z.boolean().optional() }),
  act: z.strictObject({ ...page, instruction }),
  observe: z.strictObject({ ...page, instruction }),
  extract: z.strictObject({ ...page, instruction, schema: z.record(z.string(), z.unknown()).optional() }),
}

function text(value) {
  return { content: [{ type: 'text', text: JSON.stringify(value) }] }
}

// Explicit opt-in via the SDK's ClientLLM callback. Never infer or inherit a chat key.
function deepSeek(model, key, status) {
  return { async generate(request) {
    status.failure = 'STAGEHAND_MODEL_INPUT'
    if (request.tools?.length) throw Error('Unsupported model tools')
    const messages = request.messages.map(({ role, content }) => ({
      role, content: [content].flat().map(block => {
        if (block.type !== 'text') throw Error('Text inference only')
        return block.text
      }).join('\n'),
    }))
    const structured = request.responseFormat?.type === 'json_schema'
    const format = structured ? '\nReturn a JSON object matching this JSON schema: ' +
      JSON.stringify(request.responseFormat.schema) : ''
    messages.unshift({ role: 'system', content: (request.systemPrompt || '') + format })
    status.failure = 'STAGEHAND_MODEL_CONNECTION'
    const reply = await fetch('https://api.deepseek.com/chat/completions', {
      method: 'POST', redirect: 'error', signal: AbortSignal.timeout(25000),
      headers: { Authorization: 'Bearer ' + key, 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, messages, thinking: { type: 'disabled' },
        ...(structured ? { response_format: { type: 'json_object' } } : {}) }),
    })
    if (!reply.ok) throw Error('Model returned ' + reply.status)
    status.failure = 'STAGEHAND_MODEL_OUTPUT'
    const answer = (await reply.json()).choices[0].message.content
    const generated = { role: 'assistant', content: { type: 'text', text: answer },
      outputFormat: structured ? 'json_schema' : 'text',
      ...(structured ? { structuredContent: JSON.parse(answer) } : {}) }
    status.failure = null
    return generated
  } }
}

async function initialize(endpoint) {
  const { Stagehand, localBrowser, StagehandClientCreateConfigSchema } = await import('@browserbasehq/stagehand')
  const modelName = process.env.DSH_STAGEHAND_MODEL
  const apiKey = process.env.DSH_STAGEHAND_MODEL_API_KEY
  const status = {}
  const model = modelName.startsWith('deepseek/') ? deepSeek(modelName.slice(9), apiKey, status)
    : { modelName, apiKey }
  StagehandClientCreateConfigSchema.parse({ model })
  const catalog = Object.entries(inputs).map(([method, schema]) => ({
    name: 'stagehand_' + method, inputSchema: z.toJSONSchema(schema),
    description: 'Stagehand ' + method + '. Use stagehand_tabs to find pageId. Verify results after acting.',
  }))
  if (!endpoint) return { catalog, close: async () => {} }
  const browser = await localBrowser.connect({ cdpUrl: endpoint })
  const sdk = await Stagehand.create({ browser, model, logging: { level: 'off' } })
  const ctx = browser.context
  async function select(id) {
    const selected = id ? (await ctx.pages()).find(p => p.pageId === id) : await ctx.activePage()
    if (!selected) throw Error('Unknown page')
    return selected
  }
  async function execute(name, raw) {
    const method = name.slice('stagehand_'.length)
    const parsed = inputs[method].safeParse(raw)
    if (!parsed.success) return { error: 'INVALID_ARGS' }
    const args = parsed.data
    if (method === 'tabs') {
      if (['select', 'close'].includes(args.action) !== !!args.pageId ||
          (args.url && args.action !== 'new')) return { error: 'INVALID_ARGS' }
      if (args.action === 'new') await ctx.newPage(args.url)
      if (args.action === 'select') await ctx.setActivePage(await select(args.pageId))
      if (args.action === 'close') await (await select(args.pageId)).close()
      const active = await ctx.activePage()
      return text({ tabs: await Promise.all((await ctx.pages()).map(async p => ({
        pageId: p.pageId, title: await p.title(), url: await p.url(), active: p.pageId === active?.pageId,
      }))) })
    }
    const page = await select(args.pageId)
    const options = { page, timeout: 30000 }
    switch (method) {
      case 'navigate':
        await page.goto(args.url, { timeout: 15000 })
        return text({ pageId: page.pageId, title: await page.title(), url: await page.url() })
      case 'screenshot': {
        const bytes = await page.screenshot({ type: 'png', fullPage: args.fullPage ?? false })
        return { content: [{ type: 'image', mimeType: 'image/png', data: Buffer.from(bytes).toString('base64') }] }
      }
      case 'observe': return text(await sdk.observe(args.instruction, options))
      case 'act': {
        await require('./browser-context.cjs').prepareExistingTab(page.pageId)
        const result = await sdk.act(args.instruction, options)
        if (!result.data.success) return { isError: true, ...text('STAGEHAND_ACT_FAILED') }
        return text(result)
      }
      case 'extract':
        return text(await (args.schema ? sdk.extract(args.instruction, z.fromJSONSchema(args.schema), options)
          : sdk.extract(args.instruction, options)))
    }
  }
  return {
    catalog, close: () => sdk.close(),
    async execute(name, args) {
      status.failure = null
      try { return await execute(name, args) }
      catch (error) {
        if (error.message === 'Unknown page') return { error: 'STAGEHAND_TAB_NOT_FOUND' }
        // The extension might already have dispatched a click. Never replay it.
        const timeout = /timeout|timed out|deadline/i.test(error.message)
        return { error: status.failure || (timeout ? 'STAGEHAND_TIMEOUT' : 'STAGEHAND_OPERATION_FAILED'),
          fatal: timeout }
      }
    },
  }
}
module.exports = { initialize }
