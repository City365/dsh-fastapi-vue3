/**
 * Tool-card derivation shared by `ToolCard.vue` and its sub-cards.
 *
 * Wire facts (settled with the backend owners):
 * - `present_call` / `present_result` never reach the wire. `tool/call` carries
 *   `{callId, name, arguments}` only, where `arguments` is the model's raw JSON
 *   string; `tool/result` carries `message`, the tool's `meta`
 *   (`presentation_meta`), and a flat `error` on failure.
 * - `meta.card` is authoritative: `ToolPipeline` injects it from
 *   `ToolDefinition.result_card` as `terminal | read | diff | search | web |
 *   generic`. Older logs nest it under `meta.presentation.card`, and the oldest
 *   ones publish `"generic"` for tools that now declare a real card — so a
 *   declared `generic` still lets the tool-name family win.
 * - `meta` is omitted entirely when the call failed; the card then renders from
 *   the name plus the error facts.
 * - Every `path` is workspace-relative with forward slashes.
 */
import type {
  ContentBlock,
  FileDiff,
  OpenRecord,
  ToolCallData,
  ToolErrorInfo,
  ToolPresentationMeta,
  ToolResultData,
} from '@/api/types'

/** The six card discriminants this client renders. */
export type CardKind = 'generic' | 'terminal' | 'diff' | 'read' | 'search' | 'web'

const CARDS: readonly CardKind[] = ['terminal', 'diff', 'read', 'search', 'web', 'generic']

/** One search hit file group (`grep` shape). */
export interface SearchFileGroup {
  path: string
  matches: { lineNumber: number; line: string }[]
}

/** One web source (`web_search` / `web_fetch`). */
export interface WebSource {
  url: string
  title: string
  snippet: string
}

/** One todo row (`todo_write`). */
export interface TodoRow {
  content: string
  status: string
}

/**
 * Normalized todo state for presentation only; the raw `status` string stays
 * verbatim in the card because the backend owns the vocabulary.
 *
 * `docs/03-WIRE-API.md` arbitrates the two spellings: `meta.todos[].status` is
 * snake_case (`pending | in_progress | completed`, the same enum the model sees)
 * while `meta.counts` keys are camelCase (`inProgress`). Both spellings are
 * accepted here so an older payload still glyphs correctly, and the tolerance
 * never rewrites data — it only selects a checkbox.
 * @param status - the raw status string from `meta.todos[].status`.
 * @returns the state a checkbox/glyph renders.
 */
export function todoState(status: string): 'done' | 'active' | 'pending' {
  const normalized = status.replaceAll('_', '').toLowerCase()
  if (normalized === 'completed' || normalized === 'done') return 'done'
  if (normalized === 'inprogress' || normalized === 'active') return 'active'
  return 'pending'
}

/** One derived card, flattened for rendering. */
export interface DerivedToolCard {
  card: CardKind
  /** Tool name; the row title when the tool declares nothing better. */
  title: string
  /** Terminal. */
  command: string
  description: string | null
  cwd: string | null
  output: string
  exitCode: number | null
  /** Diff. */
  diffs: FileDiff[]
  operation: string | null
  /** Read. */
  path: string
  lines: { line: number; text: string }[]
  totalLines: number | null
  /** Search: either a path list (`glob`) or file-grouped matches (`grep`). */
  shape: 'paths' | 'matches' | null
  paths: string[]
  files: SearchFileGroup[]
  total: number | null
  truncated: boolean
  /** Web. */
  url: string | null
  snippet: string | null
  sources: WebSource[]
  /** Generic extras. */
  todos: TodoRow[]
  counts: { pending: number; inProgress: number; completed: number } | null
  /** Parsed arguments, or `null` when the model emitted invalid JSON. */
  rawArguments: OpenRecord | null
  /** The verbatim `arguments` string, always shown for an unparseable call. */
  rawArgumentText: string
  rawMeta: unknown
  /** Flat failure facts; `null` for a successful call. */
  error: ToolErrorInfo | null
}

const TERMINAL_TOOLS = new Set(['bash', 'pwsh', 'shell', 'terminal', 'terminal_send', 'run_terminal', 'exec'])
const DIFF_TOOLS = new Set(['write', 'edit', 'apply_patch', 'str_replace', 'create_file', 'multi_edit'])
const READ_TOOLS = new Set(['read', 'read_file', 'view'])
const SEARCH_TOOLS = new Set(['glob', 'grep', 'search', 'list_files', 'find'])
const WEB_TOOLS = new Set(['web_search', 'web_fetch', 'fetch'])

/** Parse a tool's raw argument JSON; an invalid payload yields `null`. */
export function parseArguments(raw: string | undefined | null): OpenRecord | null {
  if (typeof raw !== 'string' || raw.trim() === '') return null
  try {
    const parsed: unknown = JSON.parse(raw)
    return typeof parsed === 'object' && parsed !== null ? (parsed as OpenRecord) : null
  } catch {
    return null
  }
}

function str(value: unknown): string | null {
  return typeof value === 'string' && value !== '' ? value : null
}

function num(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function bool(value: unknown): boolean {
  return value === true
}

/** Join the text of every content block of a durable tool result. */
export function resultText(content: readonly ContentBlock[] | undefined): string {
  if (!content) return ''
  return content
    .map((block) => (block.type === 'text' ? block.text : ''))
    .filter((text) => text !== '')
    .join('\n')
}

/**
 * The card the tool declared, tolerating the legacy `presentation` wrapper.
 * @returns one of the six card names, or `null` when the payload declares none.
 */
function declaredCard(meta: ToolPresentationMeta | null | undefined): CardKind | null {
  if (!meta) return null
  const candidates = [meta.card, meta.presentation?.card]
  for (const candidate of candidates) {
    if (typeof candidate !== 'string') continue
    const normalized = candidate.trim().toLowerCase()
    if ((CARDS as readonly string[]).includes(normalized)) return normalized as CardKind
  }
  return null
}

/** The card a tool name implies when the payload says nothing useful. */
function familyOf(name: string): CardKind | null {
  if (TERMINAL_TOOLS.has(name)) return 'terminal'
  if (DIFF_TOOLS.has(name)) return 'diff'
  if (READ_TOOLS.has(name)) return 'read'
  if (SEARCH_TOOLS.has(name)) return 'search'
  if (WEB_TOOLS.has(name)) return 'web'
  return null
}

/**
 * Resolve the card: a declared tag wins outright, otherwise the tool-name family.
 *
 * The backend injects `meta.card` from `ToolDefinition.result_card`, so a
 * declared `generic` is an opinion (e.g. `todo_write`) and is honored. Only a
 * payload that declares no card at all — a pending `tool/call`, or a log written
 * before the tag existed — falls back to the name family.
 * @param meta - the tool's `presentation_meta`, when the call settled successfully.
 * @param name - the called tool's name.
 * @returns the card to render.
 */
function resolveCard(meta: ToolPresentationMeta | null | undefined, name: string): CardKind {
  return declaredCard(meta) ?? familyOf(name) ?? 'generic'
}

function readLines(meta: ToolPresentationMeta | null | undefined, output: string, offsetFallback: number): { line: number; text: string }[] {
  const declared = meta?.lines
  if (Array.isArray(declared) && declared.length > 0) {
    return declared.map((entry, index) => ({
      line: num(entry.number) ?? index + 1,
      text: typeof entry.text === 'string' ? entry.text : '',
    }))
  }
  if (output === '') return []
  return output.split('\n').map((text, index) => ({ line: offsetFallback + index, text }))
}

function readFiles(meta: ToolPresentationMeta | null | undefined): SearchFileGroup[] {
  const declared = meta?.files
  if (!Array.isArray(declared)) return []
  return declared.map((file) => ({
    path: typeof file.path === 'string' ? file.path : '',
    matches: Array.isArray(file.matches)
      ? file.matches.map((match) => ({
          lineNumber: num(match.lineNumber) ?? 0,
          line: typeof match.line === 'string' ? match.line : '',
        }))
      : [],
  }))
}

function readSources(meta: ToolPresentationMeta | null | undefined): WebSource[] {
  const declared = meta?.sources
  if (!Array.isArray(declared)) return []
  return declared.map((source) => ({
    url: typeof source.url === 'string' ? source.url : '',
    title: typeof source.title === 'string' ? source.title : '',
    snippet: typeof source.snippet === 'string' ? source.snippet : '',
  }))
}

function readPaths(meta: ToolPresentationMeta | null | undefined): string[] {
  const declared = meta?.paths
  if (!Array.isArray(declared)) return []
  return declared.filter((entry): entry is string => typeof entry === 'string')
}

function readTodos(meta: ToolPresentationMeta | null | undefined): TodoRow[] {
  const declared = meta?.todos
  if (!Array.isArray(declared)) return []
  return declared.map((todo) => ({
    content: typeof todo.content === 'string' ? todo.content : '',
    status: typeof todo.status === 'string' ? todo.status : 'pending',
  }))
}

/** Diffs the tool recorded; `write` publishes `diffs: []` for a fresh file. */
function declaredDiffs(meta: ToolPresentationMeta | null | undefined): FileDiff[] {
  const declared = meta?.diffs
  if (!Array.isArray(declared)) return []
  return declared.map((diff) => ({
    path: typeof diff.path === 'string' ? diff.path : '',
    oldText: typeof diff.oldText === 'string' ? diff.oldText : null,
    newText: typeof diff.newText === 'string' ? diff.newText : '',
  }))
}

/**
 * Derive a card for one tool call plus its optional result.
 * @param call - the `tool/call` payload (`arguments` is the raw model JSON).
 * @param result - the matching `tool/result` payload, when it already arrived.
 * @param error - flat failure facts, when the call failed.
 * @returns a flat card ready for rendering.
 */
export function deriveToolCard(
  call: ToolCallData | null,
  result: ToolResultData | null,
  error: ToolErrorInfo | null,
): DerivedToolCard {
  const name = call?.name ?? 'tool'
  const rawArgumentText = call?.arguments ?? ''
  const args = parseArguments(rawArgumentText)
  const output = resultText(result?.message?.content)
  const meta = result?.meta ?? null
  const failed = error !== null || result?.message?.isError === true

  const base: DerivedToolCard = {
    card: 'generic',
    // Some tools publish a display title (`web_search`, `todo_write`); prefer it.
    title: str(meta?.title) ?? name,
    command: '',
    description: str(args?.description),
    cwd: null,
    output,
    exitCode: null,
    diffs: [],
    operation: null,
    path: '',
    lines: [],
    totalLines: null,
    shape: null,
    paths: [],
    files: [],
    total: null,
    truncated: false,
    url: null,
    snippet: null,
    sources: [],
    todos: [],
    counts: null,
    rawArguments: args,
    rawArgumentText,
    rawMeta: meta,
    error,
  }

  const card: CardKind = resolveCard(meta, name)

  const declaredPaths = readPaths(meta)
  const declaredFiles = readFiles(meta)
  const declaredSources = readSources(meta)
  const declaredTodos = readTodos(meta)
  const declaredDiffList = declaredDiffs(meta)
  const shape = meta?.shape === 'paths' || meta?.shape === 'matches' ? meta.shape : null
  const counts = meta?.counts
  const truncated = bool(meta?.truncated)
  const total = num(meta?.total)

  switch (card) {
    case 'terminal':
      return {
        ...base,
        card,
        command: str(args?.command) ?? str(args?.text) ?? '',
        // `meta.output` is the tool's own captured stdout/stderr; the message
        // text is the model-facing projection and can be truncated differently.
        output: str(meta?.output) ?? output,
        cwd: str(meta?.cwd) ?? str(args?.cwd) ?? str(args?.workdir),
        // A missing `exitCode` means the process was killed by a signal: no pill.
        exitCode: num(meta?.exitCode) ?? num(args?.exitCode),
      }

    case 'diff': {
      const path = str(meta?.path) ?? str(args?.path) ?? str(args?.file_path) ?? ''
      if (declaredDiffList.length > 0) {
        return { ...base, card, diffs: declaredDiffList, path, operation: str(meta?.operation) }
      }
      // `write` on a new file publishes no diffs; rebuild it from the arguments.
      const diffs: FileDiff[] = []
      if (path !== '') {
        if (typeof args?.content === 'string') diffs.push({ path, oldText: null, newText: args.content })
        else if (typeof args?.new_string === 'string') {
          diffs.push({ path, oldText: str(args?.old_string), newText: args.new_string })
        }
      }
      return { ...base, card, diffs, path, operation: str(meta?.operation) }
    }

    case 'read':
      return {
        ...base,
        card,
        path: str(meta?.path) ?? str(args?.path) ?? '',
        lines: readLines(meta, output, num(meta?.offset) ?? num(args?.offset) ?? 1),
        totalLines: num(meta?.totalLines),
      }

    case 'search':
      return {
        ...base,
        card,
        shape: shape ?? (declaredFiles.length > 0 ? 'matches' : declaredPaths.length > 0 ? 'paths' : null),
        files: declaredFiles,
        paths: declaredPaths,
        total,
        truncated,
        path: str(args?.path) ?? '',
      }

    case 'web':
      return {
        ...base,
        card,
        url: str(meta?.url) ?? str(args?.url) ?? null,
        snippet: str(meta?.snippet) ?? str(meta?.answer) ?? null,
        sources: declaredSources,
        title: declaredSources[0]?.title || str(meta?.title) || base.title,
        truncated,
      }

    default:
      return {
        ...base,
        card: 'generic',
        todos: declaredTodos,
        counts: counts
          ? {
              pending: num(counts.pending) ?? 0,
              inProgress: num(counts.inProgress) ?? 0,
              completed: num(counts.completed) ?? 0,
            }
          : null,
        rawMeta: failed ? null : meta,
      }
  }
}

/**
 * Strip the tool-result envelope prefix so the reader sees the failure itself.
 *
 * A failed tool result carries its message as `content[0].text` prefixed with
 * `Error: `; `data.error` on that path holds only `{name, code}`.
 * @param text - raw result text.
 * @returns the text without a single leading `Error: ` marker.
 */
export function stripErrorPrefix(text: string): string {
  return text.replace(/^Error:\s+/u, '').trim()
}

/**
 * Copy for a failed call: the tool's own reason when the backend supplied one,
 * otherwise the error text from the result message.
 * @param card - a derived card whose `error` may be set.
 * @returns the failure sentence to display.
 */
export function cardFailureText(card: DerivedToolCard): string {
  const reason = card.error?.reason
  if (typeof reason === 'string' && reason !== '') return reason
  const message = stripErrorPrefix(card.output)
  if (message !== '') return message
  return card.error?.code ?? card.error?.name ?? '工具调用失败'
}

/** One short reading shown in a collapsed tool row's trailing chips. */
export interface ResultChip {
  text: string
  /** `ok` / `error` / `warn` map onto the shared `.chip--*` styles. */
  tone: 'ok' | 'error' | 'warn' | 'neutral'
  title: string
}

/**
 * Trailing chips for a settled call: the outcome a reader wants without
 * expanding the row (exit status, line/path/match counts, diff size).
 * @param card - a derived card.
 * @returns the chips to render, in reading order.
 */
export function resultChips(card: DerivedToolCard): ResultChip[] {
  const chips: ResultChip[] = []
  const failed = card.error !== null
  if (failed) {
    chips.push({
      text: card.error?.code ?? card.error?.name ?? 'ERROR',
      tone: 'error',
      title: cardFailureText(card),
    })
    return chips
  }
  switch (card.card) {
    case 'terminal':
      if (card.exitCode !== null) {
        chips.push({
          text: `exit ${card.exitCode}`,
          tone: card.exitCode === 0 ? 'ok' : 'error',
          title: `退出码 ${card.exitCode}`,
        })
      } else {
        chips.push({ text: 'signal', tone: 'warn', title: '进程被信号终止（无退出码）' })
      }
      if (card.output !== '') {
        const lines = card.output.split('\n').length
        chips.push({ text: `输出 ${lines} 行`, tone: 'neutral', title: `捕获了 ${lines} 行输出` })
      }
      break
    case 'diff': {
      let added = 0
      let removed = 0
      for (const diff of card.diffs) {
        for (const line of diffLines(diff.oldText ?? null, diff.newText)) {
          if (line.kind === 'add') added += 1
          else if (line.kind === 'del') removed += 1
        }
      }
      if (card.operation) chips.push({ text: card.operation, tone: 'neutral', title: `操作 ${card.operation}` })
      chips.push({ text: `+${added} −${removed}`, tone: 'neutral', title: `${added} 行新增 / ${removed} 行删除` })
      break
    }
    case 'read':
      chips.push({
        text: `${card.lines.length} 行`,
        tone: 'neutral',
        title: card.totalLines !== null ? `显示 ${card.lines.length} / 共 ${card.totalLines} 行` : `显示 ${card.lines.length} 行`,
      })
      break
    case 'search':
      if (card.shape === 'paths') {
        chips.push({ text: `${card.paths.length} 个路径`, tone: 'neutral', title: `匹配到 ${card.paths.length} 个路径` })
      } else {
        const hits = card.files.reduce((sum, file) => sum + file.matches.length, 0)
        chips.push({ text: `${card.files.length} 文件`, tone: 'neutral', title: `${card.files.length} 个文件命中` })
        chips.push({ text: `${hits} 处匹配`, tone: 'neutral', title: `${hits} 处匹配` })
      }
      if (card.truncated) chips.push({ text: '截断', tone: 'warn', title: '结果被截断' })
      break
    case 'web':
      if (card.sources.length > 0) {
        chips.push({ text: `${card.sources.length} 条来源`, tone: 'neutral', title: `${card.sources.length} 条来源` })
      } else if (card.url) {
        chips.push({ text: '1 个链接', tone: 'neutral', title: card.url })
      }
      if (card.truncated) chips.push({ text: '截断', tone: 'warn', title: '结果被截断' })
      break
    default:
      if (card.counts) {
        chips.push({
          text: `${card.counts.completed}/${card.todos.length} 完成`,
          tone: 'neutral',
          title: `${card.counts.pending} 待办 / ${card.counts.inProgress} 进行中 / ${card.counts.completed} 完成`,
        })
      } else if (card.output !== '') {
        const lines = card.output.split('\n').length
        chips.push({ text: `输出 ${lines} 行`, tone: 'neutral', title: `捕获了 ${lines} 行输出` })
      }
      break
  }
  return chips
}

/**
 * One-line summary shown while the card is collapsed.
 *
 * The summary names the *subject* (command, path, query, url) and the trailing
 * `resultChips` carry the counts, so a collapsed row never repeats itself.
 */
export function cardSummary(card: DerivedToolCard): string {
  const arg = (key: string): string => {
    const value = card.rawArguments?.[key]
    return typeof value === 'string' ? value : ''
  }
  switch (card.card) {
    case 'terminal':
      return card.command
    case 'diff':
      return card.diffs.map((diff) => diff.path).filter((path) => path !== '').join(', ') || card.path
    case 'read':
      return card.path || card.title
    case 'search':
      return arg('pattern') || card.path || card.title
    case 'web':
      return card.url ?? card.title
    default:
      return card.title !== '' ? card.title : card.rawArguments === null ? '' : JSON.stringify(card.rawArguments)
  }
}

/**
 * Line-level diff for the diff card: shared prefix/suffix stay context, the
 * replaced middle renders as removed then added lines.
 * @param oldText - previous file content, or `null` for a new file.
 * @param newText - next file content.
 * @returns tagged lines ready for rendering.
 */
export function diffLines(oldText: string | null, newText: string): { kind: 'add' | 'del' | 'ctx'; text: string }[] {
  const next = newText.split('\n')
  if (oldText === null) return next.map((text) => ({ kind: 'add' as const, text }))
  const previous = oldText.split('\n')
  let prefix = 0
  while (prefix < previous.length && prefix < next.length && previous[prefix] === next[prefix]) prefix += 1
  let suffix = 0
  while (
    suffix < previous.length - prefix &&
    suffix < next.length - prefix &&
    previous[previous.length - 1 - suffix] === next[next.length - 1 - suffix]
  ) {
    suffix += 1
  }
  const lines: { kind: 'add' | 'del' | 'ctx'; text: string }[] = []
  for (let index = 0; index < prefix; index += 1) lines.push({ kind: 'ctx', text: previous[index] ?? '' })
  for (let index = prefix; index < previous.length - suffix; index += 1) {
    lines.push({ kind: 'del', text: previous[index] ?? '' })
  }
  for (let index = prefix; index < next.length - suffix; index += 1) {
    lines.push({ kind: 'add', text: next[index] ?? '' })
  }
  for (let index = next.length - suffix; index < next.length; index += 1) {
    lines.push({ kind: 'ctx', text: next[index] ?? '' })
  }
  return lines
}
