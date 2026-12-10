<script setup lang="ts">
/**
 * Secret-masking toolbar toggle — Vue 3 port of `ui-secret-mask`.
 *
 * Toggles `useInteractionStore().secretMask`, which persists in
 * `localStorage['dsh.secretMask']` and sets `html[data-secret-mask]`.
 * Ships the global `.dsh-secret` blur utility so marked credentials, tokens,
 * and API keys automatically obscure while masking is active.
 */
import { computed } from 'vue'
import { storeToRefs } from 'pinia'
import { useInteractionStore } from '@/stores/interaction'

const interaction = useInteractionStore()
const { secretMask } = storeToRefs(interaction)

const tooltip = computed(() => (secretMask.value ? '显示敏感信息' : '隐藏敏感信息'))

function onToggle(): void {
  interaction.toggleSecretMask()
}
</script>

<template>
  <button
    type="button"
    class="secret-toggle"
    :class="{ 'secret-toggle--active': secretMask }"
    :aria-pressed="secretMask"
    :aria-label="tooltip"
    :title="tooltip"
    @click="onToggle"
  >
    <svg
      v-if="secretMask"
      width="16"
      height="16"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      stroke-width="1.65"
      stroke-linecap="round"
      stroke-linejoin="round"
      aria-hidden="true"
    >
      <path d="M17.94 17.94A10.94 10.94 0 0 1 12 20c-5 0-9.27-3.11-11-8a11.08 11.08 0 0 1 3.17-4.76" />
      <path d="M9.9 4.24A10.94 10.94 0 0 1 12 4c5 0 9.27 3.11 11 8a11.08 11.08 0 0 1-2.16 3.19" />
      <path d="M14.12 14.12a3 3 0 0 1-4.24-4.24" />
      <path d="M3 3l18 18" />
    </svg>
    <svg
      v-else
      width="16"
      height="16"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      stroke-width="1.65"
      stroke-linecap="round"
      stroke-linejoin="round"
      aria-hidden="true"
    >
      <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" />
      <circle cx="12" cy="12" r="3" />
    </svg>
  </button>
</template>

<style scoped>
.secret-toggle {
  display: inline-grid;
  place-items: center;
  width: 28px;
  height: 28px;
  padding: 0;
  border: 1px solid transparent;
  border-radius: var(--radius-sm, 6px);
  background: transparent;
  color: var(--text-secondary, var(--dsw-alias-label-secondary));
  cursor: pointer;
  transition:
    background-color var(--transition-fast, 120ms ease),
    border-color var(--transition-fast, 120ms ease),
    color var(--transition-fast, 120ms ease);
}

.secret-toggle:hover {
  background: var(--bg-hover, var(--dsw-alias-interactive-bg-hover));
  color: var(--text-primary, var(--dsw-alias-label-primary));
}

.secret-toggle:focus-visible {
  outline: 2px solid var(--accent, var(--dsw-static-deepseek-450));
  outline-offset: 1px;
}

.secret-toggle--active {
  border-color: color-mix(in srgb, var(--accent, var(--dsw-static-deepseek-450)) 35%, transparent);
  background: var(--accent-soft, rgb(86 134 254 / 14%));
  color: var(--accent-text, var(--dsw-static-deepseek-450));
}
</style>

<style>
/* Global utility: obscure sensitive tokens whenever secret masking is active. */
.dsh-secret {
  transition: filter 150ms ease, opacity 150ms ease;
}

[data-secret-mask='true'] .dsh-secret {
  filter: blur(5px);
  user-select: none;
}

[data-secret-mask='true'] .dsh-secret:hover {
  filter: blur(2.5px);
}
</style>
