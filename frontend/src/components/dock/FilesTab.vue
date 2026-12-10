<script setup lang="ts">
/**
 * Workspace file tree tab — Vue 3 port of DeepSeek Harness `ui-sidebar-files`.
 *
 * Fetches the session workspace tree via `getFileTree()`, supports lazy folder
 * expansion, quick filename filtering, refresh, and opens clicked files in the
 * DockKit document preview via `dockStore.openResource()`.
 */
import { computed, ref, watch } from 'vue'
import { getFileTree, type FileTreeNode } from '@/api/workspace'
import { useDockStore } from '@/stores/dock'
import Icon from '@/components/common/Icon.vue'

const props = defineProps<{
  sessionId: string
}>()

const dockStore = useDockStore()

const rootPath = ref('')
const tree = ref<FileTreeNode[]>([])
const loading = ref(false)
const error = ref<string | null>(null)
const filter = ref('')
const expandedDirs = ref<Set<string>>(new Set())
const loadingDirs = ref<Set<string>>(new Set())

let activeController: AbortController | null = null

interface FlatRow {
  node: FileTreeNode
  depth: number
  expanded: boolean
  loadingChildren: boolean
}

function nodeKey(node: FileTreeNode): string {
  return node.relPath ?? node.path
}

function sortNodes(nodes: readonly FileTreeNode[]): FileTreeNode[] {
  return [...nodes].sort((a, b) => {
    if (a.isDir !== b.isDir) return a.isDir ? -1 : 1
    return a.name.localeCompare(b.name, undefined, { sensitivity: 'base' })
  })
}

function filterTree(nodes: readonly FileTreeNode[], query: string): FileTreeNode[] {
  const result: FileTreeNode[] = []
  for (const node of sortNodes(nodes)) {
    const key = nodeKey(node)
    const selfMatches = node.name.toLowerCase().includes(query) || key.toLowerCase().includes(query)
    if (node.isDir) {
      const childMatches = node.children ? filterTree(node.children, query) : []
      if (selfMatches || childMatches.length > 0) {
        result.push({
          ...node,
          children: childMatches.length > 0 ? childMatches : node.children,
        })
      }
    } else if (selfMatches) {
      result.push(node)
    }
  }
  return result
}

const flatRows = computed<FlatRow[]>(() => {
  const query = filter.value.trim().toLowerCase()
  const source = query === '' ? sortNodes(tree.value) : filterTree(tree.value, query)
  const rows: FlatRow[] = []

  function walk(nodes: readonly FileTreeNode[], depth: number): void {
    for (const node of sortNodes(nodes)) {
      const key = nodeKey(node)
      const isExpanded = node.isDir && (query !== '' || expandedDirs.value.has(key))
      rows.push({
        node,
        depth,
        expanded: isExpanded,
        loadingChildren: loadingDirs.value.has(key),
      })
      if (node.isDir && isExpanded && node.children && node.children.length > 0) {
        walk(node.children, depth + 1)
      }
    }
  }

  walk(source, 0)
  return rows
})

function replaceChildren(nodes: FileTreeNode[], targetRelPath: string, children: FileTreeNode[]): boolean {
  for (const node of nodes) {
    if (nodeKey(node) === targetRelPath) {
      node.children = children
      return true
    }
    if (node.children && replaceChildren(node.children, targetRelPath, children)) {
      return true
    }
  }
  return false
}

const loadedDirSet = ref<Set<string>>(new Set())

async function loadTree(): Promise<void> {
  if (!props.sessionId) return
  if (activeController !== null) activeController.abort()
  const controller = new AbortController()
  activeController = controller
  loading.value = true
  error.value = null
  try {
    const res = await getFileTree(props.sessionId, undefined, 3, controller.signal)
    if (controller.signal.aborted) return
    rootPath.value = res.root
    tree.value = res.entries ?? []
    loadedDirSet.value = new Set()
    // Auto-expand top-level folders when there are only a few.
    if (expandedDirs.value.size === 0 && tree.value.length <= 6) {
      const initial = new Set<string>()
      for (const entry of tree.value) {
        if (entry.isDir && entry.children && entry.children.length > 0) {
          initial.add(nodeKey(entry))
        }
      }
      expandedDirs.value = initial
    }
  } catch (err) {
    if (controller.signal.aborted) return
    error.value = err instanceof Error ? err.message : '无法加载文件树'
  } finally {
    if (activeController === controller) {
      activeController = null
      loading.value = false
    }
  }
}

async function toggleDir(node: FileTreeNode): Promise<void> {
  const key = nodeKey(node)
  const next = new Set(expandedDirs.value)
  if (next.has(key)) {
    next.delete(key)
    expandedDirs.value = next
    return
  }
  next.add(key)
  expandedDirs.value = next

  const needsFetch = (!node.children || node.children.length === 0) && !loadedDirSet.value.has(key)
  if (needsFetch && !loadingDirs.value.has(key)) {
    const pending = new Set(loadingDirs.value)
    pending.add(key)
    loadingDirs.value = pending
    try {
      const res = await getFileTree(props.sessionId, key, 2)
      replaceChildren(tree.value, key, res.entries ?? [])
      const loaded = new Set(loadedDirSet.value)
      loaded.add(key)
      loadedDirSet.value = loaded
    } catch {
      // Keep folder expanded empty on transient error.
    } finally {
      const done = new Set(loadingDirs.value)
      done.delete(key)
      loadingDirs.value = done
    }
  }
}

function onRowClick(row: FlatRow): void {
  if (row.node.isDir) {
    void toggleDir(row.node)
  } else {
    dockStore.openResource(props.sessionId, nodeKey(row.node))
  }
}

function formatFileSize(bytes?: number): string {
  if (bytes === undefined || !Number.isFinite(bytes) || bytes < 0) return ''
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

function fileAccentClass(name: string): string {
  const lower = name.toLowerCase()
  if (lower.endsWith('.ts') || lower.endsWith('.tsx')) return 'is-ts'
  if (lower.endsWith('.vue')) return 'is-vue'
  if (lower.endsWith('.py')) return 'is-py'
  if (lower.endsWith('.json') || lower.endsWith('.yml') || lower.endsWith('.yaml')) return 'is-config'
  if (lower.endsWith('.md') || lower.endsWith('.mdx')) return 'is-doc'
  if (lower.endsWith('.css') || lower.endsWith('.scss')) return 'is-style'
  return ''
}

watch(
  () => props.sessionId,
  () => {
    expandedDirs.value = new Set()
    void loadTree()
  },
  { immediate: true },
)
</script>

<template>
  <div class="files-tab" data-files-tab>
    <header class="files-tab__bar">
      <div class="files-tab__search">
        <Icon name="search" :size="12" />
        <input
          v-model="filter"
          type="search"
          class="files-tab__input"
          placeholder="筛选文件…"
          aria-label="筛选工作区文件"
        />
      </div>
      <button
        type="button"
        class="files-tab__icon-btn"
        title="刷新文件树"
        :disabled="loading"
        @click="loadTree"
      >
        <Icon name="refresh" :size="13" />
      </button>
    </header>

    <div v-if="rootPath" class="files-tab__root ellipsis" :title="rootPath">
      {{ rootPath }}
    </div>

    <div class="files-tab__body">
      <div v-if="error !== null" class="files-tab__error" role="alert">
        <Icon name="warning" :size="14" />
        <span>{{ error }}</span>
      </div>

      <div v-else-if="loading && tree.length === 0" class="files-tab__empty">
        正在扫描工作区文件…
      </div>

      <ul v-else-if="flatRows.length > 0" class="files-tab__list" role="tree">
        <li
          v-for="row in flatRows"
          :key="nodeKey(row.node)"
          role="treeitem"
          :aria-expanded="row.node.isDir ? row.expanded : undefined"
        >
          <button
            type="button"
            class="files-row"
            :style="{ paddingLeft: `${10 + row.depth * 14}px` }"
            :title="nodeKey(row.node)"
            @click="onRowClick(row)"
          >
            <span class="files-row__twist">
              <Icon
                v-if="row.node.isDir"
                :name="row.expanded ? 'chevronDown' : 'chevronRight'"
                :size="11"
              />
            </span>

            <svg
              v-if="row.node.isDir"
              class="files-row__icon files-row__icon--dir"
              width="14"
              height="14"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-width="1.65"
              stroke-linecap="round"
              stroke-linejoin="round"
              aria-hidden="true"
            >
              <path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" />
            </svg>
            <Icon
              v-else
              name="file"
              :size="13"
              class="files-row__icon"
              :class="fileAccentClass(row.node.name)"
            />

            <span class="files-row__name ellipsis">{{ row.node.name }}</span>

            <span v-if="row.loadingChildren" class="files-row__meta">…</span>
            <span v-else-if="!row.node.isDir && row.node.sizeBytes !== undefined" class="files-row__meta">
              {{ formatFileSize(row.node.sizeBytes) }}
            </span>
          </button>
        </li>
      </ul>

      <div v-else class="files-tab__empty">
        {{ filter.trim() ? '没有匹配的文件' : '工作区目录为空' }}
      </div>
    </div>
  </div>
</template>

<style scoped>
.files-tab {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.files-tab__bar {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 8px 10px 6px;
  border-bottom: 0.5px solid var(--dsw-alias-border-l1, var(--border-subtle));
}

.files-tab__search {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 6px;
  height: 26px;
  padding: 0 8px;
  border-radius: var(--dsw-radius-sm, 8px);
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  background: var(--dsw-specific-input-major, var(--bg-sunken));
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.files-tab__search:focus-within {
  border-color: var(--dsw-alias-brand-primary-new-colorprimary-new-color, var(--accent));
}

.files-tab__input {
  flex: 1;
  min-width: 0;
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 12px;
}

.files-tab__input:focus {
  outline: none;
}

.files-tab__icon-btn {
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  border-radius: var(--dsw-radius-sm, 8px);
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  cursor: pointer;
}

.files-tab__icon-btn:hover:not(:disabled) {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.files-tab__icon-btn:disabled {
  opacity: 0.45;
  cursor: default;
}

.files-tab__root {
  padding: 4px 12px;
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 11px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  border-bottom: 0.5px solid var(--dsw-alias-border-l1, var(--border-subtle));
}

.files-tab__body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 6px 6px 12px;
}

.files-tab__list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.files-row {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  min-height: 26px;
  padding: 3px 8px;
  border-radius: var(--dsw-radius-xs, 4px);
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 12.5px;
  text-align: left;
  cursor: pointer;
}

.files-row:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.files-row__twist {
  flex: none;
  width: 12px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.files-row__icon {
  flex: none;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.files-row__icon--dir {
  color: var(--dsw-static-amber-500, var(--warning));
}

.files-row__icon.is-ts {
  color: var(--dsw-static-blue-500, var(--accent));
}

.files-row__icon.is-vue {
  color: var(--dsw-static-green-500, var(--success));
}

.files-row__icon.is-py {
  color: var(--dsw-static-amber-400, var(--warning));
}

.files-row__icon.is-doc {
  color: var(--dsw-static-violet-400, var(--thinking));
}

.files-row__icon.is-style {
  color: var(--dsw-static-deepseek-400, var(--accent-text));
}

.files-row__name {
  flex: 1;
  min-width: 0;
}

.files-row__meta {
  flex: none;
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 10.5px;
  color: var(--dsw-alias-label-caption, var(--text-muted));
}

.files-tab__error {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 8px;
  padding: 10px 12px;
  border-radius: var(--dsw-radius-sm, 8px);
  background: var(--dsw-alias-interactive-bg-hover-danger, var(--danger-soft));
  color: var(--dsw-alias-state-error-primary, var(--danger));
  font-size: 12px;
}

.files-tab__empty {
  padding: 24px 12px;
  text-align: center;
  font-size: 12.5px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.ellipsis {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
