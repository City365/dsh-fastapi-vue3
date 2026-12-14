/**
 * The session store: snapshot loading, event merge, stream chunks, status.
 *
 * Mirrors the React client's object layer (`client/connection` + the session
 * controller) inside one Pinia store. Rendering reads `turns`/`messages`;
 * mutations go through the actions below and never touch API modules directly.
 */
import { defineStore } from 'pinia'
import { computed, reactive, ref, shallowRef } from 'vue'
import { SessionConnection, type ConnectionDetail, type ConnectionState } from '@/api/connection'
import {
  ApiError,
  compactSession,
  createSession,
  deleteSession,
  exportSessionJsonl,
  forkSession,
  getContextReport,
  getEvents,
  getEventsBefore,
  getSnapshot,
  getUsageReport,
  interruptSession,
  listSessions,
  postMessage,
  renameSession,
  updateSessionModel,
} from '@/api/http'
import {
  asRecord,
  type AssistantMessageData,
  type CompactionPruneData,
  type CompactionSummaryData,
  type ContextReport,
  type DeveloperMessageData,
  type Message,
  type SessionEvent,
  type SessionHeader,
  type SessionModelRef,
  type SessionStatus,
  type SessionSummary,
  type Snapshot,
  type SystemMessageData,
  type TokenUsage,
  type ToolCallData,
  type ToolResultData,
  type TurnEndReason,
  type TurnStartData,
  type UsageReport,
  type UserMessage,
  textOf,
} from '@/api/types'
import { useCatalogStore } from './catalog'
import { useInteractionStore } from './interaction'
import { useSettingsStore } from './settings'

/** One preparing tool call streamed before `assistant/message` settles. */
export interface LiveToolCall {
  index: number
  id: string
  name: string
  arguments: string
}

/** Live assistant output that has not been committed to the durable log. */
export interface LiveStream {
  active: boolean
  ended: boolean
  text: string
  reasoning: string
  toolCalls: LiveToolCall[]
  startedAt: number
}

/**
 * Facts a compacted-turn card needs, read from the newest `compaction/summary`.
 *
 * `shadowed` is the token price of the region the transaction replaced and
 * `summaryTokens` is the documented char/4 estimate of the summary text, since
 * the event carries no measured summary price.
 */
export interface CompactionFacts {
  compactionId: string
  shadowedMessages: number
  shadowedTokens: number
  summaryTokens: number
  model: string
  provider: string
  summary: string
}

/** Latest per-turn usage row, kept for the compaction action's optimistic hint. */
export interface CompactState {
  busy: boolean
  error: string | null
  lastCompactionId: string | null
}

/** One turn's worth of flow rows, as `ChatFlow.vue` renders them. */
export interface TurnGroup {
  /** Backend turn number, 1-based; `0` for the pre-turn context group. */
  turn: number
  /** seq of `turn/start`, or the first event when the turn opened before this window. */
  anchorSeq: number
  startTime: number
  endTime: number | null
  endReason: TurnEndReason | null
  /** True for rows logged before the first `turn/start` (leading context). */
  preamble: boolean
  events: SessionEvent[]
}

/** `turn/end` reasons that deserve a visible row under the turn. */
export function isFailureReason(reason: TurnEndReason | null): boolean {
  if (reason === null) return false
  return reason.kind === 'error' || reason.kind === 'aborted' || reason.kind === 'interrupted'
}

export const useSessionStore = defineStore('session', () => {
  const sessions = ref<SessionSummary[]>([])
  const sessionsLoading = ref(false)
  const sessionsError = ref<string | null>(null)
  const draftPrompt = ref('')
  const draftPreset = ref('standard')
  const draftCwd = ref<string | null>(null)
  const draftSeq = ref(0)

  const sessionId = ref<string | null>(null)
  const snapshot = shallowRef<Snapshot | null>(null)
  const header = ref<SessionHeader | null>(null)
  const events = ref<SessionEvent[]>([])
  const messages = ref<Message[]>([])
  const status = ref<SessionStatus>({ turn: 0, step: 0, state: 'idle' })
  const sessionModel = ref<SessionModelRef>({ provider: 'deepseek', model: 'deepseek-chat' })

  const loading = ref(false)
  const loadError = ref<string | null>(null)
  const connectionState = ref<ConnectionState>('idle')
  const connectionDetail = ref<ConnectionDetail | null>(null)
  const hasMoreEvents = ref(false)
  const loadingOlderEvents = ref(false)
  const oldestSeq = ref<number | null>(null)
  const projections = shallowRef<Record<string, unknown>>({})

  /** Optimistic bubble shown between the submit click and the `user/message` echo. */
  const queuedMessages = shallowRef<UserMessage[]>([])
  const pendingUser = shallowRef<{ text: string; time: number } | null>(null)
  const sending = ref(false)
  const sendError = ref<string | null>(null)

  const live = reactive<LiveStream>({
    active: false,
    ended: false,
    text: '',
    reasoning: '',
    toolCalls: [],
    startedAt: 0,
  })

  /** Measured context pressure (`GET /context`); `null` while unloaded or unsupported. */
  const context = shallowRef<ContextReport | null>(null)
  const contextError = ref<string | null>(null)
  /** Session usage accounting (`GET /usage`). */
  const usageReport = shallowRef<UsageReport | null>(null)
  const usageError = ref<string | null>(null)
  const compact = reactive<CompactState>({ busy: false, error: null, lastCompactionId: null })

  let openRequestSeq = 0
  let resyncInFlight = false
  let resyncPending = false
  let connection: SessionConnection | null = null
  let liveClearTimer: ReturnType<typeof setTimeout> | null = null
  /** Message identities already merged, so a reconnect replay never duplicates rows. */
  let seenMessages = new Set<string>()
  /** Log seq that produced each merged message, for `surfaceOp: replace`. */
  let messageSeqById = new Map<string, number>()

  const currentSummary = computed(() => sessions.value.find((entry) => entry.id === sessionId.value) ?? null)
  const running = computed(() => status.value.state === 'running')
  const connected = computed(() => connectionState.value === 'open')
  const title = computed(() => header.value?.title ?? currentSummary.value?.title ?? '新会话')
  const cwd = computed(() => header.value?.cwd ?? currentSummary.value?.cwd ?? null)
  const lastSeq = computed(() => (events.value.length === 0 ? -1 : events.value[events.value.length - 1]!.seq))

  /** Turns that carry lifecycle rows, excluding the pre-turn context group. */
  const turnCount = computed(() => turns.value.filter((group) => !group.preamble).length)

  /**
   * Distinct `(turn, step)` pairs actually opened by `step/start`.
   *
   * `status.step` only names the live step, so a settled session reads as
   * `0 步`; counting the unique pairs per turn is the real figure.
   */
  const stepCount = computed(() => {
    const seen = new Set<string>()
    for (const group of turns.value) {
      if (group.preamble) continue
      for (const event of group.events) {
        if (event.type !== 'step/start') continue
        const step = asRecord(event.data).step
        seen.add(`${group.turn}:${typeof step === 'number' ? step : '?'}`)
      }
    }
    return seen.size
  })

  /** Total `usage` reported by committed assistant messages. */
  const usage = computed<TokenUsage>(() => {
    const total: TokenUsage = { inputTokens: 0, outputTokens: 0, cacheReadTokens: 0 }
    for (const event of events.value) {
      if (event.type !== 'assistant/message') continue
      const data = event.data as unknown as AssistantMessageData
      const usage = data.usage
      if (!usage) continue
      total.inputTokens = (total.inputTokens ?? 0) + (usage.inputTokens ?? 0)
      total.outputTokens = (total.outputTokens ?? 0) + (usage.outputTokens ?? 0)
      total.cacheReadTokens = (total.cacheReadTokens ?? 0) + (usage.cacheReadTokens ?? 0)
    }
    // Billed prompt tokens include cache reads; `total` must not hide them.
    total.totalTokens = (total.inputTokens ?? 0) + (total.cacheReadTokens ?? 0) + (total.outputTokens ?? 0)
    return total
  })

  /** Session-scoped token totals: uncached input, cache reads, output, and sum. */
  const usageTotals = computed(() => {
    const value = usage.value
    const input = value.inputTokens ?? 0
    const cache = value.cacheReadTokens ?? 0
    const output = value.outputTokens ?? 0
    const total = value.totalTokens ?? input + cache + output
    return { input, cache, output, total }
  })

  // -------------------------------------------------------------------------
  // Compaction facts (four non-surface events, docs/05 §2.1)
  // -------------------------------------------------------------------------

  /**
   * One entry per `compaction/summary`, keyed by `compactionId`.
   *
   * A checkpoint message names its transaction through
   * `source.compactionId`, so this map is what its card reads.
   */
  const compactionFactsById = computed(() => {
    const map = new Map<string, CompactionFacts>()
    for (const event of events.value) {
      if (event.type !== 'compaction/summary') continue
      const data = event.data as unknown as CompactionSummaryData
      const compactionId = typeof data.compactionId === 'string' ? data.compactionId : ''
      if (compactionId === '') continue
      const summaryText = textOf(data.summary)
      map.set(compactionId, {
        compactionId,
        shadowedMessages: Array.isArray(data.shadowedSeqs) ? data.shadowedSeqs.length : 0,
        shadowedTokens: typeof data.shadowedTokenCount === 'number' ? data.shadowedTokenCount : 0,
        // The event carries no measured summary price; docs/05 §5 fixes char/4.
        summaryTokens: Math.ceil(summaryText.length / 4),
        model: typeof data.model === 'string' ? data.model : '',
        provider: typeof data.provider === 'string' ? data.provider : '',
        summary: summaryText,
      })
    }
    return map
  })

  /** Compaction accounting: the usage report wins, events are the fallback. */
  const compactionTotals = computed(() => {
    const report = usageReport.value?.compaction
    if (report) return report
    let count = 0
    let shadowed = 0
    let summaryTokens = 0
    for (const facts of compactionFactsById.value.values()) {
      count += 1
      shadowed += facts.shadowedTokens
      summaryTokens += facts.summaryTokens
    }
    for (const event of events.value) {
      if (event.type !== 'compaction/prune') continue
      const data = event.data as unknown as CompactionPruneData
      if (typeof data.shadowedTokenCount === 'number') shadowed += data.shadowedTokenCount
    }
    return { count, shadowedTokens: shadowed, summaryTokens, savedTokens: Math.max(0, shadowed - summaryTokens) }
  })

  /** Context pressure as a 0–1 share, or `null` when the report has no capacity. */
  const contextPressureRatio = computed<number | null>(() => {
    const report = context.value
    const pressure = report?.pressureTokens
    const window = report?.contextWindow
    if (typeof pressure !== 'number' || typeof window !== 'number' || window <= 0) return null
    return Math.min(1, Math.max(0, pressure / window))
  })

  /** Threshold share that turns the pressure bar into a warning. */
  const contextThresholdRatio = computed<number>(() => {
    const report = context.value
    const threshold = report?.thresholdTokens
    const window = report?.contextWindow
    if (typeof threshold === 'number' && typeof window === 'number' && window > 0) return threshold / window
    return 0.8
  })

  async function loadContext(): Promise<void> {
    const id = sessionId.value
    if (id === null) return
    try {
      context.value = await getContextReport(id)
      contextError.value = null
    } catch (cause) {
      context.value = null
      contextError.value = cause instanceof Error ? cause.message : String(cause)
    }
  }

  async function loadUsage(): Promise<void> {
    const id = sessionId.value
    if (id === null) return
    try {
      usageReport.value = await getUsageReport(id)
      usageError.value = null
    } catch (cause) {
      usageReport.value = null
      usageError.value = cause instanceof Error ? cause.message : String(cause)
    }
  }

  /** Refresh both reports; safe to call while the backend still lacks them. */
  async function refreshInsights(): Promise<void> {
    await Promise.all([loadContext(), loadUsage()])
  }

  let insightsTimer: ReturnType<typeof setTimeout> | null = null

  /** Debounced `refreshInsights()` for event bursts (a compaction writes four). */
  function refreshInsightsSoon(): void {
    if (insightsTimer !== null) return
    insightsTimer = setTimeout(() => {
      insightsTimer = null
      void refreshInsights()
    }, 400)
  }

  /** Manual compaction; a 409 `busy` answer becomes a readable hint. */
  async function compactNow(): Promise<boolean> {
    const id = sessionId.value
    if (id === null || compact.busy) return false
    compact.busy = true
    compact.error = null
    try {
      const result = await compactSession(id)
      compact.lastCompactionId = typeof result.compactionId === 'string' ? result.compactionId : null
      await refreshInsights()
      await refreshSessions()
      return true
    } catch (cause) {
      if (cause instanceof ApiError && cause.code === 'busy') {
        compact.error = '会话正在运行，压缩不可用'
      } else {
        compact.error = cause instanceof Error ? cause.message : String(cause)
      }
      return false
    } finally {
      compact.busy = false
    }
  }

  /** Wall time from the first event to the last one, in milliseconds. */
  const elapsedMs = computed(() => {
    if (events.value.length === 0) return 0
    const first = events.value[0]!.time
    const last = events.value[events.value.length - 1]!.time
    return Math.max(0, last - first)
  })

  /**
   * Events grouped per turn, preserving log order inside each group.
   *
   * The backend numbers turns from 1 and opens a first `system/message` before
   * any `turn/start` (turn 0), so rows that arrive ahead of the first
   * `turn/start` form a `preamble` group: it renders as leading context, not as
   * a numbered turn, and the rail ignores it.
   */
  const turns = computed<TurnGroup[]>(() => {
    const groups: TurnGroup[] = []
    let current: TurnGroup | null = null
    for (const event of events.value) {
      const record = asRecord(event.data)
      const turnNumber = typeof record.turn === 'number' ? record.turn : null
      if (event.type === 'turn/start') {
        const turn = (event.data as unknown as TurnStartData).turn
        current = {
          turn,
          anchorSeq: event.seq,
          startTime: event.time,
          endTime: null,
          endReason: null,
          preamble: false,
          events: [event],
        }
        groups.push(current)
        continue
      }
      if (current === null || (turnNumber !== null && turnNumber !== current.turn)) {
        if (turnNumber === null && current !== null) {
          current.events.push(event)
          continue
        }
        current = {
          turn: turnNumber ?? 0,
          anchorSeq: event.seq,
          startTime: event.time,
          endTime: null,
          endReason: null,
          // A group opened by an event other than `turn/start` carries no turn
          // header of its own: the log opened before the loop claimed input.
          preamble: turnNumber === null || turnNumber === 0,
          events: [event],
        }
        groups.push(current)
        continue
      }
      current.events.push(event)
      if (event.type === 'turn/end') {
        const reason = (record.reason as TurnEndReason | undefined) ?? null
        current.endTime = event.time
        current.endReason = reason
      }
    }
    return groups
  })

  // -------------------------------------------------------------------------
  // Session list
  // -------------------------------------------------------------------------

  const hasMoreSessions = ref(false)
  const pageSize = 50
  let requestedCount = pageSize
  let sessionListRequest = 0

  async function refreshSessions(): Promise<void> {
    const requestId = ++sessionListRequest
    sessionsLoading.value = true
    sessionsError.value = null
    try {
      // Rebuild the loaded prefix so inserts and deletes cannot shift page boundaries.
      const rows = new Map<string, SessionSummary>()
      let offset = 0
      while (offset <= requestedCount) {
        const limit = Math.min(200, requestedCount + 1 - offset)
        const page = await listSessions({ limit, offset })
        if (requestId !== sessionListRequest) return
        for (const row of page) rows.set(row.id, row)
        offset += page.length
        if (page.length < limit) break
      }
      hasMoreSessions.value = rows.size > requestedCount
      sessions.value = Array.from(rows.values()).slice(0, requestedCount)
    } catch (cause) {
      if (requestId === sessionListRequest) {
        sessionsError.value = cause instanceof Error ? cause.message : String(cause)
      }
    } finally {
      if (requestId === sessionListRequest) sessionsLoading.value = false
    }
  }

  async function loadMoreSessions(): Promise<void> {
    if (sessionsLoading.value || !hasMoreSessions.value) return
    requestedCount = sessions.value.length + pageSize
    await refreshSessions()
  }

  let sessionsRefreshTimer: ReturnType<typeof setTimeout> | null = null

  /**
   * Re-read the session list shortly after an event that can change a title.
   *
   * The backend writes `header.title` from the first human message, so the list
   * row (and the sidebar) only learns the generated title after that append;
   * debouncing keeps a burst of events to one request.
   */
  function refreshSessionsSoon(): void {
    if (sessionsRefreshTimer !== null) return
    sessionsRefreshTimer = setTimeout(() => {
      sessionsRefreshTimer = null
      void refreshSessions()
    }, 700)
  }

  /** Create a session with the current settings' route and optional workspace cwd, then open it. */
  async function createNewSession(targetCwd?: string): Promise<string | null> {
    const catalog = useCatalogStore()
    const settings = useSettingsStore()
    await catalog.load()
    try {
      const created = await createSession({
        cwd: targetCwd && targetCwd.trim() !== '' ? targetCwd : undefined,
        provider: settings.provider || catalog.defaultProvider,
        model: settings.model || catalog.defaultModel,
        reasoningEffort: settings.reasoningEffort ?? undefined,
        agentPreset: draftPreset.value || 'standard',
      })
      const interaction = useInteractionStore()
      const draftPerm = interaction.permissionBySession['__draft__']
      const draftTeam = interaction.teamModeBySession['__draft__']
      const syncTasks: Promise<unknown>[] = []
      if (draftPerm && draftPerm !== 'workspace-write') {
        syncTasks.push(interaction.setPermission(created.header.id, draftPerm).catch(() => undefined))
      }
      if (draftTeam === true) {
        syncTasks.push(interaction.setTeamMode(created.header.id, true).catch(() => undefined))
      }
      interaction.moveDraftAttachments('__draft__', created.header.id)
      if (syncTasks.length > 0) {
        await Promise.all(syncTasks)
      }
      await refreshSessions()
      await openSession(created.header.id)
      return created.header.id
    } catch (cause) {
      sessionsError.value = cause instanceof Error ? cause.message : String(cause)
      return null
    }
  }

  /** Fork one session (defaults to the active session) and switch to the new branch. */
  async function forkCurrentSession(
    opts: { upToTurn?: number; upToSeq?: number; title?: string; sourceSessionId?: string } = {},
  ): Promise<string | null> {
    const id = opts.sourceSessionId ?? sessionId.value
    if (id === null) return null
    try {
      const forked = await forkSession(id, {
        upToTurn: opts.upToTurn,
        upToSeq: opts.upToSeq,
        title: opts.title,
      })
      await refreshSessions()
      await openSession(forked.header.id)
      return forked.header.id
    } catch (cause) {
      sendError.value = cause instanceof Error ? cause.message : String(cause)
      return null
    }
  }

  /** Load older events strictly before `oldestSeq` for long paginated sessions. */
  async function loadOlderEvents(limit = 100): Promise<number> {
    const id = sessionId.value
    const cursor = oldestSeq.value
    if (id === null || cursor === null || !hasMoreEvents.value || loadingOlderEvents.value) return 0
    loadingOlderEvents.value = true
    try {
      const page = await getEventsBefore(id, cursor, limit)
      const existingSeqs = new Set(events.value.map((e) => e.seq))
      const fresh = page.events.filter((e) => !existingSeqs.has(e.seq))
      if (fresh.length > 0) {
        events.value = [...fresh, ...events.value].sort((a, b) => a.seq - b.seq)
        oldestSeq.value = events.value[0]?.seq ?? cursor
      }
      hasMoreEvents.value = page.hasMore
      return fresh.length
    } catch (cause) {
      loadError.value = cause instanceof Error ? cause.message : String(cause)
      return 0
    } finally {
      loadingOlderEvents.value = false
    }
  }

  /** Rename one session, then keep the header and the sidebar row in step. */
  async function renameSessionById(id: string, rawTitle: string): Promise<boolean> {
    const next = rawTitle.trim()
    if (next === '') return false
    try {
      const title = await renameSession(id, next)
      sessions.value = sessions.value.map((entry) => (entry.id === id ? { ...entry, title } : entry))
      if (header.value !== null && header.value.id === id) {
        header.value = { ...header.value, title }
      }
      void refreshSessions()
      return true
    } catch (cause) {
      sessionsError.value = cause instanceof Error ? cause.message : String(cause)
      return false
    }
  }

  /** Export one session by id (the sidebar action, not just the open one). */
  async function exportSessionById(id: string): Promise<boolean> {
    try {
      const { filename, text } = await exportSessionJsonl(id)
      const blob = new Blob([text], { type: 'application/jsonl' })
      const url = URL.createObjectURL(blob)
      const anchor = document.createElement('a')
      anchor.href = url
      anchor.download = filename
      anchor.click()
      URL.revokeObjectURL(url)
      return true
    } catch (cause) {
      sessionsError.value = cause instanceof Error ? cause.message : String(cause)
      return false
    }
  }

  async function removeSession(id: string): Promise<void> {
    try {
      await deleteSession(id)
    } catch (cause) {
      sessionsError.value = cause instanceof Error ? cause.message : String(cause)
      return
    }
    sessions.value = sessions.value.filter((entry) => entry.id !== id)
    if (sessionId.value === id) {
      disconnect()
      sessionId.value = null
      snapshot.value = null
      header.value = null
      events.value = []
      messages.value = []
      status.value = { turn: 0, step: 0, state: 'idle' }
    }
  }

  // -------------------------------------------------------------------------
  // Session open / snapshot / events / stream
  // -------------------------------------------------------------------------

  function disconnect(): void {
    openRequestSeq += 1
    resyncInFlight = false
    resyncPending = false
    queuedMessages.value = []
    connection?.close()
    connection = null
    connectionState.value = 'closed'
    connectionDetail.value = null
    clearLiveTimer()
    live.active = false
    live.ended = false
    live.text = ''
    live.reasoning = ''
    live.toolCalls = []
  }

  function eventMessageId(event: SessionEvent): string | null {
    switch (event.type) {
      case 'user/message':
        return typeof (event.data as unknown as UserMessage)?.id === 'string'
          ? (event.data as unknown as UserMessage).id
          : null
      case 'system/message':
        return typeof (event.data as unknown as SystemMessageData)?.message?.id === 'string'
          ? (event.data as unknown as SystemMessageData).message.id
          : null
      case 'developer/message':
        return typeof (event.data as unknown as DeveloperMessageData)?.message?.id === 'string'
          ? (event.data as unknown as DeveloperMessageData).message.id
          : null
      case 'assistant/message':
        return typeof (event.data as unknown as AssistantMessageData)?.message?.id === 'string'
          ? (event.data as unknown as AssistantMessageData).message.id
          : null
      case 'tool/result':
        return typeof (event.data as unknown as ToolResultData)?.message?.id === 'string'
          ? (event.data as unknown as ToolResultData).message.id
          : null
      default:
        return null
    }
  }

  function applySnapshot(next: Snapshot): void {
    snapshot.value = next
    header.value = next.header
    status.value = next.status ?? { turn: 0, step: 0, state: 'idle' }
    sessionModel.value = next.model ?? { provider: 'deepseek', model: 'deepseek-chat' }
    events.value = next.events ?? []
    hasMoreEvents.value = Boolean(next.hasMore)
    oldestSeq.value = typeof next.oldestSeq === 'number' ? next.oldestSeq : (events.value[0]?.seq ?? null)
    projections.value = next.projections ?? {}
    seenMessages = new Set()
    messageSeqById = new Map()
    const projected = next.messages
    if (projected && projected.length > 0) {
      messages.value = projected
      for (const message of projected) seenMessages.add(message.id)
      // Index surviving message seqs from the event log so a live compaction
      // `surfaceOp: replace` can evict replaced rows without reloading.
      for (const event of events.value) {
        const id = eventMessageId(event)
        if (id !== null && seenMessages.has(id)) messageSeqById.set(id, event.seq)
      }
    } else {
      messages.value = []
      for (const event of events.value) mergeEventMessage(event)
    }
  }

  /** Load one session and attach its live stream. */
  async function openSession(id: string): Promise<void> {
    if (sessionId.value !== id) disconnect()
    const requestSeq = ++openRequestSeq
    resyncInFlight = false
    resyncPending = false
    sessionId.value = id
    loading.value = true
    loadError.value = null
    snapshot.value = null
    events.value = []
    messages.value = []
    seenMessages = new Set()
    messageSeqById = new Map()
    pendingUser.value = null
    try {
      const loaded = await getSnapshot(id)
      if (requestSeq !== openRequestSeq || sessionId.value !== id) return
      applySnapshot(loaded)
    } catch (cause) {
      if (requestSeq !== openRequestSeq || sessionId.value !== id) return
      if (cause instanceof ApiError && cause.status === 404) {
        loading.value = false
        startDraftSession()
        return
      }
      loadError.value = cause instanceof Error ? cause.message : String(cause)
      return
    } finally {
      if (requestSeq === openRequestSeq) loading.value = false
    }
    connect()
    void refreshInsights()
  }

  function connect(): void {
    const id = sessionId.value
    if (id === null) return
    connection?.close()
    const activeConnection = new SessionConnection(id, {
      onState(state, detail) {
        if (connection !== activeConnection || sessionId.value !== id) return
        connectionState.value = state
        connectionDetail.value = detail ?? null
      },
      onFrame(frame) {
        if (connection !== activeConnection || sessionId.value !== id) return
        switch (frame.type) {
          case 'snapshot':
            if (frame.payload?.header?.id !== sessionId.value) return
            queuedMessages.value = frame.queuedMessages ?? []
            applySnapshot(frame.payload)
            resetLive()
            for (const chunk of frame.streamPrefix ?? []) applyStreamFrame(chunk)
            return
          case 'event':
            appendEvent(frame.event)
            return
          case 'queue':
            queuedMessages.value = frame.messages
            return
          case 'stream':
            applyStreamFrame(frame.frame)
            return
          case 'status':
            if (frame.status) status.value = frame.status
            return
          case 'interaction':
            if (sessionId.value !== null) {
              void useInteractionStore().loadSessionInteractions(sessionId.value)
            }
            return
          case 'error':
            loadError.value = frame.error?.message ?? '会话流错误'
            return
          default:
            return
        }
      },
    })
    connection = activeConnection
    activeConnection.connect()
  }

  function retryConnection(): void {
    connection?.close()
    connection = null
    connect()
  }

  /**
   * Recover from a sequence-number gap or server resync request without
   * silently continuing over missing durable events.
   */
  async function resyncSessionEvents(forceSnapshot = false): Promise<void> {
    const id = sessionId.value
    if (id === null) return
    const reqSeq = openRequestSeq
    if (resyncInFlight) {
      resyncPending = true
      return
    }
    resyncInFlight = true
    let needSnapshot = forceSnapshot
    try {
      while (true) {
        resyncPending = false
        if (reqSeq !== openRequestSeq || sessionId.value !== id) return
        if (!needSnapshot && events.value.length > 0) {
          const afterSeq = lastSeq.value
          try {
            const missed = await getEvents(id, afterSeq)
            if (reqSeq !== openRequestSeq || sessionId.value !== id) return
            let expected = afterSeq + 1
            let contiguous = missed.length > 0
            for (const item of missed) {
              if (item.seq !== expected) {
                contiguous = false
                break
              }
              expected += 1
            }
            if (contiguous) {
              for (const item of missed) {
                commitEvent(item)
              }
              loadError.value = null
            } else {
              needSnapshot = true
            }
          } catch {
            if (reqSeq !== openRequestSeq || sessionId.value !== id) return
            needSnapshot = true
          }
        }
        if (needSnapshot) {
          needSnapshot = false
          try {
            const fresh = await getSnapshot(id)
            if (reqSeq !== openRequestSeq || sessionId.value !== id) return
            if (fresh.header.id !== id || (fresh.events.at(-1)?.seq ?? -1) < lastSeq.value) return
            applySnapshot(fresh)
            loadError.value = null
          } catch (cause) {
            if (reqSeq !== openRequestSeq || sessionId.value !== id) return
            loadError.value = `事件流发生断号，补拉快照失败：${cause instanceof Error ? cause.message : String(cause)}`
            return
          }
        }
        if (!resyncPending) break
      }
    } finally {
      if (reqSeq === openRequestSeq) {
        resyncInFlight = false
      }
    }
  }

  /** Merge one pushed event into the log and its message projection. */
  function appendEvent(event: SessionEvent): void {
    if (events.value.some((existing) => existing.seq === event.seq)) return
    const expectedSeq = lastSeq.value + 1
    if (events.value.length > 0 && event.seq > expectedSeq) {
      // Never silently skip missing durable events; pull the gap from the backend log.
      void resyncSessionEvents(false)
      return
    }
    if (events.value.length === 0 && event.seq > 0) {
      void resyncSessionEvents(true)
      return
    }
    commitEvent(event)
  }

  function commitEvent(event: SessionEvent): void {
    if (events.value.some((existing) => existing.seq === event.seq)) return
    events.value = [...events.value, event]
    mergeEventMessage(event)
    if (event.type === 'assistant/message' || event.type === 'assistant/attempt') {
      // Settled assistant output replaces the transient live buffer atomically.
      resetLive()
    }
    if (event.type === 'user/message') pendingUser.value = null
    // The title is generated from the first human message, so the list is stale
    // until a short moment after that append; `turn/end` covers the retitling.
    if (event.type === 'user/message' || event.type === 'turn/end') refreshSessionsSoon()
    // Compaction transactions rewrite the surface: the pressure bar and the usage
    // panel are derived from `/context` and `/usage`, so re-read them once settled.
    if (event.type.startsWith('compaction/')) {
      if (event.type === 'compaction/summary' || event.type === 'compaction/prune') refreshInsightsSoon()
      if (event.type === 'compaction/end') refreshSessionsSoon()
    }
    if (event.type === 'turn/end') refreshInsightsSoon()
    if (event.type === 'turn/start') {
      status.value = { ...status.value, state: 'running', turn: (event.data as unknown as TurnStartData).turn }
    }
    if (event.type === 'request/header') {
      const record = asRecord(event.data)
      const headerObj = asRecord(record.header)
      const config = asRecord(headerObj.config)
      const provider = typeof config.provider === 'string' ? config.provider : null
      const model = typeof config.model === 'string' ? config.model : null
      const reasoningEffort = typeof config.reasoningEffort === 'string' ? config.reasoningEffort : undefined
      if (provider !== null || model !== null || reasoningEffort !== undefined) {
        sessionModel.value = {
          provider: provider ?? sessionModel.value.provider,
          model: model ?? sessionModel.value.model,
          ...(reasoningEffort !== undefined ? { reasoningEffort } : {}),
        }
      }
    }
    // `request/context` carries the resolved route for the next request; adopting
    // it keeps the header/model pill truthful when settings changed mid-session.
    if (event.type === 'request/context') {
      const record = asRecord(event.data)
      const provider = typeof record.provider === 'string' ? record.provider : null
      const model = typeof record.model === 'string' ? record.model : null
      if (provider !== null || model !== null) {
        sessionModel.value = {
          provider: provider ?? sessionModel.value.provider,
          model: model ?? sessionModel.value.model,
          ...(sessionModel.value.reasoningEffort !== undefined
            ? { reasoningEffort: sessionModel.value.reasoningEffort }
            : {}),
        }
      }
    }
    if (event.type === 'turn/end') {
      status.value = { ...status.value, state: 'idle' }
      live.ended = true
      scheduleLiveClear()
    }
  }

  function pushMessage(message: Message | null | undefined, seq?: number): void {
    if (!message || typeof message.id !== 'string') return
    if (seenMessages.has(message.id)) return
    seenMessages.add(message.id)
    if (typeof seq === 'number') messageSeqById.set(message.id, seq)
    messages.value = [...messages.value, message]
  }

  /**
   * Apply a `surfaceOp: replace` before the new message is appended.
   *
   * A compaction checkpoint replaces the surface nodes it summarized, so the
   * shadowed messages must leave the rendered transcript; otherwise the reader
   * sees both the summary and the text it replaced.
   */
  function dropReplacedSurface(op: { startSeq: number; endSeq: number }): void {
    const drop = new Set<string>()
    for (const [id, seq] of messageSeqById) {
      if (seq >= op.startSeq && seq <= op.endSeq) drop.add(id)
    }
    if (drop.size === 0) return
    messages.value = messages.value.filter((message) => !drop.has(message.id))
    for (const id of drop) {
      seenMessages.delete(id)
      messageSeqById.delete(id)
    }
  }

  /** Append the surface message an event carries, when it carries one. */
  function mergeEventMessage(event: SessionEvent): void {
    const op = event.surfaceOp
    if (op !== undefined && typeof op === 'object' && op.op === 'replace') {
      dropReplacedSurface({ startSeq: op.startSeq, endSeq: op.endSeq })
    }
    switch (event.type) {
      case 'user/message':
        pushMessage(event.data as unknown as UserMessage, event.seq)
        return
      case 'system/message':
        pushMessage((event.data as unknown as SystemMessageData).message, event.seq)
        return
      case 'developer/message':
        pushMessage((event.data as unknown as DeveloperMessageData).message, event.seq)
        return
      case 'assistant/message':
        pushMessage((event.data as unknown as AssistantMessageData).message, event.seq)
        return
      case 'tool/result':
        pushMessage((event.data as unknown as ToolResultData).message, event.seq)
        return
      default:
        return
    }
  }

  function applyStreamFrame(frame: {
    frame: string
    index?: number
    kind?: string
    text?: string
    id?: string
    name?: string
    argumentsDelta?: string
  }): void {
    switch (frame.frame) {
      case 'start':
        clearLiveTimer()
        live.active = true
        live.ended = false
        live.text = ''
        live.reasoning = ''
        live.toolCalls = []
        live.startedAt = Date.now()
        return
      case 'chunk': {
        if (!live.active) {
          live.active = true
          live.startedAt = Date.now()
        }
        live.ended = false
        if (frame.kind === 'reasoning') {
          live.reasoning += frame.text ?? ''
        } else if (frame.kind === 'text') {
          live.text += frame.text ?? ''
        } else if (frame.kind === 'tool-call') {
          const index = typeof frame.index === 'number' ? frame.index : live.toolCalls.length
          let entry = live.toolCalls.find((item) => item.index === index)
          if (entry === undefined) {
            entry = {
              index,
              id: frame.id ?? `call-${index}`,
              name: frame.name ?? '',
              arguments: '',
            }
            live.toolCalls = [...live.toolCalls, entry]
          }
          if (frame.id) entry.id = frame.id
          if (frame.name) entry.name = frame.name
          if (frame.argumentsDelta) entry.arguments += frame.argumentsDelta
        }
        return
      }
      case 'end':
        live.ended = true
        scheduleLiveClear()
        return
      default:
        return
    }
  }

  function clearLiveTimer(): void {
    if (liveClearTimer !== null) {
      clearTimeout(liveClearTimer)
      liveClearTimer = null
    }
  }

  /**
   * The committed `assistant/message` normally lands right after `stream.end`;
   * the timer only covers a dropped commit so the partial text never sticks.
   */
  function scheduleLiveClear(): void {
    clearLiveTimer()
    liveClearTimer = setTimeout(() => {
      live.active = false
      live.ended = false
      live.text = ''
      live.reasoning = ''
      live.toolCalls = []
    }, 1200)
  }

  function resetLive(): void {
    clearLiveTimer()
    live.active = false
    live.ended = false
    live.text = ''
    live.reasoning = ''
    live.toolCalls = []
  }

  // -------------------------------------------------------------------------
  // Prompting & per-session model switching
  // -------------------------------------------------------------------------

  async function setSessionModel(
    provider: string,
    model?: string,
    reasoningEffort?: string | null,
  ): Promise<boolean> {
    const id = sessionId.value
    if (id === null) return false
    try {
      const body: { provider?: string; model?: string; reasoningEffort?: string | null } = { provider, model }
      if (reasoningEffort !== undefined) body.reasoningEffort = reasoningEffort
      const updated = await updateSessionModel(id, body)
      sessionModel.value = updated
      void refreshSessions()
      return true
    } catch (cause) {
      sendError.value = cause instanceof Error ? cause.message : String(cause)
      return false
    }
  }

  async function sendMessage(
    text: string,
    mode: 'next-turn' | 'next-step' = 'next-turn',
    attachments?: string[],
  ): Promise<boolean> {
    const id = sessionId.value
    const trimmed = text.trim()
    const hasAttachments = Array.isArray(attachments) && attachments.length > 0
    if (id === null || (trimmed === '' && !hasAttachments)) return false
    sending.value = true
    sendError.value = null
    if (!running.value && trimmed !== '') pendingUser.value = { text: trimmed, time: Date.now() }
    try {
      await postMessage(id, trimmed, mode, attachments)
      return true
    } catch (cause) {
      pendingUser.value = null
      sendError.value = cause instanceof Error ? cause.message : String(cause)
      return false
    } finally {
      sending.value = false
    }
  }

  async function interrupt(): Promise<void> {
    const id = sessionId.value
    if (id === null) return
    try {
      await interruptSession(id)
    } catch (cause) {
      sendError.value = cause instanceof Error ? cause.message : String(cause)
    }
  }

  /** Fetch the JSONL export and hand the browser a download. */
  async function exportCurrent(): Promise<boolean> {
    const id = sessionId.value
    if (id === null) return false
    try {
      const { filename, text } = await exportSessionJsonl(id)
      const blob = new Blob([text], { type: 'application/jsonl' })
      const url = URL.createObjectURL(blob)
      const anchor = document.createElement('a')
      anchor.href = url
      anchor.download = filename
      anchor.click()
      URL.revokeObjectURL(url)
      return true
    } catch (cause) {
      sendError.value = cause instanceof Error ? cause.message : String(cause)
      return false
    }
  }

  /** Tool results keyed by `callId`, so a call row renders with its outcome. */
  const toolResults = computed<Map<string, { event: SessionEvent; data: ToolResultData }>>(() => {
    const map = new Map<string, { event: SessionEvent; data: ToolResultData }>()
    for (const event of events.value) {
      if (event.type !== 'tool/result') continue
      const data = event.data as unknown as ToolResultData
      const callId = data.message?.toolCallId ?? data.message?.source?.callId ?? ''
      if (callId !== '') map.set(callId, { event, data })
    }
    return map
  })

  function setDraftPreset(preset: string): void {
    draftPreset.value = preset || 'standard'
  }

  function clearDraftPrompt(): void {
    draftPrompt.value = ''
  }

  /**
   * Enter a lazy unsaved New Session draft without creating an empty session on disk.
   * The durable session is only created when the user sends their first message.
   */
  function startDraftSession(options?: {
    cwd?: string | null
    preset?: string
    prompt?: string
  }): void {
    disconnect()
    sessionId.value = null
    snapshot.value = null
    header.value = null
    events.value = []
    messages.value = []
    pendingUser.value = null
    sendError.value = null
    loadError.value = null
    resetLive()
    if (options?.cwd !== undefined) {
      draftCwd.value = options.cwd && options.cwd.trim() !== '' ? options.cwd.trim() : null
    }
    if (options?.preset) {
      draftPreset.value = options.preset
    }
    draftPrompt.value = options?.prompt ?? ''
    draftSeq.value += 1
  }

  return {
    sessions,
    sessionsLoading,
    hasMoreSessions,
    loadMoreSessions,
    sessionsError,
    draftPrompt,
    draftPreset,
    draftCwd,
    draftSeq,
    setDraftPreset,
    clearDraftPrompt,
    startDraftSession,
    sessionId,
    snapshot,
    header,
    events,
    messages,
    status,
    sessionModel,
    loading,
    loadError,
    connectionState,
    connectionDetail,
    hasMoreEvents,
    loadingOlderEvents,
    oldestSeq,
    projections,
    queuedMessages,
    pendingUser,
    sending,
    sendError,
    live,
    context,
    contextError,
    usageReport,
    usageError,
    compact,
    compactionFactsById,
    compactionTotals,
    contextPressureRatio,
    contextThresholdRatio,
    loadContext,
    loadUsage,
    refreshInsights,
    refreshInsightsSoon,
    compactNow,
    currentSummary,
    running,
    connected,
    title,
    cwd,
    lastSeq,
    usage,
    usageTotals,
    turnCount,
    stepCount,
    elapsedMs,
    turns,
    toolResults,
    refreshSessions,
    refreshSessionsSoon,
    renameSessionById,
    exportSessionById,
    createNewSession,
    forkCurrentSession,
    loadOlderEvents,
    removeSession,
    openSession,
    connect,
    retryConnection,
    disconnect,
    appendEvent,
    resetLive,
    setSessionModel,
    sendMessage,
    interrupt,
    exportCurrent,
  }
})

/** Reasonable model label for a session that has no `request/context` yet. */
export function modelLabel(model: SessionModelRef | null | undefined): string {
  if (!model) return '—'
  return model.model
}

/** Narrow helper used by row components without pulling the store in. */
export function eventTurn(event: SessionEvent): number | null {
  const turn = asRecord(event.data).turn
  return typeof turn === 'number' ? turn : null
}

/** `tool/call` payload of one event. */
export function asToolCall(event: SessionEvent): ToolCallData | null {
  return event.type === 'tool/call' ? (event.data as unknown as ToolCallData) : null
}
