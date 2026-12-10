/**
 * Typed REST client for the adapted `dsh-context` (v0.81.0) plugin.
 */
import { API_BASE, ApiError, TransportError } from './http'

export type ContextOverviewRange = 'today' | '7d' | '30d' | 'all'

export interface ContextPluginConfig {
  enabled: boolean
  defaultOverviewRange: ContextOverviewRange
  promptPrefix: string
  promptSuffix: string
}

export interface ContextPluginConfigResponse {
  config: ContextPluginConfig
  version: string
}

export interface ContextCategorySlice {
  id: string
  label: string
  tokens: number
  ratio: number
  color: string
}

export interface ContextDailyUsagePoint {
  date: string
  tokens: number
  inputTokens: number
  outputTokens: number
  costUsd: number
  costCny?: number
  sessions: number
}

export interface ContextHeatmapCell {
  date: string
  tokens: number
  sessions: number
  level: 0 | 1 | 2 | 3 | 4
  sessionLevel?: 0 | 1 | 2 | 3 | 4
  future?: boolean
}

export interface ContextTimingSlice {
  id: string
  label: string
  ms: number
  calls: number
  ratio: number
  color: string
}

export interface ContextTopToolItem {
  name: string
  count: number
  lastUsedAt: number
  sessionIds: string[]
}

export interface ContextTopCommandItem {
  program: string
  count: number
  lastUsedAt: number
  sessionIds: string[]
}

export interface ContextTopSkillItem {
  name: string
  count: number
  lastUsedAt: number
  sessionIds: string[]
}

export interface ContextOverviewSessionCard {
  id: string
  title: string
  cwd: string
  workspaceName?: string
  archived?: boolean
  createdAt?: number
  lastMessage?: string
  model: string
  updatedAt: number
  turns: number
  steps: number
  billedTokens: number
  contextTokens: number
  contextLimit: number
  occupancyPct: number
  cacheHitRate: number
  estimatedCostUsd: number
  estimatedCostCny?: number
  categories: ContextCategorySlice[]
  activeDates: string[]
  toolsUsed: string[]
  commandsUsed: string[]
  skillsUsed: string[]
}

export interface ContextOverviewPayload {
  plugin: { name: string; version: string }
  range: ContextOverviewRange
  dateRange?: { start: string; end: string }
  generatedAt: number
  kpi: {
    sessionCount: number
    archivedCount?: number
    billedTokens: number
    inputTokens: number
    outputTokens: number
    cacheReadTokens: number
    cacheHitRate: number
    estimatedCostUsd: number
    estimatedCostCny?: number
    pricedSessionCount?: number
    turns: number
    modelCalls?: number
    toolCalls: number
    toolDurationMs?: number
    activeDurationMs: number
    outputSpeedTokPerSec?: number
  }
  timing?: {
    totalMs: number
    outputSpeedTokPerSec: number
    slices: ContextTimingSlice[]
  }
  dailyUsage: ContextDailyUsagePoint[]
  heatmap: ContextHeatmapCell[]
  composition: ContextCategorySlice[]
  topTools: ContextTopToolItem[]
  topCommands: ContextTopCommandItem[]
  topSkills: ContextTopSkillItem[]
  sessions: ContextOverviewSessionCard[]
}

export interface ContextTrendStep {
  stepIndex: number
  turn: number
  step: number
  time: number
  totalTokens: number
  deltaTokens: number
  actualPrompt: number
  actualOutput: number
  actualCache: number
  compacted: boolean
  categories: {
    systemPrompt: number
    toolDefinitions: number
    userMessages: number
    injectedContext: number
    assistant: number
    toolResults: number
  }
  brief: {
    user: string
    input: string
    response: string
  }
}

export interface ContextBrowserSystemItem {
  id: string
  seq: number
  title: string
  tokens: number
  content: string
}

export interface ContextBrowserToolDefItem {
  id: string
  name: string
  source: string
  tokens: number
  schemaJson: string
}

export interface ContextBrowserUserItem {
  id: string
  seq: number
  turn: number
  time: number
  tokens: number
  preview: string
  content: string
}

export interface ContextBrowserInjectedItem {
  id: string
  seq: number
  source: string
  tokens: number
  content: string
}

export interface ContextBrowserAssistantItem {
  id: string
  seq: number
  turn: number
  step: number
  time: number
  tokens: number
  hasThinking: boolean
  hasTools: boolean
  hasAnswer: boolean
  reasoning: string
  answer: string
  toolCalls: string[]
}

export interface ContextBrowserToolResultItem {
  id: string
  seq: number
  turn: number
  step: number
  toolName: string
  callId: string
  ok: boolean
  tokens: number
  args: Record<string, unknown>
  output: string
  lines: number
}

export interface ContextEventLogItem {
  seq: number
  kind: 'inject' | 'compact' | 'prune' | 'switch' | 'mode'
  label: string
  detail: string
  deltaTokens: number
  turn: number
  step: number
  time: number
}

export interface ContextFileActivityItem {
  path: string
  readCount: number
  writeCount: number
  searchCount: number
  imageCount: number
  addedLines: number
  removedLines: number
  ops: Array<{ seq: number; kind: string; tool: string; step: number; turn: number }>
}

export interface ContextCommandRunItem {
  seq: number
  turn: number
  step: number
  command: string
  program: string
  exitCode: number
  ok: boolean
  durationMs: number
  outputLines: number
  time: number
}

export interface SessionContextDetailPayload {
  plugin: { name: string; version: string }
  session: {
    id: string
    title: string
    cwd: string
    model: string
    provider: string
    contextLimit: number
    occupancyPct: number
  }
  stats: {
    turns: number
    steps: number
    userInputs: number
    toolCalls: number
    billedTokens: number
    inputTokens: number
    outputTokens: number
    cacheReadTokens: number
    cacheHitRate: number
    estimatedCostUsd: number
  }
  timing: {
    totalMs: number
    modelMs: number
    toolMs: number
    overheadMs: number
  }
  currentContext: {
    totalTokens: number
    contextLimit: number
    reserveTokens: number
    occupancyPct: number
    categories: ContextCategorySlice[]
  }
  trend: ContextTrendStep[]
  browser: {
    systemPrompt: ContextBrowserSystemItem[]
    toolDefinitions: ContextBrowserToolDefItem[]
    userMessages: ContextBrowserUserItem[]
    injectedContext: ContextBrowserInjectedItem[]
    assistantMessages: ContextBrowserAssistantItem[]
    toolResults: ContextBrowserToolResultItem[]
  }
  events: ContextEventLogItem[]
  fileActivity: ContextFileActivityItem[]
  commands: {
    total: number
    okCount: number
    failedCount: number
    topPrograms: Array<{ program: string; count: number }>
    runs: ContextCommandRunItem[]
  }
  fleet: {
    current: {
      id: string
      title: string
      role: string
      model: string
      steps: number
      contextTokens: number
      occupancyPct: number
      estimatedCostUsd: number
    }
    subagents: Array<Record<string, unknown>>
    tasks: Array<Record<string, unknown>>
    totals?: {
      totalTokens: number
      subagentTokens: number
      estimatedCostUsd: number
      subagentCostUsd: number
    }
  }
}

async function req<T>(path: string, init: RequestInit = {}): Promise<T> {
  let response: Response
  try {
    response = await fetch(`${API_BASE}${path}`, {
      ...init,
      headers: {
        ...(init.body ? { 'content-type': 'application/json' } : {}),
        ...(init.headers ?? {}),
      },
    })
  } catch (error) {
    throw new TransportError(`请求 ${path} 失败`, error)
  }
  const text = await response.text()
  let payload: unknown = null
  if (text) {
    try {
      payload = JSON.parse(text)
    } catch {
      payload = { detail: text }
    }
  }
  if (!response.ok) {
    const errObj =
      payload && typeof payload === 'object' && 'error' in payload
        ? (payload as { error?: { code?: string; message?: string } }).error
        : undefined
    throw new ApiError(
      errObj?.code ?? `HTTP_${response.status}`,
      errObj?.message ?? response.statusText,
      response.status,
    )
  }
  return payload as T
}

export function getContextPluginConfig(): Promise<ContextPluginConfigResponse> {
  return req<ContextPluginConfigResponse>('/plugins/dsh-context/config')
}

export function updateContextPluginConfig(
  patch: Partial<ContextPluginConfig>,
): Promise<ContextPluginConfigResponse> {
  return req<ContextPluginConfigResponse>('/plugins/dsh-context/config', {
    method: 'PUT',
    body: JSON.stringify(patch),
  })
}

export function getContextOverview(range: ContextOverviewRange = '7d'): Promise<ContextOverviewPayload> {
  return req<ContextOverviewPayload>(`/plugins/dsh-context/overview?range=${encodeURIComponent(range)}`)
}

export function getSessionContextDetail(sessionId: string): Promise<SessionContextDetailPayload> {
  return req<SessionContextDetailPayload>(
    `/plugins/dsh-context/sessions/${encodeURIComponent(sessionId)}`,
  )
}
