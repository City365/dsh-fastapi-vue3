<script setup lang="ts">
/**
 * One assistant reasoning block, collapsed until the reader opens it.
 *
 * 1:1 Vue 3 port of DeepSeek Harness `ui-chat/ReasoningRow`:
 * flat 24px DisclosureRow in tertiary ink — [icon/chevron] gap6 [title 13/24]
 * [2x2 dot] [truncated summary 13/20]. No purple accent box.
 */
import { computed, nextTick, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import { usePreferencesStore } from '@/stores/preferences'
import DisclosureRow from '@/components/common/DisclosureRow.vue'
import { enhanceMarkdown, firstLine, latestParagraphFirstLine, renderMarkdown } from '@/utils/markdown'
import { presentationPolicyFor } from './processGroups'

const props = withDefaults(defineProps<{ text: string; running?: boolean }>(), { running: false })

const preferences = usePreferencesStore()
const { workDetailsMode } = storeToRefs(preferences)
const open = ref(false)
const body = ref<HTMLElement | null>(null)

const showPreview = computed(() => {
  if (open.value) return false
  if (props.running) return true
  return presentationPolicyFor(workDetailsMode.value).settledReasoningPreview
})

const summary = computed(() => {
  const line = props.running ? latestParagraphFirstLine(props.text) : firstLine(props.text)
  return line.replaceAll('**', '').trim()
})

const html = computed(() => renderMarkdown(props.text))
const hidden = computed(() => props.text.trim() === '')

watch(
  () => [open.value, html.value] as const,
  async () => {
    if (!open.value) return
    await nextTick()
    enhanceMarkdown(body.value)
  },
)
</script>

<template>
  <div
    v-if="!hidden"
    class="reasoning"
    :data-running="running || undefined"
    :data-expanded="open || undefined"
    :data-preview="summary !== '' || undefined"
  >
    <DisclosureRow
      :title="running ? '思考中' : '思考'"
      icon="brain"
      :running="running"
      :open="open"
      keep-content-when-open
      @toggle="(next) => (open = next)"
    >
      <template #collapsed>
        <span v-if="showPreview && summary !== ''" class="reasoning__sep" aria-hidden="true" />
        <span
          v-if="showPreview && summary !== ''"
          class="reasoning__summary"
          :data-streaming="running || undefined"
        >
          <span class="reasoning__summary-text" :class="{ shimmer: running }">{{ summary }}</span>
        </span>
      </template>

      <div ref="body" class="reasoning__body md" v-html="html" />
    </DisclosureRow>
  </div>
</template>

<style scoped>
.reasoning {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.reasoning__sep {
  flex: none;
  width: 2px;
  height: 2px;
  margin: 0 8px;
  border-radius: 1px;
  background: var(--dsw-alias-label-caption, var(--border-strong));
}

.reasoning__summary {
  min-width: 0;
  overflow: hidden;
  flex: 1 1 auto;
  font-size: var(--dsh-content-font-size-secondary, 13px);
  line-height: calc(20px + var(--dsh-content-font-delta-secondary, 0px));
  white-space: nowrap;
  color: inherit;
}

.reasoning__summary-text {
  display: block;
  overflow: hidden;
  text-overflow: ellipsis;
}

.reasoning__summary[data-streaming] {
  mask-image: linear-gradient(to right, black calc(100% - 48px), transparent);
}

.reasoning__body {
  padding: 2px 0;
  font-size: var(--dsh-content-font-size-secondary, 13px);
  line-height: calc(21px + var(--dsh-content-font-delta-secondary, 0px));
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.reasoning__body :deep(*) {
  font-size: var(--dsh-content-font-size-secondary, 13px);
}
</style>
