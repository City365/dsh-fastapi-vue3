/**
 * Wire types for the FastAPI backend.
 *
 * Field names are camelCase and reproduce the TypeScript sources one to one
 * (`docs/03-WIRE-API.md`): nothing here renames a backend field. Payloads are
 * merge-extensible (`extra="allow"` on the Python side), so every object type
 * keeps an open index signature and readers must tolerate unknown keys.
 */

/** A JSON value that survived the wire unchanged. */
export type Json = null | boolean | number | string | Json[] | { [key: string]: Json }

/** Any backend payload object; unknown members are preserved, never dropped. */
export interface OpenRecord {
  [key: string]: unknown
}

// ---------------------------------------------------------------------------
// Attachments and content blocks (backend `dsh/contracts/messages.py`)
// ---------------------------------------------------------------------------

export interface ImageAttachmentRef extends OpenRecord {
  attachmentId: string
  mediaType: string
  bytes: number
  width: number
  height: number
  name?: string | null
  originalDimensions?: Record<string, number> | null
}

export interface FileAttachmentRef extends OpenRecord {
  attachmentId: string
  name: string
  bytes: number
}

export interface TextBlock {
  type: 'text'
  text: string
}

export interface ReasoningBlock {
  type: 'reasoning'
  text: string
}

export interface ImageBlock {
  type: 'image'
  attachment: ImageAttachmentRef
  offloaded?: true
}

export interface FileBlock {
  type: 'file'
  attachment: FileAttachmentRef
}

export interface ToolCallBlock {
  type: 'tool-call'
  id: string
  name: string
  arguments: string
}

export interface ToolAdditionBlock {
  type: 'tool-addition'
  toolName: string
}

export interface ToolRemovalBlock {
  type: 'tool-removal'
  toolName: string
}

/** Any content block; unknown block types render through the opaque fallback. */
export type ContentBlock =
  | TextBlock
  | ReasoningBlock
  | ImageBlock
  | FileBlock
  | ToolCallBlock
  | ToolAdditionBlock
  | ToolRemovalBlock

// ---------------------------------------------------------------------------
// Message sources and messages
// ---------------------------------------------------------------------------

export interface UserSource {
  kind: 'user'
}

export interface ModelSource extends OpenRecord {
  kind: 'model'
  provider: string
  model: string
  replayState?: unknown
}

export interface ToolSource {
  kind: 'tool'
  callId: string
}

export interface SystemPromptSource extends OpenRecord {
  kind: 'system-prompt'
  complete?: true
  reset?: true
  sections?: unknown[] | null
}

/** The surface checkpoint a compaction transaction wrote over a region. */
export interface CompactCheckpointSource extends OpenRecord {
  kind: 'compact-checkpoint'
  compactionId: string
  sourceCommandId?: string | null
}

export type MessageSource = UserSource | ModelSource | ToolSource | SystemPromptSource | CompactCheckpointSource

export interface BaseMessage extends OpenRecord {
  id: string
  content: ContentBlock[]
  source: MessageSource
}

export interface SystemMessage extends BaseMessage {
  role: 'system'
  source: SystemPromptSource
}

export interface DeveloperMessage extends BaseMessage {
  role: 'developer'
}

export interface UserMessage extends BaseMessage {
  role: 'user'
}

export interface AssistantMessage extends BaseMessage {
  role: 'assistant'
  source: ModelSource
}

export interface ToolResultMessage extends BaseMessage {
  role: 'tool'
  source: ToolSource
  toolCallId: string
  isError?: boolean | null
}

export type Message = SystemMessage | DeveloperMessage | UserMessage | AssistantMessage | ToolResultMessage

// ---------------------------------------------------------------------------
// LLM accounting
// ---------------------------------------------------------------------------

export interface TokenUsage extends OpenRecord {
  inputTokens?: number
  outputTokens?: number
  totalTokens?: number | null
  cacheReadTokens?: number | null
  cacheWriteTokens?: number | null
  reasoningTokens?: number | null
}

export interface LlmFailure extends OpenRecord {
  message: string
  code: string
  status?: number | null
  providerRetryAfterMs?: number | null
  requestId?: string | null
}

export interface ToolSchema extends OpenRecord {
  name: string
  description: string
  parameters?: Record<string, unknown>
  deferLoading?: true
}

// ---------------------------------------------------------------------------
// Session events (backend `dsh/contracts/events.py`)
// ---------------------------------------------------------------------------

export type SurfaceOp = 'append' | { op: 'replace'; startSeq: number; endSeq: number }

export interface SessionEvent<D = OpenRecord> {
  type: string
  seq: number
  time: number
  data: D
  surfaceOp?: SurfaceOp
  sourceEventSeqs?: number[]
  ignorable?: true
}

export interface TurnStartData {
  turn: number
}

export type TurnEndReason =
  | { kind: 'completed' }
  | { kind: 'aborted'; reason?: OpenRecord }
  | { kind: 'blocked' }
  | { kind: 'error'; error: LlmFailure }
  | { kind: 'max-tokens' }
  | { kind: 'interrupted' }
  | { kind: 'forked' }

export interface TurnEndData {
  turn: number
  reason: TurnEndReason
}

export interface StepData {
  turn: number
  step: number
}

export interface SystemMessageData {
  turn: number
  step: number
  message: SystemMessage
}

export interface DeveloperMessageData {
  turn: number
  step: number
  message: DeveloperMessage
  headerSeq?: number | null
}

export interface AssistantMessageData {
  turn: number
  step: number
  message: AssistantMessage
  stream?: unknown[]
  usage?: TokenUsage | null
  interrupted?: true | null
}

export interface ToolCallData {
  turn: number
  step: number
  callId: string
  name: string
  arguments: string
}

export interface ToolResultData {
  turn: number
  step: number
  message: ToolResultMessage
  /**
   * Flat tool failure facts (`py-core`), present only when the call failed:
   * `{name, code, reason?}` with `code` ∈ UNKNOWN_TOOL / INVALID_TOOL_OUTPUT /
   * FS_SANDBOX_DENIED / ABORTED / ABORTED_BEFORE_DISPATCH / TOOL_ERROR.
   */
  error?: ToolErrorInfo | null
  /**
   * The tool's own replayable presentation data (`presentation_meta`). Its shape
   * is per-tool and is NOT a card tag: `card` is usually `"generic"`, and the
   * field is absent entirely on failure.
   */
  meta?: ToolPresentationMeta | null
}

export interface ToolErrorInfo extends OpenRecord {
  name?: string
  code?: string
  reason?: string | null
}

/** Per-tool presentation metadata; every tool publishes its own field set. */
export interface ToolPresentationMeta extends OpenRecord {
  /**
   * Card discriminant injected by `ToolPipeline` from
   * `ToolDefinition.result_card`: `terminal | read | diff | search | web |
   * generic`. Authoritative when present.
   */
  card?: string
  /** Legacy wrapper kept by older logs; tolerated as a fallback only. */
  presentation?: { card?: string } | null
  path?: string
  cwd?: string
  operation?: string
  offset?: number
  totalLines?: number
  lang?: string | null
  shape?: string
  truncated?: boolean
  total?: number
  paths?: string[]
  diffs?: FileDiff[]
  lines?: { number?: number; text?: string }[]
  files?: { path: string; matches?: { lineNumber?: number; line?: string }[] }[]
  sources?: { url: string; title?: string | null; snippet?: string | null }[]
  todos?: { content: string; status: string }[]
  counts?: { pending?: number; inProgress?: number; completed?: number }
  url?: string
  snippet?: string | null
  answer?: string | null
  exitCode?: number | null
  output?: string | null
}

export interface FileDiff {
  path: string
  oldText?: string | null
  newText: string
}

export interface FileMatch extends OpenRecord {
  path?: string
  line?: number
  text?: string
}

// ---------------------------------------------------------------------------
// Session snapshots, summaries, status
// ---------------------------------------------------------------------------

export interface SessionHeader extends OpenRecord {
  version: number
  id: string
  createdAt: number
  cwd?: string | null
  parentSession?: string | null
  isSeeded?: boolean
  origin?: string | null
  delegationDepth?: number | null
  agentPreset?: string | null
  title?: string | null
}

export type SessionState = 'idle' | 'running' | 'cancelled'

export interface SessionStatus {
  turn: number
  step: number
  state: SessionState
}

export interface SessionModelRef {
  provider: string
  model: string
  reasoningEffort?: string | null
}

export interface Snapshot {
  header: SessionHeader
  events: SessionEvent[]
  /** Server-side `derive_messages()` projection: the authoritative render list. */
  messages?: Message[]
  status: SessionStatus
  model: SessionModelRef
  hasMore?: boolean
  oldestSeq?: number | null
  projections?: Record<string, unknown>
}

export interface SessionSummary {
  id: string
  title: string | null
  createdAt: number
  updatedAt: number
  cwd: string | null
  turnCount: number
  eventCount: number
  model: string | null
  origin: string | null
}

export interface SessionListResponse {
  sessions: SessionSummary[]
}

export interface SessionCreateRequest {
  cwd?: string
  model?: string
  provider?: string
  reasoningEffort?: string | null
  title?: string
  agentPreset?: string
}

export interface HealthResponse {
  ok: boolean
  version?: string
  sessionFormatVersion?: number
}

export interface ProviderInfo {
  id: string
  name: string
}

export interface LlmResolvedModelInfo extends OpenRecord {
  provider: string
  id: string
  name: string
  description?: string | null
  inputModalities?: string[] | null
  context?: { contextWindow: number } | null
  defaultMaxTokens?: number | null
  reasoning?: { efforts: { id: string; name: string; description?: string | null }[]; defaultEffort?: string | null } | null
}

export interface ToolInfo {
  name: string
  description: string
}

export interface Catalog {
  providers: ProviderInfo[]
  models: LlmResolvedModelInfo[]
  agents?: { id: string; name: string }[]
  tools: ToolInfo[]
}

export interface Settings extends OpenRecord {
  provider?: string
  model?: string
  reasoningEffort?: string | null
  /**
   * Write-only in effect: the backend answers with a masked placeholder
   * (`sk-…3456`). Sending that placeholder back means "keep", `null`/`""` clears.
   */
  apiKey?: string | null
  apiKeyMasked?: string | null
  apiKeySet?: boolean
  baseUrl?: string | null
  temperature?: number | null
  maxTokens?: number | null
  /** Default working directory for newly created sessions. */
  cwd?: string | null
  /** Deterministic first-prompt title, or one model call naming the session. */
  titleProvider?: string
  /**
   * Ceiling on the window compaction budgets against. A model may advertise
   * more (flash reports 1M); the lower value wins, so a 512K ceiling halves the
   * per-request prompt cost and moves the pressure threshold to 80% of 512K.
   */
  contextLimitTokens?: number
}

// ---------------------------------------------------------------------------
// Compaction and usage reports (`GET /context`, `GET /usage`, `POST /compact`)
// ---------------------------------------------------------------------------

/** `compaction/summary` payload: what one transaction replaced. */
export interface CompactionSummaryData extends OpenRecord {
  compactionId: string
  sourceCommandId?: string | null
  summary?: ContentBlock[]
  rawOutput?: ContentBlock[] | null
  llmStreamCall?: boolean | null
  shadowedRange?: { start: number; end: number }
  shadowedSeqs?: number[]
  shadowedTokenCount?: number
  provider?: string
  model?: string
  maxTokens?: number | null
  usage?: TokenUsage | null
}

export interface CompactionStartData extends OpenRecord {
  compactionId: string
  sourceCommandId?: string | null
  turn?: number | null
}

export interface CompactionEndData extends OpenRecord {
  compactionId: string
  sourceCommandId?: string | null
  turn?: number | null
  error?: string | null
}

export interface CompactionPruneData extends OpenRecord {
  shadowedRange?: { start: number; end: number }
  shadowedSeqs?: number[]
  shadowedTokenCount?: number
}

/** Outcome of `POST /api/sessions/{id}/compact`. */
export interface CompactResult extends OpenRecord {
  compactionId: string
  startSeq?: number
  summarySeq?: number
  endSeq?: number
  summary?: ContentBlock[]
  shadowedRange?: { start: number; end: number }
  shadowedSeqs?: number[]
  shadowedTokenCount?: number
}

/** One measured surface node (`/context.nodes`). */
export interface ContextNode extends OpenRecord {
  seq: number
  tokens: number
  heuristicTokens?: number
}

/** `GET /api/sessions/{id}/context` (docs/05 §4). */
export interface ContextReport extends OpenRecord {
  logRevision?: number
  pressureTokens?: number | null
  contextWindow?: number | null
  thresholdTokens?: number | null
  retainTokens?: number | null
  surfaceTokens?: number
  totalTokens?: number
  baseline?: { kind: string; tokens: number }
  nodes?: ContextNode[]
  breakdown?: { system?: number; tools?: number; messages?: number; toolResults?: number }
}

/** One turn's billed usage (`/usage.turns[]`). */
export interface UsageTurn extends OpenRecord {
  turn: number
  requests: number
  inputTokens: number
  cacheReadTokens: number
  cacheWriteTokens: number
  outputTokens: number
  totalTokens: number
  costUsd?: number | null
}

/** `GET /api/sessions/{id}/usage` (docs/05 §4). */
export interface UsageReport extends OpenRecord {
  totals: {
    inputTokens: number
    cacheReadTokens: number
    cacheWriteTokens: number
    outputTokens: number
    totalTokens: number
    costUsd?: number | null
  }
  turns: UsageTurn[]
  compaction: {
    count: number
    shadowedTokens: number
    summaryTokens: number
    savedTokens: number
  }
}

// ---------------------------------------------------------------------------
// WebSocket frames
// ---------------------------------------------------------------------------

export interface StreamChunkFrame {
  frame: 'start' | 'chunk' | 'end'
  turn?: number
  step?: number
  index?: number
  /** `text` and `reasoning` are the two rendered kinds; anything else is ignored. */
  kind?: string
  text?: string
}

export type ServerFrame =
  | { type: 'snapshot'; payload: Snapshot; streamPrefix?: StreamChunkFrame[]; queuedMessages?: UserMessage[] }
  | { type: 'queue'; messages: UserMessage[] }
  | { type: 'event'; event: SessionEvent }
  | { type: 'stream'; frame: StreamChunkFrame }
  | { type: 'status'; status: SessionStatus }
  | { type: 'interaction'; event: OpenRecord }
  | { type: 'error'; error: { code: string; message: string } }
  | { type: 'ping' }

export type ClientFrame =
  | { type: 'ping' }
  | { type: 'pong' }
  | { type: 'message'; text: string }
  | { type: 'interrupt' }

// ---------------------------------------------------------------------------
// Helpers shared by the stores and components
// ---------------------------------------------------------------------------

/** Structural guard for the discriminated event payload union. */
export function asRecord(value: unknown): OpenRecord {
  return typeof value === 'object' && value !== null ? (value as OpenRecord) : {}
}

/** Join every text block of a content list, in order. */
export function textOf(content: readonly ContentBlock[] | undefined): string {
  if (!content) return ''
  return content
    .map((block) => (block.type === 'text' ? block.text : ''))
    .filter((text) => text !== '')
    .join('')
}

/** Join every reasoning block of a content list, in order. */
export function reasoningOf(content: readonly ContentBlock[] | undefined): string {
  if (!content) return ''
  return content
    .map((block) => (block.type === 'reasoning' ? block.text : ''))
    .filter((text) => text !== '')
    .join('\n\n')
}

/** Assistant tool-call blocks, in content order. */
export function toolCallsOf(content: readonly ContentBlock[] | undefined): ToolCallBlock[] {
  if (!content) return []
  return content.filter((block): block is ToolCallBlock => block.type === 'tool-call')
}
