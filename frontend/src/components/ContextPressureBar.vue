<script setup lang="ts">
/**
 * Context pressure strip above the composer.
 *
 * A 2px track plus a right-aligned percentage: the reader learns how close the
 * conversation is to the compaction threshold without opening a panel. A session
 * whose backend cannot report pressure renders nothing at all — an empty track
 * would read as "0%", which is a different fact.
 */
import { computed } from 'vue'
import { formatTokens } from '@/utils/format'

const props = withDefaults(
  defineProps<{
    pressureTokens?: number | null
    contextWindow?: number | null
    /** Share at which the bar switches to its warning colour (default 0.8). */
    thresholdRatio?: number
  }>(),
  { pressureTokens: null, contextWindow: null, thresholdRatio: 0.8 },
)

/** Whether the backend supplied a usable pair; nothing renders otherwise. */
const hasData = computed(
  () =>
    typeof props.pressureTokens === 'number' &&
    typeof props.contextWindow === 'number' &&
    props.contextWindow > 0,
)

const ratio = computed(() =>
  hasData.value ? Math.min(1, Math.max(0, (props.pressureTokens as number) / (props.contextWindow as number))) : 0,
)

const percent = computed(() => Math.round(ratio.value * 100))
const warn = computed(() => hasData.value && ratio.value >= props.thresholdRatio)
const title = computed(
  () =>
    `${formatTokens(props.pressureTokens ?? 0)} / ${formatTokens(props.contextWindow ?? 0)} tokens（${percent.value}%），告警阈值 ${Math.round(props.thresholdRatio * 100)}%`,
)
</script>

<template>
  <div v-if="hasData" class="pressure" :data-warn="warn || undefined" :aria-label="title" role="img">
    <div class="pressure__track" :title="title">
      <div class="pressure__fill" :style="{ width: `${percent}%` }" />
    </div>
    <span class="pressure__label" :title="title">{{ percent }}%</span>
  </div>
</template>

<style scoped>
.pressure {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 0 32px;
}

.pressure__track {
  flex: 1;
  height: 2px;
  border-radius: 1px;
  background: var(--border-base);
  overflow: hidden;
}

.pressure__fill {
  height: 100%;
  border-radius: 1px;
  background: var(--accent);
  transition: width var(--transition-base);
}

.pressure[data-warn] .pressure__fill {
  background: var(--warning);
}

.pressure__label {
  flex: none;
  min-width: 30px;
  text-align: right;
  font-family: var(--font-mono);
  font-size: 10.5px;
  line-height: 1.4;
  color: var(--text-muted);
}

.pressure[data-warn] .pressure__label {
  color: var(--warning);
}
</style>
