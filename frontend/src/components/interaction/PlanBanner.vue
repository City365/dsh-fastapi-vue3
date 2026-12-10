<script setup lang="ts">
/**
 * Plan-mode banner & approval preview — Vue 3 port of `ui-plan`.
 *
 * Visible whenever the session plan is `active` or `awaiting_approval`.
 * Shows a collapsible markdown plan preview, status badge (`计划模式` /
 * `等待批准`), and when awaiting approval renders `批准并执行`, `提出修改意见`
 * (with inline revision feedback box), and `取消计划`.
 */
import { computed, ref, watch } from 'vue'
import type { PlanDecision, SessionPlan } from '@/api/phase4'
import { useInteractionStore } from '@/stores/interaction'
import Icon from '@/components/common/Icon.vue'

const props = defineProps<{
  sessionId: string
}>()

const interaction = useInteractionStore()
const expanded = ref(true)
const revising = ref(false)
const feedbackText = ref('')
const errorText = ref<string | null>(null)

const plan = computed<SessionPlan | null>(() => interaction.planOf(props.sessionId))
const visible = computed<boolean>(() => {
  const current = plan.value
  if (!current) return false
  return current.active || current.status === 'awaiting_approval'
})
const awaitingApproval = computed<boolean>(() => plan.value?.status === 'awaiting_approval')
const busy = computed<boolean>(() => interaction.isSubmitting(`plan:${props.sessionId}`))

const statusLabel = computed<string>(() =>
  awaitingApproval.value ? '等待批准' : '计划模式',
)

watch(
  () => plan.value?.status,
  (nextStatus) => {
    if (nextStatus === 'awaiting_approval') {
      expanded.value = true
    }
    if (nextStatus !== 'awaiting_approval') {
      revising.value = false
      feedbackText.value = ''
    }
    errorText.value = null
  },
)

interface RenderedLine {
  kind: 'h1' | 'h2' | 'h3' | 'bullet' | 'quote' | 'code' | 'text' | 'blank'
  text: string
}

const previewLines = computed<RenderedLine[]>(() => {
  const raw = plan.value?.content ?? ''
  if (!raw.trim()) return []
  const lines = raw.split(/\r?\n/)
  const result: RenderedLine[] = []
  let inCodeFence = false
  for (const line of lines) {
    const trimmed = line.trim()
    if (trimmed.startsWith('```')) {
      inCodeFence = !inCodeFence
      continue
    }
    if (inCodeFence) {
      result.push({ kind: 'code', text: line })
      continue
    }
    if (trimmed === '') {
      result.push({ kind: 'blank', text: '' })
    } else if (trimmed.startsWith('### ')) {
      result.push({ kind: 'h3', text: trimmed.slice(4) })
    } else if (trimmed.startsWith('## ')) {
      result.push({ kind: 'h2', text: trimmed.slice(3) })
    } else if (trimmed.startsWith('# ')) {
      result.push({ kind: 'h1', text: trimmed.slice(2) })
    } else if (/^[-*+]\s+/.test(trimmed) || /^\d+\.\s+/.test(trimmed)) {
      result.push({ kind: 'bullet', text: trimmed })
    } else if (trimmed.startsWith('> ')) {
      result.push({ kind: 'quote', text: trimmed.slice(2) })
    } else {
      result.push({ kind: 'text', text: line })
    }
  }
  return result
})

async function submitDecision(decision: PlanDecision): Promise<void> {
  if (busy.value) return
  if (decision === 'revise' && !revising.value) {
    revising.value = true
    return
  }
  if (decision === 'revise' && feedbackText.value.trim() === '') {
    errorText.value = '请输入希望调整的具体意见'
    return
  }
  errorText.value = null
  try {
    await interaction.decidePlan(
      props.sessionId,
      decision,
      decision === 'revise' ? feedbackText.value.trim() : undefined,
    )
    revising.value = false
    feedbackText.value = ''
  } catch (error) {
    errorText.value = error instanceof Error ? error.message : '提交计划审批失败，请重试'
  }
}
</script>

<template>
  <section
    v-if="visible && plan"
    class="plan-banner"
    role="region"
    aria-label="计划模式与计划预览"
  >
    <div
      class="plan-card"
      :class="{ 'plan-card--awaiting': awaitingApproval }"
    >
      <div class="plan-card__header">
        <div class="plan-card__title-group">
          <span class="plan-card__icon" aria-hidden="true">
            <Icon name="layers" :size="15" />
          </span>
          <div class="plan-card__meta">
            <div class="plan-card__top-line">
              <span class="plan-card__title">{{ plan.title || '执行计划' }}</span>
              <span
                class="plan-card__status"
                :class="awaitingApproval ? 'plan-card__status--awaiting' : 'plan-card__status--active'"
              >
                {{ statusLabel }}
              </span>
            </div>
            <span v-if="plan.path" class="plan-card__path">{{ plan.path }}</span>
          </div>
        </div>

        <button
          type="button"
          class="plan-card__toggle"
          :aria-expanded="expanded"
          @click="expanded = !expanded"
        >
          <span>{{ expanded ? '收起预览' : '展开预览' }}</span>
          <Icon :name="expanded ? 'chevronDown' : 'chevronRight'" :size="13" />
        </button>
      </div>

      <div v-if="expanded" class="plan-card__body">
        <div v-if="previewLines.length > 0" class="plan-preview">
          <template v-for="(line, idx) in previewLines" :key="idx">
            <h4 v-if="line.kind === 'h1'" class="plan-preview__h1">{{ line.text }}</h4>
            <h5 v-else-if="line.kind === 'h2'" class="plan-preview__h2">{{ line.text }}</h5>
            <h6 v-else-if="line.kind === 'h3'" class="plan-preview__h3">{{ line.text }}</h6>
            <p v-else-if="line.kind === 'bullet'" class="plan-preview__bullet">{{ line.text }}</p>
            <blockquote v-else-if="line.kind === 'quote'" class="plan-preview__quote">
              {{ line.text }}
            </blockquote>
            <pre v-else-if="line.kind === 'code'" class="plan-preview__code"><code>{{ line.text }}</code></pre>
            <div v-else-if="line.kind === 'blank'" class="plan-preview__gap" />
            <p v-else class="plan-preview__text">{{ line.text }}</p>
          </template>
        </div>
        <p v-else class="plan-preview__empty">
          计划模式已开启，正在梳理实施步骤与变更范围…
        </p>

        <div v-if="revising && awaitingApproval" class="plan-revise">
          <textarea
            v-model="feedbackText"
            rows="2"
            class="plan-revise__input"
            :disabled="busy"
            placeholder="输入你希望修改的计划细节、约束条件或补充要求…"
            aria-label="计划修改意见"
          />
          <div class="plan-revise__actions">
            <button
              type="button"
              class="plan-btn plan-btn--ghost"
              :disabled="busy"
              @click="revising = false; errorText = null"
            >
              取消
            </button>
            <button
              type="button"
              class="plan-btn plan-btn--secondary"
              :disabled="busy || feedbackText.trim() === ''"
              @click="submitDecision('revise')"
            >
              发送修改意见
            </button>
          </div>
        </div>

        <div v-if="errorText" class="plan-card__error" role="alert">
          {{ errorText }}
        </div>
      </div>

      <div v-if="awaitingApproval" class="plan-card__footer">
        <button
          type="button"
          class="plan-btn plan-btn--danger"
          :disabled="busy"
          @click="submitDecision('reject')"
        >
          <Icon name="x" :size="14" />
          <span>取消计划</span>
        </button>

        <div class="plan-card__footer-right">
          <button
            type="button"
            class="plan-btn plan-btn--secondary"
            :disabled="busy"
            @click="submitDecision('revise')"
          >
            <span>{{ revising ? '提交修改意见' : '提出修改意见' }}</span>
          </button>

          <button
            type="button"
            class="plan-btn plan-btn--primary"
            :disabled="busy"
            @click="submitDecision('approve')"
          >
            <Icon name="check" :size="14" />
            <span>批准并执行</span>
          </button>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.plan-banner {
  display: flex;
  justify-content: center;
  width: 100%;
  padding: 6px 0 8px;
}

.plan-card {
  width: 100%;
  max-width: var(--chat-content-width, 880px);
  overflow: hidden;
  border: 1px solid var(--border-base, var(--dsw-alias-border-l2));
  border-radius: var(--dsw-radius-lg, 14px);
  background: var(--bg-elevated, var(--dsw-alias-card-fill));
  box-shadow: var(--shadow-panel, 0 6px 20px rgb(0 0 0 / 16%));
}

.plan-card--awaiting {
  border-color: color-mix(in srgb, var(--accent, var(--dsw-static-deepseek-450)) 48%, var(--border-base));
}

.plan-card__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 14px;
  background: var(--bg-tool, var(--dsw-alias-bg-module-platform));
  border-bottom: 1px solid var(--border-subtle, var(--dsw-alias-border-l1));
}

.plan-card__title-group {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.plan-card__icon {
  display: grid;
  place-items: center;
  flex: none;
  width: 30px;
  height: 30px;
  border-radius: var(--radius-sm, 8px);
  background: var(--accent-soft, rgb(86 134 254 / 14%));
  color: var(--accent-text, var(--dsw-static-deepseek-450));
}

.plan-card__meta {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.plan-card__top-line {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.plan-card__title {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-primary, var(--dsw-alias-label-primary));
  font-size: 13.5px;
  font-weight: 600;
}

.plan-card__status {
  flex: none;
  padding: 1px 7px;
  border-radius: var(--radius-pill, 999px);
  font-size: 11px;
  font-weight: 600;
  line-height: 17px;
}

.plan-card__status--active {
  background: var(--accent-soft, rgb(86 134 254 / 14%));
  color: var(--accent-text, var(--dsw-static-deepseek-450));
}

.plan-card__status--awaiting {
  background: var(--warning-soft, rgb(245 158 11 / 14%));
  color: var(--warning, var(--dsw-static-amber-400));
}

.plan-card__path {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-muted, var(--dsw-alias-label-tertiary));
  font-family: var(--font-mono, var(--ds-font-family-code));
  font-size: 11px;
}

.plan-card__toggle {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  flex: none;
  height: 26px;
  padding: 0 9px;
  border: 1px solid var(--border-subtle, var(--dsw-alias-border-l2));
  border-radius: var(--radius-sm, 6px);
  background: var(--bg-base, var(--dsw-alias-button-floating-fill));
  color: var(--text-secondary, var(--dsw-alias-label-secondary));
  font-size: 12px;
  cursor: pointer;
}

.plan-card__toggle:hover {
  background: var(--bg-hover, var(--dsw-alias-interactive-bg-hover));
  color: var(--text-primary, var(--dsw-alias-label-primary));
}

.plan-card__body {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px 16px;
}

.plan-preview {
  max-height: 240px;
  overflow-y: auto;
  padding-right: 4px;
  color: var(--text-primary, var(--dsw-alias-label-primary));
  font-size: 13px;
  line-height: 1.6;
}

.plan-preview__h1 {
  margin: 0 0 6px;
  font-size: 15px;
  font-weight: 600;
}

.plan-preview__h2 {
  margin: 8px 0 4px;
  font-size: 14px;
  font-weight: 600;
}

.plan-preview__h3 {
  margin: 6px 0 3px;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-secondary, var(--dsw-alias-label-secondary));
}

.plan-preview__text,
.plan-preview__bullet {
  margin: 0 0 3px;
  white-space: pre-wrap;
  word-break: break-word;
}

.plan-preview__bullet {
  padding-left: 6px;
}

.plan-preview__quote {
  margin: 4px 0;
  padding: 4px 10px;
  border-left: 3px solid var(--accent, var(--dsw-static-deepseek-450));
  background: var(--bg-tool, var(--dsw-alias-bg-module-platform));
  color: var(--text-secondary, var(--dsw-alias-label-secondary));
}

.plan-preview__code {
  margin: 2px 0;
  padding: 4px 8px;
  border-radius: var(--radius-xs, 4px);
  background: var(--bg-code, var(--bg-sunken));
  font-family: var(--font-mono, var(--ds-font-family-code));
  font-size: 12px;
  overflow-x: auto;
}

.plan-preview__gap {
  height: 6px;
}

.plan-preview__empty {
  margin: 0;
  color: var(--text-muted, var(--dsw-alias-label-tertiary));
  font-size: 12.5px;
}

.plan-revise {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px;
  border: 1px solid var(--border-base, var(--dsw-alias-border-l2));
  border-radius: var(--radius-md, 10px);
  background: var(--bg-base, var(--dsw-alias-bg-base));
}

.plan-revise__input {
  width: 100%;
  resize: vertical;
  min-height: 52px;
  border: none;
  background: transparent;
  color: var(--text-primary, var(--dsw-alias-label-primary));
  font-family: var(--font-ui, var(--dsw-font-family));
  font-size: 13px;
  line-height: 1.5;
  outline: none;
}

.plan-revise__input::placeholder {
  color: var(--text-muted, var(--dsw-alias-label-caption));
}

.plan-revise__actions {
  display: flex;
  justify-content: flex-end;
  gap: 6px;
}

.plan-card__error {
  padding: 6px 10px;
  border-radius: var(--radius-sm, 6px);
  background: var(--danger-soft, var(--dsw-static-red-400-a12));
  color: var(--danger, var(--dsw-static-red-400));
  font-size: 12px;
}

.plan-card__footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  padding: 10px 14px 12px;
  border-top: 1px solid var(--border-subtle, var(--dsw-alias-border-l1));
}

.plan-card__footer-right {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-left: auto;
}

.plan-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  height: 30px;
  padding: 0 12px;
  border-radius: var(--radius-sm, 8px);
  font-family: var(--font-ui, var(--dsw-font-family));
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  transition: background-color var(--transition-fast, 120ms ease);
}

.plan-btn:disabled {
  opacity: 0.55;
  cursor: default;
}

.plan-btn--primary {
  border: 1px solid transparent;
  background: var(--accent, var(--dsw-static-deepseek-500));
  color: #ffffff;
}

.plan-btn--primary:hover:not(:disabled) {
  background: var(--accent-hover, var(--dsw-static-deepseek-450));
}

.plan-btn--secondary {
  border: 1px solid var(--border-base, var(--dsw-alias-border-l3));
  background: var(--bg-tool, var(--dsw-alias-button-floating-fill));
  color: var(--text-primary, var(--dsw-alias-label-primary));
}

.plan-btn--secondary:hover:not(:disabled) {
  background: var(--bg-hover, var(--dsw-alias-interactive-bg-hover));
}

.plan-btn--ghost {
  border: 1px solid transparent;
  background: transparent;
  color: var(--text-secondary, var(--dsw-alias-label-secondary));
}

.plan-btn--ghost:hover:not(:disabled) {
  background: var(--bg-hover, var(--dsw-alias-interactive-bg-hover));
  color: var(--text-primary, var(--dsw-alias-label-primary));
}

.plan-btn--danger {
  border: 1px solid color-mix(in srgb, var(--danger, var(--dsw-static-red-400)) 32%, transparent);
  background: transparent;
  color: var(--danger, var(--dsw-static-red-400));
}

.plan-btn--danger:hover:not(:disabled) {
  background: var(--danger-soft, var(--dsw-alias-interactive-bg-hover-danger));
}
</style>
