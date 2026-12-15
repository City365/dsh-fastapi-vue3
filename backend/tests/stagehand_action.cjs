// Exercise real Stagehand and its bundled extension, substituting only the
// model HTTP response. The element ID must come from this live test page.
const fetchLocal = globalThis.fetch
globalThis.fetch = async (url, init) => {
  if (String(url).startsWith('http://127.0.0.1:')) return fetchLocal(url, init)
  if (String(url) !== 'https://api.deepseek.com/chat/completions') throw Error('Unexpected request')
  const tree = JSON.parse(init.body).messages.at(-1).content
  const match = tree.match(/\[(\d+-\d+)\][^\n]*button[^\n]*Submit/i)
  if (!match) throw Error('Submit button missing')
  const content = JSON.stringify({ action: {
    elementId: match[1], method: 'click', description: 'Submit', arguments: [],
  }, twoStep: false })
  return Response.json({ choices: [{ message: { content } }] })
}
require('../../frontend/scripts/browser-use.cjs')
