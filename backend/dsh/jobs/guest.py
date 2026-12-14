"""Isolated JS worker. Only the parent process can launch an agent."""

import json
import sys

# This file is run with python -I. The parent supplies the installed package directory.
sys.path.insert(0, sys.argv[1])
import quickjs

BRIDGE = r"""
(input => {
  const {script, args} = JSON.parse(input)
  const AsyncFunction = (async () => {}).constructor
  const body = new AsyncFunction("agent", "phase", "log", "parallel", "pipeline", "args", '"use strict";\n' + script)
  let events = [], id = 0, phaseName, terminal
  const pending = new Map()
  const check = (ok, message) => {
    if (!ok) {
      terminal = {error:message}
      throw new Error(message)
    }
  }
  const phase = title => {
    check(typeof title === 'string' && title.trim(), 'phase requires a title')
    phaseName = title
    events.push({line:'[' + title + ']'})
  }
  const log = message => events.push({line:String(message)})
  const agent = (prompt, options = {}) => {
    check(typeof prompt === 'string' && prompt.trim(), 'agent requires a prompt')
    check(options && typeof options === 'object' && !Array.isArray(options) &&
      Object.keys(options).every(k => ['label','phase','schema','provider','model'].includes(k)), 'invalid agent options')
    check(['label','phase','provider','model'].every(k => !(k in options) ||
      (typeof options[k] === 'string' && options[k].trim())), 'invalid agent option value')
    check(++id <= 128, 'workflow agent limit')
    const seq = id
    events.push({seq, prompt, options:{phase:phaseName, ...options}})
    return new Promise(resolve => pending.set(seq, resolve))
  }
  const parallel = fns => {
    check(Array.isArray(fns) && fns.every(f => typeof f === 'function'), 'parallel expects functions')
    return Promise.all(fns.map(async f => {try {return await f()} catch {return null}}))
  }
  const pipeline = (items, ...stages) => {
    check(Array.isArray(items) && stages.length && stages.every(f => typeof f === 'function'), 'invalid pipeline')
    return parallel(items.map((item,i) => async () => {
      let value = item
      for (const stage of stages) value = await stage(value, item, i)
      return value
    }))
  }
  return input => {
    if (input === 'start') {
      body(agent, phase, log, parallel, pipeline, args).then(
        value => {if (!terminal) terminal = value === undefined ? {error:'return a JSON value'} : {value}},
        error => {terminal = {error:String(error)}})
    } else if (input) {
      const {seq, value} = JSON.parse(input)
      pending.get(seq)(value)
      pending.delete(seq)
    } else {
      const result = JSON.stringify({events, terminal:terminal?.error || !pending.size ? terminal : undefined})
      events = []
      return result
    }
  }
})
"""


def main():
    ctx = quickjs.Context()
    ctx.set_memory_limit(32 * 1024 * 1024)
    ctx.set_max_stack_size(512 * 1024)
    ctx.set_time_limit(0.5)
    tick = ctx.eval(BRIDGE)(sys.stdin.readline())
    print('{"ready":true}', flush=True)
    for line in sys.stdin:
        tick(line.strip())
        for _ in range(10000):
            if not ctx.execute_pending_job():
                break
        else:
            raise ValueError("Workflow microtask limit exceeded")
        print(tick(""), flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps({"error": str(exc)[:1000]}), flush=True)
