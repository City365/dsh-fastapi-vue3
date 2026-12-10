<script setup lang="ts">
/**
 * Interactive user-questions card — Vue 3 port of `ui-user-questions`.
 *
 * Supports single-question and multi-question batches, single-select radio
 * cards with numbered indicators, `multiSelect` checkbox cards, custom
 * `"其他（自定义输入）"` free-text answers, collapsible minimization, and
 * `提交回答` / `跳过` actions.
 */
import { computed, reactive, ref, watch } from 'vue'
import type { PendingQuestion, QuestionAnswers, UserQuestionItem } from '@/api/phase4'
import { useInteractionStore } from '@/stores/interaction'
import Icon from '@/components/common/Icon.vue'

interface QuestionDraft {
  selected: string[]
  customText: string
}

const props = defineProps<{
  sessionId: string
}>()

const interaction = useInteractionStore()
const minimized = ref(false)
const activeStepIndex = ref(0)
const errorText = ref<string | null>(null)
const drafts = reactive<Record<string, QuestionDraft>>({})

const pendingQuestions = computed<PendingQuestion[]>(() => interaction.questionsOf(props.sessionId))
const activeBatch = computed<PendingQuestion | null>(() => pendingQuestions.value[0] ?? null)

const items = computed<UserQuestionItem[]>(() => {
  const batch = activeBatch.value
  if (!batch) return []
  if (Array.isArray(batch.questions) && batch.questions.length > 0) {
    return batch.questions
  }
  return [
    {
      id: batch.id,
      question: batch.question || batch.prompt || batch.title || '请回答以下问题',
      header: batch.header || batch.title,
      options: batch.options ?? [],
      multiSelect: Boolean(batch.multiSelect),
      allowCustom: batch.allowCustom ?? true,
      placeholder: batch.placeholder,
    },
  ]
})

const currentItem = computed<UserQuestionItem | null>(() => {
  if (items.value.length === 0) return null
  const idx = Math.min(Math.max(activeStepIndex.value, 0), items.value.length - 1)
  return items.value[idx] ?? null
})

const submitting = computed(() =>
  activeBatch.value ? interaction.isSubmitting(`question:${activeBatch.value.id}`) : false,
)

function ensureDraft(itemId: string): QuestionDraft {
  if (!drafts[itemId]) {
    drafts[itemId] = { selected: [], customText: '' }
  }
  return drafts[itemId]!
}

watch(
  () => activeBatch.value?.id,
  () => {
    activeStepIndex.value = 0
    minimized.value = false
    errorText.value = null
    for (const key of Object.keys(drafts)) {
      delete drafts[key]
    }
    for (const item of items.value) {
      ensureDraft(item.id)
    }
  },
  { immediate: true },
)

const currentDraft = computed<QuestionDraft>(() => {
  if (!currentItem.value) return { selected: [], customText: '' }
  return ensureDraft(currentItem.value.id)
})

function optionKey(label: string, id?: string): string {
  return id && id.trim() !== '' ? id : label
}

function isOptionSelected(item: UserQuestionItem, key: string): boolean {
  return ensureDraft(item.id).selected.includes(key)
}

function selectOption(item: UserQuestionItem, key: string): void {
  const draft = ensureDraft(item.id)
  if (item.multiSelect) {
    const exists = draft.selected.includes(key)
    draft.selected = exists
      ? draft.selected.filter((entry) => entry !== key)
      : [...draft.selected, key]
  } else {
    draft.selected = [key]
    draft.customText = ''
  }
  errorText.value = null
}

function onCustomInput(item: UserQuestionItem, value: string): void {
  const draft = ensureDraft(item.id)
  draft.customText = value
  if (!item.multiSelect && value.trim() !== '') {
    draft.selected = []
  }
  errorText.value = null
}

function hasAnswerFor(item: UserQuestionItem): boolean {
  const draft = ensureDraft(item.id)
  return draft.selected.length > 0 || draft.customText.trim() !== ''
}

const canSubmit = computed<boolean>(() => {
  if (items.value.length === 0 || submitting.value) return false
  return items.value.some((item) => hasAnswerFor(item))
})

function buildAnswersPayload(): QuestionAnswers {
  const payload: QuestionAnswers = {}
  for (const item of items.value) {
    const draft = ensureDraft(item.id)
    const custom = draft.customText.trim()
    if (item.multiSelect) {
      const merged = [...draft.selected]
      if (custom !== '') merged.push(custom)
      payload[item.id] = merged
    } else if (custom !== '') {
      payload[item.id] = custom
    } else if (draft.selected[0] !== undefined) {
      payload[item.id] = draft.selected[0]
    }
  }
  return payload
}

async function handleSubmit(): Promise<void> {
  const batch = activeBatch.value
  if (!batch || !canSubmit.value) return
  errorText.value = null
  try {
    await interaction.submitQuestionAnswers(props.sessionId, batch.id, buildAnswersPayload())
  } catch (error) {
    errorText.value = error instanceof Error ? error.message : '提交回答失败，请重试'
  }
}

async function handleDismiss(): Promise<void> {
  const batch = activeBatch.value
  if (!batch || submitting.value) return
  errorText.value = null
  try {
    await interaction.dismissQuestion(props.sessionId, batch.id)
  } catch (error) {
    errorText.value = error instanceof Error ? error.message : '跳过问题失败，请重试'
  }
}
</script>

<template>
  <section
    v-if="activeBatch && currentItem"
    class="uq-frame"
    role="region"
    aria-label="模型提问与交互回答"
  >
    <div class="uq-card" :class="{ 'uq-card--minimized': minimized }">
      <div class="uq-header">
        <div class="uq-heading-block">
          <div class="uq-eyebrow">
            <span>{{ currentItem.header || activeBatch.title || '需要你的确认' }}</span>
            <span v-if="currentItem.multiSelect" class="uq-mode-pill">可多选</span>
            <span v-if="pendingQuestions.length > 1" class="uq-queue-pill">
              队列 1 / {{ pendingQuestions.length }}
            </span>
          </div>
          <h3 class="uq-title">{{ currentItem.question }}</h3>
        </div>

        <div class="uq-header-actions">
          <button
            type="button"
            class="uq-icon-btn"
            :title="minimized ? '展开问题' : '收起问题'"
            :aria-label="minimized ? '展开问题' : '收起问题'"
            @click="minimized = !minimized"
          >
            <Icon :name="minimized ? 'chevronRight' : 'chevronDown'" :size="15" />
          </button>
          <button
            type="button"
            class="uq-icon-btn"
            title="跳过此问题"
            aria-label="跳过此问题"
            :disabled="submitting"
            @click="handleDismiss"
          >
            <Icon name="x" :size="15" />
          </button>
        </div>
      </div>

      <template v-if="!minimized">
        <div class="uq-body">
          <div
            v-if="currentItem.options && currentItem.options.length > 0"
            class="uq-options"
            :role="currentItem.multiSelect ? 'group' : 'radiogroup'"
            :aria-label="currentItem.question"
          >
            <button
              v-for="(opt, idx) in currentItem.options"
              :key="optionKey(opt.label, opt.id)"
              type="button"
              class="uq-option"
              :class="{
                'uq-option--selected': isOptionSelected(currentItem, optionKey(opt.label, opt.id)),
              }"
              :role="currentItem.multiSelect ? 'checkbox' : 'radio'"
              :aria-checked="isOptionSelected(currentItem, optionKey(opt.label, opt.id))"
              :disabled="submitting"
              @click="selectOption(currentItem, optionKey(opt.label, opt.id))"
            >
              <span
                v-if="currentItem.multiSelect"
                class="uq-checkbox"
                :class="{
                  'uq-checkbox--checked': isOptionSelected(currentItem, optionKey(opt.label, opt.id)),
                }"
                aria-hidden="true"
              >
                <Icon
                  v-if="isOptionSelected(currentItem, optionKey(opt.label, opt.id))"
                  name="check"
                  :size="11"
                />
              </span>
              <span
                v-else
                class="uq-number"
                :class="{
                  'uq-number--selected': isOptionSelected(currentItem, optionKey(opt.label, opt.id)),
                }"
                aria-hidden="true"
              >
                {{ idx + 1 }}
              </span>

              <div class="uq-option-copy">
                <div class="uq-option-line">
                  <span class="uq-option-label">{{ opt.label }}</span>
                  <span v-if="opt.recommended" class="uq-badge">推荐</span>
                </div>
                <p v-if="opt.description" class="uq-option-desc">{{ opt.description }}</p>
              </div>
            </button>
          </div>

          <div
            v-if="currentItem.allowCustom !== false"
            class="uq-custom-wrap"
            :class="{
              'uq-custom-wrap--active': currentDraft.customText.trim() !== '',
            }"
          >
            <label class="uq-custom-label" :for="`uq-custom-${currentItem.id}`">
              其他（自定义输入）
            </label>
            <textarea
              :id="`uq-custom-${currentItem.id}`"
              :value="currentDraft.customText"
              rows="2"
              class="uq-custom-input"
              :disabled="submitting"
              :placeholder="currentItem.placeholder || '输入自定义回答或补充说明…'"
              @input="onCustomInput(currentItem, ($event.target as HTMLTextAreaElement).value)"
            />
          </div>
        </div>

        <div class="uq-footer">
          <div v-if="items.length > 1" class="uq-pager">
            <button
              type="button"
              class="uq-btn uq-btn--ghost"
              :disabled="activeStepIndex <= 0"
              @click="activeStepIndex -= 1"
            >
              上一题
            </button>
            <span class="uq-progress">{{ activeStepIndex + 1 }} / {{ items.length }}</span>
            <button
              type="button"
              class="uq-btn uq-btn--ghost"
              :disabled="activeStepIndex >= items.length - 1"
              @click="activeStepIndex += 1"
            >
              下一题
            </button>
          </div>

          <span v-if="errorText" class="uq-feedback" role="alert">{{ errorText }}</span>

          <div class="uq-footer-actions">
            <button
              type="button"
              class="uq-btn uq-btn--ghost"
              :disabled="submitting"
              @click="handleDismiss"
            >
              跳过
            </button>
            <button
              type="button"
              class="uq-btn uq-btn--primary"
              :disabled="!canSubmit"
              @click="handleSubmit"
            >
              <Icon name="check" :size="14" />
              <span>提交回答</span>
            </button>
          </div>
        </div>
      </template>
    </div>
  </section>
</template>

<style scoped>
.uq-frame {
  display: flex;
  justify-content: center;
  width: 100%;
  padding: 6px 0 8px;
}

.uq-card {
  display: flex;
  flex-direction: column;
  width: 100%;
  max-width: var(--chat-content-width, 880px);
  max-height: min(60vh, 520px);
  overflow: hidden;
  border: 1px solid var(--border-base, var(--dsw-alias-border-l2));
  border-radius: var(--dsw-radius-xl, 16px);
  background: var(--bg-elevated, var(--dsw-alias-bg-layer-2));
  box-shadow: var(--shadow-panel, 0 8px 28px rgb(0 0 0 / 22%));
  color: var(--text-primary, var(--dsw-alias-label-primary));
}

.uq-card--minimized {
  max-height: none;
}

.uq-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  padding: 16px 16px 10px 20px;
}

.uq-card--minimized .uq-header {
  padding-bottom: 14px;
}

.uq-heading-block {
  flex: 1;
  min-width: 0;
}

.uq-eyebrow {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 4px;
  color: var(--text-muted, var(--dsw-alias-label-tertiary));
  font-size: 11.5px;
  line-height: 16px;
}

.uq-mode-pill,
.uq-queue-pill {
  padding: 0 6px;
  border-radius: var(--radius-xs, 4px);
  background: var(--accent-soft, rgb(86 134 254 / 14%));
  color: var(--accent-text, var(--dsw-static-deepseek-450));
  font-size: 10.5px;
  font-weight: 600;
}

.uq-title {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  line-height: 1.45;
  color: var(--text-primary, var(--dsw-alias-label-primary));
}

.uq-header-actions {
  display: flex;
  align-items: center;
  gap: 4px;
  flex: none;
}

.uq-icon-btn {
  display: grid;
  place-items: center;
  width: 26px;
  height: 26px;
  padding: 0;
  border: none;
  border-radius: var(--radius-sm, 6px);
  background: transparent;
  color: var(--text-muted, var(--dsw-alias-label-tertiary));
  cursor: pointer;
}

.uq-icon-btn:hover:not(:disabled) {
  background: var(--bg-hover, var(--dsw-alias-interactive-bg-hover));
  color: var(--text-primary, var(--dsw-alias-label-primary));
}

.uq-body {
  display: flex;
  flex: 1 1 auto;
  flex-direction: column;
  gap: 10px;
  min-height: 0;
  overflow-y: auto;
  padding: 2px 16px 8px;
}

.uq-options {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.uq-option {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  width: 100%;
  padding: 9px 12px;
  border: 1px solid var(--border-subtle, var(--dsw-alias-border-l1));
  border-radius: var(--dsw-radius-md, 10px);
  background: transparent;
  color: inherit;
  text-align: left;
  cursor: pointer;
  transition:
    background-color var(--transition-fast, 120ms ease),
    border-color var(--transition-fast, 120ms ease);
}

.uq-option:hover:not(:disabled) {
  background: var(--bg-hover, var(--dsw-alias-interactive-bg-hover));
  border-color: var(--border-base, var(--dsw-alias-border-l2));
}

.uq-option--selected {
  background: var(--bg-selected, var(--dsw-alias-interactive-bg-active));
  border-color: var(--accent, var(--dsw-static-deepseek-450));
}

.uq-number {
  display: grid;
  place-items: center;
  flex: 0 0 20px;
  width: 20px;
  height: 20px;
  margin-top: 1px;
  border-radius: var(--radius-xs, 4px);
  background: var(--bg-tool, var(--dsw-alias-bg-module-platform));
  color: var(--text-secondary, var(--dsw-alias-label-secondary));
  font-size: 12px;
  font-weight: 600;
}

.uq-number--selected {
  background: var(--accent, var(--dsw-static-deepseek-500));
  color: #ffffff;
}

.uq-checkbox {
  display: grid;
  place-items: center;
  flex: 0 0 16px;
  width: 16px;
  height: 16px;
  margin-top: 3px;
  border: 1.5px solid var(--border-strong, var(--dsw-alias-border-l4));
  border-radius: var(--radius-xs, 4px);
  background: transparent;
  color: #ffffff;
  transition:
    background-color var(--transition-fast, 120ms ease),
    border-color var(--transition-fast, 120ms ease);
}

.uq-checkbox--checked {
  border-color: var(--accent, var(--dsw-static-deepseek-500));
  background: var(--accent, var(--dsw-static-deepseek-500));
}

.uq-option-copy {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.uq-option-line {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.uq-option-label {
  font-size: 13.5px;
  font-weight: 500;
  line-height: 1.45;
  color: var(--text-primary, var(--dsw-alias-label-primary));
}

.uq-badge {
  padding: 0 5px;
  border-radius: var(--radius-xs, 4px);
  background: var(--accent-soft, rgb(86 134 254 / 16%));
  color: var(--accent-text, var(--dsw-static-deepseek-450));
  font-size: 10.5px;
  font-weight: 600;
  line-height: 17px;
}

.uq-option-desc {
  margin: 0;
  color: var(--text-muted, var(--dsw-alias-label-tertiary));
  font-size: 12.5px;
  line-height: 1.45;
}

.uq-custom-wrap {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 9px 12px;
  border: 1px solid var(--border-subtle, var(--dsw-alias-border-l2));
  border-radius: var(--dsw-radius-md, 10px);
  background: var(--bg-tool, var(--dsw-alias-bg-module-platform));
  transition: border-color var(--transition-fast, 120ms ease);
}

.uq-custom-wrap:focus-within,
.uq-custom-wrap--active {
  border-color: var(--accent, var(--dsw-static-deepseek-450));
}

.uq-custom-label {
  color: var(--text-secondary, var(--dsw-alias-label-secondary));
  font-size: 12px;
  font-weight: 500;
}

.uq-custom-input {
  width: 100%;
  resize: vertical;
  min-height: 44px;
  max-height: 120px;
  padding: 0;
  border: none;
  background: transparent;
  color: var(--text-primary, var(--dsw-alias-label-primary));
  font-family: var(--font-ui, var(--dsw-font-family));
  font-size: 13px;
  line-height: 1.5;
  outline: none;
}

.uq-custom-input::placeholder {
  color: var(--text-muted, var(--dsw-alias-label-caption));
}

.uq-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 16px 14px;
  border-top: 1px solid var(--border-subtle, var(--dsw-alias-border-l1));
}

.uq-pager {
  display: flex;
  align-items: center;
  gap: 6px;
}

.uq-progress {
  color: var(--text-secondary, var(--dsw-alias-label-secondary));
  font-size: 12.5px;
  font-weight: 500;
}

.uq-feedback {
  flex: 1;
  color: var(--danger, var(--dsw-static-red-400));
  font-size: 12px;
  text-align: right;
}

.uq-footer-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-left: auto;
}

.uq-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  height: 30px;
  padding: 0 12px;
  border-radius: var(--radius-sm, 8px);
  font-family: var(--font-ui, var(--dsw-font-family));
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  transition: background-color var(--transition-fast, 120ms ease);
}

.uq-btn:disabled {
  opacity: 0.5;
  cursor: default;
}

.uq-btn--primary {
  border: 1px solid transparent;
  background: var(--accent, var(--dsw-static-deepseek-500));
  color: #ffffff;
}

.uq-btn--primary:hover:not(:disabled) {
  background: var(--accent-hover, var(--dsw-static-deepseek-450));
}

.uq-btn--ghost {
  border: 1px solid var(--border-base, var(--dsw-alias-border-l2));
  background: transparent;
  color: var(--text-secondary, var(--dsw-alias-label-secondary));
}

.uq-btn--ghost:hover:not(:disabled) {
  background: var(--bg-hover, var(--dsw-alias-interactive-bg-hover));
  color: var(--text-primary, var(--dsw-alias-label-primary));
}
</style>
