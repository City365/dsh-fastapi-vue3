<script setup lang="ts">
/**
 * Assistant response body.
 *
 * Port of `ui-chat/AssistantMarkdown.tsx`: blocks render in their original
 * order, reasoning keeps its own disclosure, tool-call heads are skipped here
 * (the flow renders them as tool rows), and unknown blocks fall back to a JSON
 * dump. Streaming text grows in place without remounting the block.
 */
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import type { ContentBlock } from '@/api/types'
import ReasoningRow from './ReasoningRow.vue'
import { enhanceMarkdown, handleMarkdownClick, renderMarkdown } from '@/utils/markdown'

const props = withDefaults(
  defineProps<{
    blocks: readonly ContentBlock[]
    streaming?: boolean
    /** Frozen partial of an aborted turn: rendered with a stopped marker. */
    interrupted?: boolean
    /** Render only reasoning or only response blocks (grouped views). */
    groupPart?: 'reasoning' | 'response' | undefined
  }>(),
  { streaming: false, interrupted: false, groupPart: undefined },
)

const root = ref<HTMLElement | null>(null)

/** Text blocks in content order, kept as separate Markdown chunks. */
const textBlocks = computed(() =>
  props.blocks.filter(
    (block): block is Extract<ContentBlock, { type: 'text' }> => block.type === 'text' && block.text.trim() !== '',
  ),
)

/** Reasoning blocks, in content order. */
const reasoningBlocks = computed(() =>
  props.blocks.filter(
    (block): block is Extract<ContentBlock, { type: 'reasoning' }> => block.type === 'reasoning' && block.text.trim() !== '',
  ),
)

/** Blocks this view does not know how to render. */
const unknownBlocks = computed(() =>
  props.blocks.filter((block) => !['text', 'reasoning', 'tool-call'].includes(block.type)),
)

/** One sanitized HTML chunk per text block, rendered in content order. */
const rendered = computed(() => textBlocks.value.map((block) => renderMarkdown(block.text)))
const showReasoning = computed(() => props.groupPart !== 'response')
const showResponse = computed(() => props.groupPart !== 'reasoning')
const hasVisible = computed(
  () => props.streaming || props.interrupted || textBlocks.value.length > 0 || reasoningBlocks.value.length > 0,
)

watch(rendered, async () => {
  await nextTick()
  enhanceMarkdown(root.value)
})

onMounted(() => {
  enhanceMarkdown(root.value)
})

function onClick(event: MouseEvent): void {
  void handleMarkdownClick(event)
}
</script>

<template>
  <div v-if="hasVisible" ref="root" class="md-root" :data-streaming="streaming || undefined" @click="onClick">
    <template v-if="showReasoning">
      <div v-for="(block, index) in reasoningBlocks" :key="`r-${index}`" class="md-root__reasoning">
        <ReasoningRow
          :text="block.text"
          :running="streaming && index === reasoningBlocks.length - 1"
        />
      </div>
    </template>

    <template v-if="showResponse">
      <div v-for="(chunk, index) in rendered" :key="`t-${index}`" class="md" v-html="chunk" />
      <span v-if="streaming" class="caret" aria-hidden="true" />
      <span v-if="interrupted" class="md-root__stopped">已停止</span>
    </template>

    <div v-for="(block, index) in unknownBlocks" :key="`u-${index}`" class="md-root__unknown">
      <details>
        <summary>未识别的内容块 · {{ block.type }}</summary>
        <pre>{{ JSON.stringify(block, null, 2) }}</pre>
      </details>
    </div>
  </div>
</template>

<style scoped>
.md-root {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}

.md-root :deep(.code-block) {
  margin: 0 0 12px;
}

.md-root__reasoning {
  margin-bottom: 2px;
}

.md-root__stopped {
  display: inline-block;
  margin-top: 4px;
  padding: 1px 6px;
  border-radius: var(--radius-xs);
  border: 1px solid var(--border-base);
  color: var(--text-muted);
  font-size: var(--text-xs);
}

.md-root__unknown {
  font-size: var(--text-xs);
  color: var(--text-muted);
}

.md-root__unknown summary {
  cursor: pointer;
}

.md-root__unknown pre {
  margin: 6px 0;
  padding: 8px;
  overflow-x: auto;
  border-radius: var(--radius-sm);
  background: var(--bg-code);
  border: 1px solid var(--border-subtle);
}
</style>
