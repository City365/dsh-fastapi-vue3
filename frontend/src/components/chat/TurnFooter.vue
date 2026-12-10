<script setup lang="ts">
/**
 * TurnFooter — 1:1 Vue 3 port of DeepSeek Harness completed-turn action bar.
 *
 * Displays copy, quote-into-composer, fork-branch, and thumbs up/down feedback
 * actions on the left, with a subtle duration/tokens/model stats pill on the right.
 */
import { computed, onBeforeUnmount, ref } from 'vue'
import { formatDuration, formatExact, formatTokens } from '@/utils/format'
import Icon from '@/components/common/Icon.vue'

const props = withDefaults(
  defineProps<{
    turn: number
    assistantText: string
    durationMs?: number | null
    tokens?: { input: number; output: number } | null
    model?: string | null
  }>(),
  {
    durationMs: null,
    tokens: null,
    model: null,
  },
)

const emit = defineEmits<{
  quote: [text: string]
  fork: [turn: number]
  feedback: [turn: number, rating: 'up' | 'down']
}>()

const copied = ref(false)
const rating = ref<'up' | 'down' | null>(null)
let copyTimer: ReturnType<typeof setTimeout> | null = null

const hasAnswer = computed(() => props.assistantText.trim().length > 0)

const durationLabel = computed<string | null>(() => {
  if (props.durationMs === null || props.durationMs === undefined || props.durationMs <= 0) return null
  return formatDuration(props.durationMs)
})

const tokensLabel = computed<string | null>(() => {
  if (!props.tokens) return null
  const input = Number.isFinite(props.tokens.input) ? Math.max(0, props.tokens.input) : 0
  const output = Number.isFinite(props.tokens.output) ? Math.max(0, props.tokens.output) : 0
  if (input === 0 && output === 0) return null
  return `↑${formatTokens(input)} ↓${formatTokens(output)}`
})

const tokensTitle = computed<string>(() => {
  if (!props.tokens) return ''
  return `输入 ${formatExact(props.tokens.input)} · 输出 ${formatExact(props.tokens.output)} tokens`
})

const modelLabel = computed<string | null>(() => {
  const value = props.model?.trim()
  return value && value !== '' ? value : null
})

const hasStats = computed(() => durationLabel.value !== null || tokensLabel.value !== null || modelLabel.value !== null)

async function copyAnswer(): Promise<void> {
  if (!hasAnswer.value) return
  let ok = false
  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(props.assistantText)
      ok = true
    }
  } catch {
    ok = false
  }
  if (!ok && typeof document !== 'undefined') {
    try {
      const textarea = document.createElement('textarea')
      textarea.value = props.assistantText
      textarea.style.position = 'fixed'
      textarea.style.opacity = '0'
      document.body.appendChild(textarea)
      textarea.select()
      ok = document.execCommand('copy')
      document.body.removeChild(textarea)
    } catch {
      ok = false
    }
  }
  if (!ok) return
  copied.value = true
  if (copyTimer !== null) clearTimeout(copyTimer)
  copyTimer = setTimeout(() => {
    copied.value = false
    copyTimer = null
  }, 1500)
}

function onQuote(): void {
  if (!hasAnswer.value) return
  emit('quote', props.assistantText)
}

function onFork(): void {
  emit('fork', props.turn)
}

function onFeedback(next: 'up' | 'down'): void {
  rating.value = rating.value === next ? null : next
  emit('feedback', props.turn, next)
}

onBeforeUnmount(() => {
  if (copyTimer !== null) {
    clearTimeout(copyTimer)
    copyTimer = null
  }
})
</script>

<template>
  <footer class="turn-footer" :aria-label="`第 ${turn} 轮回复操作`">
    <div class="turn-footer__actions" role="toolbar" aria-label="回复快捷操作">
      <button
        type="button"
        class="turn-footer__btn"
        :class="{ 'is-done': copied }"
        :disabled="!hasAnswer"
        :title="copied ? '已复制到剪贴板' : '复制回答'"
        @click="copyAnswer"
      >
        <Icon :name="copied ? 'check' : 'copy'" :size="13" />
        <span>{{ copied ? '已复制' : '复制' }}</span>
      </button>

      <button
        type="button"
        class="turn-footer__btn"
        :disabled="!hasAnswer"
        title="引用此回复到输入框"
        @click="onQuote"
      >
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M9 11H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2h3a2 2 0 0 1 2 2v5a5 5 0 0 1-5 5" />
          <path d="M20 11h-4a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2h3a2 2 0 0 1 2 2v5a5 5 0 0 1-5 5" />
        </svg>
        <span>引用</span>
      </button>

      <button
        type="button"
        class="turn-footer__btn"
        :title="`从第 ${turn} 轮创建新分支会话`"
        @click="onFork"
      >
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <circle cx="6" cy="6" r="2.5" />
          <circle cx="6" cy="18" r="2.5" />
          <circle cx="18" cy="9" r="2.5" />
          <path d="M6 8.5v7M8.5 6h3a3.5 3.5 0 0 1 3.5 3v0" />
        </svg>
        <span>创建分支</span>
      </button>

      <span class="turn-footer__sep" aria-hidden="true" />

      <button
        type="button"
        class="turn-footer__btn turn-footer__btn--icon"
        :class="{ 'is-active-up': rating === 'up' }"
        :aria-pressed="rating === 'up'"
        title="有帮助"
        aria-label="有帮助"
        @click="onFeedback('up')"
      >
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M7 10v11" />
          <path d="M15 5.88 14 10h5.83a2 2 0 0 1 1.92 2.56l-2.33 8A2 2 0 0 1 17.5 22H4a2 2 0 0 1-2-2v-8a2 2 0 0 1 2-2h2.76a2 2 0 0 0 1.79-1.11L12 2a3.13 3.13 0 0 1 3 3.88Z" />
        </svg>
      </button>

      <button
        type="button"
        class="turn-footer__btn turn-footer__btn--icon"
        :class="{ 'is-active-down': rating === 'down' }"
        :aria-pressed="rating === 'down'"
        title="待改进"
        aria-label="待改进"
        @click="onFeedback('down')"
      >
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M17 14V3" />
          <path d="M9 18.12 10 14H4.17a2 2 0 0 1-1.92-2.56l2.33-8A2 2 0 0 1 6.5 2H20a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2h-2.76a2 2 0 0 0-1.79 1.11L12 22a3.13 3.13 0 0 1-3-3.88Z" />
        </svg>
      </button>
    </div>

    <div v-if="hasStats" class="turn-footer__stats" aria-label="本轮统计">
      <span v-if="durationLabel" class="turn-footer__stat" title="本轮耗时">
        <Icon name="clock" :size="11" />
        <span>{{ durationLabel }}</span>
      </span>
      <span v-if="tokensLabel" class="turn-footer__stat" :title="tokensTitle">
        {{ tokensLabel }}
      </span>
      <span v-if="modelLabel" class="turn-footer__stat turn-footer__stat--model ellipsis" :title="`模型 ${modelLabel}`">
        {{ modelLabel }}
      </span>
    </div>
  </footer>
</template>

<style scoped>
.turn-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px 12px;
  margin-top: 8px;
  padding-top: 6px;
}

.turn-footer__actions {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  flex-wrap: wrap;
}

.turn-footer__btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 26px;
  padding: 0 8px;
  border-radius: var(--dsw-radius-xs, var(--radius-sm, 6px));
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 12px;
  line-height: 1;
  cursor: pointer;
  transition: background var(--transition-fast, 120ms ease), color var(--transition-fast, 120ms ease);
}

.turn-footer__btn--icon {
  width: 26px;
  padding: 0;
  justify-content: center;
}

.turn-footer__btn:hover:not(:disabled) {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.turn-footer__btn:focus-visible {
  outline: 1.5px solid var(--dsw-alias-link, var(--accent));
  outline-offset: 1px;
}

.turn-footer__btn:disabled {
  opacity: 0.4;
  cursor: default;
}

.turn-footer__btn.is-done {
  color: var(--dsw-alias-state-success-primary, var(--success));
}

.turn-footer__btn.is-active-up {
  color: var(--dsw-alias-state-success-primary, var(--success));
  background: var(--success-soft, rgba(34, 197, 94, 0.12));
}

.turn-footer__btn.is-active-down {
  color: var(--dsw-alias-state-error-primary, var(--danger));
  background: var(--danger-soft, rgba(239, 68, 68, 0.12));
}

.turn-footer__sep {
  width: 0.5px;
  height: 12px;
  margin: 0 4px;
  background: var(--dsw-alias-border-l2, var(--border-base));
}

.turn-footer__stats {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  max-width: 100%;
  margin-left: auto;
  padding: 2px 8px;
  border-radius: var(--dsw-radius-sm, 8px);
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-family: var(--dsw-font-family, var(--font-ui));
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}

.turn-footer__stat {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  white-space: nowrap;
}

.turn-footer__stat + .turn-footer__stat::before {
  content: '·';
  margin-right: 4px;
  opacity: 0.6;
}

.turn-footer__stat--model {
  max-width: 180px;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.ellipsis {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
