<script setup lang="ts">
/**
 * Aggregated model-retry row for one `(turn, step)`.
 *
 * The React Chat view hides `assistant/attempt` (`visibleAssistantEvent()`
 * returns false) and keeps the attempts only as process evidence; per-attempt
 * detail belongs to the trajectory view. The Vue port keeps exactly one row per
 * step: the header counts the attempts and names the last failure, and the body
 * lists every attempt for readers who need the raw evidence.
 */
import { computed } from 'vue'
import type { AttemptEntry } from './nodeRegistry'
import DisclosureRow from '@/components/common/DisclosureRow.vue'
import Icon from '@/components/common/Icon.vue'
import { formatClock, formatDuration } from '@/utils/format'

const props = withDefaults(
  defineProps<{
    attempts: readonly AttemptEntry[]
    /** `turn/start` time, so each attempt shows an offset instead of a wall clock. */
    turnStartTime?: number
    /** The turn ended with `kind: 'error'`: this row is the only failure evidence left. */
    fatal?: boolean
  }>(),
  { turnStartTime: 0, fatal: false },
)

const total = computed(() => props.attempts.length)
const last = computed<AttemptEntry | null>(() => props.attempts[props.attempts.length - 1] ?? null)
const lastCode = computed(() => last.value?.failure?.code ?? '')
const lastMessage = computed(() => last.value?.failure?.message ?? '本次尝试没有产出内容')

/** `模型重试 N 次` for repeated attempts, `模型尝试失败 1 次` for a single one. */
const title = computed(() =>
  total.value > 1 ? `模型重试 ${total.value} 次` : '模型尝试失败 1 次',
)

const tone = computed(() => (props.fatal ? 'error' : 'warn'))

function offsetLabel(entry: AttemptEntry): string {
  if (props.turnStartTime <= 0) return formatClock(entry.time)
  return `+${formatDuration(Math.max(0, entry.time - props.turnStartTime))}`
}
</script>

<template>
  <div class="retry" :data-fatal="fatal || undefined" :data-attempts="total">
    <DisclosureRow
      :title="title"
      icon="refresh"
      :running="false"
      keep-content-when-open
    >
      <template #collapsed>
        <span v-if="lastCode" class="chip" :class="`chip--${tone}`">{{ lastCode }}</span>
        <span class="retry__message ellipsis" :title="lastMessage">{{ lastMessage }}</span>
        <span v-if="last" class="retry__at">{{ formatClock(last.time) }}</span>
      </template>

      <div class="retry__body">
        <div
          v-for="entry in attempts"
          :key="entry.seq"
          class="retry__item"
          :data-fatal="fatal || undefined"
        >
          <div class="retry__line">
            <span class="retry__index">#{{ entry.index }}</span>
            <span class="retry__offset">{{ offsetLabel(entry) }}</span>
            <code v-if="entry.failure?.code" class="retry__code">{{ entry.failure.code }}</code>
            <span v-if="entry.failure?.status !== undefined && entry.failure?.status !== null" class="chip">
              HTTP {{ entry.failure.status }}
            </span>
            <span class="retry__seq">seq {{ entry.seq }}</span>
          </div>
          <p class="retry__detail">
            {{ entry.failure?.message ?? '本次尝试没有产出内容' }}
          </p>
        </div>

        <div class="retry__note">
          <Icon name="dot" :size="8" />
          这些尝试没有落库为 assistant/message；重试排队与上限由后端 loop 决定。
        </div>
      </div>
    </DisclosureRow>
  </div>
</template>

<style scoped>
.retry {
  display: flex;
  flex-direction: column;
}

.retry :deep(.disclosure__title) {
  color: var(--warning);
}

.retry[data-fatal] :deep(.disclosure__title) {
  color: var(--danger);
}

.retry__message {
  min-width: 0;
  flex: 1;
  font-size: var(--text-xs);
  color: var(--text-muted);
  font-family: var(--font-mono);
}

.retry__at {
  flex: none;
  font-size: var(--text-xs);
  color: var(--text-muted);
  font-family: var(--font-mono);
}

.retry__body {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 2px 0;
}

.retry__item {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 4px 8px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-subtle);
  background: var(--bg-tool);
}

.retry__item[data-fatal] {
  border-color: color-mix(in srgb, var(--danger) 22%, transparent);
}

.retry__line {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  font-size: var(--text-xs);
  font-family: var(--font-mono);
  color: var(--text-muted);
}

.retry__index {
  color: var(--text-secondary);
  font-weight: 600;
}

.retry__code {
  color: var(--danger);
  font-size: var(--text-xs);
}

.retry__seq {
  margin-left: auto;
  opacity: 0.7;
}

.retry__detail {
  margin: 0;
  font-size: var(--text-xs);
  line-height: 1.6;
  color: var(--text-secondary);
  overflow-wrap: anywhere;
}

.retry__note {
  display: flex;
  align-items: center;
  gap: 5px;
  color: var(--text-muted);
  font-size: var(--text-xs);
}
</style>
