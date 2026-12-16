// The host supplies peer IDs. Handles are private to one peer and one service.
const channels = new Map()
const references = new WeakMap()
const callbacks = new Map()
const pending = new Map()
const installing = new Set()
let sequence = 0
const clients = new Map()
let write, currentSignal
let stopped = false
let starting = true

export function shutdown() {
  stopped = true
  callbacks.clear()
  for (const request of pending.values()) request.reject(Error('Channel closed'))
  pending.clear()
}

export function connect(send, signal) { write = send; currentSignal = signal }
export function response(msg) {
  const item = pending.get(msg.id)
  pending.delete(msg.id)
  if (msg.error) item?.reject(Error(msg.error))
  else item?.resolve(msg.value)
}

function rpc(payload) {
  if (stopped) return Promise.reject(Error('Channel closed'))
  if (pending.size >= 64) return Promise.reject(Error('Too many pending plugin operations'))
  return new Promise((resolve, reject) => {
    const id = ++sequence
    write({ rpc: { ...payload, id } })
    pending.set(id, { resolve, reject })
  })
}

export async function bind(names) {
  await rpc({ bind:names })
}

export async function settle() {
  await Promise.all(installing)
  starting = false
  installing.clear()
}

export function methods(value) {
  const keys = new Set()
  for (let proto = value; proto && proto !== Object.prototype && proto !== Function.prototype;
       proto = Object.getPrototypeOf(proto)) {
    for (const key of Object.getOwnPropertyNames(proto)) {
      if (!allowed(key)) continue
      if (typeof Object.getOwnPropertyDescriptor(proto,key)?.value === 'function') keys.add(key)
    }
  }
  return [...keys]
}

// Explicit opt-in only. Never evaluate arbitrary accessors while walking objects.
const accessors = Symbol.for('dsh.remote.accessors')
function allowed(key) {
  return !key.startsWith('_') && !['constructor','prototype','then','$get','$set'].includes(key)
}

function exposed(value) {
  const result = new Map()
  for (let proto = value; proto && proto !== Object.prototype; proto = Object.getPrototypeOf(proto)) {
    const keys = Object.getOwnPropertyDescriptor(proto, accessors)?.value
    if (!Array.isArray(keys)) continue
    for (const key of keys) {
      if (typeof key !== 'string' || !allowed(key)) continue
      const desc = Object.getOwnPropertyDescriptor(proto, key)
      if (desc?.get && !result.has(key)) result.set(key, desc)
    }
  }
  return result
}

function handle(owner, value) {
  const existing = owner.ids.get(value)
  if (existing) return existing
  if (owner.closed || owner.refs.size >= 64) throw Error('Reference limit')
  const id = ++sequence
  owner.ids.set(value,id)
  owner.refs.set(id, {value, methods:Array.isArray(value) ? [] : methods(value)})
  return id
}

function snapshots(owner) {
  if (!owner.refs.size) return
  const rows = []
  const start = owner.refs.size
  let count = 0
  try {
    // Map iteration visits newly discovered children. Identity breaks cycles.
    for (const [id, {value, methods}] of owner.refs) {
      const fields = []
      function add(key, v) {
        if (++count > 2048) throw Error('Field limit')
        if (v === null || ['number','boolean','string'].includes(typeof v)) fields.push([key,v])
        else if (v && typeof v === 'object' && !references.has(v) &&
                 (Array.isArray(v) || Object.getPrototypeOf(v) === Object.prototype ||
                  Object.getPrototypeOf(v) === null || Object.hasOwn(Object.getPrototypeOf(v), accessors))) {
          fields.push([key,null,handle(owner,v)])
        }
      }
      for (const key of Object.keys(value)) {
        if (!allowed(key)) continue
        const desc = Object.getOwnPropertyDescriptor(value,key)
        if (desc && 'value' in desc) add(key,desc.value)
      }
      for (const [key,desc] of exposed(value)) {
        let field
        try { field = desc.get.call(value) } catch { continue }
        add(key,field)
      }
      rows.push([id,methods,fields,Array.isArray(value) ? value.length : null])
    }
    const encoded = JSON.stringify(rows)
    if (Buffer.byteLength(encoded) > 256 * 1024) throw Error('Snapshot limit')
    if (owner.last !== encoded) { owner.last = encoded; owner.version++ }
    if (!owner.timer) owner.timer = setInterval(() => publish(owner), 75).unref()
    return {version:owner.version, rows}
  } catch (error) {
    for (const [id, item] of [...owner.refs].slice(start)) {
      owner.refs.delete(id)
      owner.ids.delete(item.value)
    }
    throw error
  }
}

async function publish(owner) {
  if (owner.sending || owner.closed || stopped) return
  owner.sending = true
  try {
    const snapshot = snapshots(owner)
    if (owner.sent === snapshot.version) return
    await rpc({service:owner.service,peer:owner.peer,callback:0,args:[],snapshot})
    owner.sent = snapshot.version
  } catch { /* retry after temporary pressure or a bad snapshot */ }
  finally { owner.sending = false }
}

async function dispose(owner, id) {
  const resource = owner.resources.get(id)
  if (!resource) return
  owner.resources.delete(id)
  resource.controller.abort()
  await resource.cleanup?.()
}

export async function disconnect(peer) {
  const tasks = []
  for (const [key, owner] of channels) {
    if (peer && peer !== owner.peer) continue
    channels.delete(key)
    owner.closed = true
    clearInterval(owner.timer)
    owner.refs.clear()
    for (const id of owner.resources.keys()) tasks.push(dispose(owner, id))
  }
  await Promise.allSettled(tasks)
}

function exportRef(owner,value) {
  const known = owner.ids.has(value)
  const ref = handle(owner,value)
  try { return {ref,snapshot:snapshots(owner)} }
  catch (error) {
    if (!known) { owner.refs.delete(ref); owner.ids.delete(value) }
    throw error
  }
}

function channelFor(peer, service) {
  const key = JSON.stringify([peer, service])
  if (!channels.has(key)) channels.set(key, {
    peer, service, resources:new Map(), refs:new Map(), ids:new WeakMap(), version:0, closed:false,
  })
  return channels.get(key)
}

// Only the host can mint a new handle for another bound consumer.
export function grant({peer, recipient, service, ref}) {
  const source = channels.get(JSON.stringify([peer, service]))?.refs.get(ref)
  if (!source) throw Error('Unknown service reference')
  const owner = channelFor(recipient, service)
  return exportRef(owner,source.value)
}

export async function serve({ service, peer, data }, services) {
  const base = services.get(service)
  if (!base) throw Error('Service unavailable')
  const owner = channelFor(peer,service)
  const { id, op } = data
  const pack = result => ({ ...result, snapshot:snapshots(owner) })
  if (op === 'close') {
    await dispose(owner, id)
    return pack({})
  }
  if (op === 'pull') {
    const stream = owner.resources.get(id)
    if (!stream?.iterator || stream.pulling) throw Error('Stream unavailable or already reading')
    stream.pulling = true
    try {
      const chunk = await stream.iterator.next()
      if (chunk.done) await dispose(owner, id)
      if (stream.controller.signal.aborted) return pack({ done:true })
      return pack({ done:false, value:chunk.value })
    } catch (error) {
      await dispose(owner, id)
      throw error
    } finally { stream.pulling = false }
  }
  const target = data.ref ? owner.refs.get(data.ref) : base
  if (op === 'call' && data.ref && ['$get','$set'].includes(data.method)) {
    const [key, value] = data.args
    const desc = target && exposed(target.value).get(key)
    if (!desc || (data.method === '$set' && !desc.set)) throw Error('Accessor unavailable')
    if (data.method === '$set') {
      if (value !== null && !['number','string','boolean'].includes(typeof value)) throw Error('Scalar required')
      desc.set.call(target.value,value)
    }
    return pack({kind:'field',ref:data.ref,key})
  }
  if (op !== 'call' || !target?.methods.includes(data.method)) throw Error('Method unavailable')
  if (owner.resources.size >= 64 || owner.resources.has(id)) throw Error('Resource limit')
  const args = data.args
  for (const [index, token, origin, snapshot] of data.references) {
    if (snapshot) {
      const client = clients.get(origin)
      sync(client,snapshot)
      args[index] = client.refs.get(token).proxy
      continue
    }
    const item = channels.get(JSON.stringify([peer,origin]))?.refs.get(token)
    if (!item) throw Error('Unknown service reference')
    args[index] = item.value
  }
  const resource = { controller:new AbortController() }
  owner.resources.set(id, resource)
  for (const index of data.signals) args[index] = resource.controller.signal
  for (const [index, callback] of data.callbacks) {
    args[index] = (...values) => {
      if (resource.controller.signal.aborted) return
      const answer = rpc({ service, peer, callback, args:values, snapshot:snapshots(owner) })
      answer.catch(() => {}) // notifications need not await listener results
      return answer
    }
  }
  let keep = false
  try {
    const result = await target.value[data.method](...args)
    if (typeof result === 'function') {
      resource.cleanup = result
      keep = true
      return pack({ kind:'subscription' })
    }
    if (result?.[Symbol.asyncIterator]) {
      resource.iterator = result[Symbol.asyncIterator]()
      resource.cleanup = () => resource.iterator.return?.()
      keep = true
      return pack({ kind:'stream' })
    }
    if (result && typeof result === 'object' && !Array.isArray(result) &&
        (methods(result).length || exposed(result).size)) {
      return { kind:'reference', ...exportRef(owner,result) }
    }
    return pack({kind:'value', value:result ?? null})
  } finally {
    if (!keep) await dispose(owner, id)
    else if (resource.controller.signal.aborted) await resource.cleanup?.()
  }
}

function sync(client, snapshot) {
  if (!snapshot || snapshot.version <= (client.version ?? 0)) return
  for (const [id, names,, length] of snapshot.rows) {
    if (!client.refs.has(id)) proxy(client,names,id,length)
  }
  for (const [id,, fields,length] of snapshot.rows) {
    const {target} = client.refs.get(id)
    for (const key of Object.keys(target)) delete target[key]
    if (length !== null) target.length = length
    for (const [key,value,child] of fields) {
      if (!allowed(key) || Object.hasOwn(target,key)) continue
      Object.defineProperty(target,key,{enumerable:true,configurable:true,
        value:child ? client.refs.get(child).proxy : value})
    }
  }
  client.version = snapshot.version
}

export async function notify(msg) {
  if (msg.callback === 0) return sync(clients.get(msg.service),msg.snapshot)
  const item = callbacks.get(msg.callback)
  if (!item || item.client.service !== msg.service) throw Error('Callback expired')
  sync(item.client, msg.snapshot)
  return await item.fn(...msg.args) ?? null
}

function proxy(client, names, ref, length = null) {
  const target = length === null ? Object.create(null) : []
  for (const method of ref ? [...names,'$get','$set'] : names) {
    Object.defineProperty(target,method,{value:(...args) => call(client, ref, method, args)})
  }
  if (!ref) return target
  const item = {target}
  item.proxy = new Proxy(target, {
    set() { throw Error('Read-only service reference') },
    defineProperty() { return false },
    deleteProperty() { return false },
    setPrototypeOf() { return false },
    preventExtensions() { return false },
  })
  references.set(item.proxy, {client, ref})
  client.refs.set(ref, item)
  return item.proxy
}

export function remote(service, names) {
  const client = { service, refs:new Map() }
  clients.set(service,client)
  return proxy(client, names)
}

function call(client, ref, method, args) {
  const signal = currentSignal()
  signal?.throwIfAborted()
  const id = ++sequence
  const refs = []
  args.forEach((arg, index) => {
    const item = references.get(arg)
    if (!item) return
    refs.push([index, item.ref, item.client.service])
  })
  const ids = []
  const signals = []
  let closed = false
  const send = async data => {
    const result = await rpc({ service:client.service, data:{...data,id} })
    sync(client, result.snapshot)
    return result
  }
  function forget() {
    closed = true
    signal?.removeEventListener('abort', cancel)
    for (const [, key] of ids) callbacks.delete(key)
    for (const index of signals) args[index].removeEventListener('abort', cancel)
  }
  async function stop() {
    if (!closed) {
      forget()
      if (!stopped) await send({op:'close'})
    }
  }
  function cancel() { stop().catch(() => {}) }
  const values = args.map((arg, index) => {
    if (references.has(arg)) return null
    if (arg instanceof AbortSignal) {
      signals.push(index)
      return null
    }
    if (typeof arg !== 'function') return arg
    const key = ++sequence
    ids.push([index, key])
    callbacks.set(key, {fn:arg, client})
    return null
  })
  const opening = send({op:'call', ref, method, args:values, signals, callbacks:ids, references:refs})
  signal?.addEventListener('abort', cancel, {once:true})
  for (const index of signals) {
    if (args[index].aborted) cancel()
    else args[index].addEventListener('abort', cancel, {once:true})
  }
  const stream = {
    [Symbol.asyncIterator]() { return this },
    async next() {
      if (closed) return {done:true}
      try {
        const chunk = await send({op:'pull'})
        if (closed || chunk.done) { forget(); return {done:true} }
        return {done:false, value:chunk.value}
      } catch (error) {
        if (closed) return {done:true}
        cancel()
        throw error
      }
    },
    async return() { await stop(); return {done:true} },
  }
  const result = opening.then(value => {
    if (value.kind === 'subscription') return stop
    if (value.kind === 'stream') return stream
    forget()
    if (value.kind === 'field') return client.refs.get(value.ref).proxy[value.key]
    if (value.kind !== 'reference') return value.value
    return client.refs.get(value.ref).proxy
  }).catch(error => { cancel(); throw error })
  // Cordis effects accept a disposer immediately even when the wire is async.
  if (method === 'subscribe' && ids.length) {
    const ready = result.then(disposer => {
      if (disposer !== stop) throw Error('subscribe must return a disposer')
    })
    ready.catch(() => {})
    if (starting) installing.add(ready)
    return Object.assign(stop, {ready})
  }
  result[Symbol.asyncIterator] = () => ({
    async next() { return (await result).next() },
    async return() { return (await result).return() },
  })
  return result
}
