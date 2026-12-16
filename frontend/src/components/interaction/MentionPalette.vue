<script setup lang="ts">
/**
 * Workspace `@` mention palette — Vue 3 port of `ui-reference` / `ui-input-trigger`.
 *
 * Fetches the active session's workspace file tree via `getFileTree(sessionId)`
 * and filters relative file paths by `query` so typing `@` lets users reference
 * real workspace files directly in the composer.
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { getFileTree, type FileTreeNode } from '@/api/workspace'
import { request } from '@/api/http'
import Icon from '@/components/common/Icon.vue'

export interface MentionItem {
  kind: 'file' | 'session'
  label: string
  value: string
  dirHint?: string
  isDir?: boolean
}

const props = defineProps<{
  open: boolean
  query: string
  sessionId: string | null
  selectedIndex: number
}>()

const emit = defineEmits<{
  select: [item: { kind: 'file' | 'session'; label: string; value: string }]
  close: []
}>()

const cardEl = ref<HTMLElement | null>(null)
const rowRefs = ref<HTMLElement[]>([])
const loading = ref(false)
const errorText = ref<string | null>(null)
const files = ref<MentionItem[]>([])

function flattenTree(nodes: FileTreeNode[], out: MentionItem[] = []): MentionItem[] {
  for (const node of nodes) {
    const rel = node.relPath ?? node.path
    const slashIdx = rel.lastIndexOf('/')
    const dirHint = slashIdx > 0 ? rel.slice(0, slashIdx) : ''
    if (!node.isDir) {
      out.push({
        kind: 'file',
        label: node.name,
        value: rel,
        dirHint,
        isDir: false,
      })
    }
    if (Array.isArray(node.children) && node.children.length > 0) {
      flattenTree(node.children, out)
    }
  }
  return out
}

let fetchVersion = 0

async function fetchWorkspaceFiles(): Promise<void> {
  const version = ++fetchVersion
  const sid = props.sessionId
  if (!sid) {
    files.value = []
    errorText.value = null
    return
  }
  files.value = []
  loading.value = true
  errorText.value = null
  try {
    const [tree, references] = await Promise.allSettled([
      getFileTree(sid, undefined, 4),
      request<{ label: string; value: string }[]>(`/sessions/${encodeURIComponent(sid)}/references`),
    ])
    if (version !== fetchVersion || sid !== props.sessionId) return
    if (tree.status === 'rejected' && references.status === 'rejected') throw tree.reason
    const sessions: MentionItem[] = references.status === 'fulfilled'
      ? references.value.map(item => ({ ...item, kind: 'session', dirHint: '历史会话' })) : []
    files.value = [...sessions, ...flattenTree(tree.status === 'fulfilled' ? tree.value.entries : [])]
  } catch (error) {
    if (version !== fetchVersion) return
    errorText.value = error instanceof Error ? error.message : '加载工作区文件列表失败'
  } finally {
    if (version === fetchVersion) loading.value = false
  }
}

watch(
  () => [props.open, props.sessionId] as const,
  ([isOpen]) => {
    if (isOpen) {
      void fetchWorkspaceFiles()
    } else {
      ++fetchVersion
      files.value = []
      loading.value = false
    }
  },
  { immediate: true },
)

const normalizedQuery = computed(() => props.query.trim().replace(/^@+/, '').toLowerCase())

const filteredItems = computed<MentionItem[]>(() => {
  const q = normalizedQuery.value
  const list = files.value
  if (q === '') return list.slice(0, 90)

  const scored: Array<{ item: MentionItem; score: number }> = []
  for (const item of list) {
    const labelLower = item.label.toLowerCase()
    const pathLower = item.kind === 'session' ? labelLower : item.value.toLowerCase()
    if (labelLower === q || pathLower === q) {
      scored.push({ item, score: 0 })
    } else if (labelLower.startsWith(q)) {
      scored.push({ item, score: 1 })
    } else if (labelLower.includes(q)) {
      scored.push({ item, score: 2 })
    } else if (pathLower.includes(q)) {
      scored.push({ item, score: 3 })
    }
  }
  scored.sort((a, b) => a.score - b.score || a.item.value.localeCompare(b.item.value))
  return scored.slice(0, 40).map((entry) => entry.item)
})

const activeIndex = computed<number>(() => {
  const len = filteredItems.value.length
  if (len === 0) return -1
  return ((props.selectedIndex % len) + len) % len
})

watch(
  () => [props.open, activeIndex.value] as const,
  async ([isOpen, idx]) => {
    if (!isOpen || idx < 0) return
    await nextTick()
    const el = rowRefs.value[idx]
    el?.scrollIntoView({ block: 'nearest' })
  },
)

function selectItem(item: MentionItem): void {
  emit('select', {
    kind: item.kind,
    label: item.label,
    value: item.value,
  })
}

function onDocumentMousedown(event: MouseEvent): void {
  if (!props.open) return
  const target = event.target as Node | null
  if (cardEl.value && target && !cardEl.value.contains(target)) {
    emit('close')
  }
}

function onDocumentKeydown(event: KeyboardEvent): void {
  if (props.open && event.key === 'Escape') {
    event.stopPropagation()
    emit('close')
  }
}

onMounted(() => {
  document.addEventListener('mousedown', onDocumentMousedown)
  document.addEventListener('keydown', onDocumentKeydown)
})

onBeforeUnmount(() => {
  document.removeEventListener('mousedown', onDocumentMousedown)
  document.removeEventListener('keydown', onDocumentKeydown)
})

defineExpose({
  filteredItems,
})
</script>

<template>
  <div
    v-if="open"
    ref="cardEl"
    class="mention-palette"
    role="listbox"
    aria-label="引用工作区文件或会话"
  >
    <div class="mention-palette__header">
      <span class="mention-palette__title">引用工作区文件或会话</span>
      <span class="mention-palette__hint">↑↓ 选择 · Enter 插入 · Esc 关闭</span>
    </div>

    <div v-if="!sessionId" class="mention-palette__status">
      请先打开或新建一个会话以浏览工作区文件
    </div>

    <div v-else-if="loading" class="mention-palette__status">
      <Icon name="refresh" :size="13" class="mention-spin" />
      <span>正在加载工作区文件…</span>
    </div>

    <div v-else-if="errorText" class="mention-palette__error">
      <span class="mention-palette__error-text">{{ errorText }}</span>
      <button type="button" class="mention-palette__retry" @click="fetchWorkspaceFiles()">
        重试
      </button>
    </div>

    <div v-else-if="filteredItems.length === 0" class="mention-palette__status">
      未找到与 “@{{ normalizedQuery }}” 匹配的工作区文件或会话
    </div>

    <div v-else class="mention-palette__viewport">
      <button
        v-for="(item, idx) in filteredItems"
        :key="item.value"
        :ref="(el) => { if (el) rowRefs[idx] = el as HTMLElement }"
        type="button"
        role="option"
        class="mention-row"
        :class="{ 'mention-row--active': idx === activeIndex }"
        :aria-selected="idx === activeIndex"
        @mousedown.prevent="selectItem(item)"
      >
        <Icon name="file" :size="14" class="mention-row__icon" />
        <span class="mention-row__label">{{ item.label }}</span>
        <span v-if="item.dirHint" class="mention-row__dir">{{ item.dirHint }}</span>
      </button>
    </div>
  </div>
</template>

<style scoped>
.mention-palette {
  position: absolute;
  left: 0;
  right: 0;
  bottom: calc(100% + 6px);
  z-index: 110;
  display: flex;
  flex-direction: column;
  max-height: 300px;
  overflow: hidden;
  padding: 4px;
  border: 1px solid var(--border-base, var(--dsw-alias-border-l2));
  border-radius: var(--dsw-radius-lg, 14px);
  background: var(--bg-elevated, var(--dsw-alias-bg-layer-2));
  box-shadow: var(--shadow-pop, 0 12px 36px rgb(0 0 0 / 32%));
}

.mention-palette__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 5px 8px 6px;
  border-bottom: 1px solid var(--border-subtle, var(--dsw-alias-border-l1));
  margin-bottom: 3px;
}

.mention-palette__title {
  color: var(--text-secondary, var(--dsw-alias-label-secondary));
  font-size: 11.5px;
  font-weight: 600;
}

.mention-palette__hint {
  color: var(--text-muted, var(--dsw-alias-label-caption));
  font-size: 11px;
}

.mention-palette__viewport {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-height: 0;
  overflow-y: auto;
}

.mention-palette__status {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 12px 10px;
  color: var(--text-muted, var(--dsw-alias-label-tertiary));
  font-size: 12.5px;
}

.mention-palette__error {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 10px;
  color: var(--danger, var(--dsw-static-red-400));
  font-size: 12px;
}

.mention-palette__error-text {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.mention-palette__retry {
  flex: none;
  padding: 3px 8px;
  border: 1px solid var(--border-base, var(--dsw-alias-border-l3));
  border-radius: var(--radius-xs, 4px);
  background: transparent;
  color: var(--text-primary, var(--dsw-alias-label-primary));
  font-size: 11.5px;
  cursor: pointer;
}

.mention-palette__retry:hover {
  background: var(--bg-hover, var(--dsw-alias-interactive-bg-hover));
}

.mention-row {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 6px 9px;
  border: none;
  border-radius: var(--dsw-radius-md, 10px);
  background: transparent;
  color: var(--text-primary, var(--dsw-alias-label-primary));
  text-align: left;
  cursor: pointer;
  transition: background-color var(--transition-fast, 120ms ease);
}

.mention-row:hover,
.mention-row--active {
  background: var(--bg-selected, var(--dsw-alias-interactive-bg-hover));
}

.mention-row__icon {
  flex: none;
  color: var(--text-muted, var(--dsw-alias-label-tertiary));
}

.mention-row__label {
  flex: none;
  font-family: var(--font-mono, var(--ds-font-family-code));
  font-size: 12.5px;
  font-weight: 500;
  color: var(--text-primary, var(--dsw-alias-label-primary));
}

.mention-row__dir {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-muted, var(--dsw-alias-label-caption));
  font-family: var(--font-mono, var(--ds-font-family-code));
  font-size: 11.5px;
}

.mention-spin {
  animation: mention-rotate 1s linear infinite;
}

@keyframes mention-rotate {
  from {
    transform: rotate(0deg);
  }
  to {
    transform: rotate(360deg);
  }
}
</style>
