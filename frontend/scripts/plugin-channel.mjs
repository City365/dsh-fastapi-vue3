// The host supplies peer IDs. Handles are private to one peer and one service.
const channels = new Map()
const references = new WeakMap()
const callbacks = new Map()
const pending = new Map()
const installing = new Set()
let sequence = 0
let write
let stopped = false
let starting = true

export function shutdown() {
  stopped = true
  callbacks.clear()
  for (const request of pending.values()) request.reject(Error('Channel closed'))
  pending.clear()
}

export function connect(send) { write = send }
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
      if (['constructor','then','__proto__','prototype'].includes(key) || key.startsWith('_')) continue
      if (typeof Object.getOwnPropertyDescriptor(proto,key)?.value === 'function') keys.add(key)
    }
  }
  return [...keys]
}

function fieldSnapshot(value) {
  const fields = Object.create(null)
  for (const [key, desc] of Object.entries(Object.getOwnPropertyDescriptors(value))) {
    if (!desc.enumerable || key.startsWith('_') || !('value' in desc)) continue
    const v = desc.value
    if (v === null || ['string','number','boolean'].includes(typeof v)) fields[key] = v
  }
  return fields
}

function snapshots(owner) {
  return [...owner.refs].map(([id, ref]) => [id, fieldSnapshot(ref.value)])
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
    owner.refs.clear()
    for (const id of owner.resources.keys()) tasks.push(dispose(owner, id))
  }
  await Promise.allSettled(tasks)
}

export async function serve({ service, peer, data }, services) {
  const base = services.get(service)
  if (!base) throw Error('Service unavailable')
  const key = JSON.stringify([peer, service])
  if (!channels.has(key)) channels.set(key, {peer, resources:new Map(), refs:new Map(), closed:false})
  const owner = channels.get(key)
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
  if (op !== 'call' || !target?.methods.includes(data.method)) throw Error('Method unavailable')
  if (owner.resources.size >= 64 || owner.resources.has(id)) throw Error('Resource limit')
  const args = data.args
  for (const [index, token] of data.references) {
    const item = owner.refs.get(token)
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
    if (result && typeof result === 'object' && !Array.isArray(result) && methods(result).length) {
      let ref = [...owner.refs].find(([,r]) => r.value === result)?.[0]
      if (!ref) {
        if (owner.refs.size >= 64 || owner.closed) throw Error('Reference unavailable')
        ref = ++sequence
        owner.refs.set(ref, {value:result, methods:methods(result)})
      }
      return pack({ kind:'reference', ref, methods:owner.refs.get(ref).methods })
    }
    return pack({kind:'value', value:result ?? null})
  } finally {
    if (!keep) await dispose(owner, id)
    else if (resource.controller.signal.aborted) await resource.cleanup?.()
  }
}

function sync(client, snapshot) {
  for (const [id, fields] of snapshot ?? []) {
    const item = client.refs.get(id)
    if (item) item.fields = fields
  }
}

export async function notify(msg) {
  const item = callbacks.get(msg.callback)
  if (!item || item.client.service !== msg.service) throw Error('Callback expired')
  sync(item.client, msg.snapshot)
  return await item.fn(...msg.args) ?? null
}

function proxy(client, names, ref) {
  const target = Object.create(null)
  for (const method of names) target[method] = (...args) => call(client, ref, method, args)
  if (!ref) return target
  const item = {fields:{}}
  item.proxy = new Proxy(target, {
    get(obj, key) { return obj[key] ?? item.fields[key] },
    set() { throw Error('Read-only service reference') },
    defineProperty() { return false },
    deleteProperty() { return false },
  })
  references.set(item.proxy, {client, ref})
  client.refs.set(ref, item)
  return item.proxy
}

export function remote(service, names) {
  const client = { service, refs:new Map() }
  return proxy(client, names)
}

function call(client, ref, method, args) {
  const id = ++sequence
  const refs = []
  args.forEach((arg, index) => {
    const item = references.get(arg)
    if (!item) return
    if (item.client !== client) throw Error('Foreign service reference')
    refs.push([index, item.ref])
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
    if (value.kind !== 'reference') return value.value
    if (!client.refs.has(value.ref)) proxy(client, value.methods, value.ref)
    sync(client, value.snapshot)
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
