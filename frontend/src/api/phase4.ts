/**
 * Typed REST client for Phase 4 Interaction endpoints:
 * session permission presets, tool approval queue, interactive user questions,
 * plan mode & approval workflow, slash commands, and binary attachments.
 */
import { API_BASE, ApiError, TransportError } from './http'

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export type PermissionPreset = 'read-only' | 'workspace-write' | 'danger-full-access'

export interface SessionPermissionResponse {
  sessionId?: string
  preset: PermissionPreset
  updatedAt?: string | number
}

export interface SessionTeamModeResponse {
  sessionId?: string
  rootSessionId?: string
  enabled: boolean
  inherited?: boolean
}

export type ApprovalDecision = 'allow_profile' | 'allow_session' | 'allow_once' | 'deny'

export interface PendingApproval {
  id: string
  sessionId?: string
  toolName: string
  command?: string
  arguments?: Record<string, unknown> | string
  reason?: string
  riskLevel?: 'low' | 'medium' | 'high'
  createdAt?: string | number
  status?: 'pending' | 'approved' | 'denied'
}

export interface ApprovalResolution {
  id: string
  decision: ApprovalDecision
  note?: string
  ok?: boolean
}

export interface QuestionOption {
  id?: string
  label: string
  description?: string
  recommended?: boolean
}

export interface UserQuestionItem {
  id: string
  question: string
  header?: string
  options?: QuestionOption[]
  multiSelect?: boolean
  allowCustom?: boolean
  placeholder?: string
}

export interface PendingQuestion {
  id: string
  sessionId?: string
  title?: string
  prompt?: string
  question?: string
  header?: string
  options?: QuestionOption[]
  multiSelect?: boolean
  allowCustom?: boolean
  placeholder?: string
  questions?: UserQuestionItem[]
  createdAt?: string | number
  status?: 'pending' | 'answered' | 'dismissed'
}

export type QuestionAnswers = Record<string, string | string[]>

export interface AnswerQuestionResponse {
  ok: boolean
  id?: string
  dismissed?: boolean
}

export type PlanStatus =
  | 'inactive'
  | 'active'
  | 'drafting'
  | 'awaiting_approval'
  | 'approved'
  | 'rejected'

export type PlanDecision = 'approve' | 'revise' | 'reject'

export interface SessionPlan {
  sessionId?: string
  active: boolean
  status: PlanStatus
  title?: string
  content: string
  path?: string
  updatedAt?: string | number
  feedback?: string
}

export interface SlashCommandInfo {
  name: string
  description: string
  argsHint?: string
  category?: string
  aliases?: string[]
}

export interface SlashCommandResult {
  ok: boolean
  command?: string
  message?: string
  output?: string
  data?: Record<string, unknown>
}

export interface UploadAttachmentInput {
  filename: string
  mediaType: string
  dataBase64: string
}

export interface UploadedAttachment {
  id: string
  filename: string
  mediaType: string
  sizeBytes?: number
  width?: number
  height?: number
  url?: string
  createdAt?: string | number
}

// ---------------------------------------------------------------------------
// Internal HTTP helper (mirrors api/http.ts error envelope handling)
// ---------------------------------------------------------------------------

interface RequestOptions {
  method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'
  body?: unknown
  signal?: AbortSignal
}

function safeJson(text: string): unknown {
  try {
    return JSON.parse(text)
  } catch {
    return text
  }
}

function readErrorEnvelope(payload: unknown, response: Response): { code: string; message: string } {
  const envelope = (payload ?? {}) as {
    error?: { code?: unknown; message?: unknown } | null
    code?: unknown
    message?: unknown
    detail?: unknown
  }
  const nestedCode = envelope.error?.code
  const nestedMessage = envelope.error?.message
  const code = typeof nestedCode === 'string'
    ? nestedCode
    : typeof envelope.code === 'string'
      ? envelope.code
      : typeof envelope.detail === 'string'
        ? envelope.detail
        : `HTTP_${response.status}`
  const message = typeof nestedMessage === 'string'
    ? nestedMessage
    : typeof envelope.message === 'string'
      ? envelope.message
      : typeof envelope.detail === 'string'
        ? envelope.detail
        : response.statusText
  return { code, message }
}

async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const { method = 'GET', body, signal } = options
  let response: Response
  try {
    response = await fetch(`${API_BASE}${path}`, {
      method,
      headers: body === undefined ? undefined : { 'content-type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal,
    })
  } catch (error) {
    throw new TransportError(`请求 ${path} 时后端未响应`, error)
  }
  const text = await response.text()
  const payload: unknown = text === '' ? null : safeJson(text)
  if (!response.ok) {
    const { code, message } = readErrorEnvelope(payload, response)
    throw new ApiError(code, message, response.status)
  }
  return payload as T
}

function isPermissionPreset(value: unknown): value is PermissionPreset {
  return value === 'read-only' || value === 'workspace-write' || value === 'danger-full-access'
}

// ---------------------------------------------------------------------------
// Session permissions
// ---------------------------------------------------------------------------

/** Read the active permission preset for one session. */
export async function getSessionPermission(
  sessionId: string,
  signal?: AbortSignal,
): Promise<SessionPermissionResponse> {
  const res = await request<
    SessionPermissionResponse | { permission?: SessionPermissionResponse | PermissionPreset; preset?: PermissionPreset }
  >(`/sessions/${encodeURIComponent(sessionId)}/permission`, { signal })
  if ('preset' in res && isPermissionPreset(res.preset)) {
    return {
      sessionId,
      preset: res.preset,
      updatedAt: 'updatedAt' in res ? res.updatedAt : undefined,
    }
  }
  if ('permission' in res && res.permission !== undefined) {
    if (isPermissionPreset(res.permission)) {
      return { sessionId, preset: res.permission }
    }
    if (typeof res.permission === 'object' && res.permission !== null && isPermissionPreset(res.permission.preset)) {
      return res.permission
    }
  }
  return { sessionId, preset: 'workspace-write' }
}

/** Update the permission preset for one session. */
export async function setSessionPermission(
  sessionId: string,
  preset: PermissionPreset,
): Promise<SessionPermissionResponse> {
  const res = await request<SessionPermissionResponse | { preset?: PermissionPreset }>(
    `/sessions/${encodeURIComponent(sessionId)}/permission`,
    { method: 'PUT', body: { preset } },
  )
  return {
    sessionId,
    preset: isPermissionPreset(res?.preset) ? res.preset : preset,
    updatedAt: 'updatedAt' in (res ?? {}) ? (res as SessionPermissionResponse).updatedAt : undefined,
  }
}

// ---------------------------------------------------------------------------
// Pending tool approvals
// ---------------------------------------------------------------------------

/** List pending tool-execution approval requests for one session. */
export async function listPendingApprovals(
  sessionId: string,
  signal?: AbortSignal,
): Promise<PendingApproval[]> {
  const res = await request<PendingApproval[] | { approvals?: PendingApproval[] }>(
    `/sessions/${encodeURIComponent(sessionId)}/approvals`,
    { signal },
  )
  if (Array.isArray(res)) return res
  return res?.approvals ?? []
}

/** Resolve one pending tool approval request. */
export async function resolveApproval(
  sessionId: string,
  approvalId: string,
  decision: ApprovalDecision,
  note?: string,
): Promise<ApprovalResolution> {
  const body: { decision: ApprovalDecision; note?: string } = { decision }
  if (note !== undefined && note.trim() !== '') {
    body.note = note.trim()
  }
  const res = await request<ApprovalResolution | { ok?: boolean }>(
    `/sessions/${encodeURIComponent(sessionId)}/approvals/${encodeURIComponent(approvalId)}`,
    { method: 'POST', body },
  )
  return {
    id: approvalId,
    decision,
    note: body.note,
    ok: 'ok' in (res ?? {}) ? res.ok : true,
  }
}

// ---------------------------------------------------------------------------
// Pending user questions
// ---------------------------------------------------------------------------

/** List pending interactive questions awaiting user answers for one session. */
export async function listPendingQuestions(
  sessionId: string,
  signal?: AbortSignal,
): Promise<PendingQuestion[]> {
  const res = await request<PendingQuestion[] | { questions?: PendingQuestion[] }>(
    `/sessions/${encodeURIComponent(sessionId)}/questions`,
    { signal },
  )
  if (Array.isArray(res)) return res
  return res?.questions ?? []
}

/** Submit answers for (or dismiss) a pending interactive user question. */
export async function answerQuestion(
  sessionId: string,
  questionId: string,
  answers: QuestionAnswers,
  dismissed = false,
): Promise<AnswerQuestionResponse> {
  const res = await request<AnswerQuestionResponse>(
    `/sessions/${encodeURIComponent(sessionId)}/questions/${encodeURIComponent(questionId)}`,
    {
      method: 'POST',
      body: { answers, dismiss: dismissed, dismissed },
    },
  )
  return {
    ok: res?.ok ?? true,
    id: res?.id ?? questionId,
    dismissed: res?.dismissed ?? dismissed,
  }
}

// ---------------------------------------------------------------------------
// Session plan mode
// ---------------------------------------------------------------------------

function normalizePlan(raw: unknown, sessionId: string): SessionPlan {
  const obj = (
    raw && typeof raw === 'object' && 'plan' in raw && (raw as { plan?: unknown }).plan
      ? (raw as { plan: Record<string, unknown> }).plan
      : (raw ?? {})
  ) as Partial<SessionPlan>
  const status: PlanStatus = obj.status ?? (obj.active ? 'active' : 'inactive')
  return {
    sessionId: obj.sessionId ?? sessionId,
    active: Boolean(obj.active ?? (status === 'active' || status === 'drafting' || status === 'awaiting_approval')),
    status,
    title: obj.title,
    content: typeof obj.content === 'string' ? obj.content : '',
    path: obj.path,
    updatedAt: obj.updatedAt,
    feedback: obj.feedback,
  }
}

/** Fetch the current plan state and markdown draft for one session. */
export async function getSessionPlan(
  sessionId: string,
  signal?: AbortSignal,
): Promise<SessionPlan> {
  const res = await request<SessionPlan | { plan?: SessionPlan }>(
    `/sessions/${encodeURIComponent(sessionId)}/plan`,
    { signal },
  )
  return normalizePlan(res, sessionId)
}

/** Update the markdown plan content for one session. */
export async function updateSessionPlan(
  sessionId: string,
  content: string,
): Promise<SessionPlan> {
  const res = await request<SessionPlan | { plan?: SessionPlan }>(
    `/sessions/${encodeURIComponent(sessionId)}/plan`,
    { method: 'PUT', body: { content } },
  )
  return normalizePlan(res, sessionId)
}

/** Approve, request revision of, or reject a session plan awaiting approval. */
export async function decideSessionPlan(
  sessionId: string,
  decision: PlanDecision,
  feedback?: string,
): Promise<SessionPlan> {
  const body: { decision: PlanDecision; feedback?: string } = { decision }
  if (feedback !== undefined && feedback.trim() !== '') {
    body.feedback = feedback.trim()
  }
  const res = await request<SessionPlan | { plan?: SessionPlan }>(
    `/sessions/${encodeURIComponent(sessionId)}/plan/decision`,
    { method: 'POST', body },
  )
  return normalizePlan(res, sessionId)
}

// ---------------------------------------------------------------------------
// Slash commands
// ---------------------------------------------------------------------------

/** Fetch the list of available slash commands from the backend. */
export async function listSlashCommands(signal?: AbortSignal): Promise<SlashCommandInfo[]> {
  const res = await request<SlashCommandInfo[] | { commands?: SlashCommandInfo[] }>(
    '/commands',
    { signal },
  )
  if (Array.isArray(res)) return res
  return res?.commands ?? []
}

/** Execute one slash command within a session context. */
export async function executeSlashCommand(
  sessionId: string,
  name: string,
  args = '',
): Promise<SlashCommandResult> {
  const normalizedName = name.startsWith('/') ? name.slice(1) : name
  const res = await request<SlashCommandResult>(
    `/sessions/${encodeURIComponent(sessionId)}/commands/${encodeURIComponent(normalizedName)}`,
    {
      method: 'POST',
      body: { args },
    },
  )
  return {
    ok: res?.ok ?? true,
    command: res?.command ?? normalizedName,
    message: res?.message,
    output: res?.output,
    data: res?.data,
  }
}

// ---------------------------------------------------------------------------
// Attachments
// ---------------------------------------------------------------------------

interface RawUploadedAttachment {
  id?: string
  attachmentId?: string
  filename?: string
  name?: string
  mediaType?: string
  sizeBytes?: number
  bytes?: number
  width?: number | null
  height?: number | null
  url?: string
  createdAt?: string | number
}

/** Upload a base64-encoded file attachment and receive its durable attachment record. */
export async function uploadAttachment(file: UploadAttachmentInput): Promise<UploadedAttachment> {
  const res = await request<RawUploadedAttachment | { attachment: RawUploadedAttachment }>(
    '/attachments',
    { method: 'POST', body: file },
  )
  const record = 'attachment' in res && res.attachment ? res.attachment : (res as RawUploadedAttachment)
  const id = (record.attachmentId ?? record.id ?? '').trim()
  if (!id) {
    throw new Error('附件上传失败：服务端未返回有效附件 ID')
  }
  return {
    id,
    filename: record.name ?? record.filename ?? file.filename,
    mediaType: record.mediaType ?? file.mediaType,
    sizeBytes: record.bytes ?? record.sizeBytes,
    width: typeof record.width === 'number' ? record.width : undefined,
    height: typeof record.height === 'number' ? record.height : undefined,
    url: record.url ?? attachmentUrl(id),
    createdAt: record.createdAt,
  }
}

/** Resolve the HTTP download/preview URL for a persisted attachment ID. */
export function attachmentUrl(attachmentId: string): string {
  return `${API_BASE}/attachments/${encodeURIComponent(attachmentId)}`
}

// ---------------------------------------------------------------------------
// Agent Team Collaboration Mode
// ---------------------------------------------------------------------------

/** Read per-root-session Agent Team Collaboration Mode state. */
export async function getSessionTeamMode(
  sessionId: string,
  signal?: AbortSignal,
): Promise<SessionTeamModeResponse> {
  const res = await request<SessionTeamModeResponse>(
    `/sessions/${encodeURIComponent(sessionId)}/team/mode`,
    { signal },
  )
  return {
    sessionId: res?.sessionId ?? sessionId,
    rootSessionId: res?.rootSessionId ?? sessionId,
    enabled: Boolean(res?.enabled),
    inherited: Boolean(res?.inherited),
  }
}

/** Enable or disable Agent Team Collaboration Mode on a session's root session. */
export async function setSessionTeamMode(
  sessionId: string,
  enabled: boolean,
): Promise<SessionTeamModeResponse> {
  const res = await request<SessionTeamModeResponse>(
    `/sessions/${encodeURIComponent(sessionId)}/team/mode`,
    {
      method: 'PUT',
      body: { enabled },
    },
  )
  return {
    sessionId: res?.sessionId ?? sessionId,
    rootSessionId: res?.rootSessionId ?? sessionId,
    enabled: Boolean(res?.enabled ?? enabled),
    inherited: Boolean(res?.inherited),
  }
}
