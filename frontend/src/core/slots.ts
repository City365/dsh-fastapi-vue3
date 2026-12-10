/**
 * 1:1 Vue3 Slot Registry mirroring `@deepseek-ai/dsh-client-ui-slots`.
 *
 * Supports all five DSH slot kinds:
 * - `single`: highest-priority (lowest `priority` number) occupant wins;
 * - `list`: ordered by `order` then registration sequence;
 * - `keyed`: addressed by `key` (e.g. `main`, `tool.call.toolview`, `conversation.chat.node`);
 * - `chain`: ordered candidate chain where the first matching entry claims rendering;
 * - `hoc`: wrapper layers composed outermost-to-innermost.
 *
 * Every registration returns an idempotent disposer for reversible mounting.
 */
import { computed, markRaw, reactive, type Component, type ComputedRef } from 'vue'

export type SlotKind = 'single' | 'list' | 'keyed' | 'chain' | 'hoc'

export interface SlotRegistrationOptions {
  name: string
  id?: string
  key?: string
  order?: number
  priority?: number
  meta?: Record<string, unknown>
}

export interface SlotEntry {
  readonly token: symbol
  readonly name: string
  readonly id?: string
  readonly key?: string
  readonly order: number
  readonly priority: number
  readonly seq: number
  readonly component: Component
  readonly meta: Record<string, unknown>
}

export type SlotDisposer = () => void

class SlotRegistry {
  private readonly buckets = reactive(new Map<string, SlotEntry[]>())
  private nextSeq = 0

  register(options: SlotRegistrationOptions, component: Component): SlotDisposer {
    const entry: SlotEntry = {
      token: Symbol(options.id ?? options.key ?? options.name),
      name: options.name,
      id: options.id,
      key: options.key,
      order: options.order ?? 0,
      priority: options.priority ?? 100,
      seq: this.nextSeq++,
      component: markRaw(component),
      meta: options.meta ?? {},
    }
    const existing = this.buckets.get(options.name)
    if (existing) {
      existing.push(entry)
    } else {
      this.buckets.set(options.name, [entry])
    }
    let disposed = false
    return () => {
      if (disposed) return
      disposed = true
      const list = this.buckets.get(options.name)
      if (!list) return
      const idx = list.findIndex((item) => item.token === entry.token)
      if (idx !== -1) list.splice(idx, 1)
    }
  }

  private raw(name: string): SlotEntry[] {
    return this.buckets.get(name) ?? []
  }

  /** Single slot: lowest `priority` wins (tie-broken by latest registration). */
  single(name: string): ComputedRef<SlotEntry | null> {
    return computed(() => {
      const entries = this.raw(name)
      if (entries.length === 0) return null
      return [...entries].sort((a, b) => a.priority - b.priority || b.seq - a.seq)[0] ?? null
    })
  }

  /** List slot: deduplicates by `id` (lowest priority wins), ordered by `order` then `seq`. */
  list(name: string): ComputedRef<SlotEntry[]> {
    return computed(() => {
      const entries = this.raw(name)
      const byId = new Map<string, SlotEntry>()
      const anon: SlotEntry[] = []
      for (const entry of entries) {
        if (!entry.id) {
          anon.push(entry)
          continue
        }
        const prev = byId.get(entry.id)
        if (!prev || entry.priority < prev.priority || (entry.priority === prev.priority && entry.seq > prev.seq)) {
          byId.set(entry.id, entry)
        }
      }
      return [...byId.values(), ...anon].sort((a, b) => a.order - b.order || a.seq - b.seq)
    })
  }

  /** Keyed slot: resolves the active entry registered under `key` (lowest `priority` wins). */
  keyed(name: string, key: string): ComputedRef<SlotEntry | null> {
    return computed(() => {
      const matching = this.raw(name).filter((entry) => entry.key === key)
      if (matching.length === 0) return null
      return [...matching].sort((a, b) => a.priority - b.priority || b.seq - a.seq)[0] ?? null
    })
  }

  /** All distinct keys registered on a keyed slot. */
  keys(name: string): ComputedRef<string[]> {
    return computed(() => {
      const out: string[] = []
      const seen = new Set<string>()
      for (const entry of this.raw(name)) {
        if (entry.key && !seen.has(entry.key)) {
          seen.add(entry.key)
          out.push(entry.key)
        }
      }
      return out
    })
  }

  /** Chain / HOC slot entries ordered by priority ascending then registration order. */
  chain(name: string): ComputedRef<SlotEntry[]> {
    return computed(() => [...this.raw(name)].sort((a, b) => a.priority - b.priority || a.seq - b.seq))
  }
}

export const slotRegistry = new SlotRegistry()

export function useSlots(): SlotRegistry {
  return slotRegistry
}
