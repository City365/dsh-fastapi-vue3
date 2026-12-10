<script setup lang="ts">
/**
 * Session status line: connection health, running state, model, and cwd.
 *
 * The React client splits this across `ui-session-status` and the composer's
 * activity pill; the Vue port keeps one compact strip under the header, where a
 * reader can see whether the socket is live before typing.
 */
import { computed } from 'vue'
import { storeToRefs } from 'pinia'
import { useSessionStore } from '@/stores/session'
import { useCatalogStore } from '@/stores/catalog'
import Icon from '@/components/common/Icon.vue'

const store = useSessionStore()
const catalog = useCatalogStore()
const { connectionState, status, sessionModel, cwd, running } = storeToRefs(store)

const connection = computed(() => {
  switch (connectionState.value) {
    case 'open':
      return { tone: 'ok' as const, label: '流已连接' }
    case 'connecting':
      return { tone: 'warn' as const, label: '连接中' }
    case 'reconnecting':
      return { tone: 'warn' as const, label: '重连中' }
    case 'closed':
      return { tone: 'error' as const, label: '流已断开' }
    default:
      return { tone: 'idle' as const, label: '未连接' }
  }
})

const modelLabel = computed(() => catalog.modelName(sessionModel.value.provider, sessionModel.value.model))
</script>

<template>
  <div class="status" role="status">
    <span class="status__dot" :data-tone="connection.tone" aria-hidden="true" />
    <span class="status__label">{{ connection.label }}</span>
    <span class="sep-dot" aria-hidden="true" />
    <span v-if="running" class="chip chip--warn">
      <Icon name="dot" :size="8" />
      运行中 · turn {{ status.turn }} / step {{ status.step }}
    </span>
    <span v-else class="status__idle">空闲</span>
    <span class="sep-dot" aria-hidden="true" />
    <span class="status__model ellipsis" :title="modelLabel">{{ modelLabel }}</span>
    <template v-if="cwd">
      <span class="sep-dot" aria-hidden="true" />
      <span class="status__cwd ellipsis" :title="cwd">{{ cwd }}</span>
    </template>
  </div>
</template>

<style scoped>
.status {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  font-size: var(--text-xs);
  color: var(--text-muted);
  font-family: var(--font-mono);
}

.status__dot {
  flex: none;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--text-muted);
}

.status__dot[data-tone='ok'] {
  background: var(--success);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--success) 18%, transparent);
}

.status__dot[data-tone='warn'] {
  background: var(--warning);
  animation: dsh-blink 1.6s ease-in-out infinite;
}

.status__dot[data-tone='error'] {
  background: var(--danger);
}

.status__label {
  flex: none;
  color: var(--text-secondary);
}

.status__idle {
  flex: none;
}

.status__model,
.status__cwd {
  min-width: 0;
  max-width: 220px;
}
</style>
