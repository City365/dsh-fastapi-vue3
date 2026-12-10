<script setup lang="ts">
/**
 * Diff card: one inline unified diff per touched file.
 *
 * Port of the React `DiffBlock` presentation used by the `write`/`edit` tools:
 * a file header with the change counts, then context/added/removed lines.
 */
import { computed } from 'vue'
import type { FileDiff } from '@/api/types'
import { diffLines } from '@/utils/toolcard'
import Icon from '@/components/common/Icon.vue'

const props = withDefaults(
  defineProps<{ diffs: readonly FileDiff[]; operation?: string | null }>(),
  { operation: null },
)

const files = computed(() =>
  props.diffs.map((diff) => {
    const lines = diffLines(diff.oldText ?? null, diff.newText)
    const added = lines.filter((line) => line.kind === 'add').length
    const removed = lines.filter((line) => line.kind === 'del').length
    return { path: diff.path, lines, added, removed }
  }),
)
</script>

<template>
  <div class="diff">
    <div v-for="file in files" :key="file.path" class="diff__file">
      <header class="diff__head">
        <Icon name="file" :size="12" />
        <code class="diff__path ellipsis" :title="file.path">{{ file.path }}</code>
        <span class="diff__count diff__count--add">+{{ file.added }}</span>
        <span class="diff__count diff__count--del">-{{ file.removed }}</span>
        <span v-if="operation" class="diff__op">{{ operation }}</span>
      </header>
      <pre class="diff__body"><code><span
        v-for="(line, index) in file.lines"
        :key="index"
        class="diff__line"
        :data-kind="line.kind"
      >{{ line.kind === 'add' ? '+' : line.kind === 'del' ? '-' : ' ' }}{{ line.text }}
</span></code></pre>
    </div>
    <p v-if="files.length === 0" class="diff__empty">（无文件变更）</p>
  </div>
</template>

<style scoped>
.diff {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
}

.diff__file {
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  overflow: hidden;
  background: var(--bg-code);
}

.diff__head {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 4px 8px;
  border-bottom: 1px solid var(--border-subtle);
  background: var(--bg-tool);
  color: var(--text-muted);
  font-size: var(--text-xs);
}

.diff__path {
  flex: 1;
  min-width: 0;
  color: var(--text-secondary);
}

.diff__count {
  font-family: var(--font-mono);
  font-size: var(--text-xs);
}

.diff__count--add {
  color: var(--diff-add-text);
}

.diff__count--del {
  color: var(--diff-del-text);
}

.diff__op {
  padding: 0 5px;
  border-radius: var(--radius-xs);
  border: 1px solid var(--border-base);
  color: var(--text-muted);
  font-size: 10px;
}

.diff__body {
  margin: 0;
  max-height: 380px;
  overflow: auto;
  padding: 6px 0;
  font-size: var(--text-xs);
  line-height: 1.55;
}

.diff__line {
  display: block;
  padding: 0 10px;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  color: var(--text-secondary);
}

.diff__line[data-kind='add'] {
  background: var(--diff-add-bg);
  color: var(--diff-add-text);
}

.diff__line[data-kind='del'] {
  background: var(--diff-del-bg);
  color: var(--diff-del-text);
}

.diff__empty {
  margin: 0;
  color: var(--text-muted);
  font-size: var(--text-xs);
}
</style>
