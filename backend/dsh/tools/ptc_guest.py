"""Isolated session JS guest. The only host channel is bounded JSON over stdio."""

import json
import sys

if __name__ == "__main__":
    sys.path.insert(0, sys.argv[1])
    import quickjs


BRIDGE = r"""
(input => {
  const {program,names} = JSON.parse(input)
  const pending = new Map(), projections = new WeakMap()
  let parts = [], calls = [], done = false, failure, seq = 0, remaining = 65536, clipped = false
  const inspect = (...items) => {
    if (clipped) return
    const images = []
    const collect = (_, v) => {
      const image = projections.get(v)?.image
      if (image) {images.push(image);return "[image]"}
      return v
    }
    const text = items.map(x => {
      if (typeof x === 'string') return x
      const view = projections.get(x)
      const raw = JSON.stringify(x, collect)
      if (view && view.snapshot === raw) return view.text
      return raw ?? String(x)
    }).join(' ') + '\n'
    parts.push({text:text.slice(0, remaining),images})
    remaining -= text.length
    if (remaining < 0) clipped = true
  }
  const tools = Object.create(null)
  for (const name of names) tools[name] = (args = {}) => {
    const normalized = JSON.parse(JSON.stringify(args))
    const id = ++seq
    calls.push({id,name,args:normalized})
    return new Promise((resolve,reject)=>pending.set(id,{resolve,reject}))
  }
  Object.freeze(tools)
  // Preserve declarations by returning a new lexical scope, without replaying code.
  // Construct the first evaluator outside the bridge's private lexical scope.
  let evaluate = new Function('tools','inspect','"use strict";return source=>eval(source)')(tools,inspect)
  const begin = code => {
    seq = 0; done = clipped = false; remaining = 65536; failure = undefined
    evaluate('(async()=>{\n' + code + '\n;return {next: source=>eval(source)}\n})()').then(
      value => {if (typeof value?.next === 'function') evaluate = value.next; done = true},
      e=>{failure=String(e);done=true})
  }
  begin(program)
  return line => {
    if (line) {
      const msg = JSON.parse(line)
      if (msg.program !== undefined) return begin(msg.program)
      const {id,value,error,text} = msg
      const p = pending.get(id)
      pending.delete(id)
      if (error) p.reject(Object.assign(new Error(error.message),error))
      else {
        const refs = new Map((msg.images || []).map(x=>[x.attachment.attachmentId, x]))
        const hydrate = v => {
          if (!v || typeof v !== "object") return v
          if (Array.isArray(v)) return v.map(hydrate)
          const ref = v.type === "image" && refs.get(v.attachment?.attachmentId)
          if (ref) {
            const obj = Object.freeze({...ref.attachment, path:ref.path})
            projections.set(obj,{image:obj.attachmentId})
            return obj
          }
          return Object.fromEntries(Object.entries(v).map(([k,x])=>[k,hydrate(x)]))
        }
        if (value && typeof value === "object" && text) projections.set(value,{text,snapshot:JSON.stringify(value)})
        p.resolve(refs.size ? hydrate(value) : value)
      }
      return
    }
    const packet = JSON.stringify({calls, parts, clipped, done:done && !pending.size, failure})
    calls = []; parts = []
    return packet
  }
})
"""


def main():
    ctx = quickjs.Context()
    ctx.set_memory_limit(64 * 1024 * 1024)
    ctx.set_max_stack_size(512 * 1024)
    ctx.set_time_limit(2)
    tick = ctx.eval(BRIDGE)(sys.stdin.readline())
    while True:
        for _ in range(10000):
            if not ctx.execute_pending_job():
                break
        else:
            raise ValueError("Program exceeded microtask limit")
        print(tick(""), flush=True)
        line = sys.stdin.readline()
        if not line:
            return
        tick(line)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps({"failure": str(exc)[:1500]}), flush=True)
