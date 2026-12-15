// Contract fixture for the optional wire capabilities absent in both pinned MCPs.
const frontend = require('node:module').createRequire(require('node:path').resolve(__dirname, '../../frontend/package.json'))
const path = frontend.resolve('@playwright/mcp')
frontend(path)
require.cache[path].exports = { createConnection: async () => ({
  close: async () => {},
  async connect(wire) {
    wire.onmessage = async ({ method, params, id }) => {
      if (!id) return
      let result
      if (method === 'initialize') result = { instructions: 'Literal {{cwd}} for this connection only.',
        capabilities: { resources: {} } }
      if (method === 'tools/list') result = { tools: [
        { name: 'browser_snapshot', description: 'test', inputSchema: { type: 'object', properties: {} } },
      ] }
      if (method === 'resources/list')
        result = params.cursor === 'page-2' ? { resources: [{ uri: 'test://two' }] }
          : { resources: [{ uri: 'test://one' }], nextCursor: 'page-2' }
      if (method === 'resources/templates/list')
        result = { resourceTemplates: [{ uriTemplate: 'test://{id}' }] }
      if (method === 'resources/read') {
        if (params.uri === 'test://slow') await new Promise(resolve => setTimeout(resolve, 15000))
        result = { contents: [{ uri: params.uri, blob: 'Zml4dHVyZQ==' }, { text: '界'.repeat(6000) }] }
      }
      await wire.send({ id, result })
    }
  },
}) }
require('../../frontend/scripts/browser-use.cjs')
