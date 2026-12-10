/**
 * 1:1 Vue 3 port of DeepSeek Harness `ui-chat` step-process grouping &
 * presentation policy (`presentation-policy.ts`, `process-activity.ts`,
 * `step-process.ts`, `process-groups.ts`).
 */
import type { AssistantMessageData, SessionEvent, ToolCallData, ToolResultData } from '@/api/types'
import type { IconName } from '@/components/common/Icon.vue'
import type { WorkDetailsMode } from '@/stores/preferences'
import type { NodeDescriptor } from './nodeRegistry'

export type RunningProcessActivity =
  | 'read'
  | 'readImage'
  | 'search'
  | 'edit'
  | 'write'
  | 'commands'
  | 'code'
  | 'webSearch'
  | 'webFetch'
  | 'subagents'
  | 'plan'
  | 'questions'
  | 'tools'

export type ProcessActivity = RunningProcessActivity | 'context'
export type ProcessTitleActivity = ProcessActivity | 'thinking'

export interface ChatPresentationPolicy {
  readonly mode: WorkDetailsMode
  readonly foldCompletedTurns: boolean
  readonly stepGrouping: 'collapsed' | 'history' | 'none'
  readonly liveProcessDetail: boolean
  readonly settledReasoningPreview: boolean
}

const POLICIES: Readonly<Record<WorkDetailsMode, ChatPresentationPolicy>> = {
  compact: {
    mode: 'compact',
    foldCompletedTurns: true,
    stepGrouping: 'collapsed',
    liveProcessDetail: false,
    settledReasoningPreview: false,
  },
  standard: {
    mode: 'standard',
    foldCompletedTurns: true,
    stepGrouping: 'collapsed',
    liveProcessDetail: true,
    settledReasoningPreview: true,
  },
  detailed: {
    mode: 'detailed',
    foldCompletedTurns: true,
    stepGrouping: 'history',
    liveProcessDetail: true,
    settledReasoningPreview: true,
  },
  verbose: {
    mode: 'verbose',
    foldCompletedTurns: false,
    stepGrouping: 'none',
    liveProcessDetail: false,
    settledReasoningPreview: true,
  },
}

export function presentationPolicyFor(mode: WorkDetailsMode): ChatPresentationPolicy {
  return POLICIES[mode] ?? POLICIES.standard
}

export function stepRunsGrouped(
  grouping: ChatPresentationPolicy['stepGrouping'],
  turnOpen: boolean,
  isLatestCompleted: boolean,
): boolean {
  return grouping === 'collapsed' || (grouping === 'history' && !turnOpen && !isLatestCompleted)
}

export interface ProcessActivityCount {
  readonly kind: ProcessActivity
  readonly count: number
}

export interface ProcessActivitySummary {
  readonly counts: readonly ProcessActivityCount[]
  readonly running?: RunningProcessActivity
  readonly runningDetail: string
  readonly preparing?: boolean
}

export interface ProcessMemberRow {
  readonly key: string
  readonly node: NodeDescriptor
  readonly groupPart?: 'reasoning' | 'response'
}

export interface ProcessGroupEntry {
  readonly kind: 'process-group'
  readonly key: string
  readonly members: readonly ProcessMemberRow[]
  readonly closed: boolean
  readonly summary: ProcessActivitySummary
  readonly errorCount: number
  readonly hasLiveTail?: boolean
}

export interface FlowNodeEntry {
  readonly kind: 'node'
  readonly key: string
  readonly node: NodeDescriptor
  readonly groupPart?: 'reasoning' | 'response'
}

export interface FlowStepEntry {
  readonly kind: 'step'
  readonly key: string
  readonly step?: number
}

export interface FlowSeedEntry {
  readonly kind: 'seed'
  readonly key: string
}

export type SegmentedFlowEntry = ProcessGroupEntry | FlowNodeEntry | FlowStepEntry | FlowSeedEntry

export function toolActivity(rawName: string): RunningProcessActivity {
  const name = rawName.trim().toLowerCase()
  if (name === 'read' || name === 'read_file' || name === 'view') return 'read'
  if (name === 'read_image') return 'readImage'
  if (
    name === 'grep' ||
    name === 'glob' ||
    name === 'search' ||
    name === 'list_files' ||
    name === 'find' ||
    name.endsWith('_inspect')
  ) {
    return 'search'
  }
  if (name === 'write' || name === 'create_file') return 'write'
  if (name === 'edit' || name === 'apply_patch' || name === 'str_replace' || name === 'multi_edit') {
    return 'edit'
  }
  if (
    ['bash', 'shell', 'exec', 'pwsh', 'exec_command', 'write_stdin', 'run_terminal'].includes(name) ||
    name.startsWith('terminal')
  ) {
    return 'commands'
  }
  if (name === 'run_code' || name === 'cua_run_code') return 'code'
  if (name === 'web_search') return 'webSearch'
  if (name === 'web_fetch' || name === 'fetch') return 'webFetch'
  if (
    name === 'subagent' ||
    name.startsWith('subagent_') ||
    name === 'invoke_subagent' ||
    name.startsWith('team_')
  ) {
    return 'subagents'
  }
  if (
    ['todo_write', 'create_goal', 'update_goal', 'get_goal', 'enter_plan_mode', 'exit_plan_mode'].includes(
      name,
    )
  ) {
    return 'plan'
  }
  if (name === 'ask_user_question' || name === 'request_user_input') return 'questions'
  return 'tools'
}

const LIVE_TOOL_DETAIL_MAX_CHARS = 160
const LIVE_TOOL_DETAIL_KEYS = [
  'title',
  'description',
  'objective',
  'task',
  'task_name',
  'name',
  'question',
  'questions',
  'prompt',
  'message',
  'command',
  'cmd',
  'queries',
  'query',
  'pattern',
  'url',
  'uri',
  'file_path',
  'path',
  'target',
  'action',
  'status',
] as const

function normalizeDetailText(raw: string): string {
  const collapsed = raw.replace(/\s+/g, ' ').trim()
  if (collapsed.length <= LIVE_TOOL_DETAIL_MAX_CHARS) return collapsed
  return `${collapsed.slice(0, LIVE_TOOL_DETAIL_MAX_CHARS - 1).trimEnd()}…`
}

function normalizeDetailValue(value: unknown): string {
  if (typeof value === 'string') return normalizeDetailText(value)
  if (Array.isArray(value) && value.every((item) => typeof item === 'string')) {
    return normalizeDetailText(value.join(', '))
  }
  return ''
}

function parseToolArgs(raw: unknown): Record<string, unknown> | null {
  if (raw && typeof raw === 'object' && !Array.isArray(raw)) {
    return raw as Record<string, unknown>
  }
  if (typeof raw === 'string' && raw.trim() !== '') {
    try {
      const parsed: unknown = JSON.parse(raw)
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        return parsed as Record<string, unknown>
      }
    } catch {
      return null
    }
  }
  return null
}

export function extractLiveToolDetail(toolName: string, rawArgs: unknown): string {
  const args = parseToolArgs(rawArgs)
  if (!args) return normalizeDetailText(toolName)
  for (const key of LIVE_TOOL_DETAIL_KEYS) {
    if (!(key in args)) continue
    const val = args[key]
    if (key === 'questions' && Array.isArray(val)) {
      for (const item of val) {
        if (item && typeof item === 'object' && 'question' in item) {
          const text = normalizeDetailValue((item as { question?: unknown }).question)
          if (text !== '') return text
        }
      }
      continue
    }
    const text = normalizeDetailValue(val)
    if (text !== '') return text
  }
  return normalizeDetailText(toolName)
}

function extractReasoningPreview(text: string): string {
  const paragraphs = text.split(/\r?\n[\t ]*\r?\n/)
  for (let i = paragraphs.length - 1; i >= 0; i -= 1) {
    const cleaned = (paragraphs[i] ?? '').replaceAll('**', '')
    const textLine = normalizeDetailText(cleaned)
    if (textLine !== '') return textLine
  }
  return ''
}

export const RUNNING_LABELS_ZH: Readonly<Record<ProcessTitleActivity, string>> = {
  thinking: '正在分析请求',
  read: '正在读取文件',
  readImage: '正在读取图片',
  write: '正在写入文件',
  search: '正在搜索代码',
  edit: '正在编辑文件',
  commands: '正在运行命令',
  code: '正在运行代码',
  webSearch: '正在搜索网页',
  webFetch: '正在访问网页',
  subagents: '正在协调子智能体',
  plan: '正在更新计划',
  questions: '等待你的操作',
  tools: '正在调用工具',
  context: '正在注入上下文',
}

export const PREPARE_LABELS_ZH: Readonly<Record<RunningProcessActivity | 'thinking', string>> = {
  thinking: '准备调用工具',
  read: '准备读取文件',
  readImage: '准备读取图片',
  write: '准备写入文件',
  search: '准备搜索代码',
  edit: '准备编辑文件',
  commands: '准备运行命令',
  code: '准备运行代码',
  webSearch: '准备搜索网页',
  webFetch: '准备访问网页',
  subagents: '准备协调子智能体',
  plan: '准备更新计划',
  questions: '准备提问',
  tools: '准备调用工具',
}

export const DONE_LABELS_ZH: Readonly<Record<ProcessTitleActivity, string>> = {
  thinking: '已完成分析',
  read: '已读取文件',
  readImage: '已读取图片',
  write: '已写入文件',
  search: '已搜索代码',
  edit: '修改了文件',
  commands: '执行了命令',
  code: '运行了代码',
  webSearch: '已搜索网页',
  webFetch: '已访问网页',
  subagents: '已协调子智能体',
  plan: '更新了计划',
  questions: '向用户提出了问题',
  tools: '已调用工具',
  context: '已注入上下文',
}

export const PROCESS_ICON_MAP: Readonly<Record<ProcessTitleActivity, IconName>> = {
  thinking: 'brain',
  read: 'file',
  readImage: 'file',
  search: 'search',
  edit: 'edit',
  write: 'edit',
  commands: 'terminal',
  code: 'code',
  webSearch: 'globe',
  webFetch: 'globe',
  subagents: 'users',
  plan: 'plan',
  questions: 'question',
  tools: 'sparkle',
  context: 'contextInject',
}

/** Compose official DSH closed-group title from top-3 categories (no raw counts). */
export function composeClosedProcessTitle(summary: ProcessActivitySummary): string {
  const labels = summary.counts.slice(0, 3).map(({ kind }) => DONE_LABELS_ZH[kind])
  const first = labels[0]
  if (first === undefined) return DONE_LABELS_ZH.thinking
  const second = labels[1]
  if (second === undefined) return first
  if (labels.length === 2) {
    const sharedPrefix = '已'
    const stripped =
      first.startsWith(sharedPrefix) && second.startsWith(sharedPrefix)
        ? second.slice(sharedPrefix.length)
        : second
    return `${first}并${stripped}`
  }
  const joined = labels.join('，')
  return summary.counts.length > 3 ? `${joined}等` : joined
}

/** Compose official DSH open-group thinking title while no tool is executing. */
export function composeThinkingTitle(summary: ProcessActivitySummary): string {
  const first = summary.counts[0]
  if (first === undefined || first.kind === 'context') {
    return RUNNING_LABELS_ZH.thinking
  }
  return `${composeClosedProcessTitle(summary)}，正在思考下一步`
}

/** Resolve headline text + icon for a ProcessGroup header matching `ChatGroupSeat.tsx`. */
export function resolveProcessHeader(
  summary: ProcessActivitySummary,
  closed: boolean,
  liveProcessDetail: boolean,
): { title: string; icon: IconName; activity: ProcessTitleActivity } {
  const activity: ProcessTitleActivity = closed
    ? (summary.counts[0]?.kind ?? 'thinking')
    : (summary.running ?? 'thinking')

  let label: string
  if (closed) {
    label = composeClosedProcessTitle(summary)
  } else if (summary.preparing) {
    label = PREPARE_LABELS_ZH[summary.running ?? 'thinking']
  } else if (summary.running !== undefined) {
    label = RUNNING_LABELS_ZH[summary.running]
  } else {
    label = composeThinkingTitle(summary)
  }

  const detail = !closed && liveProcessDetail ? summary.runningDetail : ''
  const title = detail === '' ? label : `${label} · ${detail}`
  return {
    title,
    icon: PROCESS_ICON_MAP[activity],
    activity,
  }
}

export function assistantHasReasoning(data: AssistantMessageData): boolean {
  const content = data.message?.content
  if (!Array.isArray(content)) return false
  return content.some((b) => b.type === 'reasoning' && typeof b.text === 'string' && b.text.trim() !== '')
}

export function assistantHasReplyText(data: AssistantMessageData): boolean {
  const content = data.message?.content
  if (!Array.isArray(content)) return false
  return content.some((b) => {
    if (b.type === 'text') return typeof b.text === 'string' && b.text.trim() !== ''
    return b.type !== 'reasoning' && b.type !== 'tool-call'
  })
}

export interface LiveTailActivity {
  readonly reasoning: string
  readonly toolCalls: readonly { name: string; arguments: string }[]
}

/** Summarize a slice of process rows into ranked activity counts + live detail. */
export function summarizeProcessMembers(
  members: readonly ProcessMemberRow[],
  closed: boolean,
  liveTail?: LiveTailActivity | null,
): { summary: ProcessActivitySummary; errorCount: number } {
  const counts = new Map<ProcessActivity, number>()
  const seenCalls = new Set<string>()
  let running: RunningProcessActivity | undefined
  let runningDetail = ''
  let preparing = false
  let errorCount = 0
  let allContext = members.length > 0

  for (const member of members) {
    const { node } = member
    if (node.kind !== 'context-injection' && node.kind !== 'system/message' && node.kind !== 'developer/message') {
      allContext = false
    }
    if (node.kind === 'tool/call') {
      const call = node.props.call as ToolCallData | undefined
      const result = node.props.result as ToolResultData | null | undefined
      const isLive = node.props.running === true && !result
      if (result && (result.error || result.message?.isError)) {
        errorCount += 1
      }
      if (call && !seenCalls.has(call.callId)) {
        seenCalls.add(call.callId)
        const act = toolActivity(call.name)
        counts.set(act, (counts.get(act) ?? 0) + 1)
        if (isLive) {
          running = act
          runningDetail = extractLiveToolDetail(call.name, call.arguments)
          preparing = false
        }
      }
    } else if (node.kind === 'tool/result') {
      const result = node.props.result as ToolResultData | undefined
      if (result && (result.error || result.message?.isError)) {
        errorCount += 1
      }
    }
  }

  if (!closed && liveTail) {
    if (liveTail.toolCalls.length > 0) {
      const latest = liveTail.toolCalls[liveTail.toolCalls.length - 1]!
      const act = toolActivity(latest.name || 'tools')
      running = act
      preparing = true
      runningDetail = extractLiveToolDetail(latest.name || '', latest.arguments)
      allContext = false
    } else if (running === undefined && liveTail.reasoning.trim() !== '') {
      runningDetail = extractReasoningPreview(liveTail.reasoning)
      allContext = false
    }
  }

  if (allContext && counts.size === 0 && members.length > 0) {
    counts.set('context', members.length)
  }

  const ranked: ProcessActivityCount[] = [...counts.entries()]
    .map(([kind, count]) => ({ kind, count }))
    .sort((a, b) => b.count - a.count)

  return {
    summary: {
      counts: ranked,
      running: closed ? undefined : running,
      runningDetail: closed ? '' : runningDetail,
      ...(preparing && !closed ? { preparing: true } : {}),
    },
    errorCount,
  }
}

/** Check whether a raw session event is a process member when converted to a node. */
export function isProcessNodeKind(kind: NodeDescriptor['kind']): boolean {
  return (
    kind === 'tool/call' ||
    kind === 'tool/result' ||
    kind === 'reasoning' ||
    kind === 'context-injection' ||
    kind === 'developer/message' ||
    kind === 'system/message' ||
    kind === 'assistant/attempt'
  )
}

/** Format run duration identically to official `ui-chat` (`已完成，用时 37秒` / `1分12秒`). */
export interface DurationPart {
  readonly text: string
  readonly numeric: boolean
}

export function formatRunDurationParts(elapsedMs: number): DurationPart[] {
  const totalSeconds = Math.max(1, Math.round(elapsedMs / 1000))
  if (totalSeconds < 60) {
    return [
      { text: String(totalSeconds), numeric: true },
      { text: '秒', numeric: false },
    ]
  }
  const minutes = Math.floor(totalSeconds / 60)
  const seconds = totalSeconds % 60
  if (minutes < 60) {
    const parts: DurationPart[] = [
      { text: String(minutes), numeric: true },
      { text: '分', numeric: false },
    ]
    if (seconds > 0) {
      parts.push({ text: String(seconds), numeric: true }, { text: '秒', numeric: false })
    }
    return parts
  }
  const hours = Math.floor(minutes / 60)
  const remMin = minutes % 60
  const parts: DurationPart[] = [
    { text: String(hours), numeric: true },
    { text: '小时', numeric: false },
  ]
  if (remMin > 0) {
    parts.push({ text: String(remMin), numeric: true }, { text: '分', numeric: false })
  }
  return parts
}

/** Determine whether a node carries an assistant message event with reasoning/reply split. */
export function splitAssistantEvent(
  event: SessionEvent,
  node: NodeDescriptor,
): { hasReasoning: boolean; hasReply: boolean } | null {
  if (event.type !== 'assistant/message' || node.kind !== 'assistant/message') return null
  const data = event.data as unknown as AssistantMessageData
  return {
    hasReasoning: assistantHasReasoning(data),
    hasReply: assistantHasReplyText(data),
  }
}
