/**
 * DockKit + Right-Sidebar Pinia store — 1:1 Vue 3 port of DeepSeek Harness
 * `ui-dockkit` + `ui-sidebar-right`.
 *
 * Each session owns an independent `DockSurfaceState` persisted under
 * `dsh.sidebar-right.v1.<sessionId>`. Supports 1 or 2 horizontal split panes
 * (splitRatio 20%–80%, default 50%), fullscreen mode, tab deduplication,
 * resource reveal (`openResource`), and the 600ms reveal glow (`flashPaneId`).
 */
import { defineStore } from 'pinia'
import { reactive } from 'vue'

export const SIDEBAR_PERSISTENCE_PREFIX = 'dsh.sidebar-right.v1'
export const DEFAULT_SPLIT_RATIO = 50
export const MIN_SPLIT_RATIO = 20
export const MAX_SPLIT_RATIO = 80
export const REVEAL_FLASH_MS = 600

export type DockTabKind = 'guide' | 'files' | 'document' | 'terminal' | 'info' | 'usage' | 'trajectory' | 'context'

export interface DockTab {
  id: string
  kind: DockTabKind
  title: string
  address?: string
  params?: Record<string, unknown>
}

export interface DockPane {
  id: string
  tabs: DockTab[]
  activeTabId: string | null
}

export interface DockSurfaceState {
  expanded: boolean
  fullscreen: boolean
  splitRatio: number
  panes: [DockPane] | [DockPane, DockPane]
  activePaneId: string
  flashPaneId: string | null
  flashParity: 'odd' | 'even'
  minted: number
}

export interface OpenTabOptions {
  kind: DockTabKind
  title?: string
  address?: string
  params?: Record<string, unknown>
  paneId?: string
}

export interface OpenResourceOptions {
  line?: number
  paneId?: string
}

const VALID_KINDS = new Set<DockTabKind>(['guide', 'files', 'document', 'terminal', 'info', 'usage', 'trajectory', 'context'])

const DEFAULT_TITLES: Record<DockTabKind, string> = {
  guide: '指南',
  files: '文件',
  document: '文档',
  terminal: '终端',
  info: '会话信息',
  usage: '用量',
  trajectory: '轨迹',
  context: '上下文',
}

function clampSplitRatio(ratio: number): number {
  if (!Number.isFinite(ratio)) return DEFAULT_SPLIT_RATIO
  return Math.max(MIN_SPLIT_RATIO, Math.min(MAX_SPLIT_RATIO, Math.round(ratio * 10) / 10))
}

function basename(path: string): string {
  const norm = path.replace(/\\/g, '/').replace(/\/+$/u, '')
  const idx = norm.lastIndexOf('/')
  return idx === -1 ? norm : norm.slice(idx + 1)
}

function createFreshSurface(): DockSurfaceState {
  const guideTab: DockTab = {
    id: 'tab1',
    kind: 'guide',
    title: DEFAULT_TITLES.guide,
  }
  const pane: DockPane = {
    id: 'pane1',
    tabs: [guideTab],
    activeTabId: guideTab.id,
  }
  return {
    expanded: false,
    fullscreen: false,
    splitRatio: DEFAULT_SPLIT_RATIO,
    panes: [pane],
    activePaneId: pane.id,
    flashPaneId: null,
    flashParity: 'odd',
    minted: 1,
  }
}

function storageKey(sessionId: string): string {
  return `${SIDEBAR_PERSISTENCE_PREFIX}.${sessionId}`
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function sanitizeTab(raw: unknown): DockTab | null {
  if (!isRecord(raw)) return null
  if (typeof raw.id !== 'string' || raw.id === '') return null
  if (typeof raw.kind !== 'string' || !VALID_KINDS.has(raw.kind as DockTabKind)) return null
  const kind = raw.kind as DockTabKind
  const title = typeof raw.title === 'string' && raw.title.trim() !== '' ? raw.title : DEFAULT_TITLES[kind]
  const tab: DockTab = { id: raw.id, kind, title }
  if (typeof raw.address === 'string' && raw.address !== '') tab.address = raw.address
  if (isRecord(raw.params)) tab.params = { ...raw.params }
  return tab
}

function sanitizePane(raw: unknown): DockPane | null {
  if (!isRecord(raw)) return null
  if (typeof raw.id !== 'string' || raw.id === '') return null
  if (!Array.isArray(raw.tabs)) return null
  const tabs: DockTab[] = []
  const seen = new Set<string>()
  for (const item of raw.tabs) {
    const clean = sanitizeTab(item)
    if (clean !== null && !seen.has(clean.id)) {
      seen.add(clean.id)
      tabs.push(clean)
    }
  }
  const rawActive = typeof raw.activeTabId === 'string' ? raw.activeTabId : null
  const activeTabId = rawActive !== null && seen.has(rawActive) ? rawActive : tabs[0]?.id ?? null
  return { id: raw.id, tabs, activeTabId }
}

function readPersistedSurface(sessionId: string): DockSurfaceState | null {
  if (typeof window === 'undefined') return null
  let raw: string | null = null
  try {
    raw = window.localStorage.getItem(storageKey(sessionId))
  } catch {
    return null
  }
  if (!raw) return null
  try {
    const parsed: unknown = JSON.parse(raw)
    if (!isRecord(parsed) || !Array.isArray(parsed.panes)) return null
    const cleanPanes: DockPane[] = []
    for (const entry of parsed.panes.slice(0, 2)) {
      const pane = sanitizePane(entry)
      if (pane !== null && pane.tabs.length > 0) cleanPanes.push(pane)
    }
    if (cleanPanes.length === 0) return null
    const panes: [DockPane] | [DockPane, DockPane] =
      cleanPanes.length === 2 ? [cleanPanes[0]!, cleanPanes[1]!] : [cleanPanes[0]!]
    const activePaneId =
      typeof parsed.activePaneId === 'string' && panes.some((p) => p.id === parsed.activePaneId)
        ? parsed.activePaneId
        : panes[0].id
    const minted = typeof parsed.minted === 'number' && Number.isInteger(parsed.minted) && parsed.minted > 0
      ? parsed.minted
      : 10
    return {
      expanded: parsed.expanded === true,
      fullscreen: parsed.expanded === true && parsed.fullscreen === true,
      splitRatio: clampSplitRatio(typeof parsed.splitRatio === 'number' ? parsed.splitRatio : DEFAULT_SPLIT_RATIO),
      panes,
      activePaneId,
      flashPaneId: null,
      flashParity: 'odd',
      minted,
    }
  } catch {
    try {
      window.localStorage.removeItem(storageKey(sessionId))
    } catch {
      // Ignore cleanup errors.
    }
    return null
  }
}

function writePersistedSurface(sessionId: string, surface: DockSurfaceState): void {
  if (typeof window === 'undefined') return
  const payload = {
    expanded: surface.expanded,
    fullscreen: surface.fullscreen,
    splitRatio: surface.splitRatio,
    panes: surface.panes.map((pane) => ({
      id: pane.id,
      activeTabId: pane.activeTabId,
      tabs: pane.tabs.map((tab) => ({
        id: tab.id,
        kind: tab.kind,
        title: tab.title,
        ...(tab.address !== undefined ? { address: tab.address } : {}),
        ...(tab.params !== undefined ? { params: tab.params } : {}),
      })),
    })),
    activePaneId: surface.activePaneId,
    minted: surface.minted,
  }
  try {
    window.localStorage.setItem(storageKey(sessionId), JSON.stringify(payload))
  } catch {
    // Best-effort persistence.
  }
}

export const useDockStore = defineStore('dock', () => {
  const surfaces = reactive<Record<string, DockSurfaceState>>({})
  const flashTimers = new Map<string, ReturnType<typeof setTimeout>>()

  function ensureSession(sessionId: string): DockSurfaceState {
    const existing = surfaces[sessionId]
    if (existing !== undefined) return existing
    const restored = readPersistedSurface(sessionId) ?? createFreshSurface()
    surfaces[sessionId] = restored
    return surfaces[sessionId]!
  }

  function mintId(surface: DockSurfaceState, prefix: 'pane' | 'tab'): string {
    surface.minted += 1
    return `${prefix}${surface.minted}`
  }

  function persist(sessionId: string): void {
    const surface = surfaces[sessionId]
    if (surface !== undefined) writePersistedSurface(sessionId, surface)
  }

  function triggerFlash(sessionId: string, paneId: string): void {
    const surface = ensureSession(sessionId)
    const prevTimer = flashTimers.get(sessionId)
    if (prevTimer !== undefined) clearTimeout(prevTimer)
    surface.flashParity = surface.flashParity === 'odd' ? 'even' : 'odd'
    surface.flashPaneId = paneId
    const timer = setTimeout(() => {
      flashTimers.delete(sessionId)
      const current = surfaces[sessionId]
      if (current && current.flashPaneId === paneId) {
        current.flashPaneId = null
      }
    }, REVEAL_FLASH_MS)
    flashTimers.set(sessionId, timer)
  }

  function toggleExpanded(sessionId: string, force?: boolean): void {
    const surface = ensureSession(sessionId)
    const next = force ?? !surface.expanded
    surface.expanded = next
    if (!next) {
      surface.fullscreen = false
    } else if (surface.panes.every((p) => p.tabs.length === 0)) {
      const pane = surface.panes[0]
      const guide: DockTab = {
        id: mintId(surface, 'tab'),
        kind: 'guide',
        title: DEFAULT_TITLES.guide,
      }
      pane.tabs.push(guide)
      pane.activeTabId = guide.id
      surface.activePaneId = pane.id
    }
    persist(sessionId)
  }

  function toggleFullscreen(sessionId: string, force?: boolean): void {
    const surface = ensureSession(sessionId)
    const next = force ?? !surface.fullscreen
    surface.fullscreen = next
    if (next) surface.expanded = true
    persist(sessionId)
  }

  function findMatchingTab(
    surface: DockSurfaceState,
    kind: DockTabKind,
    address?: string,
  ): { pane: DockPane; tab: DockTab } | null {
    // Guide and terminal tabs can be opened in multiple instances unless address matches.
    if (kind === 'guide') return null
    if (kind === 'terminal' && address === undefined) return null

    for (const pane of surface.panes) {
      for (const tab of pane.tabs) {
        if (tab.kind !== kind) continue
        if (kind === 'document' || kind === 'terminal') {
          if (tab.address !== undefined && tab.address === address) {
            return { pane, tab }
          }
        } else {
          // Single-instance utility tabs: files, info, usage.
          return { pane, tab }
        }
      }
    }
    return null
  }

  function openTab(sessionId: string, opts: OpenTabOptions): DockTab {
    const surface = ensureSession(sessionId)
    const wasExpanded = surface.expanded
    const existing = findMatchingTab(surface, opts.kind, opts.address)

    if (existing !== null) {
      const alreadyVisible = wasExpanded && existing.pane.activeTabId === existing.tab.id
      if (opts.title !== undefined && opts.title.trim() !== '') {
        existing.tab.title = opts.title
      }
      if (opts.params !== undefined) {
        existing.tab.params = { ...(existing.tab.params ?? {}), ...opts.params }
      }
      existing.pane.activeTabId = existing.tab.id
      surface.activePaneId = existing.pane.id
      surface.expanded = true
      if (alreadyVisible) {
        triggerFlash(sessionId, existing.pane.id)
      }
      persist(sessionId)
      return existing.tab
    }

    const targetPane =
      (opts.paneId ? surface.panes.find((p) => p.id === opts.paneId) : undefined) ??
      surface.panes.find((p) => p.id === surface.activePaneId) ??
      surface.panes[0]

    const newTab: DockTab = {
      id: mintId(surface, 'tab'),
      kind: opts.kind,
      title: opts.title?.trim() || (opts.address ? basename(opts.address) : DEFAULT_TITLES[opts.kind]),
      ...(opts.address !== undefined ? { address: opts.address } : {}),
      ...(opts.params !== undefined ? { params: { ...opts.params } } : {}),
    }

    // Clicking an entry from an active guide tab replaces that guide in place, matching DSH.
    const activeTab = targetPane.tabs.find((t) => t.id === targetPane.activeTabId)
    if (opts.kind !== 'guide' && activeTab?.kind === 'guide') {
      const activeIdx = targetPane.tabs.indexOf(activeTab)
      targetPane.tabs.splice(activeIdx, 1, newTab)
    } else {
      targetPane.tabs.push(newTab)
    }

    targetPane.activeTabId = newTab.id
    surface.activePaneId = targetPane.id
    surface.expanded = true
    persist(sessionId)
    return newTab
  }

  function openResource(sessionId: string, path: string, opts: OpenResourceOptions = {}): DockTab {
    const normalized = path.trim()
    const params: Record<string, unknown> = {
      revealNonce: Date.now(),
    }
    if (opts.line !== undefined && Number.isFinite(opts.line) && opts.line > 0) {
      params.line = Math.floor(opts.line)
    }
    return openTab(sessionId, {
      kind: 'document',
      title: basename(normalized) || normalized,
      address: normalized,
      params,
      paneId: opts.paneId,
    })
  }

  function closeTab(sessionId: string, paneId: string, tabId: string): void {
    const surface = ensureSession(sessionId)
    const paneIdx = surface.panes.findIndex((p) => p.id === paneId)
    if (paneIdx === -1) return
    const pane = surface.panes[paneIdx]!
    const tabIdx = pane.tabs.findIndex((t) => t.id === tabId)
    if (tabIdx === -1) return

    pane.tabs.splice(tabIdx, 1)

    if (pane.tabs.length > 0) {
      if (pane.activeTabId === tabId) {
        const nextIdx = Math.min(tabIdx, pane.tabs.length - 1)
        pane.activeTabId = pane.tabs[nextIdx]?.id ?? null
      }
      persist(sessionId)
      return
    }

    // Pane is now empty.
    if (surface.panes.length === 2) {
      const survivor = surface.panes[paneIdx === 0 ? 1 : 0]
      surface.panes = [survivor]
      surface.activePaneId = survivor.id
      persist(sessionId)
      return
    }

    // Last tab in the sole pane closed: re-seed guide and collapse panel.
    const guide: DockTab = {
      id: mintId(surface, 'tab'),
      kind: 'guide',
      title: DEFAULT_TITLES.guide,
    }
    pane.tabs.push(guide)
    pane.activeTabId = guide.id
    surface.activePaneId = pane.id
    surface.expanded = false
    surface.fullscreen = false
    persist(sessionId)
  }

  function focusTab(sessionId: string, paneId: string, tabId: string): void {
    const surface = ensureSession(sessionId)
    const pane = surface.panes.find((p) => p.id === paneId)
    if (!pane || !pane.tabs.some((t) => t.id === tabId)) return
    pane.activeTabId = tabId
    surface.activePaneId = pane.id
    persist(sessionId)
  }

  function focusPane(sessionId: string, paneId: string): void {
    const surface = ensureSession(sessionId)
    if (!surface.panes.some((p) => p.id === paneId)) return
    surface.activePaneId = paneId
    persist(sessionId)
  }

  function splitPane(sessionId: string): void {
    const surface = ensureSession(sessionId)
    surface.expanded = true
    if (surface.panes.length === 2) {
      const secondPane = surface.panes[1]
      surface.activePaneId = secondPane.id
      triggerFlash(sessionId, secondPane.id)
      persist(sessionId)
      return
    }
    const guide: DockTab = {
      id: mintId(surface, 'tab'),
      kind: 'guide',
      title: DEFAULT_TITLES.guide,
    }
    const rightPane: DockPane = {
      id: mintId(surface, 'pane'),
      tabs: [guide],
      activeTabId: guide.id,
    }
    surface.panes = [surface.panes[0], rightPane]
    surface.splitRatio = clampSplitRatio(surface.splitRatio)
    surface.activePaneId = rightPane.id
    persist(sessionId)
  }

  function closeSplit(sessionId: string, keepPaneId?: string): void {
    const surface = ensureSession(sessionId)
    if (surface.panes.length !== 2) return
    const left = surface.panes[0]
    const right = surface.panes[1]
    const keepLeft = keepPaneId === undefined ? surface.activePaneId !== right.id : keepPaneId === left.id
    const keeper: DockPane = keepLeft ? left : right
    const dropped: DockPane = keepLeft ? right : left

    for (const tab of dropped.tabs) {
      if (tab.kind === 'guide' && keeper.tabs.length > 0) continue
      keeper.tabs.push(tab)
    }
    if (keeper.activeTabId === null && keeper.tabs.length > 0) {
      keeper.activeTabId = keeper.tabs[0]!.id
    }
    surface.panes = [keeper]
    surface.activePaneId = keeper.id
    persist(sessionId)
  }

  function setSplitRatio(sessionId: string, ratio: number): void {
    const surface = ensureSession(sessionId)
    surface.splitRatio = clampSplitRatio(ratio)
    persist(sessionId)
  }

  function updateTabTitle(sessionId: string, paneId: string, tabId: string, title: string): void {
    const surface = ensureSession(sessionId)
    const pane = surface.panes.find((p) => p.id === paneId)
    const tab = pane?.tabs.find((t) => t.id === tabId)
    if (!tab || title.trim() === '') return
    tab.title = title.trim()
    persist(sessionId)
  }

  function updateTabAddress(sessionId: string, paneId: string, tabId: string, address: string): void {
    const surface = ensureSession(sessionId)
    const pane = surface.panes.find((p) => p.id === paneId)
    const tab = pane?.tabs.find((t) => t.id === tabId)
    if (!tab) return
    tab.address = address
    persist(sessionId)
  }

  return {
    surfaces,
    ensureSession,
    toggleExpanded,
    toggleFullscreen,
    openTab,
    openResource,
    closeTab,
    focusTab,
    focusPane,
    splitPane,
    closeSplit,
    setSplitRatio,
    triggerFlash,
    updateTabTitle,
    updateTabAddress,
  }
})
