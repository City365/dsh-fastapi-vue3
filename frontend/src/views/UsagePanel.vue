<script setup lang="ts">
/**
 * Usage tab of the right panel.
 *
 * Reads `GET /api/sessions/{id}/usage` (docs/05 §4): four disjoint token buckets,
 * the summed total, the dollar cost (absent for an unpriced route → `—`), the
 * per-turn table, and what compaction saved. Nothing is estimated here — a field
 * the backend omits renders as `—` rather than a fabricated number.
 */
import { computed } from 'vue'
import type { UsageReport } from '@/api/types'
import { formatExact, formatTokens } from '@/utils/format'
import Icon from '@/components/common/Icon.vue'

const props = withDefaults(
  defineProps<{
    report?: UsageReport | null
    error?: string | null
    loading?: boolean
    /** Fallback compaction accounting derived from events when `/usage` is absent. */
    compaction?: { count: number; shadowedTokens: number; summaryTokens: number; savedTokens: number } | null
  }>(),
  { report: null, error: null, loading: false, compaction: null },
)

const totals = computed(() => {
  const value = props.report?.totals
  return {
    input: value?.inputTokens ?? 0,
    cacheRead: value?.cacheReadTokens ?? 0,
    cacheWrite: value?.cacheWriteTokens ?? 0,
    output: value?.outputTokens ?? 0,
    total: value?.totalTokens ?? 0,
    costUsd: value?.costUsd ?? null,
  }
})

const buckets = computed(() => [
  { key: 'input', label: '输入', value: totals.value.input },
  { key: 'cacheRead', label: '缓存读', value: totals.value.cacheRead },
  { key: 'cacheWrite', label: '缓存写', value: totals.value.cacheWrite },
  { key: 'output', label: '输出', value: totals.value.output },
])

const turns = computed(() => props.report?.turns ?? [])
const compactionRow = computed(() => props.compaction ?? props.report?.compaction ?? null)

/** USD keeps four decimals: a single turn can cost fractions of a cent. */
function formatUsd(value: number | null | undefined): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '—'
  return `$${value.toFixed(4)}`
}
</script>

<template>
  <div class="usage" data-usage-panel>
    <div v-if="error !== null" class="usage__notice" role="status">
      <Icon name="warning" :size="13" />
      <span>用量数据暂不可用：{{ error }}</span>
    </div>

    <section class="usage__totals" aria-label="会话合计">
      <div class="usage__grid">
        <div v-for="bucket in buckets" :key="bucket.key" class="usage__cell">
          <span class="usage__cell-label">{{ bucket.label }}</span>
          <span class="usage__cell-value" :title="`${formatExact(bucket.value)} tokens`">
            {{ formatTokens(bucket.value) }}
          </span>
        </div>
      </div>
      <div class="usage__sum">
        <span class="usage__sum-item">
          <span class="usage__cell-label">合计</span>
          <span class="usage__sum-value">{{ formatTokens(totals.total) }}</span>
        </span>
        <span class="usage__sum-item">
          <span class="usage__cell-label">成本</span>
          <span class="usage__sum-value">{{ formatUsd(totals.costUsd) }}</span>
        </span>
      </div>
    </section>

    <section class="usage__turns" aria-label="按 turn 用量">
      <div class="usage__section-head">
        <span class="usage__section-title">按 turn</span>
        <span class="usage__section-meta">{{ turns.length }} 轮</span>
      </div>
      <p v-if="turns.length === 0" class="usage__empty">还没有带 usage 的模型请求</p>
      <div v-else class="usage__table-scroll">
        <table class="usage__table">
          <thead>
            <tr>
              <th scope="col">turn</th>
              <th scope="col">请求</th>
              <th scope="col">输入</th>
              <th scope="col">缓存读</th>
              <th scope="col">缓存写</th>
              <th scope="col">输出</th>
              <th scope="col">合计</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="turn in turns" :key="turn.turn">
              <td class="usage__num">#{{ turn.turn }}</td>
              <td class="usage__num">{{ turn.requests }}</td>
              <td class="usage__num">{{ formatTokens(turn.inputTokens) }}</td>
              <td class="usage__num">{{ formatTokens(turn.cacheReadTokens) }}</td>
              <td class="usage__num">{{ formatTokens(turn.cacheWriteTokens) }}</td>
              <td class="usage__num">{{ formatTokens(turn.outputTokens) }}</td>
              <td class="usage__num usage__num--strong">{{ formatTokens(turn.totalTokens) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <section v-if="compactionRow !== null" class="usage__compaction" aria-label="压缩节省">
      <div class="usage__section-head">
        <span class="usage__section-title">压缩节省</span>
        <span class="usage__section-meta">{{ compactionRow.count }} 次</span>
      </div>
      <dl class="usage__savings">
        <div class="usage__saving">
          <dt>被压缩</dt>
          <dd>{{ formatTokens(compactionRow.shadowedTokens) }}</dd>
        </div>
        <div class="usage__saving">
          <dt>摘要价</dt>
          <dd>{{ formatTokens(compactionRow.summaryTokens) }}</dd>
        </div>
        <div class="usage__saving usage__saving--saved">
          <dt>节省</dt>
          <dd>{{ formatTokens(compactionRow.savedTokens) }}</dd>
        </div>
      </dl>
    </section>

    <p v-if="loading" class="usage__loading">载入用量…</p>
  </div>
</template>

<style scoped>
.usage {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 0 14px 14px;
  min-width: 0;
}

.usage__notice {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  padding: 6px 8px;
  border-radius: var(--radius-sm);
  background: var(--warning-soft);
  color: var(--warning);
  font-size: var(--text-xs);
  line-height: 1.5;
}

.usage__grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 6px;
}

.usage__cell {
  display: flex;
  flex-direction: column;
  gap: 1px;
  padding: 6px 8px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-subtle);
  background: var(--bg-tool);
}

.usage__cell-label {
  font-size: 10.5px;
  color: var(--text-muted);
}

.usage__cell-value {
  font-family: var(--font-mono);
  font-size: var(--text-base);
  color: var(--text-primary);
}

.usage__sum {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-top: 6px;
  padding: 6px 8px;
  border-radius: var(--radius-sm);
  background: var(--bg-surface);
}

.usage__sum-item {
  display: flex;
  align-items: baseline;
  gap: 6px;
}

.usage__sum-value {
  font-family: var(--font-mono);
  font-size: var(--text-base);
  font-weight: 500;
  color: var(--text-primary);
}

.usage__section-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 4px;
}

.usage__section-title {
  font-size: var(--text-xs);
  color: var(--text-secondary);
}

.usage__section-meta {
  font-family: var(--font-mono);
  font-size: 10.5px;
  color: var(--text-muted);
}

.usage__table-scroll {
  max-width: 100%;
  overflow-x: auto;
}

.usage__table {
  width: 100%;
  min-width: 250px;
  border-collapse: collapse;
  font-family: var(--font-mono);
  font-size: 10.5px;
}

.usage__table th {
  padding: 3px 4px;
  text-align: right;
  font-weight: 400;
  color: var(--text-muted);
  border-bottom: 1px solid var(--border-subtle);
  white-space: nowrap;
}

.usage__table th:first-child,
.usage__table td:first-child {
  text-align: left;
}

.usage__table td {
  padding: 3px 4px;
  text-align: right;
  color: var(--text-secondary);
  border-bottom: 1px solid var(--border-subtle);
}

.usage__num--strong {
  color: var(--text-primary);
}

.usage__empty,
.usage__loading {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--text-muted);
}

.usage__savings {
  display: flex;
  gap: 6px;
  margin: 0;
}

.usage__saving {
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 1px;
  padding: 6px 8px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-subtle);
  background: var(--bg-tool);
}

.usage__saving dt {
  font-size: 10.5px;
  color: var(--text-muted);
}

.usage__saving dd {
  margin: 0;
  font-family: var(--font-mono);
  font-size: var(--text-base);
  color: var(--text-secondary);
}

.usage__saving--saved dd {
  color: var(--success);
}
</style>
