<script setup lang="ts">
/**
 * ProcessGroup — 1:1 Vue 3 port of DeepSeek Harness `ui-chat/ChatGroupSeat`.
 *
 * Flat, borderless single-line step-process header that swaps its leading
 * activity icon to a chevron on hover/open, shimmers while running, and
 * discloses its inner reasoning/tool rows inside a capped scrollable viewport
 * with dynamic top/bottom fade masks.
 *
 * When `grouped` is false (e.g. `verbose` mode, or live/latest turn in
 * `detailed` mode), the header hides and members render flat without a height cap.
 */
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import Icon from '@/components/common/Icon.vue'
import TextShimmer from './TextShimmer.vue'
import { resolveProcessHeader, type ProcessActivitySummary } from './processGroups'

const props = withDefaults(
  defineProps<{
    summary: ProcessActivitySummary
    closed: boolean
    grouped: boolean
    liveProcessDetail: boolean
    errorCount?: number
    expandable?: boolean
  }>(),
  {
    errorCount: 0,
    expandable: true,
  },
)

const open = ref(false)
const bodyEl = ref<HTMLElement | null>(null)
const canScrollUp = ref(false)
const canScrollDown = ref(false)

const header = computed(() =>
  resolveProcessHeader(props.summary, props.closed, props.liveProcessDetail),
)

const showHeader = computed(() => props.grouped)
const bodyExpanded = computed(() => !props.grouped || (props.expandable && open.value))

function updateScrollEdges(): void {
  const el = bodyEl.value
  if (!el || !props.grouped || !open.value) {
    canScrollUp.value = false
    canScrollDown.value = false
    return
  }
  canScrollUp.value = el.scrollTop > 2
  canScrollDown.value = el.scrollHeight - el.scrollTop - el.clientHeight > 2
}

async function toggle(): Promise<void> {
  if (!props.expandable) return
  const next = !open.value
  open.value = next
  if (next) {
    await nextTick()
    const el = bodyEl.value
    if (el) {
      el.scrollTop = props.closed ? 0 : el.scrollHeight
    }
    updateScrollEdges()
  }
}

watch(
  () => [props.grouped, props.closed, open.value] as const,
  async () => {
    await nextTick()
    updateScrollEdges()
  },
)

onMounted(() => {
  updateScrollEdges()
})
</script>

<template>
  <div
    class="pg"
    :data-step-process="true"
    :data-group-expanded-mode="!grouped || undefined"
    :data-process-activity="header.activity"
  >
    <button
      v-if="showHeader"
      type="button"
      class="pg__title"
      :class="{ 'pg__title--static': !expandable }"
      :aria-expanded="expandable ? open : undefined"
      @click="toggle"
    >
      <span class="pg__leading" aria-hidden="true">
        <span class="pg__activity-icon">
          <Icon :name="header.icon" :size="14" />
        </span>
        <span v-if="expandable" class="pg__chevron">
          <Icon :name="open ? 'chevronUp' : 'chevronDown'" :size="14" />
        </span>
      </span>

      <span class="pg__label-wrap">
        <TextShimmer :text="header.title" :active="!closed" />
      </span>
    </button>

    <div
      v-if="bodyExpanded"
      ref="bodyEl"
      class="pg__body"
      :class="{
        'pg__body--expanded': !grouped,
        'pg__body--fade-top': grouped && canScrollUp,
        'pg__body--fade-bottom': grouped && canScrollDown,
      }"
      @scroll.passive="updateScrollEdges"
    >
      <div class="pg__content">
        <slot />
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 1:1 port of ChatGroupSeat.module.css */
.pg {
  min-width: 0;
  display: flex;
  flex-direction: column;
}

.pg__title {
  display: flex;
  max-width: 100%;
  align-items: center;
  gap: 6px;
  padding: 0;
  border: 0;
  background: none;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font: inherit;
  font-size: var(--dsh-content-font-size, 14px);
  line-height: calc(24px + var(--dsh-content-font-delta, 0px));
  text-align: left;
  cursor: pointer;
  transition: color 100ms ease;
}

.pg__title--static {
  cursor: default;
}

@media (hover: hover) {
  .pg__title:not(.pg__title--static):hover {
    color: var(--dsw-alias-label-secondary, var(--text-secondary));
  }
}

.pg__title[aria-expanded='true'] {
  padding-bottom: 8px;
}

.pg__leading {
  position: relative;
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: calc(16px + var(--dsh-content-font-delta, 0px));
  height: calc(16px + var(--dsh-content-font-delta, 0px));
  color: inherit;
}

.pg__activity-icon,
.pg__chevron {
  position: absolute;
  inset: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  transition: opacity 100ms ease;
}

.pg__activity-icon {
  opacity: 1;
}

.pg__chevron {
  opacity: 0;
}

.pg__title:not(.pg__title--static):focus-visible .pg__activity-icon,
.pg__title[aria-expanded='true'] .pg__activity-icon {
  opacity: 0;
}

.pg__title:not(.pg__title--static):focus-visible .pg__chevron,
.pg__title[aria-expanded='true'] .pg__chevron {
  opacity: 1;
}

@media (hover: hover) {
  .pg__title:not(.pg__title--static):hover .pg__activity-icon {
    opacity: 0;
  }

  .pg__title:not(.pg__title--static):hover .pg__chevron {
    opacity: 1;
  }
}

.pg__label-wrap {
  min-width: 0;
  flex: 1 1 auto;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.pg__label-wrap :deep(.shimmer) {
  display: inline-grid;
  max-width: 100%;
  color: inherit;
}

.pg__label-wrap :deep(.shimmer__text) {
  display: inline-block;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.pg__body {
  max-height: min(400px, 50vh);
  overflow-y: auto;
  overscroll-behavior-y: auto;
  scrollbar-gutter: stable;
}

.pg__body--expanded {
  max-height: none;
  overflow: visible;
  scrollbar-gutter: auto;
}

.pg__body--fade-top {
  mask-image: linear-gradient(to bottom, transparent 0, #000 24px, #000 100%);
}

.pg__body--fade-bottom {
  mask-image: linear-gradient(to bottom, #000 0, #000 calc(100% - 24px), transparent 100%);
}

.pg__body--fade-top.pg__body--fade-bottom {
  mask-image: linear-gradient(
    to bottom,
    transparent 0,
    #000 24px,
    #000 calc(100% - 24px),
    transparent 100%
  );
}

.pg__content {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}

.pg__content > * {
  flex-shrink: 0;
}

@media (prefers-reduced-motion: reduce) {
  .pg__title,
  .pg__activity-icon,
  .pg__chevron {
    transition: none;
  }
}
</style>
