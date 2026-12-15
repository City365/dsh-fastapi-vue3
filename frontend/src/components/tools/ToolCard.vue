<script setup lang="ts">
/**
 * One tool call row, dispatching on the `card` discriminant.
 *
 * 1:1 Vue 3 port of DeepSeek Harness `ui-tool/ToolRow` (Figma 122:9479):
 * flat 24px single-line DisclosureRow — [16px icon/chevron] gap6 [13px verb
 * title] [2x2 dot] [13px ellipsized summary] + optional mono +N -M for diff
 * cards. Zero boxed background or chunky status pills on collapsed rows.
 */
import { computed, ref } from 'vue'
import { attachmentUrl } from '@/api/phase4'
import { useSessionStore } from '@/stores/session'
import type { ToolCallData, ToolErrorInfo, ToolResultData } from '@/api/types'
import DisclosureRow from '@/components/common/DisclosureRow.vue'
import Icon, { type IconName } from '@/components/common/Icon.vue'
import TerminalCard from './TerminalCard.vue'
import DiffCard from './DiffCard.vue'
import { cardFailureText, cardSummary, deriveToolCard, diffLines, todoState, type CardKind } from '@/utils/toolcard'
import { formatExact } from '@/utils/format'

const props = withDefaults(
  defineProps<{
    call?: ToolCallData | null
    result?: ToolResultData | null
    running?: boolean
  }>(),
  { call: null, result: null, running: false },
)

const open = ref(false)
const session = useSessionStore()
type Dispatch = {
  rootCallId: string; subCallId: string; name: string; isError?: boolean
  content?: { text?: string; attachment?: { attachmentId: string } }[]
}
const program = computed(() => {
  if (props.call?.name !== 'run_code') return null
  const rows = new Map<string, Dispatch>()
  for (const event of session.events) {
    if (event.type !== 'tool/ptc-dispatch-start' && event.type !== 'tool/ptc-dispatch') continue
    const data = event.data as unknown as Dispatch
    if (data.rootCallId === props.call.callId) rows.set(data.subCallId, data)
  }
  let code = props.call.arguments
  try { code = JSON.parse(code).code } catch { /* Keep malformed source visible. */ }
  const policy = props.result?.meta?.sandbox as { mode?: string; enforcement?: string } | undefined
  return { code, rows: [...rows.values()], policy }
})

const failure = computed<ToolErrorInfo | null>(() => props.result?.error ?? null)
const card = computed(() => deriveToolCard(props.call ?? null, props.result ?? null, failure.value))
const settled = computed(() => props.result !== null && props.result !== undefined)
const failed = computed(() => failure.value !== null || props.result?.message?.isError === true)

const status = computed(() => {
  if (failed.value) return { tone: 'error' as const, label: failure.value?.code ?? '失败' }
  if (props.running && !settled.value) return { tone: 'warn' as const, label: '运行中' }
  if (settled.value) return { tone: 'ok' as const, label: '完成' }
  return { tone: 'warn' as const, label: '等待结果' }
})

const icon = computed<IconName>(() => {
  const map: Record<CardKind, IconName> = {
    terminal: 'terminal',
    diff: 'diff',
    read: 'file',
    search: 'search',
    web: 'globe',
    generic: 'prompt',
  }
  return map[card.value.card]
})

/** Localized DSH tool verb title matching `ui-tool` ToolRow presentation. */
const TOOL_LABELS: Record<string, string> = {
  bash: '运行命令',
  shell: '运行命令',
  exec: '运行命令',
  terminal: '运行终端',
  terminal_send: '发送终端输入',
  run_terminal: '运行命令',
  read: '读取文件',
  read_file: '读取文件',
  view: '查看文件',
  read_image: '查看图片',
  write: '写入文件',
  create_file: '创建文件',
  edit: '编辑文件',
  apply_patch: '应用补丁',
  str_replace: '编辑文件',
  multi_edit: '批量编辑',
  glob: '查找文件',
  list_files: '列出文件',
  find: '查找文件',
  grep: '搜索内容',
  search: '搜索内容',
  web_search: '联网搜索',
  web_fetch: '读取网页',
  fetch: '读取网页',
  todo_write: '更新待办',
  ask_user_question: '向用户提问',
  enter_plan_mode: '进入规划模式',
  exit_plan_mode: '退出规划模式',
  invoke_subagent: '启动子智能体',
  wait_agent: '等待子智能体',
  send_agent_message: '向子智能体发消息',
  stop_agent: '停止子智能体',
  team_task_create: '创建团队任务',
  team_task_update: '更新团队任务',
  team_task_list: '查看团队任务',
  load_skill: '加载技能',
  update_goal: '更新目标',
  schedule_task: '创建定时任务',
  job_list: '查看后台任务',
  job_output: '读取后台输出',
  job_stop: '停止后台任务',
}

const displayTitle = computed(() => {
  const rawName = (props.call?.name ?? '').trim().toLowerCase()
  if (rawName && TOOL_LABELS[rawName]) return TOOL_LABELS[rawName]
  return card.value.title
})

const failureText = computed(() => cardFailureText(card.value))

const summary = computed(() => {
  if (failed.value) {
    const first = failureText.value.split(/\r?\n/u)[0] ?? failureText.value
    return first.length > 140 ? `${first.slice(0, 140)}…` : first
  }
  if (card.value.card === 'terminal') {
    const label = card.value.description?.trim() || card.value.command.trim()
    return label.length > 140 ? `${label.slice(0, 140)}…` : label
  }
  const text = cardSummary(card.value)
  return text.length > 140 ? `${text.slice(0, 140)}…` : text
})

/** Compact +N -M diff totals shown only on diff cards (matches ToolRow.module.css .diffStat). */
const diffTotals = computed<{ added: number; removed: number } | null>(() => {
  if (failed.value || card.value.card !== 'diff' || card.value.diffs.length === 0) return null
  let added = 0
  let removed = 0
  for (const diff of card.value.diffs) {
    for (const line of diffLines(diff.oldText ?? null, diff.newText)) {
      if (line.kind === 'add') added += 1
      else if (line.kind === 'del') removed += 1
    }
  }
  return { added, removed }
})

const argBytes = computed(() => (typeof props.call?.arguments === 'string' ? props.call.arguments.length : 0))
const unparsed = computed(() => card.value.rawArguments === null && card.value.rawArgumentText.trim() !== '')
const todoCounts = computed(() => card.value.counts)
</script>

<template>
  <article class="tool" :data-card="card.card" :data-status="status.tone" :data-expanded="open || undefined">
    <DisclosureRow
      :title="displayTitle"
      :icon="icon"
      :running="running && !settled"
      :open="open"
      keep-content-when-open
      @toggle="(next) => (open = next)"
    >
      <template #collapsed>
        <span v-if="summary !== '' && summary !== displayTitle" class="tool__sep" aria-hidden="true" />
        <span
          v-if="summary !== '' && summary !== displayTitle"
          class="tool__summary ellipsis"
          :class="{
            'tool__summary--error': failed,
            shimmer: running && !settled,
          }"
          :title="summary"
        >
          {{ summary }}
        </span>
        <span v-if="diffTotals" class="tool__diff-stat" :title="`+${diffTotals.added} / -${diffTotals.removed}`">
          <span class="tool__diff-add">+{{ diffTotals.added }}</span>
          <span class="tool__diff-del">-{{ diffTotals.removed }}</span>
        </span>
      </template>

      <div class="tool__body">
        <div v-if="failed" class="tool__error">
          <Icon name="warning" :size="12" />
          <span v-if="failure?.code" class="tool__error-code">{{ failure.code }}</span>
          <span>{{ failureText }}</span>
        </div>

        <TerminalCard
          v-if="card.card === 'terminal'"
          :command="card.command"
          :cwd="card.cwd"
          :description="card.description"
          :output="card.output"
          :exit-code="card.exitCode"
          :running="running && !settled"
        />

        <DiffCard v-else-if="card.card === 'diff'" :diffs="card.diffs" :operation="card.operation" />

        <div v-else-if="card.card === 'read'" class="read">
          <div class="read__head">
            <Icon name="file" :size="12" />
            <code class="ellipsis">{{ card.path || '（未声明路径）' }}</code>
            <span class="read__count">
              {{ card.lines.length }} 行<template v-if="card.totalLines !== null"> / 共 {{ card.totalLines }}</template>
            </span>
          </div>
          <div class="read__table">
            <div v-for="line in card.lines" :key="line.line" class="read__row">
              <span class="read__no">{{ line.line }}</span>
              <code class="read__text">{{ line.text }}</code>
            </div>
          </div>
        </div>

        <div v-else-if="card.card === 'search'" class="search">
          <template v-if="card.shape === 'matches' && card.files.length > 0">
            <div v-for="file in card.files" :key="file.path" class="search__file">
              <div class="search__file-head">
                <Icon name="file" :size="11" />
                <code class="ellipsis">{{ file.path }}</code>
                <span class="search__file-count">{{ file.matches.length }}</span>
              </div>
              <div v-for="match in file.matches" :key="`${file.path}:${match.lineNumber}`" class="search__row">
                <span class="search__line">{{ match.lineNumber }}</span>
                <code class="search__text">{{ match.line }}</code>
              </div>
            </div>
          </template>

          <template v-else-if="card.paths.length > 0">
            <div v-for="path in card.paths" :key="path" class="search__row">
              <Icon name="file" :size="11" />
              <code class="search__path">{{ path }}</code>
            </div>
          </template>

          <p v-else class="search__empty">{{ card.output || '（无匹配结果）' }}</p>

          <div v-if="card.truncated || card.total !== null" class="search__foot">
            <span v-if="card.total !== null">总计 {{ card.total }}</span>
            <span v-if="card.truncated" class="chip chip--warn">已截断</span>
          </div>
        </div>

        <div v-else-if="card.card === 'web'" class="web">
          <template v-if="card.sources.length > 0">
            <div v-for="source in card.sources" :key="source.url" class="web__source">
              <a class="web__url" :href="source.url" target="_blank" rel="noreferrer noopener">
                {{ source.title || source.url }}
              </a>
              <p v-if="source.snippet" class="web__snippet">{{ source.snippet }}</p>
            </div>
          </template>
          <template v-else>
            <a v-if="card.url" class="web__url" :href="card.url" target="_blank" rel="noreferrer noopener">
              {{ card.title || card.url }}
            </a>
            <p v-if="card.snippet" class="web__snippet">{{ card.snippet }}</p>
          </template>
          <div v-if="card.truncated" class="chip chip--warn">已截断</div>
        </div>

        <div v-else class="generic">
          <template v-if="card.todos.length > 0">
            <div v-if="todoCounts" class="todos__counts">
              <span class="chip">{{ todoCounts.pending }} 待办</span>
              <span class="chip chip--warn">{{ todoCounts.inProgress }} 进行中</span>
              <span class="chip chip--ok">{{ todoCounts.completed }} 完成</span>
            </div>
            <ul class="todos">
              <li
                v-for="(todo, index) in card.todos"
                :key="index"
                class="todos__row"
                :data-state="todoState(todo.status)"
                :data-status="todo.status"
              >
                <span class="todos__mark" aria-hidden="true">
                  {{ todoState(todo.status) === 'done' ? '✔' : todoState(todo.status) === 'active' ? '◐' : '○' }}
                </span>
                <span class="todos__text">{{ todo.content }}</span>
                <code class="todos__status">{{ todo.status }}</code>
              </li>
            </ul>
          </template>

          <template v-if="(program || call?.name === 'cua') && !failed && result?.message?.content?.length">
            <template v-for="(block, i) in result.message.content" :key="i">
              <img v-if="block.type === 'image'" class="ptc-image" loading="lazy" alt="程序输出图片"
                   :src="attachmentUrl(block.attachment.attachmentId)" />
              <pre v-else-if="block.type === 'text'" class="generic__output">{{ block.text }}</pre>
            </template>
          </template>
          <pre v-else-if="unparsed" class="generic__output generic__output--raw">{{ card.rawArgumentText }}</pre>
          <pre v-else-if="card.output !== '' && !failed" class="generic__output">{{ card.output }}</pre>
          <pre v-else-if="card.rawMeta !== null" class="generic__output">{{ JSON.stringify(card.rawMeta, null, 2) }}</pre>
          <pre v-else-if="card.rawArguments !== null" class="generic__output">{{ JSON.stringify(card.rawArguments, null, 2) }}</pre>
          <p v-else class="generic__empty">（无参数、无输出）</p>
        </div>

        <section v-if="program" class="generic">
          <small v-if="result?.meta?.runtime">运行环境 {{ result.meta.runtime }}
            <span v-if="program.policy"> · {{ program.policy.mode }}
              {{ program.policy.enforcement === 'partial' ? '（部分限制）' : '' }}</span>
          </small>
          <details><summary>TypeScript 程序</summary><pre class="generic__output">{{ program.code }}</pre></details>
          <details v-for="row in program.rows" :key="row.subCallId">
            <summary>{{ row.name }} · {{ row.isError === undefined ? (running ? '运行中' : '已中断') : row.isError ? '失败' : '完成' }}</summary>
            <template v-for="(block, i) in row.content" :key="i">
              <pre v-if="block.text" class="generic__output">{{ block.text }}</pre>
              <img v-else-if="block.attachment" class="ptc-image" loading="lazy" alt="嵌套工具图片"
                   :src="attachmentUrl(block.attachment.attachmentId)" />
            </template>
          </details>
        </section>
        <div v-if="unparsed" class="tool__foot">
          <span v-if="call?.callId" class="tool__call-id">{{ call.callId }}</span>
          <span v-if="argBytes > 0">参数 {{ formatExact(argBytes) }} 字节</span>
          <span class="chip chip--warn">arguments 非 JSON</span>
        </div>
      </div>
    </DisclosureRow>
  </article>
</template>

<style scoped>
.ptc-image { max-width: 100%; max-height: 360px; object-fit: contain; }
/* 1:1 port of ToolRow.module.css: flat borderless row; expanded body carries the card surface. */
.tool {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.tool__sep {
  flex: none;
  width: 2px;
  height: 2px;
  border-radius: 1px;
  margin: 0 8px;
  background: var(--dsw-alias-label-caption, var(--border-strong));
}

.tool__summary {
  min-width: 0;
  flex: 1 1 auto;
  font-size: var(--dsh-content-font-size-secondary, 13px);
  line-height: calc(24px + var(--dsh-content-font-delta, 0px));
  color: inherit;
  font-family: var(--dsw-font-family, var(--font-ui));
}

.tool__summary--error {
  color: var(--dsw-alias-state-error-primary, var(--danger));
}

.tool__diff-stat {
  flex: none;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  margin-left: 10px;
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: calc(var(--dsh-content-font-size-secondary, 13px) - 2px);
  transform: translateY(0.5px);
}

.tool[data-expanded] .tool__diff-add,
.tool:hover .tool__diff-add {
  color: var(--dsw-alias-state-success-primary, var(--success));
}

.tool[data-expanded] .tool__diff-del,
.tool:hover .tool__diff-del {
  color: var(--dsw-alias-state-error-primary, var(--danger));
}

.tool__body {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin: 4px 0 4px 0;
}

.tool__error {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  padding: 8px 12px;
  border-radius: var(--dsw-radius-md, 12px);
  border: 0.5px solid color-mix(in srgb, var(--dsw-alias-state-error-primary, var(--danger)) 25%, transparent);
  background: var(--danger-soft);
  color: var(--dsw-alias-state-error-primary, var(--danger));
  font-size: 12px;
  line-height: 1.5;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.tool__error-code {
  flex: none;
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-weight: 500;
}

.tool__foot {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  font-size: 12px;
  color: var(--text-muted);
}

.tool__call-id {
  max-width: 240px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: var(--ds-font-family-code, var(--font-mono));
}

.read,
.search,
.web,
.generic {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.read__head {
  display: flex;
  align-items: center;
  gap: 6px;
  color: var(--text-muted);
  font-size: 12px;
}

.read__head code {
  flex: 1;
  min-width: 0;
  color: var(--text-secondary);
}

.read__count {
  flex: none;
  font-variant-numeric: tabular-nums;
}

.read__table,
.generic__output {
  max-height: 260px;
  overflow: auto;
  border: 0.5px solid var(--dsw-alias-border-l1, var(--border-subtle));
  border-radius: var(--dsw-radius-lg, 16px);
  background: var(--dsw-alias-markdown-code-block, var(--bg-code));
}

.generic__output {
  margin: 0;
  padding: 12px 16px;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-size: 12px;
  line-height: 1.6;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.generic__output--raw {
  color: var(--warning);
}

.generic__empty {
  margin: 0;
  color: var(--text-muted);
  font-size: 12px;
}

.read__row {
  display: flex;
  gap: 10px;
  padding: 0 12px;
  font-size: 12px;
  line-height: 1.6;
}

.read__row:hover {
  background: var(--bg-hover);
}

.read__no {
  flex: none;
  width: 34px;
  text-align: right;
  color: var(--text-muted);
  font-family: var(--ds-font-family-code, var(--font-mono));
  user-select: none;
}

.read__text {
  flex: 1;
  min-width: 0;
  color: var(--text-secondary);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.search__file {
  display: flex;
  flex-direction: column;
  gap: 1px;
  padding: 2px 0;
}

.search__empty {
  margin: 0;
  padding: 8px 12px;
  border-radius: var(--dsw-radius-md, 12px);
  border: 0.5px solid var(--dsw-alias-border-l1, var(--border-subtle));
  background: var(--dsw-alias-markdown-code-block, var(--bg-code));
  color: var(--text-muted);
  font-size: 12px;
}

.search__file-head {
  display: flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  padding: 2px 8px;
  color: var(--text-muted);
  font-size: 12px;
}

.search__file-head code {
  flex: 1;
  min-width: 0;
  color: var(--accent-text);
}

.search__file-count {
  flex: none;
  font-variant-numeric: tabular-nums;
}

.search__row {
  display: flex;
  align-items: baseline;
  gap: 6px;
  min-width: 0;
  padding: 1px 8px 1px 16px;
  border-radius: var(--radius-xs);
  font-size: 12px;
}

.search__row:hover {
  background: var(--bg-hover);
}

.search__line {
  flex: none;
  width: 34px;
  text-align: right;
  color: var(--text-muted);
  font-family: var(--ds-font-family-code, var(--font-mono));
}

.search__path {
  flex: 1;
  min-width: 0;
  color: var(--accent-text);
  overflow-wrap: anywhere;
}

.search__text {
  flex: 1;
  min-width: 0;
  color: var(--text-secondary);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.search__foot {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--text-muted);
}

.web__source {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 6px 0;
  border-bottom: 0.5px solid var(--border-subtle);
}

.web__source:last-child {
  border-bottom: none;
}

.web__url {
  font-size: 13px;
  overflow-wrap: anywhere;
}

.web__snippet {
  margin: 0;
  color: var(--text-secondary);
  font-size: 12px;
  line-height: 1.6;
  white-space: pre-wrap;
}

.todos__counts {
  display: flex;
  gap: 4px;
  flex-wrap: wrap;
}

.todos {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.todos__row {
  display: flex;
  align-items: baseline;
  gap: 7px;
  padding: 2px 6px;
  border-radius: var(--radius-xs);
  font-size: 13px;
}

.todos__row:hover {
  background: var(--bg-hover);
}

.todos__mark {
  flex: none;
  width: 12px;
  color: var(--text-muted);
}

.todos__row[data-state='done'] .todos__mark {
  color: var(--success);
}

.todos__row[data-state='active'] .todos__mark {
  color: var(--warning);
}

.todos__text {
  flex: 1;
  min-width: 0;
  color: var(--text-secondary);
}

.todos__row[data-state='done'] .todos__text {
  color: var(--text-muted);
  text-decoration: line-through;
}

.todos__status {
  flex: none;
  color: var(--text-muted);
  font-size: 11px;
}
</style>
