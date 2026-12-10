<script setup lang="ts">
/**
 * Terminal card: the command line, its working directory, and the captured
 * output. Mirrors `TerminalBlock` in the React tool package — an exit capsule,
 * a running state, and a bounded output viewport.
 */
import { computed } from 'vue'
import Icon from '@/components/common/Icon.vue'

const props = withDefaults(
  defineProps<{
    command: string
    cwd?: string | null
    description?: string | null
    output?: string
    exitCode?: number | null
    running?: boolean
  }>(),
  { cwd: null, description: null, output: '', exitCode: null, running: false },
)

const failed = computed(() => !props.running && props.exitCode !== null && props.exitCode !== 0)
/** No exit code on a settled card means the process died on a signal: no pill. */
const showStatus = computed(() => props.running || props.exitCode !== null)
const status = computed(() => {
  if (props.running) return { tone: 'warn' as const, label: '运行中' }
  if (failed.value) return { tone: 'error' as const, label: `退出码 ${props.exitCode}` }
  if (props.exitCode === 0) return { tone: 'ok' as const, label: '退出码 0' }
  return { tone: 'idle' as const, label: '已结束' }
})
const outputText = computed(() => (props.output === '' ? '（无输出）' : props.output))
</script>

<template>
  <div class="terminal">
    <div class="terminal__meta">
      <span class="terminal__prompt" aria-hidden="true">$</span>
      <code class="terminal__command">{{ command === '' ? '（无命令）' : command }}</code>
      <span class="chip" :class="`chip--${status.tone === 'idle' ? 'ok' : status.tone}`">
        {{ status.label }}
      </span>
    </div>
    <div v-if="cwd || description" class="terminal__sub">
      <Icon name="terminal" :size="11" />
      <span v-if="cwd" class="terminal__cwd ellipsis">{{ cwd }}</span>
      <span v-if="cwd && description" class="sep-dot" aria-hidden="true" />
      <span v-if="description" class="ellipsis">{{ description }}</span>
    </div>
    <pre class="terminal__output" :data-failed="failed || undefined">{{ outputText }}</pre>
  </div>
</template>

<style scoped>
.terminal {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.terminal__meta {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.terminal__prompt {
  flex: none;
  color: var(--accent-text);
  font-family: var(--font-mono);
  font-size: var(--text-sm);
}

.terminal__command {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-primary);
  font-size: var(--text-sm);
}

.terminal__sub {
  display: flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  color: var(--text-muted);
  font-size: var(--text-xs);
  font-family: var(--font-mono);
}

.terminal__cwd {
  min-width: 0;
  max-width: 60%;
}

.terminal__output {
  margin: 0;
  max-height: 320px;
  overflow: auto;
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-subtle);
  background: var(--bg-code);
  color: var(--text-secondary);
  font-size: var(--text-xs);
  line-height: 1.58;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.terminal__output[data-failed] {
  border-color: color-mix(in srgb, var(--danger) 28%, transparent);
}
</style>
