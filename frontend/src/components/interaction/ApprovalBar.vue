<script setup lang="ts">
/**
 * Tool-execution approval takeover bar — Vue 3 port of `ui-approval`.
 *
 * Appears directly above the composer whenever the active session has pending
 * tool approval requests. Displays the tool name badge, command or formatted
 * argument preview, explanation text, optional denial note input, and two
 * resolution actions (`允许一次` / `拒绝`).
 */
import { computed, ref, watch } from 'vue'
import type { ApprovalDecision, PendingApproval } from '@/api/phase4'
import { useInteractionStore } from '@/stores/interaction'
import Icon from '@/components/common/Icon.vue'

const props = defineProps<{
  sessionId: string
}>()

const interaction = useInteractionStore()
const noteText = ref('')
const showNoteInput = ref(false)
const errorText = ref<string | null>(null)

const approvals = computed<PendingApproval[]>(() => interaction.approvalsOf(props.sessionId))
const activeApproval = computed<PendingApproval | null>(() => approvals.value[0] ?? null)
const submitting = computed(() =>
  activeApproval.value ? interaction.isSubmitting(`approval:${activeApproval.value.id}`) : false,
)

watch(
  () => activeApproval.value?.id,
  () => {
    noteText.value = ''
    showNoteInput.value = false
    errorText.value = null
  },
)

const previewText = computed<string>(() => {
  const item = activeApproval.value
  if (!item) return ''
  if (typeof item.command === 'string' && item.command.trim() !== '') {
    return item.command.trim()
  }
  if (typeof item.arguments === 'string' && item.arguments.trim() !== '') {
    return item.arguments.trim()
  }
  if (item.arguments && typeof item.arguments === 'object') {
    try {
      return JSON.stringify(item.arguments, null, 2)
    } catch {
      return String(item.arguments)
    }
  }
  return ''
})

const riskBadgeLabel = computed<string | null>(() => {
  const level = activeApproval.value?.riskLevel
  if (level === 'high') return '高风险操作'
  if (level === 'medium') return '写入操作'
  if (level === 'low') return '低风险'
  return null
})

async function handleDecision(decision: ApprovalDecision): Promise<void> {
  const item = activeApproval.value
  if (!item || submitting.value) return
  errorText.value = null
  try {
    await interaction.decideApproval(
      props.sessionId,
      item.id,
      decision,
      decision === 'deny' ? noteText.value : undefined,
    )
    noteText.value = ''
    showNoteInput.value = false
  } catch (error) {
    errorText.value = error instanceof Error ? error.message : '提交审批决定失败，请重试'
  }
}
</script>

<template>
  <section
    v-if="activeApproval"
    class="approval-bar"
    role="region"
    aria-label="工具执行审批"
  >
    <div class="approval-card">
      <div class="approval-card__strip">
        <Icon name="warning" :size="15" class="approval-card__strip-icon" />
        <span class="approval-card__strip-title">需要人工审批</span>
        <span v-if="approvals.length > 1" class="approval-card__queue">
          待处理 1 / {{ approvals.length }}
        </span>
        <span
          v-if="riskBadgeLabel"
          class="approval-card__risk"
          :data-risk="activeApproval.riskLevel"
        >
          {{ riskBadgeLabel }}
        </span>
      </div>

      <div class="approval-card__body">
        <div class="approval-card__heading">
          <span class="approval-card__tool-badge">
            <Icon name="terminal" :size="13" />
            <span>{{ activeApproval.toolName }}</span>
          </span>
          <span class="approval-card__headline">请求执行工具操作</span>
        </div>

        <p v-if="activeApproval.reason" class="approval-card__reason">
          {{ activeApproval.reason }}
        </p>

        <pre v-if="previewText" class="approval-card__preview"><code>{{ previewText }}</code></pre>

        <div class="approval-card__note-wrap">
          <button
            v-if="!showNoteInput"
            type="button"
            class="approval-card__note-toggle"
            :disabled="submitting"
            @click="showNoteInput = true"
          >
            + 添加拒绝备注或修改建议（可选）
          </button>
          <input
            v-else
            v-model="noteText"
            type="text"
            class="approval-card__note-input"
            :disabled="submitting"
            placeholder="可选：说明拒绝原因或给模型的替代指令…"
            aria-label="拒绝原因备注"
            @keydown.enter.prevent="handleDecision('deny')"
          />
        </div>

        <div v-if="errorText" class="approval-card__error" role="alert">
          {{ errorText }}
        </div>
      </div>

      <div class="approval-card__actions">
        <button
          type="button"
          class="approval-btn approval-btn--danger"
          :disabled="submitting"
          @click="handleDecision('deny')"
        >
          <Icon name="x" :size="14" />
          <span>拒绝</span>
        </button>

        <div class="approval-card__actions-right">
          <template v-if="activeApproval.toolName === 'cua.getApp'">
            <button type="button" class="approval-btn" :disabled="submitting"
              @click="handleDecision('allow_profile')">允许所有会话</button>
            <button type="button" class="approval-btn approval-btn--primary" :disabled="submitting"
              @click="handleDecision('allow_session')">仅允许本会话</button>
          </template>
          <button v-else
            type="button"
            class="approval-btn approval-btn--primary"
            :disabled="submitting"
            @click="handleDecision('allow_once')"
          >
            <Icon name="check" :size="14" />
            <span>{{ activeApproval.toolName === 'browser.open' ? '允许本次浏览器连接' : '允许一次' }}</span>
          </button>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.approval-bar {
  display: flex;
  justify-content: center;
  width: 100%;
  padding: 6px 0 8px;
}

.approval-card {
  width: 100%;
  max-width: var(--chat-content-width, 880px);
  overflow: hidden;
  border: 1px solid color-mix(in srgb, var(--warning, var(--dsw-static-amber-400)) 42%, var(--border-base));
  border-radius: var(--dsw-radius-xl, 16px);
  background: var(--bg-elevated, var(--dsw-alias-bg-layer-2));
  box-shadow: var(--shadow-panel, 0 8px 28px rgb(0 0 0 / 24%));
}

.approval-card__strip {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 9px 16px;
  background: var(--warning-soft, rgb(245 158 11 / 12%));
  color: var(--warning, var(--dsw-static-amber-400));
  font-size: 12.5px;
  font-weight: 600;
  line-height: 18px;
}

.approval-card__strip-icon {
  flex: none;
}

.approval-card__strip-title {
  flex: none;
}

.approval-card__queue {
  margin-left: auto;
  padding: 1px 7px;
  border-radius: var(--radius-pill, 999px);
  background: color-mix(in srgb, var(--warning, var(--dsw-static-amber-400)) 16%, transparent);
  font-size: 11px;
  font-weight: 500;
}

.approval-card__risk {
  padding: 1px 7px;
  border-radius: var(--radius-xs, 4px);
  font-size: 11px;
  font-weight: 600;
  background: color-mix(in srgb, var(--warning, var(--dsw-static-amber-400)) 16%, transparent);
}

.approval-card__risk[data-risk='high'] {
  background: var(--danger-soft, var(--dsw-static-red-400-a12));
  color: var(--danger, var(--dsw-static-red-400));
}

.approval-card__body {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 14px 16px 4px;
}

.approval-card__heading {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.approval-card__tool-badge {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 8px;
  border: 1px solid var(--border-base, var(--dsw-alias-border-l2));
  border-radius: var(--radius-sm, 6px);
  background: var(--bg-tool, var(--dsw-alias-bg-module-platform));
  color: var(--text-primary, var(--dsw-alias-label-primary));
  font-family: var(--font-mono, var(--ds-font-family-code));
  font-size: 12px;
  font-weight: 600;
}

.approval-card__headline {
  color: var(--text-primary, var(--dsw-alias-label-primary));
  font-size: 14px;
  font-weight: 500;
}

.approval-card__reason {
  margin: 0;
  color: var(--text-secondary, var(--dsw-alias-label-secondary));
  font-size: 13px;
  line-height: 1.55;
}

.approval-card__preview {
  margin: 0;
  padding: 10px 12px;
  max-height: 180px;
  overflow: auto;
  border: 1px solid var(--border-subtle, var(--dsw-alias-border-l1));
  border-radius: var(--radius-md, 10px);
  background: var(--bg-code, var(--bg-sunken));
  color: var(--text-primary, var(--dsw-alias-label-primary));
  font-family: var(--font-mono, var(--ds-font-family-code));
  font-size: 12.5px;
  line-height: 1.55;
  white-space: pre-wrap;
  word-break: break-word;
}

.approval-card__note-wrap {
  display: flex;
  align-items: center;
}

.approval-card__note-toggle {
  padding: 0;
  border: none;
  background: transparent;
  color: var(--text-muted, var(--dsw-alias-label-caption));
  font-size: 12px;
  cursor: pointer;
}

.approval-card__note-toggle:hover:not(:disabled) {
  color: var(--text-secondary, var(--dsw-alias-label-secondary));
  text-decoration: underline;
}

.approval-card__note-input {
  width: 100%;
  height: 32px;
  padding: 0 10px;
  border: 1px solid var(--border-base, var(--dsw-alias-border-l3));
  border-radius: var(--radius-sm, 6px);
  background: var(--bg-base, var(--dsw-alias-bg-base));
  color: var(--text-primary, var(--dsw-alias-label-primary));
  font-family: var(--font-ui, var(--dsw-font-family));
  font-size: 12.5px;
  outline: none;
}

.approval-card__note-input:focus {
  border-color: var(--accent, var(--dsw-static-deepseek-450));
}

.approval-card__note-input::placeholder {
  color: var(--text-muted, var(--dsw-alias-label-caption));
}

.approval-card__error {
  padding: 6px 10px;
  border-radius: var(--radius-sm, 6px);
  background: var(--danger-soft, var(--dsw-static-red-400-a12));
  color: var(--danger, var(--dsw-static-red-400));
  font-size: 12px;
}

.approval-card__actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  padding: 12px 16px 14px;
}

.approval-card__actions-right {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-left: auto;
}

.approval-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  height: 32px;
  padding: 0 13px;
  border-radius: var(--radius-sm, 8px);
  font-family: var(--font-ui, var(--dsw-font-family));
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  transition:
    background-color var(--transition-fast, 120ms ease),
    border-color var(--transition-fast, 120ms ease),
    color var(--transition-fast, 120ms ease);
}

.approval-btn:disabled {
  opacity: 0.55;
  cursor: default;
}

.approval-btn--primary {
  border: 1px solid transparent;
  background: var(--accent, var(--dsw-static-deepseek-500));
  color: #ffffff;
}

.approval-btn--primary:hover:not(:disabled) {
  background: var(--accent-hover, var(--dsw-static-deepseek-450));
}

.approval-btn--secondary {
  border: 1px solid var(--border-base, var(--dsw-alias-border-l3));
  background: var(--bg-tool, var(--dsw-alias-button-floating-fill));
  color: var(--text-primary, var(--dsw-alias-label-primary));
}

.approval-btn--secondary:hover:not(:disabled) {
  background: var(--bg-hover, var(--dsw-alias-interactive-bg-hover));
  border-color: var(--border-strong, var(--dsw-alias-border-l4));
}

.approval-btn--danger {
  border: 1px solid color-mix(in srgb, var(--danger, var(--dsw-static-red-400)) 35%, transparent);
  background: transparent;
  color: var(--danger, var(--dsw-static-red-400));
}

.approval-btn--danger:hover:not(:disabled) {
  background: var(--danger-soft, var(--dsw-alias-interactive-bg-hover-danger));
  border-color: var(--danger, var(--dsw-static-red-400));
}
</style>
