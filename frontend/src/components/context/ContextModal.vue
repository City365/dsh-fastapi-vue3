<script setup lang="ts">
/**
 * Centered `/context` slash-command modal for `dsh-context` (v0.81.0).
 */
import { computed, onBeforeUnmount, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import Icon from '@/components/common/Icon.vue'
import ContextIcon from './ContextIcon.vue'
import ContextSessionDashboard from './ContextSessionDashboard.vue'
import { useContextPluginStore } from '@/stores/contextPlugin'
import { useSessionStore } from '@/stores/session'

const router = useRouter()
const contextPlugin = useContextPluginStore()
const sessionStore = useSessionStore()

const targetSessionId = computed(() => contextPlugin.modalSessionId || sessionStore.sessionId)

function openInsightsPage(): void {
  contextPlugin.closeContextModal()
  void router.push('/context-insights')
}

function onKeydown(e: KeyboardEvent): void {
  if (e.key === 'Escape' && contextPlugin.modalOpen) {
    contextPlugin.closeContextModal()
  }
}

onMounted(() => window.addEventListener('keydown', onKeydown))
onBeforeUnmount(() => window.removeEventListener('keydown', onKeydown))
</script>

<template>
  <Teleport to="body">
    <div
      v-if="contextPlugin.modalOpen"
      class="ctx-modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label="当前会话上下文"
      @click.self="contextPlugin.closeContextModal()"
    >
      <div class="ctx-modal">
        <header class="ctx-modal__head">
          <div class="ctx-modal__title">
            <ContextIcon :size="18" />
            <span>上下文（/context）</span>
            <span class="ctx-modal__ver">dsh-context v{{ contextPlugin.version }}</span>
          </div>
          <div class="ctx-modal__actions">
            <button type="button" class="ctx-modal__link" @click="openInsightsPage">
              <span>跨会话洞察</span>
              <span aria-hidden="true">↗</span>
            </button>
            <button
              type="button"
              class="ctx-modal__close"
              aria-label="关闭"
              @click="contextPlugin.closeContextModal()"
            >
              <Icon name="x" :size="15" />
            </button>
          </div>
        </header>

        <div class="ctx-modal__body">
          <ContextSessionDashboard :session-id="targetSessionId" />
        </div>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.ctx-modal-backdrop {
  position: fixed;
  inset: 0;
  z-index: 1200;
  background: rgba(15, 20, 30, 0.48);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
}

.ctx-modal {
  width: min(920px, 94vw);
  height: min(760px, 86vh);
  background: var(--bg-panel, #f9fafb);
  border: 1px solid var(--border-base, var(--border-subtle));
  border-radius: 14px;
  box-shadow: 0 22px 54px rgba(0, 0, 0, 0.25);
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.ctx-modal__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 12px 16px;
  border-bottom: 1px solid var(--border-subtle);
  background: var(--bg-elevated, #ffffff);
  flex-shrink: 0;
}

.ctx-modal__title {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 14px;
  font-weight: 600;
}

.ctx-modal__ver {
  font-size: 11px;
  font-weight: 500;
  color: var(--text-secondary);
  background: var(--bg-sunken, #f1f3f5);
  border-radius: 999px;
  padding: 1px 7px;
}

.ctx-modal__actions {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.ctx-modal__link {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  color: var(--text-primary);
  font-size: 12px;
  padding: 4px 10px;
  border-radius: 7px;
  cursor: pointer;
}

.ctx-modal__link:hover {
  background: var(--bg-hover);
}

.ctx-modal__close {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  border: 0;
  border-radius: 7px;
  background: transparent;
  color: var(--text-secondary);
  cursor: pointer;
}

.ctx-modal__close:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.ctx-modal__body {
  flex: 1;
  min-height: 0;
  overflow: hidden;
}
</style>
