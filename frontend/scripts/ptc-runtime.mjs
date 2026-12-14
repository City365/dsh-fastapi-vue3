// Trusted protocol adapter. Only the DSH sandboxed child evaluates programs.
import { createInterface } from 'node:readline'
import { Context } from '@deepseek-ai/cordis'
import { PtcImage, PtcInspectableValue } from '@deepseek-ai/dsh-ptc-runtime'
import { NodePtcRuntime } from '@deepseek-ai/dsh-ptc-runtime-node'
import SandboxPolicy from '@deepseek-ai/dsh-sandbox-policy'

const ctx = new Context()
const owner = {}
const pending = new Map()
const send = obj => process.stdout.write(JSON.stringify(obj) + '\n')
let active, controller, next = 0, initialized = false

async function start({mode, persist}) {
  for (const name of ['session-projection', 'fs-local', 'subprocess-local', 'sandbox-local']) {
    await ctx.plugin((await import('@deepseek-ai/dsh-' + name)).default, {})
  }
  await ctx.plugin(SandboxPolicy, {mode:'read-only'})
  await ctx.plugin(NodePtcRuntime, {
    executionMode: mode, scriptPersistence: persist, replScoped: mode === 'persistent-in-memory',
    maxOutputBytes: 65536, maxPendingCalls: 128,
  })
  initialized = true
}

function invoke(name, args) {
  const id = ++next
  return new Promise((resolve, reject) => {
    pending.set(id, {resolve, reject})
    send({call:{id, name, args:args ?? {}}})
  })
}

function settle({id, value, error, images, text}) {
  const pair = pending.get(id)
  if (!pair) throw Error('Unexpected reply id')
  pending.delete(id)
  if (error) return pair.reject(new Error(error.message))
  const refs = new Map((images ?? []).map(({path,attachment}) =>
    [attachment.attachmentId, new PtcImage(path,attachment)]))
  function substitute(v) {
    if (!v || typeof v !== 'object') return v
    if (Array.isArray(v)) return v.map(substitute)
    if (v.type === 'image' && refs.has(v.attachment?.attachmentId)) return refs.get(v.attachment.attachmentId)
    return Object.fromEntries(Object.entries(v).map(([k,x])=>[k,substitute(x)]))
  }
  pair.resolve(refs.size ? substitute(value) :
    text && value && typeof value === 'object' ? new PtcInspectableValue(value,text) : value)
}

async function run(spec) {
  if (!initialized) await start(spec)
  next = 0
  const functions = Object.fromEntries(spec.names.map(name=>[name,args=>invoke(name,args)]))
  const result = await ctx.ptcRuntime.run(ctx.ptcRuntime.resolve({
    program:spec.program, cwd:spec.cwd, timeoutMs:spec.timeoutMs, sandboxPolicy:spec.policy,
    signal:controller.signal, discardCompletion:true, stateOwner:owner,
    bindings:[{global:'tools',functions,errorClass:{name:'ToolCallError',memberNameProperty:'toolName'}}],
  }))
  send({result})
}

function fail(e) {
  send({failure:String(e).slice(0,1200)})
}
const input = createInterface({input:process.stdin, crlfDelay:Infinity})
try {
  for await (const line of input) {
    const msg = JSON.parse(line)
    if (msg.id) settle(msg)
    else {
      if (active) throw Error('Overlapping programs')
      controller = new AbortController()
      active = run(msg).catch(fail).finally(()=>{active = null})
    }
  }
} catch(e) {
  fail(e)
} finally {
  controller?.abort()
  for (const {reject} of pending.values()) reject(new Error('Program stopped'))
  await active
  await ctx.fiber.dispose()
}
