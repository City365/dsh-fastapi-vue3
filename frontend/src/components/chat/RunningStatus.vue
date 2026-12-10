<script setup lang="ts">
/**
 * RunningStatus — 1:1 Vue 3 port of DeepSeek Harness `ui-chat/RunningStatus`
 * and `RunningWhaleTail`.
 *
 * Renders the DeepSeek-blue animated whale-tail icon and live elapsed clock
 * (`深度求索中，用时 X秒 ···`) at the bottom of an active turn, separated from
 * preceding output rows by a subtle 0.5px hairline divider.
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import TextShimmer from './TextShimmer.vue'

const LIVE_RUN_CLOCK_INTERVAL_MS = 1000
const REST_PATH =
  'M8.844 13.742C8.967 12.328 8.45 10.4 8.45 9.65C8.45 8.94 8.88 8.43 9.6 8.43C11.285 8.43 12.106 8.281 12.685 8.104C13.71 7.791 14.585 6.768 15.055 5.945C15.137 5.803 14.99 5.641 14.829 5.671C13.829 5.86 12.828 5.376 11.827 4.978C10.659 4.514 9.491 4.707 8.935 4.876C8.805 4.915 8.658 4.819 8.636 4.686C8.468 3.643 7.405 2.615 5.498 2.238C4.54 2.048 3.748 1.574 3.347 1.202C3.252 1.113 3.088 1.125 3.03 1.242C2.628 2.059 2.168 3.82 5.248 6.115C5.82 6.494 6.31 6.785 6.574 7.637C6.72 8.104 6.157 9.168 6.061 9.368C5.157 11.27 5.089 12.19 4.926 13.742'

const props = withDefaults(
  defineProps<{
    startTime?: number
    paused?: boolean
    showDivider?: boolean
  }>(),
  {
    startTime: undefined,
    paused: false,
    showDivider: false,
  },
)

const now = ref(Date.now())
let timer: ReturnType<typeof setInterval> | null = null

function clearClock(): void {
  if (timer !== null) {
    clearInterval(timer)
    timer = null
  }
}

function syncClock(): void {
  clearClock()
  if (props.startTime === undefined || props.paused) return
  now.value = Date.now()
  timer = setInterval(() => {
    now.value = Date.now()
  }, LIVE_RUN_CLOCK_INTERVAL_MS)
}

function formatRunDuration(ms: number): string {
  const total = Math.max(0, Math.floor(ms / 1000))
  const hours = Math.floor(total / 3600)
  const minutes = Math.floor(total / 60) % 60
  const seconds = total % 60
  const parts: string[] = []
  if (hours > 0) parts.push(`${hours}小时`)
  if (total >= 60) parts.push(`${minutes}分`)
  parts.push(`${seconds}秒`)
  return parts.join('')
}

const label = computed(() => {
  if (props.startTime === undefined) return '深度求索中'
  const duration = formatRunDuration(Math.max(1000, now.value - props.startTime))
  return `深度求索中，用时 ${duration} ···`
})

watch(() => [props.startTime, props.paused] as const, syncClock)
onMounted(syncClock)
onBeforeUnmount(clearClock)
</script>

<template>
  <div class="running" data-chat-running>
    <span class="running__sr" role="status" aria-live="polite" aria-atomic="true">深度求索中</span>
    <span class="running__divider" :class="{ 'is-visible': showDivider }" aria-hidden="true" />
    <span class="running__content">
      <span class="running__icon" aria-hidden="true">
        <span class="running__whale-animated" />
        <svg class="running__whale-still" width="100%" height="100%" viewBox="0 0 16 16" fill="none">
          <path :d="REST_PATH" stroke="currentColor" stroke-width="1" />
        </svg>
      </span>
      <TextShimmer class="running__text" :text="label" active />
    </span>
  </div>
</template>

<style scoped>
/* 1:1 port of ui-chat/ChatView.module.css (.running, .runningDivider, .runningContent, .runningIcon) */
.running {
  position: relative;
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  margin-top: -6px;
  --dsw-alias-label-shimmer: var(--dsw-alias-label-deep-diving-shimmer);
  color: var(--dsw-alias-label-deep-diving, var(--accent));
  font-size: calc(var(--dsh-content-font-size, 14px) - 2px);
  line-height: calc(22px + var(--dsh-content-font-delta, 0px));
}

.running__sr {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip: rect(0 0 0 0);
  white-space: nowrap;
}

.running__divider {
  position: absolute;
  top: -4px;
  left: 0;
  right: 0;
  height: 0.5px;
  background: color-mix(in srgb, var(--dsw-alias-border-l1, var(--border-subtle)) 75%, var(--dsw-alias-border-l2, var(--border-base)));
  opacity: 0;
  pointer-events: none;
}

.running__divider.is-visible {
  opacity: 1;
}

@media (prefers-reduced-motion: no-preference) {
  .running__divider {
    transition: opacity 160ms ease;
  }
}

.running__content {
  display: inline-flex;
  align-items: center;
  min-width: 0;
  gap: 6px;
  margin-top: 4px;
  height: calc(28px + var(--dsh-content-font-delta, 0px));
}

.running__text {
  min-width: 0;
  font-variant-numeric: tabular-nums;
}

.running__icon {
  position: relative;
  display: inline-flex;
  flex: none;
  width: calc(14px + var(--dsh-content-font-delta, 0px));
  height: calc(14px + var(--dsh-content-font-delta, 0px));
  contain: strict;
  overflow: hidden;
}

.running__whale-animated {
  display: none;
  position: absolute;
  inset: 0;
}

.running__whale-still {
  display: initial;
}

@supports (mask-mode: alpha) and (mask-image: url('')) {
  @media (prefers-reduced-motion: no-preference) and (forced-colors: none) {
    .running__whale-animated {
      display: block;
      background: currentColor;
      -webkit-mask: url('../../assets/running-whale@2x.png') center / 100% 100% no-repeat;
      mask: url('../../assets/running-whale@2x.png') center / 100% 100% no-repeat;
      mask-mode: alpha;
      will-change: transform;
    }

    .running__whale-still {
      display: none;
    }
  }
}
</style>
