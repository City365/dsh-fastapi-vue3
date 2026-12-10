<script setup lang="ts">
/**
 * Logged non-user context: system prompts, developer notices, injected context.
 *
 * Port of `ContextInjectionRow` + `ContextBody`: the header names the role and
 * the producer, and the body renders the producer-declared form. Unknown forms
 * fall back to the opaque text body, exactly as the React client does.
 */
import { computed, ref } from 'vue'
import type { ContentBlock } from '@/api/types'
import DisclosureRow from '@/components/common/DisclosureRow.vue'
import Icon from '@/components/common/Icon.vue'

const props = withDefaults(
  defineProps<{
    /** Row title (`系统提示` / `注入上下文` / …). */
    title: string
    content?: readonly ContentBlock[]
    /** Producer label shown after the title (role or tool name). */
    producer?: string | null
    /** Producer-declared information form; drives the summary chip. */
    form?: string | null
    /** Default open state for a row the reader probably wants expanded. */
    defaultOpen?: boolean
  }>(),
  { content: () => [], producer: null, form: null, defaultOpen: false },
)

const open = ref(props.defaultOpen)

const text = computed(() =>
  props.content
    .map((block) => {
      if (block.type === 'text') return block.text
      if (block.type === 'tool-addition') return `+ ${block.toolName}`
      if (block.type === 'tool-removal') return `- ${block.toolName}`
      return ''
    })
    .filter((line) => line !== '')
    .join('\n'),
)

const summary = computed(() => {
  if (props.form === 'skill-catalog') return '技能目录'
  if (props.form === 'recall') return '历史召回'
  if (props.form === 'workspace-instructions') return '工作区说明'
  const firstLine = text.value.split('\n').find((line) => line.trim() !== '') ?? ''
  return firstLine.length > 90 ? `${firstLine.slice(0, 90)}…` : firstLine
})

const lineCount = computed(() => text.value.split('\n').length)
</script>

<template>
  <div class="context" :data-form="form ?? undefined">
    <DisclosureRow :title="title" :open="open" keep-content-when-open @toggle="(next) => (open = next)">
      <template #collapsed>
        <span v-if="producer" class="context__producer ellipsis">{{ producer }}</span>
        <span v-if="producer && summary" class="sep-dot" aria-hidden="true" />
        <span v-if="summary" class="context__summary ellipsis">{{ summary }}</span>
      </template>

      <div class="context__body">
        <div v-if="form" class="context__form">
          <Icon name="layers" :size="12" />
          {{ form }}
        </div>
        <pre class="context__text">{{ text }}<template v-if="text === ''">（空内容）</template></pre>
        <div class="context__foot">{{ lineCount }} 行 · 折叠态不参与搜索高亮</div>
      </div>
    </DisclosureRow>
  </div>
</template>

<style scoped>
.context {
  display: flex;
  flex-direction: column;
}

.context__producer {
  flex: none;
  max-width: 140px;
  font-family: var(--font-mono);
  font-size: var(--text-xs);
  color: var(--text-muted);
}

.context__summary {
  min-width: 0;
  font-size: var(--text-sm);
  color: var(--text-muted);
}

.context__body {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.context__form {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  align-self: flex-start;
  padding: 1px 6px;
  border-radius: var(--radius-xs);
  border: 1px solid var(--border-base);
  color: var(--text-muted);
  font-family: var(--font-mono);
  font-size: var(--text-xs);
}

.context__text {
  margin: 0;
  max-height: 320px;
  overflow: auto;
  padding: 8px 10px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  background: var(--bg-code);
  color: var(--text-secondary);
  font-size: var(--text-xs);
  line-height: 1.6;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.context__foot {
  font-size: var(--text-xs);
  color: var(--text-muted);
}
</style>
