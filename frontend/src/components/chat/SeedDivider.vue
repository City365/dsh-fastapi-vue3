<script setup lang="ts">
/**
 * SeedDivider — 1:1 Vue 3 port of DeepSeek Harness `session/end-seed` divider.
 *
 * Separates inherited parent-branch context from new turns in a forked session,
 * with a clickable parent session short-id link when `parentSession` is set.
 */
import { computed } from 'vue'

const props = withDefaults(
  defineProps<{
    parentSession?: string | null
  }>(),
  {
    parentSession: null,
  },
)

const emit = defineEmits<{
  'open-parent': [sessionId: string]
}>()

const parentId = computed<string | null>(() => {
  const value = props.parentSession?.trim()
  return value && value !== '' ? value : null
})

const shortParentId = computed<string>(() => {
  if (parentId.value === null) return ''
  return parentId.value.length > 10 ? parentId.value.slice(0, 8) : parentId.value
})

function onOpenParent(): void {
  if (parentId.value === null) return
  emit('open-parent', parentId.value)
}
</script>

<template>
  <div class="seed-divider" role="separator" aria-label="继承历史上下文分界线">
    <span class="seed-divider__line" aria-hidden="true" />
    <div class="seed-divider__pill">
      <svg
        class="seed-divider__icon"
        width="12"
        height="12"
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        stroke-width="1.8"
        stroke-linecap="round"
        stroke-linejoin="round"
        aria-hidden="true"
      >
        <circle cx="6" cy="6" r="2.5" />
        <circle cx="6" cy="18" r="2.5" />
        <circle cx="18" cy="10" r="2.5" />
        <path d="M6 8.5v7M8.5 6h3a4 4 0 0 1 4 4v0" />
      </svg>
      <span class="seed-divider__label">已继承历史上下文 · 以下为当前分支对话</span>
      <button
        v-if="parentId !== null"
        type="button"
        class="seed-divider__link"
        :title="`打开父会话 ${parentId}`"
        @click="onOpenParent"
      >
        #{{ shortParentId }}
      </button>
    </div>
    <span class="seed-divider__line" aria-hidden="true" />
  </div>
</template>

<style scoped>
.seed-divider {
  display: flex;
  align-items: center;
  gap: 12px;
  width: 100%;
  margin: 18px 0;
  user-select: none;
}

.seed-divider__line {
  flex: 1;
  min-width: 16px;
  height: 0.5px;
  background: linear-gradient(
    to right,
    transparent,
    var(--dsw-alias-border-l3, var(--border-base)) 30%,
    var(--dsw-alias-border-l3, var(--border-base)) 70%,
    transparent
  );
}

.seed-divider__pill {
  flex: none;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: 100%;
  padding: 4px 12px;
  border-radius: var(--radius-pill, 999px);
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  background: var(--dsw-alias-bg-module-platform, var(--bg-surface));
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 11.5px;
  line-height: 1.4;
}

.seed-divider__icon {
  flex: none;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.seed-divider__label {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.seed-divider__link {
  flex: none;
  padding: 1px 6px;
  border-radius: var(--radius-pill, 999px);
  border: 0.5px solid color-mix(in srgb, var(--dsw-alias-link, var(--accent)) 28%, transparent);
  background: color-mix(in srgb, var(--dsw-alias-link, var(--accent)) 10%, transparent);
  color: var(--dsw-alias-link, var(--accent-text));
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 11px;
  line-height: 1.4;
  cursor: pointer;
  transition: background var(--transition-fast, 120ms ease), border-color var(--transition-fast, 120ms ease);
}

.seed-divider__link:hover {
  background: color-mix(in srgb, var(--dsw-alias-link, var(--accent)) 18%, transparent);
  border-color: color-mix(in srgb, var(--dsw-alias-link, var(--accent)) 45%, transparent);
}

.seed-divider__link:focus-visible {
  outline: 1.5px solid var(--dsw-alias-link, var(--accent));
  outline-offset: 1px;
}
</style>
