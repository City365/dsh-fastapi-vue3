/**
 * Workspace store — Vue 3 port of DeepSeek Harness `ui-workspace`.
 *
 * Manages registered workspaces, active workspace selection, persisted
 * collapse state, directory-picker modal visibility, Open-in-App catalog,
 * and grouping sessions under their owning workspace root.
 */
import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import type { SessionSummary } from '@/api/types'
import {
  createWorkspace,
  deleteWorkspace,
  listOpenInApps,
  listWorkspaces,
  openInApp,
  pickNativeDirectory,
  updateWorkspace,
  type OpenInAppInfo,
  type WorkspaceRecord,
} from '@/api/workspace'

const COLLAPSED_STORAGE_KEY = 'dsh.workspace.collapsed.v1'
const ACTIVE_STORAGE_KEY = 'dsh.workspace.active.v1'
const VIEW_OPTIONS_STORAGE_KEY = 'dsh.workspace.view.v5'

export type SessionGroupBy = 'workspace' | 'workspace-tree' | 'flat'
export type SessionOrderBy = 'manual' | 'updated'
export type ArchivedFilter = 'default' | 'show' | 'only'

interface PersistedWorkspaceView {
  groupBy: SessionGroupBy
  orderBy: SessionOrderBy
  archivedFilter: ArchivedFilter
  pinnedSessionIds: string[]
  archivedSessionIds: string[]
  manualSessionOrder: string[]
}

function loadViewOptions(): PersistedWorkspaceView {
  const fallback: PersistedWorkspaceView = {
    groupBy: 'workspace',
    orderBy: 'updated',
    archivedFilter: 'default',
    pinnedSessionIds: [],
    archivedSessionIds: [],
    manualSessionOrder: [],
  }
  if (typeof window === 'undefined') return fallback
  try {
    const raw = window.localStorage.getItem(VIEW_OPTIONS_STORAGE_KEY)
    if (!raw) return fallback
    const parsed = JSON.parse(raw) as Partial<PersistedWorkspaceView>
    return {
      groupBy:
        parsed.groupBy === 'workspace' || parsed.groupBy === 'workspace-tree' || parsed.groupBy === 'flat'
          ? parsed.groupBy
          : 'workspace',
      orderBy: parsed.orderBy === 'manual' || parsed.orderBy === 'updated' ? parsed.orderBy : 'updated',
      archivedFilter:
        parsed.archivedFilter === 'default' || parsed.archivedFilter === 'show' || parsed.archivedFilter === 'only'
          ? parsed.archivedFilter
          : 'default',
      pinnedSessionIds: Array.isArray(parsed.pinnedSessionIds)
        ? parsed.pinnedSessionIds.filter((x): x is string => typeof x === 'string')
        : [],
      archivedSessionIds: Array.isArray(parsed.archivedSessionIds)
        ? parsed.archivedSessionIds.filter((x): x is string => typeof x === 'string')
        : [],
      manualSessionOrder: Array.isArray(parsed.manualSessionOrder)
        ? parsed.manualSessionOrder.filter((x): x is string => typeof x === 'string')
        : [],
    }
  } catch {
    return fallback
  }
}

function saveViewOptions(state: PersistedWorkspaceView): void {
  if (typeof window === 'undefined') return
  try {
    window.localStorage.setItem(VIEW_OPTIONS_STORAGE_KEY, JSON.stringify(state))
  } catch {
    // ignore storage errors
  }
}

export interface WorkspaceSessionGroup {
  /** Workspace ID, or `null` for the fallback ungrouped bucket. */
  id: string | null
  name: string
  rootPath: string | null
  workspace: WorkspaceRecord | null
  sessions: SessionSummary[]
  /** Tree indentation depth when `groupBy === 'workspace-tree'`. */
  depth?: number
}

function loadStringList(key: string): string[] {
  if (typeof window === 'undefined') return []
  try {
    const raw = window.localStorage.getItem(key)
    if (!raw) return []
    const parsed: unknown = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    return parsed.filter((item): item is string => typeof item === 'string')
  } catch {
    return []
  }
}

function saveStringList(key: string, values: readonly string[]): void {
  if (typeof window === 'undefined') return
  try {
    window.localStorage.setItem(key, JSON.stringify(values))
  } catch {
    // Best-effort persistence in restricted storage environments.
  }
}

function loadNullableString(key: string): string | null {
  if (typeof window === 'undefined') return null
  try {
    const val = window.localStorage.getItem(key)
    return val && val.trim() !== '' ? val : null
  } catch {
    return null
  }
}

function saveNullableString(key: string, value: string | null): void {
  if (typeof window === 'undefined') return
  try {
    if (value === null) window.localStorage.removeItem(key)
    else window.localStorage.setItem(key, value)
  } catch {
    // Best-effort persistence.
  }
}

/**
 * Normalize a filesystem path for cross-platform prefix comparison
 * (POSIX + Windows drive letters and backslashes).
 */
export function normalizeFsPath(raw: string | null | undefined): string {
  if (!raw) return ''
  let normalized = raw.trim().replace(/\\/g, '/')
  if (/^[A-Za-z]:\//.test(normalized)) {
    normalized = normalized[0]!.toLowerCase() + normalized.slice(1)
  }
  while (normalized.length > 1 && normalized.endsWith('/') && !/^[a-z]:\/$/.test(normalized)) {
    normalized = normalized.slice(0, -1)
  }
  return normalized
}

function isWithinRoot(cwdNorm: string, rootNorm: string): boolean {
  if (cwdNorm === '' || rootNorm === '') return false
  if (cwdNorm === rootNorm) return true
  const prefix = rootNorm.endsWith('/') ? rootNorm : `${rootNorm}/`
  return cwdNorm.startsWith(prefix)
}

export function basenameOfPath(raw: string): string {
  const norm = normalizeFsPath(raw)
  if (norm === '' || norm === '/') return raw || '/'
  const parts = norm.split('/').filter(Boolean)
  return parts[parts.length - 1] ?? raw
}

export const useWorkspaceStore = defineStore('workspace', () => {
  const workspaces = ref<WorkspaceRecord[]>([])
  const loading = ref(false)
  const error = ref<string | null>(null)
  const activeWorkspaceId = ref<string | null>(loadNullableString(ACTIVE_STORAGE_KEY))
  const collapsedWorkspaceIds = ref<string[]>(loadStringList(COLLAPSED_STORAGE_KEY))
  const pickerOpen = ref(false)
  const pickingDirectory = ref(false)
  const openInApps = ref<OpenInAppInfo[]>([])
  const openInAppsLoaded = ref(false)

  const initialView = loadViewOptions()
  const groupBy = ref<SessionGroupBy>(initialView.groupBy)
  const orderBy = ref<SessionOrderBy>(initialView.orderBy)
  const archivedFilter = ref<ArchivedFilter>(initialView.archivedFilter)
  const pinnedSessionIds = ref<string[]>(initialView.pinnedSessionIds)
  const archivedSessionIds = ref<string[]>(initialView.archivedSessionIds)
  const manualSessionOrder = ref<string[]>(initialView.manualSessionOrder)

  function persistView(): void {
    saveViewOptions({
      groupBy: groupBy.value,
      orderBy: orderBy.value,
      archivedFilter: archivedFilter.value,
      pinnedSessionIds: pinnedSessionIds.value,
      archivedSessionIds: archivedSessionIds.value,
      manualSessionOrder: manualSessionOrder.value,
    })
  }

  function setGroupBy(mode: SessionGroupBy): void {
    groupBy.value = mode
    persistView()
  }

  function setOrderBy(mode: SessionOrderBy, currentOrder?: readonly string[]): void {
    if (mode === 'manual' && manualSessionOrder.value.length === 0 && currentOrder && currentOrder.length > 0) {
      manualSessionOrder.value = [...currentOrder]
    }
    orderBy.value = mode
    persistView()
  }

  function setArchivedFilter(filter: ArchivedFilter): void {
    archivedFilter.value = filter
    persistView()
  }

  function isPinned(sessionId: string): boolean {
    return pinnedSessionIds.value.includes(sessionId)
  }

  function togglePinSession(sessionId: string): void {
    if (pinnedSessionIds.value.includes(sessionId)) {
      pinnedSessionIds.value = pinnedSessionIds.value.filter((id) => id !== sessionId)
    } else {
      pinnedSessionIds.value = [sessionId, ...pinnedSessionIds.value]
    }
    persistView()
  }

  function isArchived(sessionId: string): boolean {
    return archivedSessionIds.value.includes(sessionId)
  }

  function toggleArchiveSession(sessionId: string): void {
    if (archivedSessionIds.value.includes(sessionId)) {
      archivedSessionIds.value = archivedSessionIds.value.filter((id) => id !== sessionId)
    } else {
      archivedSessionIds.value = [...archivedSessionIds.value, sessionId]
    }
    persistView()
  }

  function reorderSession(sourceId: string, targetId: string, allVisibleIds: readonly string[]): void {
    if (sourceId === targetId) return
    const base = manualSessionOrder.value.length > 0
      ? [...manualSessionOrder.value, ...allVisibleIds.filter((id) => !manualSessionOrder.value.includes(id))]
      : [...allVisibleIds]
    const without = base.filter((id) => id !== sourceId)
    const targetIndex = without.indexOf(targetId)
    if (targetIndex === -1) return
    without.splice(targetIndex, 0, sourceId)
    manualSessionOrder.value = without
    orderBy.value = 'manual'
    persistView()
  }

  const activeWorkspace = computed<WorkspaceRecord | null>(() => {
    if (activeWorkspaceId.value === null) return workspaces.value[0] ?? null
    return workspaces.value.find((w) => w.id === activeWorkspaceId.value) ?? workspaces.value[0] ?? null
  })

  function isCollapsed(id: string): boolean {
    return collapsedWorkspaceIds.value.includes(id)
  }

  async function loadWorkspaces(): Promise<WorkspaceRecord[]> {
    loading.value = true
    error.value = null
    try {
      const list = await listWorkspaces()
      workspaces.value = list
      if (activeWorkspaceId.value !== null && !list.some((w) => w.id === activeWorkspaceId.value)) {
        selectWorkspace(list[0]?.id ?? null)
      } else if (activeWorkspaceId.value === null && list.length > 0) {
        selectWorkspace(list[0]!.id)
      }
      return list
    } catch (err) {
      error.value = err instanceof Error ? err.message : '加载工作区失败'
      return workspaces.value
    } finally {
      loading.value = false
    }
  }

  async function addWorkspace(rootPath: string, name?: string): Promise<WorkspaceRecord | null> {
    error.value = null
    const trimmedPath = rootPath.trim()
    if (trimmedPath === '') return null
    try {
      const created = await createWorkspace({
        rootPath: trimmedPath,
        name: name?.trim() || undefined,
      })
      const idx = workspaces.value.findIndex((w) => w.id === created.id)
      if (idx === -1) {
        workspaces.value = [...workspaces.value, created]
      } else {
        const next = [...workspaces.value]
        next[idx] = created
        workspaces.value = next
      }
      selectWorkspace(created.id)
      return created
    } catch (err) {
      error.value = err instanceof Error ? err.message : '添加工作区失败'
      return null
    }
  }

  async function renameWorkspace(id: string, name: string): Promise<WorkspaceRecord | null> {
    const trimmed = name.trim()
    if (trimmed === '') return null
    try {
      const updated = await updateWorkspace(id, { name: trimmed })
      workspaces.value = workspaces.value.map((w) => (w.id === id ? updated : w))
      return updated
    } catch (err) {
      error.value = err instanceof Error ? err.message : '重命名工作区失败'
      return null
    }
  }

  async function removeWorkspace(id: string): Promise<boolean> {
    error.value = null
    try {
      await deleteWorkspace(id)
      workspaces.value = workspaces.value.filter((w) => w.id !== id)
      collapsedWorkspaceIds.value = collapsedWorkspaceIds.value.filter((entry) => entry !== id)
      saveStringList(COLLAPSED_STORAGE_KEY, collapsedWorkspaceIds.value)
      if (activeWorkspaceId.value === id) {
        selectWorkspace(workspaces.value[0]?.id ?? null)
      }
      return true
    } catch (err) {
      error.value = err instanceof Error ? err.message : '移除工作区失败'
      return false
    }
  }

  function toggleWorkspace(id: string): void {
    const current = new Set(collapsedWorkspaceIds.value)
    if (current.has(id)) current.delete(id)
    else current.add(id)
    collapsedWorkspaceIds.value = Array.from(current)
    saveStringList(COLLAPSED_STORAGE_KEY, collapsedWorkspaceIds.value)
  }

  function selectWorkspace(id: string | null): void {
    activeWorkspaceId.value = id
    saveNullableString(ACTIVE_STORAGE_KEY, id)
  }

  async function loadOpenInApps(force = false): Promise<OpenInAppInfo[]> {
    if (openInAppsLoaded.value && !force) return openInApps.value
    try {
      const apps = await listOpenInApps()
      openInApps.value = apps
      openInAppsLoaded.value = true
      return apps
    } catch {
      return openInApps.value
    }
  }

  async function launchInApp(path: string, appId: string): Promise<boolean> {
    try {
      const res = await openInApp(path, appId)
      return res.ok !== false
    } catch {
      return false
    }
  }

  /**
   * Group sessions by registered workspace using longest normalized rootPath match.
   * Sessions without a matching workspace fall into the trailing "未分组会话" group.
   */
  function sessionsGroupedByWorkspace(sessions: readonly SessionSummary[]): WorkspaceSessionGroup[] {
    const normalizedRoots = workspaces.value.map((ws) => ({
      ws,
      norm: normalizeFsPath(ws.rootPath),
    }))
    // Longest prefix wins when workspaces are nested.
    const matchOrder = [...normalizedRoots].sort((a, b) => b.norm.length - a.norm.length)

    const buckets = new Map<string, SessionSummary[]>()
    for (const ws of workspaces.value) {
      buckets.set(ws.id, [])
    }
    const ungrouped: SessionSummary[] = []

    for (const session of sessions) {
      const cwdNorm = normalizeFsPath(session.cwd)
      const owner = cwdNorm === '' ? undefined : matchOrder.find((entry) => isWithinRoot(cwdNorm, entry.norm))
      if (owner) {
        buckets.get(owner.ws.id)?.push(session)
      } else {
        ungrouped.push(session)
      }
    }

    const groups: WorkspaceSessionGroup[] = workspaces.value.map((ws) => ({
      id: ws.id,
      name: ws.name?.trim() || basenameOfPath(ws.rootPath),
      rootPath: ws.rootPath,
      workspace: ws,
      sessions: buckets.get(ws.id) ?? [],
    }))

    if (ungrouped.length > 0 || groups.length === 0) {
      groups.push({
        id: null,
        name: '默认工作区',
        rootPath: null,
        workspace: null,
        sessions: ungrouped,
      })
    }

    return groups
  }

  /**
   * Open the host OS native folder chooser (`IFileOpenDialog` / `NSOpenPanel`)
   * and return the chosen path. Returns `null` on cancel; returns `undefined`
   * when no native chooser is available on the host (caller may fall back).
   */
  async function pickDirectoryPath(options?: {
    title?: string
    initialDir?: string
  }): Promise<string | null | undefined> {
    if (pickingDirectory.value) return null
    pickingDirectory.value = true
    error.value = null
    try {
      const res = await pickNativeDirectory({
        title: options?.title ?? '选择文件夹',
        initialDir: options?.initialDir ?? activeWorkspace.value?.rootPath ?? undefined,
      })
      if (!res.available) return undefined
      if (res.cancelled || !res.path) return null
      return res.path
    } catch (err) {
      error.value = err instanceof Error ? err.message : '打开系统文件选择器失败'
      return null
    } finally {
      pickingDirectory.value = false
    }
  }

  /**
   * Open the OS native folder chooser and adopt the chosen directory as a workspace.
   * Falls back to the in-page `DirectoryPickerModal` only if the host is headless.
   */
  async function pickAndAddWorkspace(initialDir?: string): Promise<WorkspaceRecord | null> {
    const picked = await pickDirectoryPath({ title: '选择文件夹', initialDir })
    if (picked === undefined) {
      pickerOpen.value = true
      return null
    }
    if (!picked) return null
    return await addWorkspace(picked)
  }

  return {
    workspaces,
    loading,
    error,
    activeWorkspaceId,
    activeWorkspace,
    collapsedWorkspaceIds,
    pickerOpen,
    pickingDirectory,
    openInApps,
    groupBy,
    orderBy,
    archivedFilter,
    pinnedSessionIds,
    archivedSessionIds,
    manualSessionOrder,
    setGroupBy,
    setOrderBy,
    setArchivedFilter,
    isPinned,
    togglePinSession,
    isArchived,
    toggleArchiveSession,
    reorderSession,
    isCollapsed,
    loadWorkspaces,
    addWorkspace,
    pickDirectoryPath,
    pickAndAddWorkspace,
    renameWorkspace,
    removeWorkspace,
    toggleWorkspace,
    selectWorkspace,
    loadOpenInApps,
    launchInApp,
    sessionsGroupedByWorkspace,
  }
})
