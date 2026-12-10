<script setup lang="ts">
/**
 * Folded card for one compaction checkpoint.
 *
 * A `user/message` whose source is `compact-checkpoint` is not something the human
 * typed: it is the summary the compaction transaction wrote over an earlier span.
 * Rendering it as a normal bubble misleads the reader, so it collapses to a
 * 44px row that states how much moved (docs/05 §5) and expands into the summary.
 */
import { computed, nextTick, ref, onMounted, watch } from 'vue'
import type { CompactionFacts } from '@/stores/session'
import Icon from '@/components/common/Icon.vue'
import { enhanceMarkdown, renderMarkdown } from '@/utils/markdown'
import { formatTokens } from '@/utils/format'

const props = withDefaults(
  defineProps<{
    /** Facts from the newest `compaction/summary` for this checkpoint. */
    facts?: CompactionFacts | null
    /** Fallback summary text (the checkpoint message body) when facts are absent. */
    text?: string
    /** Start expanded (used by the smoke render check). */
    defaultOpen?: boolean
  }>(),
  { facts: null, text: '', defaultOpen: false },
)

const open = ref(props.defaultOpen)
const body = ref<HTMLElement | null>(null)

const summaryText = computed(() => (props.facts?.summary.trim() ? props.facts.summary : props.text))

const title = computed(() => `已压缩 ${props.facts?.shadowedMessages ?? 0} 条消息`)

/** `12.3k → 1.8k tokens · deepseek-chat` — every part is optional. */
const subtitle = computed(() => {
  const facts = props.facts
  if (facts === null) return ''
  const parts: string[] = []
  if (facts.shadowedTokens > 0 || facts.summaryTokens > 0) {
    parts.push(`${formatTokens(facts.shadowedTokens)} → ${formatTokens(facts.summaryTokens)} tokens`)
  }
  if (facts.model !== '') parts.push(facts.model)
  return parts.join(' · ')
})

const html = computed(() => renderMarkdown(summaryText.value))

async function paint(): Promise<void> {
  if (!open.value) return
  await nextTick()
  enhanceMarkdown(body.value)
}

watch(open, () => void paint())
onMounted(() => void paint())
</script>

<template>
  <section class="compaction" :data-open="open || undefined" :data-compaction="facts?.compactionId">
    <button type="button" class="compaction__head" :aria-expanded="open" @click="open = !open">
      <span class="compaction__icon" aria-hidden="true"><Icon name="layers" :size="14" /></span>
      <span class="compaction__titles">
        <span class="compaction__title">{{ title }}</span>
        <span v-if="subtitle" class="compaction__sub">{{ subtitle }}</span>
      </span>
      <Icon class="compaction__chevron" :name="open ? 'chevronDown' : 'chevronRight'" :size="12" />
    </button>

    <div v-if="open" ref="body" class="compaction__body md" v-html="html" />
  </section>
</template>

<style scoped>
.compaction {
  display: flex;
  flex-direction: column;
  max-width: var(--md-measure);
  border: 1px solid var(--border-base);
  border-radius: 8px;
  background: var(--bg-surface);
  overflow: hidden;
}

/* The collapsed row is exactly 44px: 5px + 34px content + 5px. */
.compaction__head {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  height: 44px;
  padding: 5px 10px;
  text-align: left;
}

.compaction__head:hover {
  background: var(--bg-hover);
}

.compaction__icon {
  flex: none;
  display: inline-flex;
  color: var(--text-muted);
}

.compaction__titles {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.compaction__title {
  font-size: var(--text-base);
  line-height: 1.35;
  color: var(--text-primary);
  font-weight: 500;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.compaction__sub {
  font-family: var(--font-mono);
  font-size: 10.5px;
  line-height: 1.4;
  color: var(--text-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.compaction__chevron {
  flex: none;
  color: var(--text-muted);
}

.compaction__body {
  padding: 2px 12px 10px 34px;
  border-top: 1px solid var(--border-subtle);
  font-size: var(--text-sm);
  color: var(--text-secondary);
  max-height: 420px;
  overflow: auto;
}
</style>
