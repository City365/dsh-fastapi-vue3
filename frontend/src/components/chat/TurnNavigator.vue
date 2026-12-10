<script setup lang="ts">
/**
 * TurnNavigator — 1:1 Vue 3 port of DeepSeek Harness `ui-turn-navigator`.
 *
 * Renders a floating vertical tick rail along the chat flow margin where each
 * non-preamble turn is a subtle horizontal tick bar. Hovering the rail or a
 * tick opens a crisp preview popover with turn prompt snippets, step/tool
 * counts, status dots, and an optional "加载更早对话" trigger.
 */
import { computed, onBeforeUnmount, ref } from 'vue'
import {
  asRecord,
  textOf,
  type AssistantMessageData,
  type UserMessage,
} from '@/api/types'
import type { TurnGroup } from '@/stores/session'
import { formatClock } from '@/utils/format'
import Icon from '@/components/common/Icon.vue'

type TurnVisualStatus = 'running' | 'completed' | 'error' | 'aborted'

interface TurnRailItem {
  turn: number
  promptPreview: string
  assistantPreview: string
  stepCount: number
  toolCount: number
  status: TurnVisualStatus
  timeLabel: string
}

const props = withDefaults(
  defineProps<{
    turns: TurnGroup[]
    activeTurn: number | null
    hasMore?: boolean
    loadingOlder?: boolean
  }>(),
  {
    hasMore: false,
    loadingOlder: false,
  },
)

const emit = defineEmits<{
  jump: [turn: number]
  'load-older': []
}>()

const railOpen = ref(false)
const hoveredTurn = ref<number | null>(null)
let closeTimer: ReturnType<typeof setTimeout> | null = null

function compactWhitespace(raw: string): string {
  return raw.replace(/\s+/g, ' ').trim()
}

const items = computed<TurnRailItem[]>(() => {
  const result: TurnRailItem[] = []
  for (const group of props.turns) {
    if (group.preamble) continue

    let promptPreview = ''
    let assistantPreview = ''
    const seenSteps = new Set<number>()
    let toolCount = 0

    for (const event of group.events) {
      if (event.type === 'user/message' && promptPreview === '') {
        const msg = event.data as unknown as UserMessage
        promptPreview = compactWhitespace(textOf(msg?.content))
      } else if (event.type === 'assistant/message') {
        const msg = (event.data as unknown as AssistantMessageData)?.message
        const text = compactWhitespace(textOf(msg?.content))
        if (text !== '') assistantPreview = text
      } else if (event.type === 'step/start') {
        const step = asRecord(event.data).step
        if (typeof step === 'number') seenSteps.add(step)
      } else if (event.type === 'tool/call') {
        toolCount += 1
      }
    }

    let status: TurnVisualStatus = 'completed'
    if (group.endReason === null) {
      status = 'running'
    } else if (group.endReason.kind === 'error') {
      status = 'error'
    } else if (group.endReason.kind === 'aborted' || group.endReason.kind === 'interrupted') {
      status = 'aborted'
    }

    result.push({
      turn: group.turn,
      promptPreview: promptPreview || `第 ${group.turn} 轮对话`,
      assistantPreview,
      stepCount: seenSteps.size,
      toolCount,
      status,
      timeLabel: formatClock(group.startTime),
    })
  }
  return result
})

const shouldRender = computed(() => items.value.length > 0 || props.hasMore)

const previewItem = computed<TurnRailItem | null>(() => {
  if (items.value.length === 0) return null
  if (hoveredTurn.value !== null) {
    const found = items.value.find((item) => item.turn === hoveredTurn.value)
    if (found) return found
  }
  if (props.activeTurn !== null) {
    const active = items.value.find((item) => item.turn === props.activeTurn)
    if (active) return active
  }
  return items.value[items.value.length - 1] ?? null
})

function cancelClose(): void {
  if (closeTimer !== null) {
    clearTimeout(closeTimer)
    closeTimer = null
  }
}

function openRail(turn?: number): void {
  cancelClose()
  railOpen.value = true
  if (turn !== undefined) hoveredTurn.value = turn
}

function scheduleClose(): void {
  cancelClose()
  closeTimer = setTimeout(() => {
    railOpen.value = false
    hoveredTurn.value = null
    closeTimer = null
  }, 150)
}

function onJump(turn: number): void {
  emit('jump', turn)
}

function onLoadOlder(): void {
  if (props.loadingOlder) return
  emit('load-older')
}

function statusLabel(status: TurnVisualStatus): string {
  switch (status) {
    case 'running':
      return '运行中'
    case 'error':
      return '出错'
    case 'aborted':
      return '已中止'
    case 'completed':
      return '已完成'
  }
}

onBeforeUnmount(() => {
  cancelClose()
})
</script>

<template>
  <nav
    v-if="shouldRender"
    class="turn-nav"
    aria-label="对话轮次导航"
    @mouseenter="openRail()"
    @mouseleave="scheduleClose"
    @focusin="openRail()"
    @focusout="scheduleClose"
  >
    <div class="turn-nav__rail">
      <button
        v-if="hasMore"
        type="button"
        class="turn-nav__more-dot"
        :disabled="loadingOlder"
        :title="loadingOlder ? '正在加载更早对话…' : '加载更早对话'"
        aria-label="加载更早对话"
        @click="onLoadOlder"
      >
        <span class="turn-nav__more-glyph" aria-hidden="true">•••</span>
      </button>

      <div class="turn-nav__ticks" role="list">
        <button
          v-for="item in items"
          :key="item.turn"
          type="button"
          role="listitem"
          class="turn-nav__tick"
          :class="{
            'is-active': item.turn === activeTurn,
            'is-hovered': item.turn === hoveredTurn,
            'is-running': item.status === 'running',
            'is-error': item.status === 'error',
          }"
          :aria-label="`跳转到第 ${item.turn} 轮：${item.promptPreview}`"
          :aria-current="item.turn === activeTurn ? 'true' : undefined"
          @mouseenter="openRail(item.turn)"
          @focus="openRail(item.turn)"
          @click="onJump(item.turn)"
        />
      </div>
    </div>

    <div
      v-if="railOpen"
      class="turn-nav__popover"
      role="dialog"
      aria-label="轮次预览列表"
      @mouseenter="cancelClose"
      @mouseleave="scheduleClose"
    >
      <header class="turn-nav__pop-head">
        <span class="turn-nav__pop-title">对话导航</span>
        <span class="turn-nav__pop-count">{{ items.length }} 轮</span>
      </header>

      <button
        v-if="hasMore"
        type="button"
        class="turn-nav__load-older"
        :disabled="loadingOlder"
        @click="onLoadOlder"
      >
        <Icon :name="loadingOlder ? 'refresh' : 'clock'" :size="12" />
        <span>{{ loadingOlder ? '正在加载更早对话…' : '加载更早对话' }}</span>
      </button>

      <div v-if="previewItem" class="turn-nav__spotlight">
        <div class="turn-nav__spotlight-meta">
          <span class="turn-nav__turn-id">#{{ previewItem.turn }}</span>
          <span
            class="turn-nav__status-dot"
            :class="`is-${previewItem.status}`"
            :title="statusLabel(previewItem.status)"
          />
          <span class="turn-nav__status-text">{{ statusLabel(previewItem.status) }}</span>
          <span v-if="previewItem.timeLabel" class="turn-nav__time">{{ previewItem.timeLabel }}</span>
        </div>
        <div class="turn-nav__spotlight-prompt">{{ previewItem.promptPreview }}</div>
        <div v-if="previewItem.assistantPreview" class="turn-nav__spotlight-reply">
          {{ previewItem.assistantPreview }}
        </div>
        <div v-if="previewItem.stepCount > 0 || previewItem.toolCount > 0" class="turn-nav__spotlight-stats">
          <span v-if="previewItem.stepCount > 0">{{ previewItem.stepCount }} 步</span>
          <span v-if="previewItem.toolCount > 0">{{ previewItem.toolCount }} 次工具调用</span>
        </div>
      </div>

      <ul v-if="items.length > 0" class="turn-nav__list">
        <li v-for="item in items" :key="item.turn">
          <button
            type="button"
            class="turn-nav__row"
            :class="{
              'is-active': item.turn === activeTurn,
              'is-hovered': item.turn === hoveredTurn,
            }"
            @mouseenter="hoveredTurn = item.turn"
            @click="onJump(item.turn)"
          >
            <span class="turn-nav__status-dot" :class="`is-${item.status}`" aria-hidden="true" />
            <span class="turn-nav__row-num">#{{ item.turn }}</span>
            <span class="turn-nav__row-text ellipsis">{{ item.promptPreview }}</span>
            <span v-if="item.toolCount > 0" class="turn-nav__row-meta">
              {{ item.toolCount }} 工具
            </span>
          </button>
        </li>
      </ul>
    </div>
  </nav>
</template>

<style scoped>
.turn-nav {
  position: absolute;
  top: 50%;
  right: 10px;
  z-index: 12;
  transform: translateY(-50%);
  display: flex;
  align-items: center;
  pointer-events: auto;
}

.turn-nav__rail {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 2px;
  max-height: min(420px, 68vh);
  padding: 6px 4px;
  overflow-y: auto;
  overscroll-behavior: contain;
  scrollbar-width: none;
}

.turn-nav__rail::-webkit-scrollbar {
  display: none;
}

.turn-nav__more-dot {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 14px;
  margin-bottom: 2px;
  padding: 0;
  border: none;
  border-radius: 4px;
  background: transparent;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 9px;
  letter-spacing: 1px;
  cursor: pointer;
}

.turn-nav__more-dot:hover:not(:disabled) {
  color: var(--accent);
}

.turn-nav__more-dot:disabled {
  opacity: 0.45;
  cursor: default;
}

.turn-nav__ticks {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 1px;
}

.turn-nav__tick {
  position: relative;
  width: 22px;
  height: 11px;
  padding: 0;
  border: 0;
  border-radius: 6px;
  background: transparent;
  cursor: pointer;
}

.turn-nav__tick::before {
  position: absolute;
  top: 50%;
  right: 0;
  width: 18px;
  height: 2.5px;
  border-radius: 999px;
  background: var(--dsw-alias-border-l4, var(--border-strong));
  content: '';
  transform: translateY(-50%) scaleX(0.58);
  transform-origin: right center;
  transition: transform 140ms ease, background-color 140ms ease, opacity 140ms ease;
}

.turn-nav__tick:hover::before,
.turn-nav__tick.is-hovered::before {
  transform: translateY(-50%) scaleX(0.88);
  background: var(--dsw-alias-label-tertiary, var(--text-secondary));
}

.turn-nav__tick.is-error::before {
  background: var(--dsw-alias-state-error-secondary, var(--danger));
}

.turn-nav__tick.is-running::before {
  animation: dsh-turn-tick-pulse 1.1s ease-in-out infinite;
}

.turn-nav__tick.is-active::before {
  transform: translateY(-50%) scaleX(1);
  background: var(--accent, var(--dsw-alias-state-business-primary));
}

.turn-nav__tick:focus-visible {
  outline: none;
}

.turn-nav__tick:focus-visible::before {
  transform: translateY(-50%) scaleX(1);
  background: var(--accent, var(--dsw-alias-state-business-primary));
}

.turn-nav__popover {
  position: absolute;
  top: 50%;
  right: calc(100% + 8px);
  transform: translateY(-50%);
  width: 288px;
  max-height: min(440px, 72vh);
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px;
  border-radius: var(--dsw-radius-lg, var(--radius-md, 12px));
  border: 0.5px solid var(--dsw-alias-border-l3, var(--border-base));
  background: var(--dsw-alias-bg-layer-1, var(--bg-elevated));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  box-shadow: var(--dsw-elevation-panel, var(--shadow-pop));
  animation: dsh-turn-pop-in 120ms ease-out;
}

.turn-nav__pop-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 0 2px;
}

.turn-nav__pop-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.turn-nav__pop-count {
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 11px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.turn-nav__load-older {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  width: 100%;
  height: 28px;
  padding: 0 10px;
  border-radius: var(--dsw-radius-sm, var(--radius-sm, 6px));
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  background: var(--dsw-alias-bg-module-platform, var(--bg-surface));
  color: var(--dsw-alias-link, var(--accent-text));
  font-size: 12px;
  cursor: pointer;
  transition: background var(--transition-fast, 120ms ease), border-color var(--transition-fast, 120ms ease);
}

.turn-nav__load-older:hover:not(:disabled) {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  border-color: var(--dsw-alias-border-l3, var(--border-strong));
}

.turn-nav__load-older:disabled {
  opacity: 0.55;
  cursor: default;
}

.turn-nav__spotlight {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 8px 10px;
  border-radius: var(--dsw-radius-sm, var(--radius-sm, 8px));
  border: 0.5px solid var(--dsw-alias-border-l1, var(--border-subtle));
  background: var(--dsw-alias-bg-module-platform, var(--bg-surface));
}

.turn-nav__spotlight-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.turn-nav__turn-id {
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-weight: 600;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.turn-nav__status-text {
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.turn-nav__time {
  margin-left: auto;
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 10.5px;
}

.turn-nav__spotlight-prompt {
  font-size: 12.5px;
  font-weight: 500;
  line-height: 1.45;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.turn-nav__spotlight-reply {
  font-size: 11.5px;
  line-height: 1.45;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.turn-nav__spotlight-stats {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 2px;
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 10.5px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.turn-nav__list {
  list-style: none;
  margin: 0;
  padding: 0;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 2px;
  max-height: 200px;
}

.turn-nav__row {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  padding: 5px 7px;
  border-radius: var(--dsw-radius-xs, var(--radius-xs, 6px));
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 12px;
  text-align: left;
  cursor: pointer;
  transition: background var(--transition-fast, 120ms ease);
}

.turn-nav__row:hover,
.turn-nav__row.is-hovered {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.turn-nav__row.is-active {
  background: var(--dsw-specific-sidebar-nav-item-active-accent, var(--bg-selected));
  color: var(--accent-text, var(--dsw-alias-link));
}

.turn-nav__status-dot {
  flex: none;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--dsw-alias-state-success-primary, var(--success));
}

.turn-nav__status-dot.is-running {
  background: var(--accent, var(--dsw-alias-state-business-primary));
  animation: dsh-turn-tick-pulse 1.1s ease-in-out infinite;
}

.turn-nav__status-dot.is-error {
  background: var(--dsw-alias-state-error-primary, var(--danger));
}

.turn-nav__status-dot.is-aborted {
  background: var(--dsw-alias-state-warn-primary, var(--warning));
}

.turn-nav__row-num {
  flex: none;
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 11px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.turn-nav__row.is-active .turn-nav__row-num {
  color: inherit;
}

.turn-nav__row-text {
  flex: 1;
  min-width: 0;
}

.turn-nav__row-meta {
  flex: none;
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 10.5px;
  color: var(--dsw-alias-label-caption, var(--text-muted));
}

.ellipsis {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

@keyframes dsh-turn-pop-in {
  from {
    opacity: 0;
    transform: translateY(-50%) translateX(4px);
  }
  to {
    opacity: 1;
    transform: translateY(-50%) translateX(0);
  }
}

@keyframes dsh-turn-tick-pulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.35;
  }
}

@media (prefers-reduced-motion: reduce) {
  .turn-nav__tick::before,
  .turn-nav__tick.is-running::before,
  .turn-nav__status-dot.is-running,
  .turn-nav__popover {
    animation: none;
    transition: none;
  }
}
</style>
