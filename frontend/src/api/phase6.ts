/**
 * Typed REST client for Phase 6 Settings Center & Ecosystem endpoints:
 * multi-provider profiles, managed credential vault, MCP servers,
 * discovered SKILL.md entries, agent presets, and full-text session search.
 */
import { API_BASE, ApiError, TransportError } from './http'

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export type ProviderProtocol = 'openai' | 'anthropic' | 'deepseek'

export interface ProviderModelEntry {
  id: string
  name?: string
  description?: string | null
  contextWindow?: number | null
  defaultMaxTokens?: number | null
}

export interface ProviderProfileRecord {
  id: string
  name: string
  protocol: ProviderProtocol
  baseUrl: string
  apiKeyRef?: string | null
  available?: boolean
  models: ProviderModelEntry[]
}

export interface ProviderProfileInput {
  id: string
  name: string
  protocol: ProviderProtocol
  baseUrl: string
  apiKeyRef?: string | null
  apiKey?: string | null
  models: Array<string | ProviderModelEntry>
}

export type CredentialSource = 'file' | 'env' | 'project-env' | 'user-env'

export interface CredentialRecord {
  ref: string
  configured: boolean
  source: CredentialSource | null
  writable: boolean
  masked: string | null
}

export type McpTransport = 'stdio' | 'http'

export interface McpServerConfig {
  pluginId?: string
  id: string
  name?: string
  transport: McpTransport
  command?: string
  args?: string[]
  env?: Record<string, string>
  url?: string
  headers?: Record<string, string>
  enabled?: boolean
  description?: string
  status?: string
  toolsCount?: number
  attempt?: number
  reconnect?: { maxAttempts: number }
  oauth?: { credentialKey: string; clientId?: string; scope?: string }
  account?: { authorized: boolean; pending?: string; canRevoke?: boolean; error?: string }
  lastError?: string
  sessionIds?: string[]
  toolLoading?: 'eager' | 'on-demand'
}

export function mcpOAuth(id: string, action: string, attempt?: string) {
  return request<{ url?: string; error?: string }>('/mcp/servers/' + encodeURIComponent(id) + '/oauth/' + action,
    { method: 'POST', body: { attempt } })
}

export function mcpConnectionLabel(s: McpServerConfig): string {
  if (s.enabled === false) return '已禁用'
  if (s.status === 'waiting-credentials') return '等待凭据'
  if (s.status === 'waiting-authorization') {
    const reason: Record<string, string> = { expired: '授权已过期', scope: '授权范围不足', binding: '配置已变更', rejected: '令牌被拒绝' }
    return reason[s.lastError ?? ''] ?? '等待授权'
  }
  if (s.status === 'connected') return '已连接 · ' + (s.toolsCount ?? 0) + ' 个工具'
  if (s.status === 'reconnecting') return '等待重连 ' + s.attempt + '/' + s.reconnect?.maxAttempts
  if (s.status === 'connecting') return '连接中'
  if (s.status === 'error') return '重连已停止'
  return '未连接'
}

export interface McpToolSummary {
  name: string
  description?: string
}

export interface McpTestResult {
  ok: boolean
  id?: string
  latencyMs?: number
  tools?: McpToolSummary[]
  error?: string
  message?: string
}

export interface SkillRecord {
  name: string
  description?: string
  path?: string
  source?: string
  triggers?: string[]
  tags?: string[]
}

export interface AgentPresetRecord {
  id: string
  name: string
  description?: string
  provider?: string
  model?: string
  tools?: string[]
  systemPrompt?: string
  badge?: string
  builtin?: boolean
}

export interface SessionSearchHit {
  id: string
  title?: string | null
  cwd?: string | null
  updatedAt?: number
  createdAt?: number
  snippet?: string
  matchedIn?: string
  matchCount?: number
  turnCount?: number
}

export type ScheduleStatus = 'active' | 'paused' | 'completed'
export type ScheduleTargetKind = 'session' | 'new_once' | 'new'

export interface ScheduleDelivery {
  messageId: string
  targetSessionId: string
  scheduledAt: number
  deliveredAt: number
  prompt?: string | null
}

export interface ScheduleDeliveryPage {
  deliveries: ScheduleDelivery[]
  nextBefore: number | null
  historyTruncated: boolean
}

export interface ScheduleRecord {
  id: string
  sessionId: string
  targetKind: ScheduleTargetKind
  lastDelivery?: ScheduleDelivery | null
  title?: string | null
  cwd?: string | null
  prompt: string
  delaySeconds?: number | null
  cronExpression?: string | null
  status: ScheduleStatus
  nextRunAt?: number | null
  lastRunAt?: number | null
  runCount: number
  createdAt: number
  updatedAt: number
}

export interface CreateScheduleInput {
  targetKind?: ScheduleTargetKind
  title?: string | null
  prompt: string
  sessionId?: string | null
  cwd?: string | null
  cronExpression?: string | null
  delaySeconds?: number | null
}

export interface UpdateScheduleInput {
  targetKind?: ScheduleTargetKind
  title?: string | null
  prompt?: string
  cwd?: string | null
  cronExpression?: string | null
  delaySeconds?: number | null
  status?: 'active' | 'paused' | 'completed' | 'ended'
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
  const code =
    typeof nestedCode === 'string'
      ? nestedCode
      : typeof envelope.code === 'string'
        ? envelope.code
        : typeof envelope.detail === 'string'
          ? envelope.detail
          : `HTTP_${response.status}`
  const message =
    typeof nestedMessage === 'string'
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

function normalizeProtocol(raw: unknown): ProviderProtocol {
  if (raw === 'anthropic' || raw === 'deepseek' || raw === 'openai') return raw
  return 'openai'
}

function normalizeModelEntry(entry: unknown): ProviderModelEntry | null {
  if (typeof entry === 'string') {
    const id = entry.trim()
    return id ? { id, name: id } : null
  }
  if (entry && typeof entry === 'object' && 'id' in entry) {
    const obj = entry as Record<string, unknown>
    const id = typeof obj.id === 'string' ? obj.id.trim() : ''
    if (!id) return null
    return {
      ...obj,
      id,
      name: typeof obj.name === 'string' && obj.name.trim() !== '' ? obj.name.trim() : id,
      description: typeof obj.description === 'string' ? obj.description : undefined,
      contextWindow: typeof obj.contextWindow === 'number' ? obj.contextWindow : undefined,
      defaultMaxTokens: typeof obj.defaultMaxTokens === 'number' ? obj.defaultMaxTokens : undefined,
    }
  }
  return null
}

function normalizeProfile(raw: Record<string, unknown>): ProviderProfileRecord {
  const id = typeof raw.id === 'string' ? raw.id : ''
  const name = typeof raw.name === 'string' && raw.name.trim() !== '' ? raw.name : id
  const rawModels = Array.isArray(raw.models) ? raw.models : []
  const models: ProviderModelEntry[] = []
  for (const item of rawModels) {
    const normalized = normalizeModelEntry(item)
    if (normalized) models.push(normalized)
  }
  return {
    id,
    name,
    protocol: normalizeProtocol(raw.protocol),
    baseUrl: typeof raw.baseUrl === 'string' ? raw.baseUrl : '',
    apiKeyRef: typeof raw.apiKeyRef === 'string' ? raw.apiKeyRef : null,
    available: typeof raw.available === 'boolean' ? raw.available : undefined,
    models,
  }
}

function normalizeCredential(raw: Record<string, unknown>): CredentialRecord {
  const src = raw.source
  const source: CredentialSource | null =
    src === 'file' || src === 'env' || src === 'project-env' || src === 'user-env' ? src : null
  return {
    ref: typeof raw.ref === 'string' ? raw.ref : '',
    configured: Boolean(raw.configured),
    source,
    writable: raw.writable !== false,
    masked: typeof raw.masked === 'string' ? raw.masked : null,
  }
}

// ---------------------------------------------------------------------------
// Multi-provider profiles
// ---------------------------------------------------------------------------

/** List user-configured custom LLM provider profiles (without exposing secrets). */
export async function listProviderProfiles(
  signal?: AbortSignal,
): Promise<ProviderProfileRecord[]> {
  const res = await request<
    Record<string, unknown>[] | { profiles?: Record<string, unknown>[] }
  >('/providers/profiles', { signal })
  const list = Array.isArray(res) ? res : (res?.profiles ?? [])
  return list.map(normalizeProfile)
}

/** Replace and hot-reload custom provider profiles on the backend. */
export async function updateProviderProfiles(
  profiles: ProviderProfileInput[],
): Promise<ProviderProfileRecord[]> {
  const res = await request<
    Record<string, unknown>[] | { profiles?: Record<string, unknown>[] }
  >('/providers/profiles', {
    method: 'PUT',
    body: { profiles },
  })
  const list = Array.isArray(res) ? res : (res?.profiles ?? [])
  return list.map(normalizeProfile)
}

// ---------------------------------------------------------------------------
// Credentials vault
// ---------------------------------------------------------------------------

/** List known credential references with their resolution layer and masked preview. */
export async function listCredentials(signal?: AbortSignal): Promise<CredentialRecord[]> {
  const res = await request<
    Record<string, unknown>[] | { credentials?: Record<string, unknown>[] }
  >('/credentials', { signal })
  const list = Array.isArray(res) ? res : (res?.credentials ?? [])
  return list.map(normalizeCredential)
}

/** Persist one credential value into the managed credential store. */
export async function setCredential(ref: string, value: string): Promise<CredentialRecord> {
  const res = await request<Record<string, unknown> | { credential?: Record<string, unknown> }>(
    `/credentials/${encodeURIComponent(ref)}`,
    {
      method: 'PUT',
      body: { value },
    },
  )
  const record =
    res && typeof res === 'object' && 'credential' in res && res.credential
      ? (res.credential as Record<string, unknown>)
      : (res as Record<string, unknown>)
  return normalizeCredential({ ref, ...record })
}

/** Remove one credential from the managed credential store. */
export async function deleteCredential(
  ref: string,
): Promise<{ ok: boolean; removed: boolean }> {
  const res = await request<{ ok?: boolean; removed?: boolean }>(
    `/credentials/${encodeURIComponent(ref)}`,
    { method: 'DELETE' },
  )
  return {
    ok: res?.ok !== false,
    removed: Boolean(res?.removed ?? true),
  }
}

// ---------------------------------------------------------------------------
// MCP servers
// ---------------------------------------------------------------------------

/** List configured MCP connectors. */
export async function listMcpServers(signal?: AbortSignal, plugins = false): Promise<McpServerConfig[]> {
  const res = await request<McpServerConfig[] | { servers?: McpServerConfig[] }>(
    '/mcp/servers',
    { signal },
  )
  return (Array.isArray(res) ? res : res?.servers ?? []).filter(s => Boolean(s.pluginId) === plugins)
}

/** Create or update one MCP server configuration. */
export async function upsertMcpServer(server: McpServerConfig): Promise<McpServerConfig> {
  const res = await request<McpServerConfig | { server?: McpServerConfig }>('/mcp/servers', {
    method: 'POST',
    body: server,
  })
  if (res && typeof res === 'object' && 'server' in res && res.server) {
    return res.server
  }
  return (res as McpServerConfig) ?? server
}

/** Delete one configured MCP server by ID. */
export async function deleteMcpServer(id: string): Promise<{ ok: boolean }> {
  const res = await request<{ ok?: boolean }>(`/mcp/servers/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  })
  return { ok: res?.ok !== false }
}

/** Probe connectivity and list advertised tools for one MCP server. */
export async function testMcpServer(id: string): Promise<McpTestResult> {
  const res = await request<Record<string, unknown>>(
    `/mcp/servers/${encodeURIComponent(id)}/test`,
    { method: 'POST' },
  )
  const rawTools = Array.isArray(res?.tools) ? res.tools : undefined
  const tools: McpToolSummary[] | undefined = rawTools?.map((item) =>
    typeof item === 'string'
      ? { name: item }
      : {
          name: typeof (item as Record<string, unknown>)?.name === 'string'
            ? String((item as Record<string, unknown>).name)
            : String(item),
          description:
            typeof (item as Record<string, unknown>)?.description === 'string'
              ? String((item as Record<string, unknown>).description)
              : undefined,
        },
  )
  return {
    ok: Boolean(res?.ok),
    id: typeof res?.id === 'string' ? res.id : id,
    latencyMs: typeof res?.latencyMs === 'number' ? res.latencyMs : undefined,
    tools,
    error: typeof res?.error === 'string' ? res.error : undefined,
    message: typeof res?.message === 'string' ? res.message : undefined,
  }
}

// ---------------------------------------------------------------------------
// Skills, agent presets, and session search
// ---------------------------------------------------------------------------

/** List discovered SKILL.md entries for the optional workspace directory. */
export async function listSkills(
  cwd?: string,
  signal?: AbortSignal,
): Promise<SkillRecord[]> {
  const query = cwd && cwd.trim() !== '' ? `?cwd=${encodeURIComponent(cwd.trim())}` : ''
  const res = await request<SkillRecord[] | { skills?: SkillRecord[] }>(`/skills${query}`, {
    signal,
  })
  if (Array.isArray(res)) return res
  return res?.skills ?? []
}

/** List built-in and registered agent presets. */
export async function listPresets(signal?: AbortSignal): Promise<AgentPresetRecord[]> {
  const res = await request<AgentPresetRecord[] | { presets?: AgentPresetRecord[] }>('/presets', {
    signal,
  })
  if (Array.isArray(res)) return res
  return res?.presets ?? []
}

/** Full-text search across durable sessions. */
export async function searchSessions(
  q: string,
  signal?: AbortSignal,
): Promise<SessionSearchHit[]> {
  const trimmed = q.trim()
  if (trimmed === '') return []
  const res = await request<
    | SessionSearchHit[]
    | { sessions?: SessionSearchHit[]; results?: SessionSearchHit[]; hits?: SessionSearchHit[] }
  >(`/sessions/search?q=${encodeURIComponent(trimmed)}`, { signal })
  if (Array.isArray(res)) return res
  return res?.sessions ?? res?.results ?? res?.hits ?? []
}

// ---------------------------------------------------------------------------
// Global automation schedules
// ---------------------------------------------------------------------------

/** List all automation schedules across sessions, optionally filtered by status. */
export async function listSchedules(
  status?: 'all' | 'active' | 'paused' | 'ended' | 'completed',
  signal?: AbortSignal,
): Promise<ScheduleRecord[]> {
  const query = status && status !== 'all' ? `?status=${encodeURIComponent(status)}` : ''
  const res = await request<{ schedules?: ScheduleRecord[] }>(`/schedules${query}`, { signal })
  return Array.isArray(res?.schedules) ? res.schedules : []
}

/** Create a global automation schedule. */
export async function createSchedule(input: CreateScheduleInput): Promise<ScheduleRecord> {
  const res = await request<{ schedule: ScheduleRecord }>('/schedules', {
    method: 'POST',
    body: input,
  })
  return res.schedule
}

/** Update an existing automation schedule (metadata, trigger, or pause/resume status). */
export async function updateSchedule(
  id: string,
  input: UpdateScheduleInput,
): Promise<ScheduleRecord> {
  const res = await request<{ schedule: ScheduleRecord }>(
    `/schedules/${encodeURIComponent(id)}`,
    {
      method: 'PATCH',
      body: input,
    },
  )
  return res.schedule
}

export async function runScheduleNow(id: string): Promise<ScheduleRecord> {
  const res = await request<{ schedule: ScheduleRecord }>(
    `/schedules/${encodeURIComponent(id)}/run`, { method: 'POST' },
  )
  return res.schedule
}

export function listScheduleDeliveries(
  id: string,
  before: number | null,
  signal?: AbortSignal,
): Promise<ScheduleDeliveryPage> {
  const query = before === null ? '' : `?before=${before}`
  return request<ScheduleDeliveryPage>(
    `/schedules/${encodeURIComponent(id)}/deliveries${query}`, { signal },
  )
}

/** Delete one automation schedule by id. */
export async function deleteSchedule(id: string): Promise<void> {
  await request<unknown>(`/schedules/${encodeURIComponent(id)}`, { method: 'DELETE' })
}

/** Remove all completed/ended automation schedules. */
export async function clearEndedSchedules(): Promise<number> {
  const res = await request<{ removed?: number }>('/schedules/clear-ended', { method: 'POST' })
  return typeof res?.removed === 'number' ? res.removed : 0
}

// ---------------------------------------------------------------------------
// Built-in Plugins Inventory (Settings -> 内置插件)
// ---------------------------------------------------------------------------

export interface BuiltinPluginPreset {
  id: string
  name: string
  isDefault: boolean
  description?: string
}

export interface BuiltinPluginItem {
  id: string
  name: string
  description: string
  presets?: string[]
  status: 'active' | 'disabled' | 'error'
  tools?: string[]
  config?: Record<string, unknown>
}

export interface BuiltinPluginsPayload {
  defaultPresetId: string
  presets: BuiltinPluginPreset[]
  sessionPlugins: BuiltinPluginItem[]
  hostPlugins: BuiltinPluginItem[]
}

/** Fetch the built-in session and host plugins inventory for Settings -> 内置插件. */
export async function listBuiltinPlugins(signal?: AbortSignal): Promise<BuiltinPluginsPayload> {
  return await request<BuiltinPluginsPayload>('/plugins/builtin', { signal })
}

export interface BuiltinConfig {
  subagent: { maxDepth: number; maxParallel: number; defaultModel: string; allowModelChoice: boolean }
  webSearch: { searchProvider: string; fetchProvider: string; searchMaxResults: number; fetchTimeoutMs: number }
  agentLoop: { maxSteps: number | null | ''; maxParallelTools: number; autoCompact: boolean }
  terminal: { timeoutMs: number; maxOutputBytes: number }
}

interface WebProvider { id: string; label: string; description: string }

export function builtinConfig(patch?: { [K in keyof BuiltinConfig]?: Partial<BuiltinConfig[K]> }) {
  return request<{
    config: BuiltinConfig
    webProviders: { search: WebProvider[]; fetch: WebProvider[] }
  }>('/plugins/builtin/config', patch ? { method: 'PUT', body: patch } : {})
}
