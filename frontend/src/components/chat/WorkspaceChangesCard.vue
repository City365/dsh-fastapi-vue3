<script setup lang="ts">
/**
 * WorkspaceChangesCard — 1:1 Vue 3 port of DeepSeek Harness
 * `ui-workspace-changes` turn-tail summary card.
 *
 * Scans a turn's `tool/call` + successful `tool/result` pairs for file
 * mutations (`write`, `edit`, `apply_patch`), deduplicates by normalized path,
 * computes operation badges (`新建` / `修改` / `删除`) and approximate
 * `+added / -removed` line deltas, and renders a collapsible changes card.
 */
import { computed, ref } from 'vue'
import {
  asRecord,
  type FileDiff,
  type SessionEvent,
  type ToolCallData,
  type ToolResultData,
} from '@/api/types'
import { useDockStore } from '@/stores/dock'
import Icon from '@/components/common/Icon.vue'

type ChangeOp = 'create' | 'modify' | 'delete'

interface FileChangeEntry {
  path: string
  basename: string
  dir: string
  op: ChangeOp
  added: number
  removed: number
}

const WRITE_TOOLS = new Set(['write', 'write_file', 'create_file', 'fs_write'])
const EDIT_TOOLS = new Set(['edit', 'edit_file', 'replace_in_file', 'str_replace', 'fs_edit', 'multi_edit'])
const PATCH_TOOLS = new Set(['apply_patch', 'patch', 'patch_file'])
const DELETE_TOOLS = new Set(['delete', 'delete_file', 'remove_file', 'rm_file'])

const props = defineProps<{
  events: SessionEvent[]
  sessionId: string | null
}>()

const emit = defineEmits<{
  'open-file': [path: string]
}>()

const dockStore = useDockStore()
const expanded = ref(true)

function normalizePath(raw: string): string {
  const cleaned = raw.trim().replace(/\\/g, '/').replace(/^\.\//, '')
  return cleaned
}

function splitPath(normalized: string): { basename: string; dir: string } {
  const idx = normalized.lastIndexOf('/')
  if (idx === -1) return { basename: normalized, dir: '' }
  return {
    basename: normalized.slice(idx + 1) || normalized,
    dir: normalized.slice(0, idx),
  }
}

function countLines(text: string): number {
  if (text === '') return 0
  const lines = text.split(/\r?\n/)
  if (lines.length > 0 && lines[lines.length - 1] === '') lines.pop()
  return lines.length
}

/**
 * Approximate line additions and removals between two strings.
 * Uses a fast multiset/prefix-suffix diff for bounded runtime on large files.
 */
function estimateLineDelta(oldText: string, newText: string): { added: number; removed: number } {
  if (oldText === newText) return { added: 0, removed: 0 }
  if (oldText === '') return { added: countLines(newText), removed: 0 }
  if (newText === '') return { added: 0, removed: countLines(oldText) }

  const oldLines = oldText.split(/\r?\n/)
  const newLines = newText.split(/\r?\n/)

  let start = 0
  while (start < oldLines.length && start < newLines.length && oldLines[start] === newLines[start]) {
    start += 1
  }

  let oldEnd = oldLines.length - 1
  let newEnd = newLines.length - 1
  while (oldEnd >= start && newEnd >= start && oldLines[oldEnd] === newLines[newEnd]) {
    oldEnd -= 1
    newEnd -= 1
  }

  const oldSlice = oldLines.slice(start, oldEnd + 1)
  const newSlice = newLines.slice(start, newEnd + 1)

  if (oldSlice.length === 0) return { added: newSlice.length, removed: 0 }
  if (newSlice.length === 0) return { added: 0, removed: oldSlice.length }

  // Small slices use exact LCS; large slices fall back to line-frequency overlap.
  if (oldSlice.length * newSlice.length <= 40_000) {
    const cols = newSlice.length + 1
    let prev = new Uint16Array(cols)
    let curr = new Uint16Array(cols)
    for (let i = 1; i <= oldSlice.length; i += 1) {
      const a = oldSlice[i - 1]
      for (let j = 1; j <= newSlice.length; j += 1) {
        if (a === newSlice[j - 1]) {
          curr[j] = (prev[j - 1] ?? 0) + 1
        } else {
          const up = prev[j] ?? 0
          const left = curr[j - 1] ?? 0
          curr[j] = up >= left ? up : left
        }
      }
      const swap = prev
      prev = curr
      curr = swap
      curr.fill(0)
    }
    const common = prev[newSlice.length] ?? 0
    return {
      added: Math.max(0, newSlice.length - common),
      removed: Math.max(0, oldSlice.length - common),
    }
  }

  const freq = new Map<string, number>()
  for (const line of oldSlice) {
    freq.set(line, (freq.get(line) ?? 0) + 1)
  }
  let matched = 0
  for (const line of newSlice) {
    const count = freq.get(line) ?? 0
    if (count > 0) {
      matched += 1
      freq.set(line, count - 1)
    }
  }
  return {
    added: Math.max(0, newSlice.length - matched),
    removed: Math.max(0, oldSlice.length - matched),
  }
}

function mergeOp(existing: ChangeOp, next: ChangeOp): ChangeOp {
  if (next === 'delete') return 'delete'
  if (existing === 'create') return 'create'
  if (existing === 'delete' && next === 'create') return 'modify'
  return next
}

function pickString(record: Record<string, unknown>, keys: readonly string[]): string | null {
  for (const key of keys) {
    const value = record[key]
    if (typeof value === 'string' && value.trim() !== '') return value
  }
  return null
}

function parsePatchText(patchText: string): Array<{ path: string; op: ChangeOp; added: number; removed: number }> {
  const entries: Array<{ path: string; op: ChangeOp; added: number; removed: number }> = []
  let current: { path: string; op: ChangeOp; added: number; removed: number } | null = null

  const flush = () => {
    if (current && current.path !== '') entries.push(current)
    current = null
  }

  for (const rawLine of patchText.split(/\r?\n/)) {
    const addMatch = /^\*\*\* Add File:\s*(.+)$/.exec(rawLine)
    if (addMatch?.[1]) {
      flush()
      current = { path: normalizePath(addMatch[1]), op: 'create', added: 0, removed: 0 }
      continue
    }
    const updateMatch = /^\*\*\* Update File:\s*(.+)$/.exec(rawLine)
    if (updateMatch?.[1]) {
      flush()
      current = { path: normalizePath(updateMatch[1]), op: 'modify', added: 0, removed: 0 }
      continue
    }
    const deleteMatch = /^\*\*\* Delete File:\s*(.+)$/.exec(rawLine)
    if (deleteMatch?.[1]) {
      flush()
      current = { path: normalizePath(deleteMatch[1]), op: 'delete', added: 0, removed: 0 }
      continue
    }
    const unifiedNew = /^\+\+\+\s+(?:b\/)?(.+)$/.exec(rawLine)
    if (unifiedNew?.[1] && unifiedNew[1].trim() !== '/dev/null') {
      flush()
      current = { path: normalizePath(unifiedNew[1]), op: 'modify', added: 0, removed: 0 }
      continue
    }
    const unifiedDel = /^---\s+(?:a\/)?(.+)$/.exec(rawLine)
    if (unifiedDel?.[1] && !current && unifiedDel[1].trim() !== '/dev/null') {
      current = { path: normalizePath(unifiedDel[1]), op: 'modify', added: 0, removed: 0 }
      continue
    }

    if (!current) continue
    if (rawLine.startsWith('+') && !rawLine.startsWith('+++')) {
      current.added += 1
    } else if (rawLine.startsWith('-') && !rawLine.startsWith('---')) {
      current.removed += 1
    }
  }
  flush()
  return entries
}

function parseJsonArgs(raw: string): Record<string, unknown> {
  if (!raw || raw.trim() === '') return {}
  try {
    const parsed: unknown = JSON.parse(raw)
    return asRecord(parsed)
  } catch {
    return {}
  }
}

const changes = computed<FileChangeEntry[]>(() => {
  const callsById = new Map<string, ToolCallData>()
  for (const event of props.events) {
    if (event.type !== 'tool/call') continue
    const data = event.data as unknown as ToolCallData
    if (typeof data.callId === 'string' && data.callId !== '') {
      callsById.set(data.callId, data)
    }
  }

  const byPath = new Map<string, FileChangeEntry>()

  function recordChange(rawPath: string, op: ChangeOp, added: number, removed: number): void {
    const path = normalizePath(rawPath)
    if (path === '') return
    const existing = byPath.get(path)
    if (existing) {
      existing.op = mergeOp(existing.op, op)
      existing.added += added
      existing.removed += removed
      return
    }
    const { basename, dir } = splitPath(path)
    byPath.set(path, {
      path,
      basename,
      dir,
      op,
      added,
      removed,
    })
  }

  for (const event of props.events) {
    if (event.type !== 'tool/result') continue
    const result = event.data as unknown as ToolResultData
    if (result.error || result.message?.isError === true) continue

    const callId = result.message?.toolCallId
    const call = typeof callId === 'string' ? callsById.get(callId) : undefined
    const toolName = (call?.name ?? '').trim().toLowerCase()
    const meta = result.meta ?? null

    const isMutationTool =
      WRITE_TOOLS.has(toolName) ||
      EDIT_TOOLS.has(toolName) ||
      PATCH_TOOLS.has(toolName) ||
      DELETE_TOOLS.has(toolName)

    // Prefer authoritative `meta.diffs` when present on a mutation or diff card.
    const diffs: FileDiff[] = Array.isArray(meta?.diffs) ? meta.diffs : []
    if (diffs.length > 0 && (isMutationTool || meta?.card === 'diff' || !call)) {
      for (const diff of diffs) {
        if (typeof diff.path !== 'string' || diff.path.trim() === '') continue
        const oldText = typeof diff.oldText === 'string' ? diff.oldText : ''
        const newText = typeof diff.newText === 'string' ? diff.newText : ''
        let op: ChangeOp = 'modify'
        if (meta?.operation === 'delete' || (oldText !== '' && newText === '' && DELETE_TOOLS.has(toolName))) {
          op = 'delete'
        } else if (
          meta?.operation === 'create' ||
          ((diff.oldText === null || diff.oldText === undefined || oldText === '') && newText !== '')
        ) {
          op = 'create'
        }
        const delta = estimateLineDelta(oldText, newText)
        recordChange(diff.path, op, delta.added, delta.removed)
      }
      continue
    }

    if (!isMutationTool || !call) continue

    const args = parseJsonArgs(call.arguments)

    if (PATCH_TOOLS.has(toolName)) {
      const patchText = pickString(args, ['patch', 'input', 'diff', 'patchText', 'patch_text'])
      if (patchText !== null) {
        const parsed = parsePatchText(patchText)
        if (parsed.length > 0) {
          for (const item of parsed) {
            recordChange(item.path, item.op, item.added, item.removed)
          }
          continue
        }
      }
    }

    const targetPath =
      pickString(args, ['path', 'file_path', 'filePath', 'target_file', 'filename']) ??
      (typeof meta?.path === 'string' ? meta.path : null)

    if (targetPath === null) continue

    if (DELETE_TOOLS.has(toolName) || meta?.operation === 'delete') {
      recordChange(targetPath, 'delete', 0, 0)
    } else if (WRITE_TOOLS.has(toolName)) {
      const content = pickString(args, ['content', 'text', 'new_text', 'newText']) ?? ''
      const op: ChangeOp = meta?.operation === 'modify' || meta?.operation === 'overwrite' ? 'modify' : 'create'
      recordChange(targetPath, op, countLines(content), 0)
    } else {
      const oldStr = pickString(args, ['old_string', 'old_text', 'oldText', 'search', 'target']) ?? ''
      const newStr = pickString(args, ['new_string', 'new_text', 'newText', 'replacement', 'replace']) ?? ''
      const delta = estimateLineDelta(oldStr, newStr)
      recordChange(targetPath, 'modify', delta.added, delta.removed)
    }
  }

  return [...byPath.values()]
})

const totalAdded = computed(() => changes.value.reduce((sum, item) => sum + item.added, 0))
const totalRemoved = computed(() => changes.value.reduce((sum, item) => sum + item.removed, 0))

function opLabel(op: ChangeOp): string {
  switch (op) {
    case 'create':
      return '新建'
    case 'modify':
      return '修改'
    case 'delete':
      return '删除'
  }
}

function onOpenFile(path: string): void {
  emit('open-file', path)
  if (props.sessionId && props.sessionId.trim() !== '') {
    dockStore.openResource(props.sessionId, path)
  }
}
</script>

<template>
  <section v-if="changes.length > 0" class="changes-card" aria-label="工作区文件变更">
    <button
      type="button"
      class="changes-card__header"
      :aria-expanded="expanded"
      @click="expanded = !expanded"
    >
      <span class="changes-card__title-group">
        <span class="changes-card__icon" aria-hidden="true">
          <Icon name="file" :size="14" />
        </span>
        <span class="changes-card__title">工作区变更</span>
        <span class="changes-card__count">{{ changes.length }} 个文件</span>
      </span>

      <span class="changes-card__summary">
        <span v-if="totalAdded > 0" class="changes-card__delta is-add">+{{ totalAdded }}</span>
        <span v-if="totalRemoved > 0" class="changes-card__delta is-del">-{{ totalRemoved }}</span>
        <span class="changes-card__chevron" :class="{ 'is-open': expanded }" aria-hidden="true">
          <Icon name="chevronDown" :size="13" />
        </span>
      </span>
    </button>

    <ul v-if="expanded" class="changes-card__list">
      <li v-for="item in changes" :key="item.path">
        <button
          type="button"
          class="changes-row"
          :title="`打开 ${item.path}`"
          @click="onOpenFile(item.path)"
        >
          <span class="changes-row__badge" :class="`is-${item.op}`">
            {{ opLabel(item.op) }}
          </span>
          <span class="changes-row__path">
            <span class="changes-row__name ellipsis">{{ item.basename }}</span>
            <span v-if="item.dir" class="changes-row__dir ellipsis">{{ item.dir }}</span>
          </span>
          <span class="changes-row__stats">
            <span v-if="item.added > 0" class="changes-card__delta is-add">+{{ item.added }}</span>
            <span v-if="item.removed > 0" class="changes-card__delta is-del">-{{ item.removed }}</span>
          </span>
        </button>
      </li>
    </ul>
  </section>
</template>

<style scoped>
.changes-card {
  margin-top: 10px;
  border-radius: var(--dsw-radius-md, var(--radius-md, 10px));
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  background: var(--dsw-alias-card-fill, var(--bg-panel));
  overflow: hidden;
}

.changes-card__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  width: 100%;
  padding: 8px 12px;
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font: inherit;
  font-size: 12.5px;
  text-align: left;
  cursor: pointer;
  transition: background var(--transition-fast, 120ms ease);
}

.changes-card__header:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.changes-card__title-group {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}

.changes-card__icon {
  display: inline-flex;
  align-items: center;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.changes-card__title {
  font-weight: 500;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.changes-card__count {
  padding: 1px 6px;
  border-radius: var(--radius-pill, 999px);
  background: var(--dsw-alias-bg-module-platform, var(--bg-surface));
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 11px;
}

.changes-card__summary {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex: none;
}

.changes-card__delta {
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 11.5px;
  font-variant-numeric: tabular-nums;
  font-weight: 500;
}

.changes-card__delta.is-add {
  color: var(--dsw-alias-file-diff-added-marker, var(--diff-add-text, var(--success)));
}

.changes-card__delta.is-del {
  color: var(--dsw-alias-file-diff-deleted-marker, var(--diff-del-text, var(--danger)));
}

.changes-card__chevron {
  display: inline-flex;
  align-items: center;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  transform: rotate(-90deg);
  transition: transform 140ms ease;
}

.changes-card__chevron.is-open {
  transform: rotate(0deg);
}

.changes-card__list {
  list-style: none;
  margin: 0;
  padding: 4px 6px 6px;
  border-top: 0.5px solid var(--dsw-alias-border-l1, var(--border-subtle));
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.changes-row {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 5px 8px;
  border-radius: var(--dsw-radius-xs, var(--radius-sm, 6px));
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 12.5px;
  text-align: left;
  cursor: pointer;
  transition: background var(--transition-fast, 120ms ease);
}

.changes-row:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.changes-row:focus-visible {
  outline: 1.5px solid var(--dsw-alias-link, var(--accent));
  outline-offset: -1px;
}

.changes-row__badge {
  flex: none;
  padding: 1px 6px;
  border-radius: var(--radius-xs, 4px);
  font-size: 10.5px;
  font-weight: 500;
  line-height: 1.45;
}

.changes-row__badge.is-create {
  background: var(--success-soft, rgba(34, 197, 94, 0.12));
  color: var(--dsw-alias-state-success-primary, var(--success));
}

.changes-row__badge.is-modify {
  background: var(--accent-soft, rgba(86, 134, 254, 0.14));
  color: var(--dsw-alias-link, var(--accent-text));
}

.changes-row__badge.is-delete {
  background: var(--danger-soft, rgba(239, 68, 68, 0.12));
  color: var(--dsw-alias-state-error-primary, var(--danger));
}

.changes-row__path {
  display: flex;
  align-items: baseline;
  gap: 6px;
  min-width: 0;
  flex: 1;
}

.changes-row__name {
  flex: none;
  max-width: 55%;
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 12px;
  font-weight: 500;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.changes-row__dir {
  min-width: 0;
  flex: 1;
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 11px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.changes-row__stats {
  flex: none;
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.ellipsis {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

@media (prefers-reduced-motion: reduce) {
  .changes-card__header,
  .changes-card__chevron,
  .changes-row {
    transition: none;
  }
}
</style>
