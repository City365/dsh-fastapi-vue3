<script setup lang="ts">
/**
 * One durable message row — 1:1 Vue 3 port of DeepSeek Harness
 * `ui-primitives/UserMessageBubble` + `ui-chat/MessageItem`.
 */
import { computed, ref } from 'vue'
import type { ContentBlock, Message } from '@/api/types'
import { textOf } from '@/api/types'
import { attachmentUrl } from '@/api/phase4'
import type { DraftAttachment } from '@/stores/interaction'
import type { CompactionFacts } from '@/stores/session'
import AssistantMarkdown from './AssistantMarkdown.vue'
import CompactionCard from '@/components/CompactionCard.vue'
import AttachmentGallery from '@/components/interaction/AttachmentGallery.vue'
import ContextRow from './ContextRow.vue'
import Icon from '@/components/common/Icon.vue'
import { formatClock, formatDate } from '@/utils/format'

const props = withDefaults(
  defineProps<{
    message: Message
    time?: number
    pending?: boolean
    alwaysShowActions?: boolean
    interrupted?: boolean
    checkpoint?: CompactionFacts | null
    groupPart?: 'reasoning' | 'response'
  }>(),
  {
    time: undefined,
    pending: false,
    alwaysShowActions: false,
    interrupted: false,
    checkpoint: null,
    groupPart: undefined,
  },
)

const copied = ref(false)
const role = computed(() => props.message.role)

const isCheckpoint = computed(
  () => (props.message.source as { kind?: string }).kind === 'compact-checkpoint',
)

const renderable = computed<ContentBlock[]>(() =>
  props.message.content.filter((block) => block.type !== 'tool-call'),
)

const plainText = computed(() => textOf(props.message.content))

const attachments = computed(() =>
  props.message.content.filter(
    (block): block is Extract<ContentBlock, { type: 'image' | 'file' }> =>
      block.type === 'image' || block.type === 'file',
  ),
)

const renderedAttachments = computed<DraftAttachment[]>(() =>
  attachments.value.map((block) => {
    if (block.type === 'image') {
      return {
        id: block.attachment.attachmentId,
        filename: block.attachment.name ?? block.attachment.attachmentId,
        mediaType: block.attachment.mediaType || 'image/png',
        sizeBytes: block.attachment.bytes ?? 0,
        width: block.attachment.width,
        height: block.attachment.height,
        url: attachmentUrl(block.attachment.attachmentId),
      }
    }
    return {
      id: block.attachment.attachmentId,
      filename: block.attachment.name ?? block.attachment.attachmentId,
      mediaType: 'application/octet-stream',
      sizeBytes: block.attachment.bytes ?? 0,
      url: attachmentUrl(block.attachment.attachmentId),
    }
  }),
)

const timeMs = computed(() => {
  if (typeof props.time === 'number' && props.time > 0) return props.time
  const carried = props.message.time
  return typeof carried === 'number' ? carried : 0
})
const timeLabel = computed(() => formatClock(timeMs.value))
const exactTime = computed(() => formatDate(timeMs.value))

async function copy(): Promise<void> {
  const text = plainText.value
  if (text === '') return
  try {
    await navigator.clipboard.writeText(text)
    copied.value = true
    window.setTimeout(() => {
      copied.value = false
    }, 1400)
  } catch {
    copied.value = false
  }
}
</script>

<template>
  <article
    class="msg"
    :class="{ 'msg--user': role === 'user' && !isCheckpoint }"
    :data-role="role"
    :data-pending="pending || undefined"
    :data-checkpoint="isCheckpoint || undefined"
  >
    <CompactionCard v-if="isCheckpoint" :facts="checkpoint" :text="plainText" />

    <template v-else-if="role === 'user'">
      <div class="user-bubble">
        <div v-if="renderedAttachments.length > 0" class="msg__attachments">
          <AttachmentGallery :attachments="renderedAttachments" readonly />
        </div>
        <p v-if="plainText !== ''" class="user-bubble__text">{{ plainText }}</p>
      </div>
      <div
        v-if="!pending"
        class="msg__actions msg__actions--right"
        :class="{ 'msg__actions--visible': alwaysShowActions }"
      >
        <span v-if="timeLabel" class="msg__time" :title="exactTime">{{ timeLabel }}</span>
        <button type="button" class="mini" :title="copied ? '已复制' : '复制消息'" @click="copy">
          <Icon :name="copied ? 'check' : 'copy'" :size="15" />
        </button>
      </div>
    </template>

    <template v-else-if="role === 'assistant'">
      <AssistantMarkdown :blocks="renderable" :interrupted="interrupted" :group-part="groupPart" />
    </template>

    <template v-else-if="role === 'system'">
      <ContextRow title="系统提示" :content="renderable" producer="system-prompt" form="system-prompt" />
    </template>

    <template v-else-if="role === 'developer'">
      <ContextRow title="开发者消息" :content="renderable" producer="developer" />
    </template>

    <template v-else>
      <ContextRow title="工具结果" :content="renderable" producer="tool" />
    </template>
  </article>
</template>

<style scoped>
.msg {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}

.msg--user {
  align-items: flex-end;
  gap: 6px;
}

/* 1:1 port of UserMessageBubble.module.css */
.user-bubble {
  max-width: min(85%, 640px);
  padding: 10px 16px;
  border-radius: var(--dsw-radius-xl, 16px);
  background: var(--dsw-specific-bubble, var(--bg-bubble));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: var(--dsh-content-font-size, 14px);
  line-height: calc(22px + var(--dsh-content-font-delta, 0px));
  white-space: pre-wrap;
  word-break: break-word;
}

.msg[data-pending] .user-bubble {
  opacity: 0.72;
}

.user-bubble__text {
  margin: 0;
}

.msg__attachments {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 6px;
}

.msg__attachments:last-child {
  margin-bottom: 0;
}

.msg__actions {
  display: flex;
  align-items: center;
  gap: 8px;
  height: calc(28px + var(--dsh-content-font-delta, 0px));
  opacity: 0;
  transition: opacity 80ms ease;
}

.msg__actions--right {
  justify-content: flex-end;
}

.msg__actions--visible,
.msg:hover .msg__actions,
.msg:focus-within .msg__actions {
  opacity: 1;
}

@media (hover: none) {
  .msg__actions {
    opacity: 1;
  }
}

.msg__time {
  padding-right: 12px;
  font-size: var(--dsh-content-font-size-secondary, 13px);
  line-height: calc(24px + var(--dsh-content-font-delta, 0px));
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}

.mini {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: calc(28px + var(--dsh-content-font-delta, 0px));
  height: calc(28px + var(--dsh-content-font-delta, 0px));
  padding: 6px;
  border-radius: var(--dsw-radius-sm, var(--radius-xs));
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.mini:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-secondary, var(--text-primary));
}
</style>
