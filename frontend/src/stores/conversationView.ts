/**
 * Per-session Conversation View tab state — 1:1 Vue 3 port of DeepSeek Harness
 * `packages/client/ui-conversation/src/client/view-selection.ts` + `view-pins.ts`.
 *
 * Manages the header view tabs (`对话` / `轨迹` / `上下文` / `编队`) and
 * user-pinned/unpinned tab preferences persisted in `localStorage`.
 */
import { ref } from 'vue'
import { defineStore } from 'pinia'

export type BuiltinConversationViewId = 'chat' | 'trajectory' | 'context' | 'fleet'
export type ConversationViewId = BuiltinConversationViewId | `plugin:${string}`

export interface ConversationViewDef {
  readonly id: ConversationViewId
  readonly label: string
  readonly fixed?: boolean
  readonly pluginId?: string
  readonly uiAssetUrl?: string | null
}

const UNPINNED_STORAGE_KEY = 'dsh.conversation.unpinnedViews.v1'

function loadUnpinned(): ConversationViewId[] {
  if (typeof window === 'undefined') return []
  try {
    const raw = window.localStorage.getItem(UNPINNED_STORAGE_KEY)
    if (!raw) return []
    const parsed = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    return parsed.filter(
      (x): x is ConversationViewId =>
        x === 'trajectory' ||
        x === 'context' ||
        x === 'fleet' ||
        (typeof x === 'string' && x.startsWith('plugin:')),
    )
  } catch {
    return []
  }
}

function saveUnpinned(ids: ConversationViewId[]): void {
  if (typeof window === 'undefined') return
  try {
    window.localStorage.setItem(UNPINNED_STORAGE_KEY, JSON.stringify(ids))
  } catch {
    // ignore quota errors
  }
}

export const useConversationViewStore = defineStore('conversationView', () => {
  const activeBySession = ref<Record<string, ConversationViewId>>({})
  const unpinned = ref<ConversationViewId[]>(loadUnpinned())

  function getViews(
    contextEnabled: boolean,
    dynamicViews: Array<{ id: string; label: string; pluginId: string; uiAssetUrl: string | null }> = [],
  ): ConversationViewDef[] {
    const list: ConversationViewDef[] = [
      { id: 'chat', label: '对话', fixed: true },
      { id: 'trajectory', label: '轨迹' },
    ]
    if (contextEnabled) {
      list.push(
        { id: 'context', label: '上下文' },
        { id: 'fleet', label: '编队' },
      )
    }
    for (const dyn of dynamicViews) {
      const id = (dyn.id.startsWith('plugin:') ? dyn.id : `plugin:${dyn.id}`) as ConversationViewId
      if (list.some((item) => item.id === id)) continue
      list.push({
        id,
        label: dyn.label,
        pluginId: dyn.pluginId,
        uiAssetUrl: dyn.uiAssetUrl,
      })
    }
    return list
  }

  function getActiveView(sessionId: string | null, contextEnabled: boolean): ConversationViewId {
    if (!sessionId) return 'chat'
    const current = activeBySession.value[sessionId] ?? 'chat'
    if (!contextEnabled && (current === 'context' || current === 'fleet')) {
      return 'chat'
    }
    return current
  }

  function setActiveView(sessionId: string | null, viewId: ConversationViewId): void {
    if (!sessionId) return
    activeBySession.value = { ...activeBySession.value, [sessionId]: viewId }
  }

  function isPinned(viewId: ConversationViewId): boolean {
    if (viewId === 'chat') return true
    return !unpinned.value.includes(viewId)
  }

  function togglePin(viewId: ConversationViewId): void {
    if (viewId === 'chat') return
    const next = unpinned.value.includes(viewId)
      ? unpinned.value.filter((id) => id !== viewId)
      : [...unpinned.value, viewId]
    unpinned.value = next
    saveUnpinned(next)
  }

  return {
    activeBySession,
    unpinned,
    getViews,
    getActiveView,
    setActiveView,
    isPinned,
    togglePin,
  }
})
