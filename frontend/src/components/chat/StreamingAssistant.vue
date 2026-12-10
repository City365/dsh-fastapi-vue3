<script setup lang="ts">
/**
 * Live assistant output: renders streaming reasoning, markdown text, and
 * in-flight tool calls in the exact same flat DSH row chrome as settled turns.
 *
 * Pre-token waiting state is owned by `ProcessGroup` ("正在分析请求") and
 * `RunningStatus` ("深度求索中，用时 X秒 ···"), so this component renders
 * nothing until live reasoning, reply text, or tool-call chunks arrive.
 */
import { computed } from 'vue'
import type { LiveToolCall } from '@/stores/session'
import AssistantMarkdown from './AssistantMarkdown.vue'
import Icon from '@/components/common/Icon.vue'

const props = withDefaults(
  defineProps<{
    text: string
    reasoning?: string
    toolCalls?: LiveToolCall[]
    startedAt?: number
    ended?: boolean
    now?: number
  }>(),
  { reasoning: '', toolCalls: () => [], startedAt: 0, ended: false, now: 0 },
)

const blocks = computed(() => {
  const list: { type: 'reasoning' | 'text'; text: string }[] = []
  if (props.reasoning !== '') list.push({ type: 'reasoning', text: props.reasoning })
  if (props.text !== '') list.push({ type: 'text', text: props.text })
  return list
})

const waiting = computed(() => props.text === '' && props.reasoning === '' && props.toolCalls.length === 0)

function toolPreview(call: LiveToolCall): string {
  const bytes = call.arguments.length
  if (bytes === 0) return '准备参数…'
  return `正在准备参数 · ${Math.ceil(bytes / 1024)}KB`
}
</script>

<template>
  <article v-if="!waiting" class="streaming" aria-live="polite" aria-busy="true">
    <AssistantMarkdown v-if="blocks.length > 0" :blocks="blocks" streaming />
    <div v-if="toolCalls.length > 0" class="streaming__tools">
      <div v-for="call in toolCalls" :key="call.index" class="streaming__tool">
        <span class="streaming__tool-icon" aria-hidden="true"><Icon name="terminal" :size="14" /></span>
        <span class="streaming__tool-name">{{ call.name || '调用工具' }}</span>
        <span class="streaming__tool-sep" aria-hidden="true" />
        <span class="streaming__tool-meta shimmer">{{ toolPreview(call) }}</span>
      </div>
    </div>
  </article>
</template>

<style scoped>
.streaming {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.streaming__tools {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.streaming__tool {
  display: flex;
  align-items: center;
  height: calc(24px + var(--dsh-content-font-delta, 0px));
  font-size: var(--dsh-content-font-size-secondary, 13px);
  line-height: calc(24px + var(--dsh-content-font-delta, 0px));
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.streaming__tool-icon {
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 16px;
  height: 16px;
  margin-right: 6px;
}

.streaming__tool-name {
  flex: none;
  font-weight: 400;
}

.streaming__tool-sep {
  flex: none;
  width: 2px;
  height: 2px;
  border-radius: 1px;
  margin: 0 8px;
  background: var(--dsw-alias-label-caption, var(--border-strong));
}

.streaming__tool-meta {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
