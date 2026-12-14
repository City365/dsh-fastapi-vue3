/**
 * REST client for the FastAPI backend.
 *
 * Every request targets `/api`, which Vite proxies to 127.0.0.1:8770 in dev
 * and which the backend serves itself from `frontend/dist` in production.
 */
import type {
  Catalog,
  CompactResult,
  ContextReport,
  HealthResponse,
  SessionCreateRequest,
  SessionEvent,
  SessionListResponse,
  SessionSummary,
  Settings,
  Snapshot,
  UsageReport,
} from './types'

/** Base path of the wire API; relative so both dev proxy and production mount work. */
export const API_BASE = '/api'

export async function importSessionLog(log: File, attachments: File[], cwd?: string): Promise<Snapshot> {
  const form = new FormData()
  form.append('log', log)
  for (const file of attachments) form.append('attachments', file)
  if (cwd) form.append('cwd', cwd)
  const { session } = await request<{ session: Snapshot }>('/sessions/import', { method: 'POST', body: form })
  return session
}

/** A backend refusal carrying the wire error code from `docs/03-WIRE-API.md` §5. */
export class ApiError extends Error {
  readonly code: string
  readonly status: number

  constructor(code: string, message: string, status: number) {
    super(message)
    this.name = 'ApiError'
    this.code = code
    this.status = status
  }
}

/** A transport-level failure: the backend is not listening or the socket died. */
export class TransportError extends Error {
  override readonly cause?: unknown

  constructor(message: string, cause?: unknown) {
    super(message)
    this.name = 'TransportError'
    this.cause = cause
  }
}

interface RequestOptions {
  method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'
  body?: unknown
  signal?: AbortSignal
}

export async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const { method = 'GET', body, signal } = options
  const form = body instanceof FormData
  let response: Response
  try {
    response = await fetch(`${API_BASE}${path}`, {
      method,
      headers: body === undefined || form ? undefined : { 'content-type': 'application/json' },
      body: body === undefined ? undefined : form ? body : JSON.stringify(body),
      signal,
    })
  } catch (error) {
    throw new TransportError(`请求 ${path} 时后端未响应（127.0.0.1:8770）`, error)
  }
  const text = await response.text()
  const payload: unknown = text === '' ? null : safeJson(text)
  if (!response.ok) {
    const { code, message } = readErrorEnvelope(payload, response)
    throw new ApiError(code, message, response.status)
  }
  return payload as T
}

/**
 * Unwrap the backend's nested error body: every non-2xx answer is
 * `{"error": {"code": "SESSION_NOT_FOUND", "message": "…"}}` (see
 * `backend/dsh/server/app.py`). A flat `code`/`message` body and FastAPI's own
 * `detail` string are tolerated for robustness; neither is the wire contract.
 */
function readErrorEnvelope(payload: unknown, response: Response): { code: string; message: string } {
  const envelope = (payload ?? {}) as {
    error?: { code?: unknown; message?: unknown } | null
    code?: unknown
    message?: unknown
    detail?: unknown
  }
  const nestedCode = envelope.error?.code
  const nestedMessage = envelope.error?.message
  const code = typeof nestedCode === 'string' ? nestedCode
    : typeof envelope.code === 'string' ? envelope.code
      : typeof envelope.detail === 'string' ? envelope.detail : `HTTP_${response.status}`
  const message = typeof nestedMessage === 'string' ? nestedMessage
    : typeof envelope.message === 'string' ? envelope.message
      : typeof envelope.detail === 'string' ? envelope.detail : response.statusText
  return { code, message }
}

function safeJson(text: string): unknown {
  try {
    return JSON.parse(text)
  } catch {
    return text
  }
}

/** Whether the backend answered `/api/health`. */
export async function getHealth(signal?: AbortSignal): Promise<HealthResponse> {
  return request<HealthResponse>('/health', { signal })
}

/** Providers, models, agents, and tools the backend registered. */
export async function getCatalog(signal?: AbortSignal): Promise<Catalog> {
  return request<Catalog>('/catalog', { signal })
}

/** One page of the session list, newest first. */
export async function listSessions(
  params: { limit?: number; offset?: number } = {},
  signal?: AbortSignal,
): Promise<SessionSummary[]> {
  const limit = params.limit ?? 50
  const offset = params.offset ?? 0
  const response = await request<SessionListResponse>(`/sessions?limit=${limit}&offset=${offset}`, { signal })
  return response.sessions ?? []
}

/** Create a session and return its full snapshot. */
export async function createSession(body: SessionCreateRequest = {}): Promise<Snapshot> {
  const response = await request<{ session: Snapshot }>('/sessions', { method: 'POST', body })
  return response.session
}

/** Full snapshot of one session (header, events, derived messages, status, model). */
export async function getSnapshot(sessionId: string, signal?: AbortSignal): Promise<Snapshot> {
  return request<Snapshot>(`/sessions/${encodeURIComponent(sessionId)}`, { signal })
}

/** Delete one session. */
export async function deleteSession(sessionId: string): Promise<void> {
  await request<{ ok: boolean }>(`/sessions/${encodeURIComponent(sessionId)}`, { method: 'DELETE' })
}

/**
 * Rename a session; the backend normalizes the title (single line, ≤80 bytes)
 * and rejects an empty one.
 * @param sessionId - session to rename.
 * @param title - the new human title.
 * @returns the title the backend persisted.
 */
export async function renameSession(sessionId: string, title: string): Promise<string> {
  const response = await request<{ title?: string }>(`/sessions/${encodeURIComponent(sessionId)}/title`, {
    method: 'POST',
    body: { title },
  })
  return response.title ?? title
}

/** Switch one session's active provider/model route and optional reasoning effort. */
export async function updateSessionModel(
  sessionId: string,
  body: { provider?: string; model?: string; reasoningEffort?: string | null },
): Promise<{ provider: string; model: string; reasoningEffort?: string | null }> {
  return request<{ provider: string; model: string; reasoningEffort?: string | null }>(
    `/sessions/${encodeURIComponent(sessionId)}/model`,
    { method: 'PATCH', body },
  )
}

/** Fork one session at an optional turn or sequence boundary. */
export async function forkSession(
  sessionId: string,
  body: { atSeq?: number; upToTurn?: number; upToSeq?: number; origin?: 'side'; title?: string } = {},
): Promise<Snapshot> {
  const response = await request<{ session: Snapshot }>(
    `/sessions/${encodeURIComponent(sessionId)}/fork`,
    { method: 'POST', body },
  )
  return response.session
}

/** Read one backward cursor page of events strictly before `before`. */
export async function getEventsBefore(
  sessionId: string,
  before: number,
  limit = 100,
  signal?: AbortSignal,
): Promise<{ events: SessionEvent[]; hasMore: boolean }> {
  return request<{ events: SessionEvent[]; hasMore: boolean }>(
    `/sessions/${encodeURIComponent(sessionId)}/events?before=${before}&limit=${limit}`,
    { signal },
  )
}

/** Events appended after `after` (default: the whole log). */
export async function getEvents(sessionId: string, after?: number, signal?: AbortSignal): Promise<SessionEvent[]> {
  const query = after === undefined ? '' : `?after=${after}`
  const response = await request<{ events: SessionEvent[] }>(
    `/sessions/${encodeURIComponent(sessionId)}/events${query}`,
    { signal },
  )
  return response.events ?? []
}

/** Queue one user message (optionally with attachment IDs); the running agent claims it at its next turn or step. */
export async function postMessage(
  sessionId: string,
  text: string,
  mode: 'next-turn' | 'next-step' = 'next-turn',
  attachments?: string[],
): Promise<{ accepted: boolean; turn: number }> {
  const body: { text: string; mode: 'next-turn' | 'next-step'; attachments?: string[]; clientTimeZone?: string } = { text, mode }
  const timeZone = Intl.DateTimeFormat().resolvedOptions().timeZone
  if (timeZone) body.clientTimeZone = timeZone
  if (attachments && attachments.length > 0) body.attachments = attachments
  return request<{ accepted: boolean; turn: number }>(
    `/sessions/${encodeURIComponent(sessionId)}/messages`,
    { method: 'POST', body },
  )
}

/** Cancel the live turn. */
export async function interruptSession(sessionId: string): Promise<void> {
  await request<{ ok: boolean }>(`/sessions/${encodeURIComponent(sessionId)}/interrupt`, { method: 'POST' })
}

/** Current provider/model/key/temperature/maxTokens settings. */
export async function getSettings(signal?: AbortSignal): Promise<Settings> {
  return request<Settings>('/settings', { signal })
}

/** Measured context pressure for one session (`docs/05` §4). */
export async function getContextReport(sessionId: string, signal?: AbortSignal): Promise<ContextReport> {
  return request<ContextReport>(`/sessions/${encodeURIComponent(sessionId)}/context`, { signal })
}

/** Per-turn and session-wide token/cost accounting (`docs/05` §4). */
export async function getUsageReport(sessionId: string, signal?: AbortSignal): Promise<UsageReport> {
  return request<UsageReport>(`/sessions/${encodeURIComponent(sessionId)}/usage`, { signal })
}

/**
 * Run one manual compaction transaction.
 *
 * A busy session answers 409 with `error.code = "busy"`; the caller surfaces that
 * as a disabled action instead of a failure.
 */
export async function compactSession(sessionId: string): Promise<CompactResult> {
  return request<CompactResult>(`/sessions/${encodeURIComponent(sessionId)}/compact`, { method: 'POST' })
}

/** Patch settings; omitted fields stay untouched. */
export async function putSettings(patch: Settings): Promise<Settings> {
  return request<Settings>('/settings', { method: 'PUT', body: patch })
}

/**
 * Download the session log as JSONL (`text/plain` + `Content-Disposition`).
 * @param sessionId - session to export.
 * @returns the suggested filename and the verbatim log text.
 */
export async function exportSessionJsonl(sessionId: string): Promise<{ filename: string; text: string }> {
  const path = `/sessions/${encodeURIComponent(sessionId)}/export`
  let response: Response
  try {
    response = await fetch(`${API_BASE}${path}`)
  } catch (error) {
    throw new TransportError(`导出 ${sessionId} 时后端未响应（127.0.0.1:8770）`, error)
  }
  const text = await response.text()
  if (!response.ok) {
    const payload: unknown = text === '' ? null : safeJson(text)
    const { code, message } = readErrorEnvelope(payload, response)
    throw new ApiError(code, message, response.status)
  }
  const disposition = response.headers.get('content-disposition') ?? ''
  const match = /filename\*?=(?:UTF-8''|")?([^";]+)/iu.exec(disposition)
  return { filename: match?.[1]?.trim() ?? `${sessionId}.jsonl`, text }
}

export interface SessionGoal {
  objective: string
  status: 'active' | 'paused' | 'achieved' | 'blocked'
  armed: boolean
  blocker?: string
  rounds: number
  maxRounds: number
  updatedAt: number
}

export async function sessionGoal(
  id: string,
  change?: { action: 'pause' | 'resume' | 'clear'; updatedAt: number },
): Promise<SessionGoal | null> {
  const response = await request<{ goal: SessionGoal | null }>(
    `/sessions/${encodeURIComponent(id)}/goal`,
    change ? { method: 'PATCH', body: change } : {},
  )
  return response.goal
}
