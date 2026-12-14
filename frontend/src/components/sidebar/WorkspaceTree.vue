<script setup lang="ts">
/**
 * Workspace-grouped sidebar session tree — 1:1 Vue 3 port of DeepSeek Harness
 * `ui-workspace`.
 *
 * Groups sessions under collapsible workspace sections with per-workspace
 * "+ 新建会话" actions, search filtering, directory picker integration, inline
 * rename, and full session context menu (重命名 / 导出 JSONL / 复制会话 ID /
 * 在应用中打开 / 删除).
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import type { SessionSummary } from '@/api/types'
import {
  normalizeFsPath,
  useWorkspaceStore,
  type ArchivedFilter,
  type SessionGroupBy,
  type SessionOrderBy,
  type WorkspaceSessionGroup,
} from '@/stores/workspace'
import { useSessionStore } from '@/stores/session'
import { formatDate, formatRelative } from '@/utils/format'
import Icon from '@/components/common/Icon.vue'
import DirectoryPickerModal from './DirectoryPickerModal.vue'

const props = withDefaults(
  defineProps<{
    sessions?: SessionSummary[]
    activeSessionId?: string | null
    showDraft?: boolean
    loading?: boolean
  }>(),
  {
    sessions: undefined,
    activeSessionId: undefined,
    showDraft: false,
    loading: false,
  },
)

const emit = defineEmits<{
  'open-session': [id: string]
  'create-session': [cwd: string]
  'rename-session': [id: string, title: string]
  'delete-session': [id: string]
  'export-session': [id: string]
}>()

const workspaceStore = useWorkspaceStore()
const sessionStore = useSessionStore()
const {
  workspaces,
  pickerOpen,
  openInApps,
  error: workspaceError,
  groupBy,
  orderBy,
  archivedFilter,
  pinnedSessionIds,
  archivedSessionIds,
  manualSessionOrder,
} = storeToRefs(workspaceStore)

const allSessions = computed<SessionSummary[]>(() => props.sessions ?? sessionStore.sessions)
const currentSessionId = computed<string | null>(() =>
  props.activeSessionId !== undefined ? props.activeSessionId : sessionStore.sessionId,
)

const filter = ref('')
const searchExpanded = ref(false)
const viewOptionsOpen = ref(false)
const dragSourceId = ref<string | null>(null)
const dragOverId = ref<string | null>(null)
const searchInputRef = ref<HTMLInputElement | null>(null)
const menuSessionId = ref<string | null>(null)

function openSearch(): void {
  searchExpanded.value = true
  void nextTick(() => searchInputRef.value?.focus())
}

function closeSearch(): void {
  filter.value = ''
  searchExpanded.value = false
}
const confirmDeleteId = ref<string | null>(null)
const confirmRemoveWsId = ref<string | null>(null)
const copiedSessionId = ref<string | null>(null)
const openInSubmenuOpen = ref(false)

const renamingSessionId = ref<string | null>(null)
const renameDraft = ref('')
const renameInputRef = ref<HTMLInputElement | null>(null)
const treeRoot = ref<HTMLElement | null>(null)

function sortSessionList(list: readonly SessionSummary[]): SessionSummary[] {
  const pinnedSet = new Set(pinnedSessionIds.value)
  const manualRank = new Map<string, number>()
  manualSessionOrder.value.forEach((id, idx) => manualRank.set(id, idx))

  return [...list].sort((a, b) => {
    const aPinned = pinnedSet.has(a.id) ? 0 : 1
    const bPinned = pinnedSet.has(b.id) ? 0 : 1
    if (aPinned !== bPinned) return aPinned - bPinned
    if (orderBy.value === 'manual') {
      const ra = manualRank.get(a.id) ?? Number.MAX_SAFE_INTEGER
      const rb = manualRank.get(b.id) ?? Number.MAX_SAFE_INTEGER
      if (ra !== rb) return ra - rb
    }
    const ta = a.updatedAt || a.createdAt || 0
    const tb = b.updatedAt || b.createdAt || 0
    return tb - ta
  })
}

const filteredSessions = computed<SessionSummary[]>(() => {
  const archivedSet = new Set(archivedSessionIds.value)
  const byArchive = allSessions.value.filter((entry) => {
    const archived = archivedSet.has(entry.id)
    if (archivedFilter.value === 'default') return !archived
    if (archivedFilter.value === 'only') return archived
    return true
  })

  const q = filter.value.trim().toLowerCase()
  const matched = q === ''
    ? byArchive
    : byArchive.filter((entry) => {
        const title = (entry.title ?? '').toLowerCase()
        const cwd = (entry.cwd ?? '').toLowerCase()
        const model = (entry.model ?? '').toLowerCase()
        return title.includes(q) || entry.id.toLowerCase().includes(q) || cwd.includes(q) || model.includes(q)
      })
  return sortSessionList(matched)
})

const groups = computed<WorkspaceSessionGroup[]>(() => {
  if (groupBy.value === 'flat') {
    return [
      {
        id: null,
        name: '全部对话',
        rootPath: null,
        workspace: null,
        sessions: filteredSessions.value,
        depth: 0,
      },
    ]
  }
  const raw = workspaceStore.sessionsGroupedByWorkspace(filteredSessions.value).map((g) => ({
    ...g,
    sessions: sortSessionList(g.sessions),
    depth: 0,
  }))

  // Workspace tree mode: compute nesting depth for workspaces whose rootPath lives under another workspace.
  if (groupBy.value === 'workspace-tree') {
    const normById = new Map<string, string>()
    for (const g of raw) {
      if (g.id && g.rootPath) normById.set(g.id, normalizeFsPath(g.rootPath))
    }
    for (const g of raw) {
      if (!g.id || !g.rootPath) continue
      const selfNorm = normById.get(g.id) ?? ''
      let depth = 0
      for (const [otherId, otherNorm] of normById.entries()) {
        if (otherId === g.id || !otherNorm) continue
        const prefix = otherNorm.endsWith('/') ? otherNorm : `${otherNorm}/`
        if (selfNorm.startsWith(prefix)) depth += 1
      }
      g.depth = depth
    }
  }

  const q = filter.value.trim().toLowerCase()
  if (q === '') return raw
  return raw.filter((group) => {
    if (group.sessions.length > 0) return true
    return group.name.toLowerCase().includes(q) || (group.rootPath ?? '').toLowerCase().includes(q)
  })
})

const isFlatUngroupedOnly = computed<boolean>(() => groupBy.value === 'flat')

function pickGroupBy(mode: SessionGroupBy): void {
  workspaceStore.setGroupBy(mode)
  viewOptionsOpen.value = false
}

function pickOrderBy(mode: SessionOrderBy): void {
  workspaceStore.setOrderBy(mode, filteredSessions.value.map((s) => s.id))
  viewOptionsOpen.value = false
}

function pickArchivedFilter(mode: ArchivedFilter): void {
  workspaceStore.setArchivedFilter(mode)
  viewOptionsOpen.value = false
}

function onRowDragStart(sessionId: string, event: DragEvent): void {
  dragSourceId.value = sessionId
  if (event.dataTransfer) {
    event.dataTransfer.effectAllowed = 'move'
    event.dataTransfer.setData('text/plain', sessionId)
  }
}

function onRowDragOver(sessionId: string, event: DragEvent): void {
  if (!dragSourceId.value || dragSourceId.value === sessionId) return
  event.preventDefault()
  dragOverId.value = sessionId
}

function onRowDrop(targetId: string, event: DragEvent): void {
  event.preventDefault()
  const sourceId = dragSourceId.value
  dragSourceId.value = null
  dragOverId.value = null
  if (!sourceId || sourceId === targetId) return
  workspaceStore.reorderSession(sourceId, targetId, filteredSessions.value.map((s) => s.id))
}

function onRowDragEnd(): void {
  dragSourceId.value = null
  dragOverId.value = null
}

const SESSION_WATERMARK_BASE = 5
const SESSION_WATERMARK_AUTO_MAX = 50
const expandedOverflowGroups = ref<Record<string, boolean>>({})

function groupKeyOf(group: WorkspaceSessionGroup): string {
  return group.id ?? '__ungrouped__'
}

function baseWatermarkFor(group: WorkspaceSessionGroup): number {
  let limit = SESSION_WATERMARK_BASE
  const activeId = currentSessionId.value
  if (activeId) {
    const idx = group.sessions.findIndex((s) => s.id === activeId)
    if (idx >= 0 && idx + 1 <= SESSION_WATERMARK_AUTO_MAX) {
      limit = Math.max(limit, idx + 1)
    }
  }
  return limit
}

function visibleSessionsFor(group: WorkspaceSessionGroup): SessionSummary[] {
  if (isFlatUngroupedOnly.value || filter.value.trim() !== '') {
    return group.sessions
  }
  const key = groupKeyOf(group)
  if (expandedOverflowGroups.value[key]) {
    return group.sessions
  }
  return group.sessions.slice(0, baseWatermarkFor(group))
}

function hiddenCountFor(group: WorkspaceSessionGroup): number {
  if (isFlatUngroupedOnly.value || filter.value.trim() !== '') return 0
  return Math.max(0, group.sessions.length - visibleSessionsFor(group).length)
}

function canCollapseOverflow(group: WorkspaceSessionGroup): boolean {
  if (isFlatUngroupedOnly.value || filter.value.trim() !== '') return false
  const key = groupKeyOf(group)
  return expandedOverflowGroups.value[key] === true && group.sessions.length > baseWatermarkFor(group)
}

function toggleGroupOverflow(group: WorkspaceSessionGroup): void {
  const key = groupKeyOf(group)
  expandedOverflowGroups.value = {
    ...expandedOverflowGroups.value,
    [key]: !expandedOverflowGroups.value[key],
  }
}

function isGroupCollapsed(group: WorkspaceSessionGroup): boolean {
  if (isFlatUngroupedOnly.value) return false
  if (filter.value.trim() !== '') return false
  const key = group.id ?? '__ungrouped__'
  return workspaceStore.isCollapsed(key)
}

function toggleGroup(group: WorkspaceSessionGroup): void {
  const key = group.id ?? '__ungrouped__'
  workspaceStore.toggleWorkspace(key)
}

function openPicker(): void {
  void workspaceStore.pickAndAddWorkspace()
}

async function onDirectorySelected(path: string): Promise<void> {
  workspaceStore.pickerOpen = false
  await workspaceStore.addWorkspace(path)
}

function createInGroup(group: WorkspaceSessionGroup, event: MouseEvent): void {
  event.stopPropagation()
  if (group.id !== null) workspaceStore.selectWorkspace(group.id)
  emit('create-session', group.rootPath ?? '')
}

function requestRemoveWorkspace(wsId: string, event: MouseEvent): void {
  event.stopPropagation()
  if (confirmRemoveWsId.value !== wsId) {
    confirmRemoveWsId.value = wsId
    window.setTimeout(() => {
      if (confirmRemoveWsId.value === wsId) confirmRemoveWsId.value = null
    }, 3000)
    return
  }
  confirmRemoveWsId.value = null
  void workspaceStore.removeWorkspace(wsId)
}

function closeMenu(): void {
  menuSessionId.value = null
  confirmDeleteId.value = null
  openInSubmenuOpen.value = false
}

function openMenu(sessionId: string, event: MouseEvent): void {
  event.stopPropagation()
  event.preventDefault()
  if (menuSessionId.value === sessionId) {
    closeMenu()
    return
  }
  menuSessionId.value = sessionId
  confirmDeleteId.value = null
  openInSubmenuOpen.value = false
  void workspaceStore.loadOpenInApps()
}

function startRename(session: SessionSummary): void {
  closeMenu()
  renamingSessionId.value = session.id
  renameDraft.value = session.title?.trim() || '未命名会话'
  void nextTick(() => {
    renameInputRef.value?.focus()
    renameInputRef.value?.select()
  })
}

function commitRename(session: SessionSummary): void {
  if (renamingSessionId.value !== session.id) return
  const next = renameDraft.value.trim()
  const current = session.title?.trim() || '未命名会话'
  renamingSessionId.value = null
  if (next === '' || next === current) return
  emit('rename-session', session.id, next)
}

function cancelRename(): void {
  renamingSessionId.value = null
  renameDraft.value = ''
}

async function copySessionId(sessionId: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(sessionId)
    copiedSessionId.value = sessionId
    window.setTimeout(() => {
      if (copiedSessionId.value === sessionId) copiedSessionId.value = null
    }, 1500)
  } catch {
    // Clipboard unavailable.
  }
  closeMenu()
}

function handleExport(sessionId: string): void {
  closeMenu()
  emit('export-session', sessionId)
}

function handleDelete(sessionId: string): void {
  if (confirmDeleteId.value !== sessionId) {
    confirmDeleteId.value = sessionId
    return
  }
  closeMenu()
  emit('delete-session', sessionId)
}

async function handleOpenInApp(session: SessionSummary, appId: string): Promise<void> {
  closeMenu()
  const target = session.cwd?.trim()
  if (!target) return
  await workspaceStore.launchInApp(target, appId)
}

function onDocumentPointerDown(event: PointerEvent): void {
  const target = event.target
  if (viewOptionsOpen.value && target instanceof Element && !target.closest('.ws-view-anchor')) {
    viewOptionsOpen.value = false
  }
  if (menuSessionId.value === null) return
  if (treeRoot.value !== null && target instanceof Node) {
    const insideMenu = target instanceof Element && target.closest('.ws-menu') !== null
    const insideTrigger = target instanceof Element && target.closest('.ws-row__menu-btn') !== null
    if (insideMenu || insideTrigger) return
  }
  closeMenu()
}

watch(
  [menuSessionId, viewOptionsOpen],
  ([openId, viewOpen]) => {
    if (openId !== null || viewOpen) window.addEventListener('pointerdown', onDocumentPointerDown, true)
    else window.removeEventListener('pointerdown', onDocumentPointerDown, true)
  },
)

onMounted(() => {
  if (workspaces.value.length === 0) {
    void workspaceStore.loadWorkspaces()
  }
})

onBeforeUnmount(() => {
  window.removeEventListener('pointerdown', onDocumentPointerDown, true)
})
</script>

<template>
  <section ref="treeRoot" class="ws-tree" aria-label="工作区与会话">
    <div class="ws-tree__toolbar">
      <div v-if="!searchExpanded" class="ws-tree__head-row">
        <span class="ws-tree__section-label">工作区</span>
        <div class="ws-tree__head-actions">
          <button type="button" class="ws-tree__icon-btn" title="搜索会话" aria-label="搜索会话" @click="openSearch">
            <Icon name="search" :size="14" />
          </button>
          <div class="ws-view-anchor">
            <button
              type="button"
              class="ws-tree__icon-btn"
              :class="{ 'is-active': viewOptionsOpen }"
              title="视图选项"
              aria-label="视图选项"
              aria-haspopup="menu"
              :aria-expanded="viewOptionsOpen"
              @click="viewOptionsOpen = !viewOptionsOpen"
            >
              <svg
                width="14"
                height="14"
                viewBox="0 0 16 16"
                fill="none"
                stroke="currentColor"
                stroke-width="1.35"
                stroke-linecap="round"
                aria-hidden="true"
              >
                <path d="M2.5 5h11M2.5 11h11" />
                <circle cx="5.5" cy="5" r="1.4" fill="var(--dsw-specific-sidebar-fill, var(--chrome-bg))" />
                <circle cx="10.5" cy="11" r="1.4" fill="var(--dsw-specific-sidebar-fill, var(--chrome-bg))" />
              </svg>
            </button>

            <!-- Exact 1:1 port of ui-workspace ViewOptionsMenu (3 sections) -->
            <div v-if="viewOptionsOpen" class="ws-view-menu" role="menu" aria-label="视图选项">
              <div class="ws-view-menu__label">分组方式</div>
              <button
                type="button"
                class="ws-view-menu__item"
                role="menuitemradio"
                :aria-checked="groupBy === 'workspace'"
                @click="pickGroupBy('workspace')"
              >
                <span class="ws-view-menu__left">
                  <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                    <path d="M2.25 4.25A1.25 1.25 0 0 1 3.5 3h2.9l1.35 1.5h4.75a1.25 1.25 0 0 1 1.25 1.25v6a1.25 1.25 0 0 1-1.25 1.25h-9A1.25 1.25 0 0 1 2.25 11.75v-7.5Z" />
                  </svg>
                  <span>按工作区</span>
                </span>
                <span v-if="groupBy === 'workspace'" class="ws-view-menu__check" aria-hidden="true">✓</span>
              </button>
              <button
                type="button"
                class="ws-view-menu__item"
                role="menuitemradio"
                :aria-checked="groupBy === 'workspace-tree'"
                @click="pickGroupBy('workspace-tree')"
              >
                <span class="ws-view-menu__left">
                  <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                    <rect x="2.2" y="2.2" width="4" height="3.2" rx="0.7" />
                    <rect x="8.8" y="6.2" width="5" height="3.2" rx="0.7" />
                    <rect x="8.8" y="10.8" width="5" height="3.2" rx="0.7" />
                    <path d="M4.2 5.4v7h4.6M4.2 7.8h4.6" />
                  </svg>
                  <span>按工作区树</span>
                </span>
                <span v-if="groupBy === 'workspace-tree'" class="ws-view-menu__check" aria-hidden="true">✓</span>
              </button>
              <button
                type="button"
                class="ws-view-menu__item"
                role="menuitemradio"
                :aria-checked="groupBy === 'flat'"
                @click="pickGroupBy('flat')"
              >
                <span class="ws-view-menu__left">
                  <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" aria-hidden="true">
                    <path d="M2.5 4h11M2.5 8h11M2.5 12h11" />
                  </svg>
                  <span>单列表</span>
                </span>
                <span v-if="groupBy === 'flat'" class="ws-view-menu__check" aria-hidden="true">✓</span>
              </button>

              <div class="ws-view-menu__sep" role="separator" />
              <div class="ws-view-menu__label">排序方式</div>
              <button
                type="button"
                class="ws-view-menu__item"
                role="menuitemradio"
                :aria-checked="orderBy === 'manual'"
                @click="pickOrderBy('manual')"
              >
                <span class="ws-view-menu__left">
                  <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                    <path d="m5.5 6.2 2.5-2.5 2.5 2.5M5.5 9.8 8 12.3l2.5-2.5" />
                  </svg>
                  <span>手动排序</span>
                </span>
                <span v-if="orderBy === 'manual'" class="ws-view-menu__check" aria-hidden="true">✓</span>
              </button>
              <button
                type="button"
                class="ws-view-menu__item"
                role="menuitemradio"
                :aria-checked="orderBy === 'updated'"
                @click="pickOrderBy('updated')"
              >
                <span class="ws-view-menu__left">
                  <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                    <circle cx="8" cy="8" r="5.5" />
                    <path d="M8 5v3.1l2 1.4" />
                  </svg>
                  <span>最近更新</span>
                </span>
                <span v-if="orderBy === 'updated'" class="ws-view-menu__check" aria-hidden="true">✓</span>
              </button>

              <div class="ws-view-menu__sep" role="separator" />
              <div class="ws-view-menu__label">筛选会话</div>
              <button
                type="button"
                class="ws-view-menu__item"
                role="menuitemradio"
                :aria-checked="archivedFilter === 'default'"
                @click="pickArchivedFilter('default')"
              >
                <span class="ws-view-menu__left">
                  <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                    <path d="M2.5 3.5h11v2.5h-11zM3.8 6v6.5h8.4V6M2.2 2.2l11.6 11.6" />
                  </svg>
                  <span>隐藏已归档</span>
                </span>
                <span v-if="archivedFilter === 'default'" class="ws-view-menu__check" aria-hidden="true">✓</span>
              </button>
              <button
                type="button"
                class="ws-view-menu__item"
                role="menuitemradio"
                :aria-checked="archivedFilter === 'show'"
                @click="pickArchivedFilter('show')"
              >
                <span class="ws-view-menu__left">
                  <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                    <circle cx="8" cy="8" r="5.5" />
                    <path d="M5.5 8h5M8 5.5v5" />
                  </svg>
                  <span>全部对话（显示已归档）</span>
                </span>
                <span v-if="archivedFilter === 'show'" class="ws-view-menu__check" aria-hidden="true">✓</span>
              </button>
              <button
                type="button"
                class="ws-view-menu__item"
                role="menuitemradio"
                :aria-checked="archivedFilter === 'only'"
                @click="pickArchivedFilter('only')"
              >
                <span class="ws-view-menu__left">
                  <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                    <path d="M2.5 3.5h11v2.5h-11zM3.8 6v6.5h8.4V6M6.4 9.2l1.2 1.2 2.3-2.4" />
                  </svg>
                  <span>仅显示已归档</span>
                </span>
                <span v-if="archivedFilter === 'only'" class="ws-view-menu__check" aria-hidden="true">✓</span>
              </button>
            </div>
          </div>
          <button type="button" class="ws-tree__icon-btn" title="添加工作区目录" aria-label="添加工作区目录" @click="openPicker">
            <svg
              width="14"
              height="14"
              viewBox="0 0 16 16"
              fill="none"
              stroke="currentColor"
              stroke-width="1.35"
              stroke-linecap="round"
              stroke-linejoin="round"
              aria-hidden="true"
            >
              <path d="M2.25 4.25A1.25 1.25 0 0 1 3.5 3h2.9l1.35 1.5h4.75a1.25 1.25 0 0 1 1.25 1.25v6a1.25 1.25 0 0 1-1.25 1.25h-9A1.25 1.25 0 0 1 2.25 11.75v-7.5Z" />
              <path d="M8 6.75v3.5M6.25 8.5h3.5" />
            </svg>
          </button>
        </div>
      </div>
      <div v-else class="ws-tree__search">
        <Icon name="search" :size="13" />
        <input
          ref="searchInputRef"
          v-model="filter"
          type="search"
          class="ws-tree__search-input"
          placeholder="搜索工作区或会话…"
          aria-label="搜索工作区或会话"
          @keydown.esc="closeSearch"
        />
        <button type="button" class="ws-tree__icon-btn" title="关闭搜索" @click="closeSearch">
          <Icon name="x" :size="12" />
        </button>
      </div>
    </div>

    <div v-if="workspaceError !== null" class="ws-tree__error" role="status">
      <Icon name="warning" :size="12" />
      <span class="ellipsis" :title="workspaceError">{{ workspaceError }}</span>
    </div>

    <div class="ws-tree__scroll">
      <div v-if="loading && allSessions.length === 0 && workspaces.length === 0" class="ws-tree__skeleton">
        <div v-for="i in 4" :key="i" class="ws-tree__skeleton-bar" />
      </div>

      <template v-else>
        <div
          v-for="group in groups"
          :key="group.id ?? '__ungrouped__'"
          class="ws-group"
          :data-workspace-id="group.id ?? undefined"
        >
          <div
            v-if="!isFlatUngroupedOnly"
            class="ws-group__head"
            :style="group.depth ? { paddingLeft: `${8 + group.depth * 14}px` } : undefined"
            role="button"
            tabindex="0"
            :aria-expanded="!isGroupCollapsed(group)"
            :title="group.rootPath ?? group.name"
            @click="toggleGroup(group)"
            @keydown.enter.prevent="toggleGroup(group)"
            @keydown.space.prevent="toggleGroup(group)"
          >
            <svg
              class="ws-group__folder"
              :class="{ 'ws-group__folder--default': group.id === null }"
              width="15"
              height="15"
              viewBox="0 0 16 16"
              fill="none"
              stroke="currentColor"
              stroke-width="1.35"
              stroke-linecap="round"
              stroke-linejoin="round"
              aria-hidden="true"
            >
              <path d="M2.25 4.25A1.25 1.25 0 0 1 3.5 3h2.9l1.35 1.5h4.75a1.25 1.25 0 0 1 1.25 1.25v6a1.25 1.25 0 0 1-1.25 1.25h-9A1.25 1.25 0 0 1 2.25 11.75v-7.5Z" />
            </svg>
            <span class="ws-group__name ellipsis">{{ group.name }}</span>

            <div class="ws-group__actions" @click.stop>
              <button
                type="button"
                class="ws-group__action"
                :title="`在 ${group.name} 中新建会话`"
                :aria-label="`在 ${group.name} 中新建会话`"
                @click="createInGroup(group, $event)"
              >
                <Icon name="plus" :size="12" />
              </button>
              <button
                v-if="group.id !== null"
                type="button"
                class="ws-group__action ws-group__action--danger"
                :class="{ 'is-confirm': confirmRemoveWsId === group.id }"
                :title="confirmRemoveWsId === group.id ? '再点一次移除工作区' : '从列表中移除工作区'"
                @click="requestRemoveWorkspace(group.id, $event)"
              >
                <Icon name="x" :size="11" />
              </button>
            </div>
          </div>

          <ul
            v-if="!isGroupCollapsed(group)"
            class="ws-group__list"
            :class="{ 'ws-group__list--flat': isFlatUngroupedOnly }"
          >
            <li
              v-if="props.showDraft && archivedFilter !== 'only' && group.id === null"
              class="ws-row-wrap"
            >
              <div class="ws-row ws-row--active" role="button" tabindex="0">
                <div class="ws-row__top">
                  <span class="ws-row__title ellipsis">新会话</span>
                </div>
              </div>
            </li>

            <li
              v-if="group.sessions.length === 0 && !(props.showDraft && archivedFilter !== 'only')"
              class="ws-group__empty"
            >
              <span>{{ archivedFilter === 'only' ? '暂无已归档会话' : '暂无会话' }}</span>
              <button
                v-if="archivedFilter === 'only'"
                type="button"
                class="ws-group__empty-btn"
                @click="pickArchivedFilter('default')"
              >
                查看其他会话
              </button>
              <button v-else type="button" class="ws-group__empty-btn" @click="createInGroup(group, $event)">
                + 新建会话
              </button>
            </li>

            <li v-for="session in visibleSessionsFor(group)" :key="session.id" class="ws-row-wrap">
              <div
                class="ws-row"
                :class="{
                  'ws-row--active': session.id === currentSessionId,
                  'ws-row--archived': workspaceStore.isArchived(session.id),
                  'ws-row--drop-target': dragOverId === session.id,
                }"
                draggable="true"
                role="button"
                tabindex="0"
                :data-session-id="session.id"
                @dragstart="onRowDragStart(session.id, $event)"
                @dragover="onRowDragOver(session.id, $event)"
                @drop="onRowDrop(session.id, $event)"
                @dragend="onRowDragEnd"
                @click="renamingSessionId === session.id ? undefined : emit('open-session', session.id)"
                @keydown.enter.prevent="renamingSessionId === session.id ? undefined : emit('open-session', session.id)"
                @keydown.space.prevent="renamingSessionId === session.id ? undefined : emit('open-session', session.id)"
                @contextmenu="openMenu(session.id, $event)"
              >
                <div class="ws-row__top">
                  <input
                    v-if="renamingSessionId === session.id"
                    ref="renameInputRef"
                    v-model="renameDraft"
                    type="text"
                    class="ws-row__rename"
                    aria-label="重命名会话"
                    @click.stop
                    @keydown.enter.prevent.stop="commitRename(session)"
                    @keydown.esc.prevent.stop="cancelRename"
                    @blur="commitRename(session)"
                  />
                  <span
                    v-else
                    class="ws-row__title ellipsis"
                    :title="session.title?.trim() || '未命名会话'"
                    @dblclick.stop="startRename(session)"
                  >
                    <span v-if="workspaceStore.isPinned(session.id)" class="ws-row__pin" title="已置顶">📌</span>
                    {{ session.title?.trim() || '未命名会话' }}
                  </span>

                  <span v-if="copiedSessionId === session.id" class="ws-row__copied">已复制</span>
                  <span v-else-if="workspaceStore.isArchived(session.id)" class="ws-row__archived-tag">已归档</span>
                  <span v-else class="ws-row__time" :title="formatDate(session.updatedAt || session.createdAt)">
                    {{ formatRelative(session.updatedAt || session.createdAt) }}
                  </span>

                  <button
                    v-if="renamingSessionId !== session.id"
                    type="button"
                    class="ws-row__menu-btn"
                    title="会话操作"
                    aria-haspopup="menu"
                    :aria-expanded="menuSessionId === session.id"
                    @click="openMenu(session.id, $event)"
                  >
                    ···
                  </button>
                </div>

                <div v-if="menuSessionId === session.id" class="ws-menu" role="menu" @click.stop>
                  <button
                    type="button"
                    class="ws-menu__item"
                    role="menuitem"
                    @click="workspaceStore.togglePinSession(session.id); closeMenu()"
                  >
                    <span>{{ workspaceStore.isPinned(session.id) ? '取消置顶' : '置顶会话' }}</span>
                  </button>
                  <button type="button" class="ws-menu__item" role="menuitem" @click="startRename(session)">
                    <Icon name="prompt" :size="12" />
                    <span>重命名</span>
                  </button>
                  <button
                    type="button"
                    class="ws-menu__item"
                    role="menuitem"
                    @click="workspaceStore.toggleArchiveSession(session.id); closeMenu()"
                  >
                    <span>{{ workspaceStore.isArchived(session.id) ? '取消归档' : '归档会话' }}</span>
                  </button>
                  <button type="button" class="ws-menu__item" role="menuitem" @click="handleExport(session.id)">
                    <Icon name="file" :size="12" />
                    <span>导出 JSONL</span>
                  </button>
                  <button type="button" class="ws-menu__item" role="menuitem" @click="copySessionId(session.id)">
                    <Icon name="copy" :size="12" />
                    <span>复制会话 ID</span>
                  </button>

                  <div v-if="session.cwd" class="ws-menu__sub">
                    <button
                      type="button"
                      class="ws-menu__item"
                      role="menuitem"
                      :aria-expanded="openInSubmenuOpen"
                      @click="openInSubmenuOpen = !openInSubmenuOpen"
                    >
                      <Icon name="globe" :size="12" />
                      <span class="ws-menu__grow">在应用中打开</span>
                      <Icon :name="openInSubmenuOpen ? 'chevronDown' : 'chevronRight'" :size="11" />
                    </button>
                    <div v-if="openInSubmenuOpen" class="ws-menu__apps">
                      <button
                        v-for="app in openInApps"
                        :key="app.id"
                        type="button"
                        class="ws-menu__item ws-menu__item--indent"
                        role="menuitem"
                        :disabled="app.available === false"
                        @click="handleOpenInApp(session, app.id)"
                      >
                        <span>{{ app.name }}</span>
                      </button>
                      <span v-if="openInApps.length === 0" class="ws-menu__empty">暂无可用外部应用</span>
                    </div>
                  </div>

                  <div class="ws-menu__divider" role="separator" />

                  <button
                    type="button"
                    class="ws-menu__item ws-menu__item--danger"
                    role="menuitem"
                    :aria-pressed="confirmDeleteId === session.id"
                    @click="handleDelete(session.id)"
                  >
                    <Icon name="trash" :size="12" />
                    <span>{{ confirmDeleteId === session.id ? '再点一次确认删除' : '删除' }}</span>
                  </button>
                </div>
              </div>
            </li>

            <li
              v-if="hiddenCountFor(group) > 0 || canCollapseOverflow(group)"
              class="ws-row-wrap"
            >
              <button
                type="button"
                class="ws-more-btn"
                :aria-expanded="canCollapseOverflow(group)"
                @click="toggleGroupOverflow(group)"
              >
                {{
                  hiddenCountFor(group) > 0
                    ? `展开其余 ${hiddenCountFor(group)} 个会话`
                    : '收起'
                }}
              </button>
            </li>
          </ul>
        </div>
        <button
          v-if="sessionStore.hasMoreSessions"
          type="button"
          class="ws-more-btn"
          :disabled="loading"
          @click="sessionStore.loadMoreSessions()"
        >
          {{ loading ? '加载中…' : '加载更早的会话' }}
        </button>
      </template>
    </div>

    <DirectoryPickerModal
      :open="pickerOpen"
      @select="onDirectorySelected"
      @close="workspaceStore.pickerOpen = false"
    />
  </section>
</template>

<style scoped>
.ws-tree {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-height: 0;
  gap: 8px;
  padding: 0 8px 6px;
}

.ws-tree__toolbar {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 0 2px;
}

.ws-tree__search {
  display: flex;
  align-items: center;
  gap: 6px;
  height: 28px;
  padding: 0 8px;
  border-radius: var(--dsw-radius-sm, 8px);
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  background: var(--dsw-specific-input-major, var(--bg-sunken));
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.ws-tree__search:focus-within {
  border-color: var(--dsw-alias-brand-primary-new-colorprimary-new-color, var(--accent));
}

.ws-tree__search-input {
  flex: 1;
  min-width: 0;
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 12.5px;
}

.ws-tree__search-input::placeholder {
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.ws-tree__search-input:focus {
  outline: none;
}

.ws-tree__add-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  height: 28px;
  padding: 0 10px;
  border-radius: var(--dsw-radius-sm, 8px);
  border: 0.5px dashed var(--dsw-alias-border-l3, var(--border-base));
  background: transparent;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-size: 12.5px;
  cursor: pointer;
  transition: background 120ms ease, color 120ms ease, border-color 120ms ease;
}

.ws-tree__add-btn:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  border-color: var(--dsw-alias-border-l4, var(--border-strong));
}

.ws-tree__error {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 5px 8px;
  border-radius: var(--dsw-radius-sm, 8px);
  background: var(--dsw-alias-interactive-bg-hover-danger, var(--danger-soft));
  color: var(--dsw-alias-state-error-primary, var(--danger));
  font-size: 11.5px;
}

.ws-tree__scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding-right: 2px;
}

.ws-tree__skeleton {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.ws-tree__skeleton-bar {
  height: 36px;
  border-radius: var(--dsw-radius-sm, 8px);
  background: var(--dsw-alias-bg-skeleton, var(--bg-hover));
}

.ws-group {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.ws-group__head {
  display: flex;
  align-items: center;
  gap: 6px;
  height: 32px;
  padding: 0 8px;
  border-radius: var(--dsw-radius-md, 12px);
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 14px;
  line-height: 20px;
  font-weight: 400;
  cursor: pointer;
  user-select: none;
  transition: background 120ms ease, color 120ms ease;
}

.ws-group__head:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.ws-group__chevron {
  flex: none;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.ws-group__folder {
  flex: none;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.ws-group__folder--default {
  color: var(--dsw-alias-state-business-primary, var(--accent));
}

.ws-group__name {
  flex: 1;
  min-width: 0;
}

.ws-group__count {
  flex: none;
  padding: 0 5px;
  border-radius: 999px;
  font-size: 10.5px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-variant-numeric: tabular-nums;
}

.ws-group__actions {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  flex: none;
  opacity: 0;
  transition: opacity 120ms ease;
}

.ws-group__head:hover .ws-group__actions,
.ws-group__head:focus-within .ws-group__actions {
  opacity: 1;
}

.ws-group__action {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 20px;
  height: 20px;
  border-radius: var(--dsw-radius-xs, 4px);
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  cursor: pointer;
}

.ws-group__action:hover {
  background: var(--dsw-alias-interactive-bg-active, var(--bg-active));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.ws-group__action--danger.is-confirm {
  background: var(--dsw-alias-interactive-bg-hover-danger, var(--danger-soft));
  color: var(--dsw-alias-state-error-primary, var(--danger));
}

.ws-group__list {
  list-style: none;
  margin: 0;
  padding: 0 0 0 10px;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.ws-group__list--flat {
  padding-left: 0;
}

.ws-group__empty {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  padding: 5px 8px;
  font-size: 11.5px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.ws-group__empty-btn {
  border: none;
  background: transparent;
  color: var(--dsw-alias-link, var(--accent-text));
  font-size: 11.5px;
  cursor: pointer;
  padding: 2px 4px;
  border-radius: var(--dsw-radius-xs, 4px);
}

.ws-group__empty-btn:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.ws-row-wrap {
  position: relative;
}

/* 1:1 port of WorkspaceBrowser.module.css .sessionOverflowButton */
.ws-more-btn {
  width: 100%;
  height: 28px;
  padding: 0 10px;
  border: none;
  border-radius: var(--dsw-radius-sm, 6px);
  background: transparent;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 12px;
  line-height: 28px;
  text-align: left;
  cursor: pointer;
  transition: color 100ms ease;
}

.ws-more-btn:hover {
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.ws-tree__head-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  height: 32px;
  padding: 0 2px 0 8px;
}

.ws-tree__section-label {
  font-size: 12px;
  font-weight: 500;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.ws-tree__head-actions {
  display: inline-flex;
  align-items: center;
  gap: 2px;
}

.ws-tree__icon-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  border-radius: var(--dsw-radius-sm, 6px);
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  cursor: pointer;
}

.ws-tree__icon-btn:hover,
.ws-tree__icon-btn.is-active {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.ws-view-anchor {
  position: relative;
  display: inline-flex;
}

.ws-view-menu {
  position: absolute;
  top: calc(100% + 6px);
  right: -24px;
  z-index: 80;
  width: 224px;
  padding: 6px;
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  border-radius: 12px;
  background: var(--dsw-specific-input-major, var(--bg-elevated));
  box-shadow: var(--dsw-elevation-panel, var(--shadow-pop));
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.ws-view-menu__label {
  padding: 4px 10px 3px;
  font-size: 11.5px;
  font-weight: 500;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.ws-view-menu__sep {
  height: 0.5px;
  margin: 4px 6px;
  background: var(--dsw-alias-border-l3, var(--border-subtle));
}

.ws-view-menu__item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  height: 32px;
  padding: 0 10px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 13px;
  text-align: left;
  cursor: pointer;
}

.ws-view-menu__item:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.ws-view-menu__left {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.ws-view-menu__left svg {
  flex: none;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.ws-view-menu__check {
  flex: none;
  font-size: 13px;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.ws-row--archived {
  opacity: 0.62;
}

.ws-row--drop-target {
  box-shadow: inset 0 2px 0 var(--dsw-alias-state-business-primary, var(--accent));
}

.ws-row__pin {
  margin-right: 4px;
  font-size: 11px;
}

.ws-row__archived-tag {
  flex: none;
  font-size: 11px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.ws-row {
  position: relative;
  display: flex;
  flex-direction: column;
  justify-content: center;
  height: 32px;
  padding: 0 10px;
  border-radius: var(--dsw-radius-md, 12px);
  cursor: pointer;
  transition: background 100ms ease;
}

.ws-row:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.ws-row--active {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.ws-row__time {
  flex: none;
  font-family: var(--dsw-font-family, var(--font-ui));
  font-size: 11px;
  line-height: 16px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-variant-numeric: tabular-nums;
}

.ws-row:hover .ws-row__time,
.ws-row:focus-within .ws-row__time {
  display: none;
}

.ws-row__top {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.ws-row__title {
  flex: 1;
  min-width: 0;
  font-size: 14px;
  line-height: 20px;
  font-weight: 400;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.ws-row--active .ws-row__title {
  font-weight: 400;
}

.ws-row__rename {
  flex: 1;
  min-width: 0;
  height: 24px;
  padding: 0 6px;
  border-radius: var(--dsw-radius-sm, 8px);
  border: 0.5px solid var(--dsw-alias-border-l4, var(--accent));
  background: var(--dsw-alias-button-elevated-fill, var(--bg-elevated));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 14px;
  line-height: 20px;
}

.ws-row__rename:focus {
  outline: none;
}

.ws-row__copied {
  flex: none;
  font-size: 11px;
  color: var(--dsw-alias-state-success-primary, var(--success));
}

.ws-row__menu-btn {
  flex: none;
  display: none;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  margin-right: -4px;
  border-radius: var(--dsw-radius-xs, 4px);
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 13px;
  letter-spacing: 0.5px;
  cursor: pointer;
}

.ws-row:hover .ws-row__menu-btn,
.ws-row:focus-within .ws-row__menu-btn,
.ws-row__menu-btn[aria-expanded='true'] {
  display: inline-flex;
}

.ws-row__menu-btn:hover {
  background: var(--dsw-alias-interactive-bg-active, var(--bg-active));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.ws-row__meta {
  display: flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  font-size: 10.5px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.ws-row__dot {
  flex: none;
}

.ws-row__model {
  flex: 1;
  min-width: 0;
}

.ws-row__turns {
  flex: none;
}

.ws-menu {
  position: absolute;
  z-index: 40;
  top: calc(100% + 2px);
  right: 4px;
  min-width: 176px;
  padding: 4px;
  display: flex;
  flex-direction: column;
  gap: 1px;
  border-radius: var(--dsw-radius-md, 12px);
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  background: var(--dsw-alias-bg-layer-1, var(--bg-elevated));
  box-shadow: var(--shadow-pop, 0 12px 32px rgb(0 0 0 / 22%));
}

.ws-menu__item {
  display: flex;
  align-items: center;
  gap: 7px;
  width: 100%;
  padding: 6px 8px;
  border-radius: var(--dsw-radius-sm, 8px);
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 12.5px;
  text-align: left;
  cursor: pointer;
}

.ws-menu__item:hover:not(:disabled) {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.ws-menu__item:disabled {
  opacity: 0.45;
  cursor: default;
}

.ws-menu__item--indent {
  padding-left: 24px;
  font-size: 12px;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.ws-menu__item--danger {
  color: var(--dsw-alias-state-error-primary, var(--danger));
}

.ws-menu__item--danger[aria-pressed='true'] {
  background: var(--dsw-alias-interactive-bg-hover-danger, var(--danger-soft));
}

.ws-menu__grow {
  flex: 1;
}

.ws-menu__apps {
  display: flex;
  flex-direction: column;
  gap: 1px;
  padding-bottom: 2px;
}

.ws-menu__empty {
  padding: 4px 24px;
  font-size: 11px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.ws-menu__divider {
  height: 0.5px;
  margin: 3px 4px;
  background: var(--dsw-alias-border-l2, var(--border-subtle));
}

.ellipsis {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
