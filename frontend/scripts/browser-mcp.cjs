// The caller supplies the live connection, never a server endpoint from the model.
const methods = new Map([
  ['resources/list', 'resources'], ['resources/templates/list', 'resourceTemplates'],
  ['resources/read', 'contents'],
])
async function resource(method, args, capabilities, rpc) {
  const field = methods.get(method)
  const read = field === 'contents'
  const key = read ? 'uri' : 'cursor'
  if (!field || Object.keys(args).some(k => k !== key) ||
      ((read || key in args) && typeof args[key] !== 'string')) return { error: 'INVALID_ARGS' }
  if (!read && !capabilities?.resources) return { resource: { [field]: [] } }
  try {
    return { resource: await rpc(method, args) }
  } catch { return { error: 'MCP_RESOURCE_UNAVAILABLE' } }
}

const common = new Set(['list_console_messages', 'get_console_message', 'list_network_requests',
  'browser_console_messages', 'browser_network_requests'])
const launched = new Set(['performance_start_trace', 'performance_stop_trace',
  'performance_analyze_insight', 'emulate'])
function debugNames(devtools, external) {
  if (process.env.DSH_BROWSER_DEBUG_TOOLS !== '1') return []
  const names = [...common].filter(n => n.startsWith('browser_') !== devtools)
  if (devtools && !external) names.push(...launched)
  return names
}

function restrict(tool) {
  const props = tool.inputSchema.properties
  for (const key of ['filename', 'filePath', 'initScript', 'isolatedContext', 'filter',
    'includePreservedMessages', 'includePreservedRequests', 'serviceWorkerId', 'all',
    'geolocation', 'userAgent', 'extraHttpHeaders', 'viewport']) delete props[key]
  if (tool.name === 'emulate') {
    for (const key in props)
      if (!['cpuThrottlingRate', 'networkConditions', 'colorScheme'].includes(key)) delete props[key]
  }
  if (tool.name === 'performance_start_trace') {
    delete props.reload
    tool.description = 'Start a trace on this page without reloading. Stop manually if autoStop is false.'
  }
  if (props.pageSize) props.pageSize.maximum = 50
}

function parameters(name, args) {
  if (name === 'performance_start_trace') return { ...args, reload: false }
  if (name === 'list_console_messages' || name === 'list_network_requests')
    return { ...args, pageSize: Math.min(50, args.pageSize ?? 20) }
  return args
}

// Keep diagnostics out of the canonical value as well as the UI when redacted.
// Arbitrary application log messages cannot be guaranteed free of secrets.
function project(name, result, allowed) {
  if (!common.has(name) && !launched.has(name)) return result
  let text = result.content.filter(c => c.type === 'text').map(c => c.text).join('\n')
    .replace(/(?:https?|wss?):\/\/[^\s<>"']+/gi, s => {
      if (!allowed(s)) return '[outside scope]'
      const url = new URL(s)
      return url.origin + url.pathname
    })
    .replace(/^.*(?:authorization|set-cookie|cookie|password|passwd|secret|api[_-]?key|token|bearer\s|data:\S+;base64|sk-[\w-]{10,}).*$/gim, '[redacted]')
    .replace(/[A-Za-z0-9+/=_-]{128,}/g, '[opaque data]')
  // A console argument may put the label and value on separate lines.
  if (name === 'get_console_message' && text.includes('[redacted]')) text = '[redacted]'
  const bytes = Buffer.from(text)
  const summary = bytes.length <= 8192 ? text :
    bytes.subarray(0, 8100).toString('utf8') + '\n[truncated from ' + bytes.length + ' bytes; narrow the query]'
  return { content: [{ type: 'text', text: summary }], isError: !!result.isError }
}
module.exports = { methods, resource, debugNames, restrict, parameters, project }
