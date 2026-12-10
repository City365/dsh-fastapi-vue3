<script setup lang="ts">
/**
 * Composer statistics pills: token accounting, wall time, turn/step counts, model.
 *
 * Port of `ui-chat/StatsPills.tsx` in its compact posture. Token figures are the
 * four disjoint readings a reader can reconcile — uncached input, cache reads,
 * output, and the sum — instead of one ambiguous "hit" number.
 */
import { computed } from 'vue'
import { formatDuration, formatExact, formatTokens } from '@/utils/format'
import Icon from '@/components/common/Icon.vue'

const props = withDefaults(
  defineProps<{
    inputTokens?: number
    cacheTokens?: number
    outputTokens?: number
    totalTokens?: number
    elapsedMs?: number
    model?: string
    turns?: number
    steps?: number
    running?: boolean
  }>(),
  {
    inputTokens: 0,
    cacheTokens: 0,
    outputTokens: 0,
    totalTokens: 0,
    elapsedMs: 0,
    model: '',
    turns: 0,
    steps: 0,
    running: false,
  },
)

/** Segments with a non-zero reading; a missing bucket is hidden entirely. */
const tokenSegments = computed(() => {
  const segments: { label: string; value: string }[] = []
  if (props.inputTokens > 0) segments.push({ label: '输入', value: formatTokens(props.inputTokens) })
  if (props.cacheTokens > 0) segments.push({ label: '缓存', value: formatTokens(props.cacheTokens) })
  if (props.outputTokens > 0) segments.push({ label: '输出', value: formatTokens(props.outputTokens) })
  if (props.totalTokens > 0) segments.push({ label: '合计', value: formatTokens(props.totalTokens) })
  return segments
})

const tokenTitle = computed(
  () =>
    `输入 ${formatExact(props.inputTokens)} · 缓存读 ${formatExact(props.cacheTokens)} · 输出 ${formatExact(props.outputTokens)} · 合计 ${formatExact(props.totalTokens)} tokens`,
)

const elapsedLabel = computed(() => formatDuration(props.elapsedMs))
const countsLabel = computed(() => `${props.turns} 轮 / ${props.steps} 步`)
</script>

<template>
  <div class="pills" role="group" aria-label="会话统计">
    <span v-if="tokenSegments.length > 0" class="pill" :title="tokenTitle">
      <Icon name="prompt" :size="12" />
      <template v-for="(segment, index) in tokenSegments" :key="segment.label">
        <span v-if="index > 0" class="pill__sep" aria-hidden="true">·</span>
        <span class="pill__label">{{ segment.label }}</span>
        <span class="pill__value">{{ segment.value }}</span>
      </template>
    </span>

    <span class="pill" :title="`墙钟时间 ${elapsedLabel}（首条事件到最后一条）`">
      <Icon name="clock" :size="12" />
      <span class="pill__value">{{ elapsedLabel }}</span>
    </span>

    <span class="pill" :title="`${turns} 轮、${steps} 个 step`">
      <Icon name="layers" :size="12" />
      <span class="pill__value">{{ countsLabel }}</span>
    </span>

    <span v-if="model" class="pill pill--model" :title="`当前模型 ${model}`">
      <Icon name="dot" :size="8" :class="running ? 'pill__dot pill__dot--running' : 'pill__dot'" />
      <span class="pill__value ellipsis">{{ model }}</span>
    </span>
  </div>
</template>

<style scoped>
.pills {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 10px;
  flex-wrap: wrap;
  min-width: 0;
}

.pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 22px;
  max-width: 460px;
  padding: 1px 6px;
  border-radius: var(--dsw-radius-sm, 8px);
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-family: var(--dsw-font-family, var(--font-ui));
  font-variant-numeric: tabular-nums;
  font-size: calc(var(--dsh-content-font-size-secondary, 13px) - 1px);
  line-height: 20px;
  white-space: nowrap;
  transition: background var(--transition-fast), color var(--transition-fast);
}

.pill:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.pill__label {
  color: var(--text-muted);
}

.pill__value {
  color: var(--text-secondary);
}

.pill__sep {
  color: var(--text-muted);
  opacity: 0.7;
}

.pill--model {
  max-width: 260px;
}

.pill__dot {
  color: var(--text-muted);
}

.pill__dot--running {
  color: var(--accent);
  animation: dsh-blink 1.4s ease-in-out infinite;
}
</style>
