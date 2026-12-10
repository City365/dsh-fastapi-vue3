<script setup lang="ts">
/**
 * TrajectoryTab — 1:1 Vue 3 port of DeepSeek Harness `ui-trajectory`
 * chronological session event inspector for DockWorkbench.
 *
 * Reads live `events` from `useSessionStore()`, provides search and category
 * filtering (`全部` / `消息` / `工具` / `压缩` / `生命周期` / `请求`), relative
 * timestamp deltas, `surfaceOp` pills, expandable pretty-printed JSON payloads,
 * and one-click JSON copy.
 */
import { computed, onBeforeUnmount, ref } from 'vue'
import { storeToRefs } from 'pinia'
import {
  asRecord,
  textOf,
  type AssistantMessageData,
  type SessionEvent,
  type SurfaceOp,
  type ToolCallData,
  type ToolResultData,
  type TurnEndData,
  type UserMessage,
} from '@/api/types'
import { useSessionStore } from '@/stores/session'
import { formatDate } from '@/utils/format'
import Icon from '@/components/common/Icon.vue'

type EventCategory = 'all' | 'message' | 'tool' | 'compaction' | 'lifecycle' | 'request'

interface CategoryDef {
  id: EventCategory
  label: string
}

interface TrajectoryRow {
  event: SessionEvent
  category: Exclude<EventCategory, 'all'> | 'other'
  deltaMs: number
  preview: string
  surfaceLabel: string | null
  surfaceKind: 'append' | 'replace' | null
}

const CATEGORIES: readonly CategoryDef[] = [
  { id: 'all', label: '全部' },
  { id: 'message', label: '消息' },
  { id: 'tool', label: '工具' },
  { id: 'compaction', label: '压缩' },
  { id: 'lifecycle', label: '生命周期' },
  { id: 'request', label: '请求' },
]

const props = defineProps<{
  sessionId: string
}>()

const sessionStore = useSessionStore()
const { events, messages, sessionId: activeSessionId } = storeToRefs(sessionStore)

const query = ref('')
const activeCategory = ref<EventCategory>('all')
const expandedSeqs = ref<Set<number>>(new Set())
const dataOnlyMode = ref(false)
const copiedSeq = ref<number | null>(null)
let copyTimer: ReturnType<typeof setTimeout> | null = null

const scopedEvents = computed<SessionEvent[]>(() => {
  if (activeSessionId.value !== null && activeSessionId.value !== props.sessionId) {
    return []
  }
  return events.value
})

function classifyEvent(type: string): Exclude<EventCategory, 'all'> | 'other' {
  if (
    type === 'user/message' ||
    type === 'assistant/message' ||
    type === 'assistant/attempt' ||
    type === 'system/message' ||
    type === 'developer/message' ||
    type.endsWith('/message')
  ) {
    return 'message'
  }
  if (type.startsWith('tool/')) return 'tool'
  if (type.startsWith('compaction/')) return 'compaction'
  if (
    type.startsWith('turn/') ||
    type.startsWith('step/') ||
    type.startsWith('session/') ||
    type.startsWith('retry/') ||
    type.startsWith('error/')
  ) {
    return 'lifecycle'
  }
  if (type.startsWith('request/') || type.startsWith('llm/') || type.startsWith('model/')) {
    return 'request'
  }
  return 'other'
}

function formatSurfaceOp(op: SurfaceOp | undefined): { label: string | null; kind: 'append' | 'replace' | null } {
  if (op === undefined) return { label: null, kind: null }
  if (op === 'append') return { label: 'append', kind: 'append' }
  if (typeof op === 'object' && op.op === 'replace') {
    return { label: `replace ${op.startSeq}–${op.endSeq}`, kind: 'replace' }
  }
  return { label: null, kind: null }
}

function summarizeEvent(event: SessionEvent): string {
  const rec = asRecord(event.data)
  switch (event.type) {
    case 'user/message': {
      const text = textOf((event.data as unknown as UserMessage)?.content).replace(/\s+/g, ' ').trim()
      return text.slice(0, 90)
    }
    case 'assistant/message':
    case 'assistant/attempt': {
      const data = event.data as unknown as AssistantMessageData
      const text = textOf(data?.message?.content).replace(/\s+/g, ' ').trim()
      if (text) return text.slice(0, 90)
      const count = data?.message?.content?.length ?? 0
      return count > 0 ? `${count} blocks` : ''
    }
    case 'tool/call': {
      const data = event.data as unknown as ToolCallData
      return `${data.name ?? 'tool'}(${(data.arguments ?? '').slice(0, 48)})`
    }
    case 'tool/result': {
      const data = event.data as unknown as ToolResultData
      if (data.error?.code) return `error: ${data.error.code}`
      const card = data.meta?.card
      const path = data.meta?.path
      if (path) return `${card ?? 'result'} · ${path}`
      return data.message?.isError ? 'isError' : (card ?? 'ok')
    }
    case 'turn/start':
      return typeof rec.turn === 'number' ? `turn ${rec.turn}` : ''
    case 'turn/end': {
      const data = event.data as unknown as TurnEndData
      const kind = data?.reason?.kind ?? 'ended'
      return typeof data?.turn === 'number' ? `turn ${data.turn} · ${kind}` : kind
    }
    case 'step/start':
    case 'step/end': {
      const turn = typeof rec.turn === 'number' ? `T${rec.turn}` : ''
      const step = typeof rec.step === 'number' ? `S${rec.step}` : ''
      return [turn, step].filter(Boolean).join(' ')
    }
    case 'request/context': {
      const provider = typeof rec.provider === 'string' ? rec.provider : ''
      const model = typeof rec.model === 'string' ? rec.model : ''
      return [provider, model].filter(Boolean).join(' / ')
    }
    case 'compaction/summary': {
      const shadowed = Array.isArray(rec.shadowedSeqs) ? rec.shadowedSeqs.length : 0
      return shadowed > 0 ? `shadowed ${shadowed} seqs` : ''
    }
    default:
      return ''
  }
}

const allRows = computed<TrajectoryRow[]>(() => {
  const list = scopedEvents.value
  const rows: TrajectoryRow[] = []
  for (let i = 0; i < list.length; i += 1) {
    const event = list[i]!
    const prev = i > 0 ? list[i - 1]! : null
    const deltaMs = prev ? Math.max(0, event.time - prev.time) : 0
    const surface = formatSurfaceOp(event.surfaceOp)
    rows.push({
      event,
      category: classifyEvent(event.type),
      deltaMs,
      preview: summarizeEvent(event),
      surfaceLabel: surface.label,
      surfaceKind: surface.kind,
    })
  }
  return rows
})

const categoryCounts = computed<Record<EventCategory, number>>(() => {
  const counts: Record<EventCategory, number> = {
    all: allRows.value.length,
    message: 0,
    tool: 0,
    compaction: 0,
    lifecycle: 0,
    request: 0,
  }
  for (const row of allRows.value) {
    if (row.category !== 'other') {
      counts[row.category] += 1
    }
  }
  return counts
})

const summaryStats = computed(() => {
  let turns = 0
  let steps = 0
  let surfaceEvents = 0
  for (const event of scopedEvents.value) {
    if (event.type === 'turn/start') turns += 1
    if (event.type === 'step/start') steps += 1
    if (event.surfaceOp !== undefined) surfaceEvents += 1
  }
  return {
    totalEvents: scopedEvents.value.length,
    turns,
    steps,
    surfaceMessages: surfaceEvents > 0 ? surfaceEvents : messages.value.length,
  }
})

const filteredRows = computed<TrajectoryRow[]>(() => {
  const q = query.value.trim().toLowerCase()
  return allRows.value.filter((row) => {
    if (activeCategory.value !== 'all' && row.category !== activeCategory.value) {
      return false
    }
    if (q === '') return true
    if (`#${row.event.seq}`.includes(q) || String(row.event.seq).includes(q)) return true
    if (row.event.type.toLowerCase().includes(q)) return true
    if (row.preview.toLowerCase().includes(q)) return true
    if (row.surfaceLabel && row.surfaceLabel.toLowerCase().includes(q)) return true
    try {
      return JSON.stringify(row.event.data).toLowerCase().includes(q)
    } catch {
      return false
    }
  })
})

function formatDelta(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return '+0ms'
  if (ms < 1000) return `+${Math.round(ms)}ms`
  if (ms < 60_000) return `+${(ms / 1000).toFixed(ms < 10_000 ? 2 : 1)}s`
  const whole = Math.round(ms / 1000)
  return `+${Math.floor(whole / 60)}m${String(whole % 60).padStart(2, '0')}s`
}

function isExpanded(seq: number): boolean {
  return expandedSeqs.value.has(seq)
}

function toggleRow(seq: number): void {
  const next = new Set(expandedSeqs.value)
  if (next.has(seq)) next.delete(seq)
  else next.add(seq)
  expandedSeqs.value = next
}

function collapseAll(): void {
  expandedSeqs.value = new Set()
}

function prettyJson(event: SessionEvent): string {
  const target = dataOnlyMode.value ? event.data : event
  try {
    return JSON.stringify(target, null, 2)
  } catch {
    return String(target)
  }
}

async function copyEventJson(event: SessionEvent): Promise<void> {
  const payload = prettyJson(event)
  let ok = false
  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(payload)
      ok = true
    }
  } catch {
    ok = false
  }
  if (!ok && typeof document !== 'undefined') {
    try {
      const textarea = document.createElement('textarea')
      textarea.value = payload
      textarea.style.position = 'fixed'
      textarea.style.opacity = '0'
      document.body.appendChild(textarea)
      textarea.select()
      ok = document.execCommand('copy')
      document.body.removeChild(textarea)
    } catch {
      ok = false
    }
  }
  if (!ok) return
  copiedSeq.value = event.seq
  if (copyTimer !== null) clearTimeout(copyTimer)
  copyTimer = setTimeout(() => {
    copiedSeq.value = null
    copyTimer = null
  }, 1500)
}

onBeforeUnmount(() => {
  if (copyTimer !== null) {
    clearTimeout(copyTimer)
    copyTimer = null
  }
})
</script>

<template>
  <div class="trajectory" data-trajectory-tab>
    <header class="trajectory__summary" aria-label="事件轨迹统计">
      <div class="trajectory__stat">
        <span class="trajectory__stat-label">事件</span>
        <span class="trajectory__stat-value">{{ summaryStats.totalEvents }}</span>
      </div>
      <div class="trajectory__stat">
        <span class="trajectory__stat-label">轮次</span>
        <span class="trajectory__stat-value">{{ summaryStats.turns }}</span>
      </div>
      <div class="trajectory__stat">
        <span class="trajectory__stat-label">步骤</span>
        <span class="trajectory__stat-value">{{ summaryStats.steps }}</span>
      </div>
      <div class="trajectory__stat">
        <span class="trajectory__stat-label">表面消息</span>
        <span class="trajectory__stat-value">{{ summaryStats.surfaceMessages }}</span>
      </div>
    </header>

    <div class="trajectory__controls">
      <div class="trajectory__search-row">
        <div class="trajectory__search">
          <Icon name="search" :size="12" />
          <input
            v-model="query"
            type="search"
            class="trajectory__input"
            placeholder="筛选类型、#seq 或载荷内容…"
            aria-label="搜索轨迹事件"
          />
          <button
            v-if="query"
            type="button"
            class="trajectory__clear"
            title="清除搜索"
            aria-label="清除搜索"
            @click="query = ''"
          >
            <Icon name="x" :size="11" />
          </button>
        </div>

        <button
          v-if="expandedSeqs.size > 0"
          type="button"
          class="trajectory__tool-btn"
          title="折叠所有已展开事件"
          @click="collapseAll"
        >
          全部折叠
        </button>
      </div>

      <div class="trajectory__pills" role="tablist" aria-label="事件分类筛选">
        <button
          v-for="cat in CATEGORIES"
          :key="cat.id"
          type="button"
          role="tab"
          class="trajectory__pill"
          :class="{ 'is-active': activeCategory === cat.id }"
          :aria-selected="activeCategory === cat.id"
          @click="activeCategory = cat.id"
        >
          <span>{{ cat.label }}</span>
          <span class="trajectory__pill-count">{{ categoryCounts[cat.id] }}</span>
        </button>
      </div>
    </div>

    <div class="trajectory__body">
      <div v-if="scopedEvents.length === 0" class="trajectory__empty">
        暂无会话事件记录
      </div>

      <div v-else-if="filteredRows.length === 0" class="trajectory__empty">
        没有匹配的事件（共 {{ scopedEvents.length }} 条）
      </div>

      <ol v-else class="trajectory__list">
        <li
          v-for="row in filteredRows"
          :key="row.event.seq"
          class="traj-item"
          :class="{ 'is-expanded': isExpanded(row.event.seq) }"
        >
          <button
            type="button"
            class="traj-row"
            :aria-expanded="isExpanded(row.event.seq)"
            @click="toggleRow(row.event.seq)"
          >
            <span class="traj-row__chevron" aria-hidden="true">
              <Icon :name="isExpanded(row.event.seq) ? 'chevronDown' : 'chevronRight'" :size="11" />
            </span>

            <span class="traj-row__seq">#{{ row.event.seq }}</span>

            <span class="traj-row__type" :class="`cat-${row.category}`">
              {{ row.event.type }}
            </span>

            <span
              v-if="row.surfaceLabel"
              class="traj-row__surface"
              :class="`is-${row.surfaceKind}`"
              title="surfaceOp"
            >
              {{ row.surfaceLabel }}
            </span>

            <span v-if="row.preview" class="traj-row__preview ellipsis" :title="row.preview">
              {{ row.preview }}
            </span>

            <span
              class="traj-row__delta"
              :title="formatDate(row.event.time) || String(row.event.time)"
            >
              {{ formatDelta(row.deltaMs) }}
            </span>
          </button>

          <div v-if="isExpanded(row.event.seq)" class="traj-detail">
            <div class="traj-detail__bar">
              <div class="traj-detail__meta">
                <span>{{ formatDate(row.event.time) || row.event.time }}</span>
                <span v-if="row.event.ignorable" class="traj-detail__tag">ignorable</span>
                <span v-if="row.event.sourceEventSeqs?.length" class="traj-detail__tag">
                  src: {{ row.event.sourceEventSeqs.join(', ') }}
                </span>
              </div>
              <div class="traj-detail__actions">
                <button
                  type="button"
                  class="traj-detail__btn"
                  :class="{ 'is-toggled': dataOnlyMode }"
                  @click="dataOnlyMode = !dataOnlyMode"
                >
                  {{ dataOnlyMode ? '仅 data' : '完整事件' }}
                </button>
                <button
                  type="button"
                  class="traj-detail__btn"
                  :class="{ 'is-done': copiedSeq === row.event.seq }"
                  @click="copyEventJson(row.event)"
                >
                  <Icon :name="copiedSeq === row.event.seq ? 'check' : 'copy'" :size="11" />
                  <span>{{ copiedSeq === row.event.seq ? '已复制' : '复制 JSON' }}</span>
                </button>
              </div>
            </div>
            <pre class="traj-detail__json"><code>{{ prettyJson(row.event) }}</code></pre>
          </div>
        </li>
      </ol>
    </div>
  </div>
</template>

<style scoped>
.trajectory {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.trajectory__summary {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 6px;
  padding: 8px 10px;
  border-bottom: 0.5px solid var(--dsw-alias-border-l1, var(--border-subtle));
  background: var(--dsw-alias-bg-module-platform, var(--bg-surface));
}

.trajectory__stat {
  display: flex;
  flex-direction: column;
  gap: 1px;
  padding: 5px 8px;
  border-radius: var(--dsw-radius-xs, var(--radius-sm, 6px));
  border: 0.5px solid var(--dsw-alias-border-l1, var(--border-subtle));
  background: var(--dsw-alias-bg-layer-1, var(--bg-panel));
}

.trajectory__stat-label {
  font-size: 10.5px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.trajectory__stat-value {
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 13px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.trajectory__controls {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 8px 10px;
  border-bottom: 0.5px solid var(--dsw-alias-border-l1, var(--border-subtle));
}

.trajectory__search-row {
  display: flex;
  align-items: center;
  gap: 6px;
}

.trajectory__search {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 6px;
  height: 26px;
  padding: 0 8px;
  border-radius: var(--dsw-radius-sm, var(--radius-sm, 8px));
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  background: var(--dsw-specific-input-major, var(--bg-sunken));
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.trajectory__search:focus-within {
  border-color: var(--dsw-alias-trajectory-accent, var(--accent));
}

.trajectory__input {
  flex: 1;
  min-width: 0;
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 12px;
}

.trajectory__input:focus {
  outline: none;
}

.trajectory__clear {
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 18px;
  height: 18px;
  border: none;
  border-radius: 4px;
  background: transparent;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  cursor: pointer;
}

.trajectory__clear:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.trajectory__tool-btn {
  flex: none;
  height: 26px;
  padding: 0 8px;
  border-radius: var(--dsw-radius-sm, var(--radius-sm, 6px));
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  background: transparent;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-size: 11.5px;
  cursor: pointer;
}

.trajectory__tool-btn:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.trajectory__pills {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
}

.trajectory__pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 22px;
  padding: 0 8px;
  border-radius: var(--radius-pill, 999px);
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-subtle));
  background: transparent;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-size: 11px;
  cursor: pointer;
  transition: background var(--transition-fast, 120ms ease), border-color var(--transition-fast, 120ms ease), color var(--transition-fast, 120ms ease);
}

.trajectory__pill:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.trajectory__pill.is-active {
  border-color: color-mix(in srgb, var(--dsw-alias-trajectory-accent, var(--accent)) 45%, transparent);
  background: var(--accent-soft, rgba(86, 134, 254, 0.14));
  color: var(--dsw-alias-link, var(--accent-text));
  font-weight: 500;
}

.trajectory__pill-count {
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 10px;
  opacity: 0.8;
}

.trajectory__body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 6px;
}

.trajectory__empty {
  padding: 28px 12px;
  text-align: center;
  font-size: 12.5px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.trajectory__list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.traj-item {
  border-radius: var(--dsw-radius-xs, var(--radius-sm, 6px));
  border: 0.5px solid transparent;
  overflow: hidden;
}

.traj-item.is-expanded {
  border-color: var(--dsw-alias-border-l2, var(--border-base));
  background: var(--dsw-alias-bg-module-platform, var(--bg-panel));
}

.traj-row {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  min-height: 28px;
  padding: 4px 7px;
  border: none;
  border-radius: var(--dsw-radius-xs, var(--radius-sm, 6px));
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 12px;
  text-align: left;
  cursor: pointer;
}

.traj-row:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.traj-row__chevron {
  flex: none;
  width: 12px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.traj-row__seq {
  flex: none;
  min-width: 34px;
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.traj-row__type {
  flex: none;
  padding: 1px 6px;
  border-radius: var(--radius-xs, 4px);
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 11px;
  font-weight: 500;
  background: var(--dsw-alias-bg-module-platform, var(--bg-surface));
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.traj-row__type.cat-message {
  background: var(--accent-soft, rgba(86, 134, 254, 0.14));
  color: var(--dsw-alias-link, var(--accent-text));
}

.traj-row__type.cat-tool {
  background: color-mix(in srgb, var(--dsw-static-violet-400, var(--thinking)) 15%, transparent);
  color: var(--dsw-static-violet-400, var(--thinking));
}

.traj-row__type.cat-compaction {
  background: var(--warning-soft, rgba(247, 173, 49, 0.14));
  color: var(--dsw-alias-state-warn-label, var(--warning));
}

.traj-row__type.cat-lifecycle {
  background: var(--success-soft, rgba(78, 209, 126, 0.12));
  color: var(--dsw-alias-state-success-primary, var(--success));
}

.traj-row__type.cat-request {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-surface));
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.traj-row__surface {
  flex: none;
  padding: 0 5px;
  border-radius: var(--radius-pill, 999px);
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 10px;
  line-height: 1.5;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.traj-row__surface.is-replace {
  border-color: color-mix(in srgb, var(--warning) 40%, transparent);
  color: var(--dsw-alias-state-warn-label, var(--warning));
}

.traj-row__preview {
  flex: 1;
  min-width: 0;
  font-size: 11.5px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.traj-row__delta {
  flex: none;
  margin-left: auto;
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 10.5px;
  font-variant-numeric: tabular-nums;
  color: var(--dsw-alias-label-caption, var(--text-muted));
}

.traj-detail {
  border-top: 0.5px solid var(--dsw-alias-border-l1, var(--border-subtle));
  background: var(--dsw-alias-markdown-code-block, var(--bg-code));
}

.traj-detail__bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 5px 9px;
  border-bottom: 0.5px solid var(--dsw-alias-border-l1, var(--border-subtle));
}

.traj-detail__meta {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 10.5px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.traj-detail__tag {
  padding: 0 5px;
  border-radius: 4px;
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-surface));
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.traj-detail__actions {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  flex: none;
}

.traj-detail__btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 22px;
  padding: 0 7px;
  border-radius: 4px;
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  background: var(--dsw-alias-bg-layer-1, var(--bg-panel));
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-size: 11px;
  cursor: pointer;
}

.traj-detail__btn:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.traj-detail__btn.is-toggled {
  color: var(--dsw-alias-link, var(--accent-text));
  border-color: color-mix(in srgb, var(--dsw-alias-link, var(--accent)) 40%, transparent);
}

.traj-detail__btn.is-done {
  color: var(--dsw-alias-state-success-primary, var(--success));
}

.traj-detail__json {
  margin: 0;
  padding: 8px 10px;
  max-height: 320px;
  overflow: auto;
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 11px;
  line-height: 1.5;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  white-space: pre-wrap;
  word-break: break-word;
}

.ellipsis {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
