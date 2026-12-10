<script setup lang="ts">
/**
 * TurnProcessBar — 1:1 Vue 3 port of DeepSeek Harness `ui-chat/TurnProcessNodeView`.
 *
 * Settled Turn duration & whole-Turn process disclosure header rendered above
 * the final assistant answer (`已完成，用时 37秒 ⌄`).
 */
import { computed } from 'vue'
import type { TurnEndReason } from '@/api/types'
import Icon from '@/components/common/Icon.vue'
import { formatRunDurationParts } from './processGroups'

const props = withDefaults(
  defineProps<{
    turn: number
    open: boolean
    canCollapse: boolean
    endReason: TurnEndReason | null
    durationMs: number | null
  }>(),
  {
    durationMs: null,
  },
)

const emit = defineEmits<{
  toggle: []
}>()

const kind = computed(() => props.endReason?.kind ?? null)
const stopped = computed(() => kind.value === 'aborted')
const failed = computed(() => kind.value === 'error')

const durationParts = computed(() => {
  if (props.durationMs === null || stopped.value || failed.value) return null
  return formatRunDurationParts(Math.max(1000, props.durationMs))
})

const label = computed(() => {
  if (stopped.value) return '已停止'
  if (failed.value) return '处理失败'
  return durationParts.value !== null ? '已完成，用时 ' : '已完成'
})
</script>

<template>
  <button
    type="button"
    class="turn-process"
    :data-open="open || undefined"
    :data-turn-process="turn"
    :disabled="!canCollapse"
    :aria-expanded="canCollapse ? open : undefined"
    @click="emit('toggle')"
  >
    <span class="turn-process__label">
      {{ label }}
      <template v-if="durationParts">
        <span
          v-for="(part, index) in durationParts"
          :key="index"
          :class="{ 'turn-process__num': part.numeric }"
        >{{ part.text }}</span>
      </template>
    </span>
    <Icon v-if="canCollapse" class="turn-process__chevron" name="chevronDown" :size="14" />
  </button>
</template>

<style scoped>
/* 1:1 port of TurnProcessNodeView.module.css */
.turn-process {
  box-sizing: border-box;
  display: flex;
  align-items: center;
  width: 100%;
  min-width: 0;
  height: calc(33px + var(--dsh-content-font-delta, 0px));
  padding: 0 0 8px;
  border: none;
  border-bottom: 0.5px solid var(--dsw-alias-border-l2, var(--border-subtle));
  background: none;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font: inherit;
  font-size: var(--dsh-content-font-size, 14px);
  cursor: pointer;
  text-align: left;
  transition: color 100ms ease;
}

.turn-process:disabled {
  cursor: default;
}

@media (hover: hover) {
  .turn-process:hover:not(:disabled) {
    color: var(--dsw-alias-label-secondary, var(--text-secondary));
  }
}

.turn-process__label {
  min-width: 0;
  overflow: hidden;
  font-size: inherit;
  line-height: calc(24px + var(--dsh-content-font-delta, 0px));
  text-overflow: ellipsis;
  white-space: nowrap;
}

.turn-process__num {
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-variant-numeric: tabular-nums;
}

.turn-process__chevron {
  flex: none;
  margin-left: 4px;
  color: inherit;
  transition: transform 100ms ease;
}

.turn-process[data-open] .turn-process__chevron {
  transform: rotate(180deg);
}

@media (prefers-reduced-motion: reduce) {
  .turn-process,
  .turn-process__chevron {
    transition: none;
  }
}
</style>
