<script setup lang="ts">
/**
 * Collapsible row chrome shared by reasoning, context, and tool rows.
 *
 * 1:1 Vue 3 port of DeepSeek Harness `ui-primitives/DisclosureRow`:
 * flat 24px single-line row — [16px leading (icon swaps to chevron on hover)]
 * gap 6px [title 13/24] [collapsed slot]. Transparent surface, tertiary ink
 * darkening to secondary on hover.
 */
import { computed, ref, watch } from 'vue'
import Icon, { type IconName } from './Icon.vue'

const props = withDefaults(
  defineProps<{
    title: string
    icon?: IconName
    /** Controlled open state; omit to let the row own it. */
    open?: boolean
    expandable?: boolean
    running?: boolean
    /** Keep the body in the DOM while collapsed (search/scroll stability). */
    keepContentWhenOpen?: boolean
    /** Chevron sits on the right instead of the left. */
    chevronEnd?: boolean
  }>(),
  { icon: undefined, open: undefined, expandable: true, running: false, keepContentWhenOpen: false, chevronEnd: false },
)

const emit = defineEmits<{ toggle: [open: boolean] }>()

const internal = ref(props.open ?? false)
watch(
  () => props.open,
  (value) => {
    if (value !== undefined) internal.value = value
  },
)

const expanded = computed(() => (props.open === undefined ? internal.value : props.open))
const bodyVisible = computed(() => expanded.value || props.keepContentWhenOpen)

function toggle(): void {
  if (!props.expandable) return
  const next = !expanded.value
  internal.value = next
  emit('toggle', next)
}
</script>

<template>
  <div class="disclosure" :data-open="expanded || undefined" :data-running="running || undefined">
    <button
      type="button"
      class="disclosure__row"
      :data-expandable="expandable || undefined"
      :aria-expanded="expandable ? expanded : undefined"
      :aria-disabled="expandable ? undefined : 'true'"
      @click="toggle"
    >
      <span v-if="!chevronEnd" class="disclosure__leading" aria-hidden="true">
        <template v-if="icon">
          <span class="disclosure__icon-idle" :class="{ 'is-open': expanded }">
            <Icon :name="icon" :size="14" />
          </span>
          <span v-if="expandable" class="disclosure__chevron-hover" :class="{ 'is-open': expanded }">
            <Icon :name="expanded ? 'chevronDown' : 'chevronRight'" :size="13" />
          </span>
        </template>
        <Icon
          v-else-if="expandable"
          class="disclosure__chevron"
          :name="expanded ? 'chevronDown' : 'chevronRight'"
          :size="13"
        />
      </span>
      <span v-else-if="icon" class="disclosure__leading" aria-hidden="true">
        <Icon :name="icon" :size="14" />
      </span>

      <span class="disclosure__title">{{ title }}</span>
      <span class="disclosure__collapsed"><slot name="collapsed" /></span>

      <span v-if="chevronEnd && expandable" class="disclosure__trailing" aria-hidden="true">
        <Icon :name="expanded ? 'chevronDown' : 'chevronRight'" :size="13" />
      </span>
    </button>
    <div v-if="bodyVisible" v-show="expanded" class="disclosure__body">
      <slot />
    </div>
  </div>
</template>

<style scoped>
.disclosure {
  display: flex;
  flex-direction: column;
  width: 100%;
  min-width: 0;
}

/* 1:1 port of DisclosureRow.module.css .row: flat 24px single line, no background box. */
.disclosure__row {
  position: relative;
  display: flex;
  align-items: center;
  width: 100%;
  min-width: 0;
  height: calc(24px + var(--dsh-content-font-delta, 0px));
  padding: 0;
  border: none;
  border-radius: var(--dsw-radius-xs, 4px);
  background: transparent;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  text-align: left;
  transition: color 100ms ease;
}

.disclosure__row[data-expandable] {
  cursor: pointer;
}

@media (hover: hover) {
  .disclosure__row:hover {
    color: var(--dsw-alias-label-secondary, var(--text-secondary));
  }
}

.disclosure__leading {
  position: relative;
  flex: none;
  width: calc(16px + var(--dsh-content-font-delta, 0px));
  height: calc(16px + var(--dsh-content-font-delta, 0px));
  display: inline-flex;
  align-items: center;
  justify-content: center;
  margin-right: 6px;
  color: inherit;
}

.disclosure__icon-idle {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  opacity: 1;
  transition: opacity 100ms ease;
}

.disclosure__chevron-hover {
  position: absolute;
  inset: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  opacity: 0;
  transition: opacity 100ms ease;
}

.disclosure__icon-idle.is-open {
  opacity: 0;
}

.disclosure__chevron-hover.is-open {
  opacity: 1;
}

@media (hover: hover) {
  .disclosure__row:hover .disclosure__icon-idle {
    opacity: 0;
  }

  .disclosure__row:hover .disclosure__chevron-hover {
    opacity: 1;
  }
}

.disclosure__chevron,
.disclosure__trailing {
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: inherit;
}

.disclosure__trailing {
  margin-left: 6px;
}

.disclosure__title {
  flex: none;
  font-size: var(--dsh-content-font-size-secondary, 13px);
  line-height: calc(24px + var(--dsh-content-font-delta, 0px));
  font-weight: 400;
  color: inherit;
}

.disclosure__collapsed {
  display: flex;
  align-items: center;
  min-width: 0;
  flex: 1 1 auto;
  overflow: hidden;
}

.disclosure__body {
  padding: 4px 0 4px calc(22px + var(--dsh-content-font-delta, 0px));
  min-width: 0;
}

@media (prefers-reduced-motion: reduce) {
  .disclosure__row,
  .disclosure__icon-idle,
  .disclosure__chevron-hover {
    transition: none;
  }
}
</style>
