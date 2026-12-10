/**
 * Typed REST & WebSocket client for Phase 3 Workbench endpoints:
 * workspaces, host directory browsing, Open-in-App, session file tree &
 * bounded document preview, and persistent interactive terminals.
 */
import { API_BASE, ApiError, TransportError } from './http'

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface WorkspaceRecord {
  id: string
  name: string
  rootPath: string
  createdAt?: string | number
  updatedAt?: string | number
  lastOpenedAt?: string | number
  archived?: boolean
  pinned?: boolean
  hasGit?: boolean
}

export interface CreateWorkspaceInput {
  rootPath: string
  name?: string
}

export interface UpdateWorkspacePatch {
  name?: string
  archived?: boolean
  pinned?: boolean
  touch?: boolean
}

export interface DirectoryEntry {
  name: string
  path: string
  isDir: boolean
  hasGit: boolean
}

export interface BrowseDirectoryResponse {
  current: string
  parent: string | null
  entries: DirectoryEntry[]
}

export interface NativePickDirectoryResponse {
  path: string | null
  cancelled: boolean
  available: boolean
  error?: string
}

export interface OpenInAppInfo {
  id: string
  name: string
  icon?: string
  available?: boolean
}

export interface FileTreeNode {
  name: string
  /** Workspace-relative POSIX path emitted by `WorkspaceFileService.list_tree()`. */
  path: string
  relPath?: string
  isDir: boolean
  sizeBytes?: number
  language?: string
  children?: FileTreeNode[]
  truncated?: boolean
}

export interface FileTreeResponse {
  root: string
  path?: string
  entries: FileTreeNode[]
  totalEntries?: number
  truncated?: boolean
}

export interface WorkspaceFileLine {
  line: number
  text: string
}

export interface WorkspaceFileResponse {
  path: string
  relPath: string
  language: string | null
  sizeBytes: number
  binary: boolean
  mimeType: string | null
  totalLines: number
  offset: number
  lines: WorkspaceFileLine[] | number
  content?: string | null
  dataUrl?: string | null
  truncated?: boolean
}

export interface TerminalInfo {
  id: string
  sessionId?: string
  title?: string
  cwd?: string
  shell?: string
  status?: string
  exitCode?: number | null
  createdAt?: number
  cols?: number
  rows?: number
}

export interface CreateTerminalOptions {
  cwd?: string
  title?: string
  shell?: string
  cols?: number
  rows?: number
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

function queryString(params: Record<string, string | number | undefined>): string {
  const qs = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== '') qs.set(key, String(value))
  }
  const serialized = qs.toString()
  return serialized === '' ? '' : `?${serialized}`
}

// ---------------------------------------------------------------------------
// Workspaces
// ---------------------------------------------------------------------------

export async function listWorkspaces(signal?: AbortSignal): Promise<WorkspaceRecord[]> {
  const res = await request<WorkspaceRecord[] | { workspaces?: WorkspaceRecord[] }>('/workspaces', { signal })
  if (Array.isArray(res)) return res
  return res.workspaces ?? []
}

export async function createWorkspace(input: CreateWorkspaceInput): Promise<WorkspaceRecord> {
  const res = await request<WorkspaceRecord | { workspace: WorkspaceRecord }>('/workspaces', {
    method: 'POST',
    body: input,
  })
  return 'workspace' in res && res.workspace ? res.workspace : (res as WorkspaceRecord)
}

export async function updateWorkspace(id: string, patch: UpdateWorkspacePatch): Promise<WorkspaceRecord> {
  const res = await request<WorkspaceRecord | { workspace: WorkspaceRecord }>(
    `/workspaces/${encodeURIComponent(id)}`,
    { method: 'PATCH', body: patch },
  )
  return 'workspace' in res && res.workspace ? res.workspace : (res as WorkspaceRecord)
}

export async function deleteWorkspace(id: string): Promise<void> {
  await request<{ ok?: boolean }>(`/workspaces/${encodeURIComponent(id)}`, { method: 'DELETE' })
}

// ---------------------------------------------------------------------------
// Host directory browsing & Open-in-App
// ---------------------------------------------------------------------------

export async function browseDirectory(path?: string, signal?: AbortSignal): Promise<BrowseDirectoryResponse> {
  const query = queryString({ path })
  return request<BrowseDirectoryResponse>(`/directories/browse${query}`, { signal })
}

/** Invoke the host OS native folder selection dialog (Windows Explorer / macOS NSOpenPanel / zenity). */
export async function pickNativeDirectory(
  options?: { title?: string; initialDir?: string },
  signal?: AbortSignal,
): Promise<NativePickDirectoryResponse> {
  return request<NativePickDirectoryResponse>('/directories/pick', {
    method: 'POST',
    body: {
      ...(options?.title ? { title: options.title } : {}),
      ...(options?.initialDir ? { initialDir: options.initialDir } : {}),
    },
    signal,
  })
}

export async function listOpenInApps(signal?: AbortSignal): Promise<OpenInAppInfo[]> {
  const res = await request<OpenInAppInfo[] | { apps?: OpenInAppInfo[] }>('/open-in-app/apps', { signal })
  if (Array.isArray(res)) return res
  return res.apps ?? []
}

export async function openInApp(path: string, appId: string): Promise<{ ok: boolean }> {
  return request<{ ok: boolean }>('/open-in-app/open', {
    method: 'POST',
    body: { path, appId },
  })
}

// ---------------------------------------------------------------------------
// Session file tree & bounded file reader
// ---------------------------------------------------------------------------

export async function getFileTree(
  sessionId: string,
  path?: string,
  depth?: number,
  signal?: AbortSignal,
): Promise<FileTreeResponse> {
  const query = queryString({ path, depth })
  return request<FileTreeResponse>(
    `/sessions/${encodeURIComponent(sessionId)}/files/tree${query}`,
    { signal },
  )
}

export async function readWorkspaceFile(
  sessionId: string,
  path: string,
  offset?: number,
  limit?: number,
  signal?: AbortSignal,
): Promise<WorkspaceFileResponse> {
  const query = queryString({ path, offset, limit })
  return request<WorkspaceFileResponse>(
    `/sessions/${encodeURIComponent(sessionId)}/files/read${query}`,
    { signal },
  )
}

// ---------------------------------------------------------------------------
// Session persistent terminals
// ---------------------------------------------------------------------------

export async function listTerminals(sessionId: string, signal?: AbortSignal): Promise<TerminalInfo[]> {
  const res = await request<TerminalInfo[] | { terminals?: TerminalInfo[] }>(
    `/sessions/${encodeURIComponent(sessionId)}/terminals`,
    { signal },
  )
  if (Array.isArray(res)) return res
  return res.terminals ?? []
}

export async function createTerminal(
  sessionId: string,
  opts: CreateTerminalOptions = {},
): Promise<TerminalInfo> {
  const res = await request<TerminalInfo | { terminal: TerminalInfo }>(
    `/sessions/${encodeURIComponent(sessionId)}/terminals`,
    { method: 'POST', body: opts },
  )
  return 'terminal' in res && res.terminal ? res.terminal : (res as TerminalInfo)
}

export async function deleteTerminal(sessionId: string, terminalId: string): Promise<void> {
  await request<{ ok?: boolean }>(
    `/sessions/${encodeURIComponent(sessionId)}/terminals/${encodeURIComponent(terminalId)}`,
    { method: 'DELETE' },
  )
}

export function terminalWsUrl(sessionId: string, terminalId: string): string {
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${protocol}//${window.location.host}${API_BASE}/sessions/${encodeURIComponent(sessionId)}/terminals/${encodeURIComponent(terminalId)}/ws`
}
