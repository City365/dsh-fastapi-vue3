<script setup lang="ts">
/**
 * The conversation flow: turn groups, TurnNavigator rail, SeedDivider,
 * WorkspaceChangesCard, TurnFooter, TextShimmer, and live rows.
 *
 * 1:1 Vue 3 port of DeepSeek Harness `ui-chat/ChatFlow.tsx`.
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import {
  textOf,
  type AssistantMessageData,
  type Message,
  type SessionEvent,
  type ToolResultData,
  type TurnEndReason,
} from '@/api/types'
import { useSessionStore, isFailureReason } from '@/stores/session'
import { usePreferencesStore } from '@/stores/preferences'
import { useDockStore } from '@/stores/dock'
import { attemptEntry, resolveNode, type AttemptEntry, type NodeDescriptor } from './nodeRegistry'
import RetryRow from './RetryRow.vue'
import StreamingAssistant from './StreamingAssistant.vue'
import MessageItem from './MessageItem.vue'
import ProcessGroup from './ProcessGroup.vue'
import TurnProcessBar from './TurnProcessBar.vue'
import TurnNavigator from './TurnNavigator.vue'
import TurnFooter from './TurnFooter.vue'
import RunningStatus from './RunningStatus.vue'
import WorkspaceChangesCard from './WorkspaceChangesCard.vue'
import SeedDivider from './SeedDivider.vue'
import Icon from '@/components/common/Icon.vue'
import { formatClock, formatDuration } from '@/utils/format'
import {
  isProcessNodeKind,
  presentationPolicyFor,
  splitAssistantEvent,
  stepRunsGrouped,
  summarizeProcessMembers,
  type LiveTailActivity,
  type ProcessMemberRow,
  type SegmentedFlowEntry,
} from './processGroups'

const emit = defineEmits<{
  quote: [text: string]
}>()

const store = useSessionStore()
const preferences = usePreferencesStore()
const dockStore = useDockStore()
const {
  sessionId,
  header,
  events,
  turns,
  running,
  live,
  pendingUser,
  toolResults,
  loadError,
  loading,
  connectionState,
  compactionFactsById,
  hasMoreEvents,
  loadingOlderEvents,
  sessionModel,
} = storeToRefs(store)
const { workDetailsMode, showSystemMessages } = storeToRefs(preferences)

const compactionFacts = compactionFactsById

const scrollEl = ref<HTMLElement | null>(null)
const stick = ref(true)
const activeTurn = ref<number | null>(null)
const now = ref(Date.now())

let ticker: ReturnType<typeof setInterval> | null = null

const resultIndex = computed(() => {
  const map = new Map<string, ToolResultData>()
  for (const [callId, entry] of toolResults.value) map.set(callId, entry.data)
  return map
})

const callIds = computed(() => {
  const set = new Set<string>()
  for (const event of events.value) {
    if (event.type !== 'tool/call') continue
    const callId = (event.data as { callId?: unknown }).callId
    if (typeof callId === 'string') set.add(callId)
  }
  return set
})

const replacedSeqs = computed(() => {
  const set = new Set<number>()
  for (const event of events.value) {
    const op = event.surfaceOp
    if (op === undefined || typeof op !== 'object' || op.op !== 'replace') continue
    for (let seq = op.startSeq; seq <= op.endSeq; seq += 1) {
      if (seq !== event.seq) set.add(seq)
    }
  }
  return set
})

function resultCallId(event: SessionEvent): string | null {
  if (event.type !== 'tool/result') return null
  const data = event.data as unknown as ToolResultData
  return data.message?.toolCallId ?? data.message?.source?.callId ?? null
}

const groups = computed(() =>
  turns.value.map((group) => {
    const nodes: NodeDescriptor[] = []
    for (const event of group.events) {
      if (event.type === 'tool/result') {
        const callId = resultCallId(event)
        if (callId !== null && callIds.value.has(callId)) continue
      }
      const node = resolveNode(event, {
        resultFor: (callId) => resultIndex.value.get(callId) ?? null,
        running: running.value,
      })
      if (node !== null) nodes.push(node)
    }
    return { ...group, nodes }
  }),
)

function turnAssistantText(groupEvents: SessionEvent[]): string {
  const chunks: string[] = []
  for (const ev of groupEvents) {
    if (ev.type !== 'assistant/message') continue
    const data = ev.data as unknown as AssistantMessageData
    const text = textOf(data.message?.content)
    if (text.trim()) chunks.push(text.trim())
  }
  return chunks.join('\n\n')
}

function turnTokens(groupEvents: SessionEvent[]): { input: number; output: number } | null {
  let input = 0
  let output = 0
  let saw = false
  for (const ev of groupEvents) {
    if (ev.type !== 'assistant/message') continue
    const usage = (ev.data as unknown as AssistantMessageData).usage
    if (!usage) continue
    saw = true
    input += (usage.inputTokens ?? 0) + (usage.cacheReadTokens ?? 0)
    output += usage.outputTokens ?? 0
  }
  return saw ? { input, output } : null
}

const policy = computed(() => presentationPolicyFor(workDetailsMode.value))
const isVerbose = computed(() => workDetailsMode.value === 'verbose')

/** Per-turn expanded state for whole-Turn `TurnProcessBar` disclosure. */
const turnProcessOpen = ref<Record<number, boolean>>({})

watch(
  () => [sessionId.value, workDetailsMode.value] as const,
  () => {
    turnProcessOpen.value = {}
  },
)

function isTurnProcessOpen(turn: number): boolean {
  return turnProcessOpen.value[turn] === true
}

function toggleTurnProcess(turn: number): void {
  turnProcessOpen.value = {
    ...turnProcessOpen.value,
    [turn]: !isTurnProcessOpen(turn),
  }
}

const latestCompletedTurn = computed<number | null>(() => {
  for (let i = groups.value.length - 1; i >= 0; i -= 1) {
    const g = groups.value[i]!
    if (!g.preamble && g.endReason !== null) return g.turn
  }
  return null
})

const latestOpenTurn = computed<number | null>(() => {
  for (let i = groups.value.length - 1; i >= 0; i -= 1) {
    const g = groups.value[i]!
    if (!g.preamble && g.endReason === null) return g.turn
  }
  return null
})

/**
 * Whether the open turn's pre-reply phase (waiting, reasoning, or tool-call
 * preparation) is owned by an active `ProcessGroup` ("正在分析请求").
 */
const liveTailAbsorbed = computed<boolean>(() => {
  if (latestOpenTurn.value === null) return false
  if (live.value.text !== '') return false
  if (!running.value && !streaming.value) return false
  return stepRunsGrouped(policy.value.stepGrouping, true, false)
})

/** Whether live reasoning stays folded in a closed ProcessGroup while reply text streams below it. */
const groupedLiveReasoning = computed<boolean>(() => {
  if (latestOpenTurn.value === null) return false
  if (!streaming.value || live.value.reasoning === '' || live.value.text === '') return false
  return stepRunsGrouped(policy.value.stepGrouping, true, false)
})

const groupsWithRows = computed(() =>
  groups.value.map((group) => {
    const stepCount = group.events.filter((event) => event.type === 'step/start').length
    const turnOpen = group.endReason === null
    const isLatestCompleted = !turnOpen && group.turn === latestCompletedTurn.value
    const grouped = stepRunsGrouped(policy.value.stepGrouping, turnOpen, isLatestCompleted)
    const isActiveLiveTurn =
      turnOpen && group.turn === latestOpenTurn.value && liveTailAbsorbed.value
    const isGroupedReasoningTurn =
      turnOpen && group.turn === latestOpenTurn.value && groupedLiveReasoning.value
    const attachLiveTail = isActiveLiveTurn || isGroupedReasoningTurn
    const liveTail: LiveTailActivity | null = attachLiveTail
      ? { reasoning: live.value.reasoning, toolCalls: isActiveLiveTurn ? live.value.toolCalls : [] }
      : null

    const attemptsByStep = new Map<number, AttemptEntry[]>()
    let cursor = 0
    for (const event of group.events) {
      if (event.type === 'step/start') {
        const step = (event.data as { step?: unknown }).step
        if (typeof step === 'number') cursor = step
        continue
      }
      if (event.type !== 'assistant/attempt') continue
      const list = attemptsByStep.get(cursor) ?? []
      list.push(attemptEntry(event, list.length + 1))
      attemptsByStep.set(cursor, list)
    }

    const entries: SegmentedFlowEntry[] = []
    let pendingProcess: ProcessMemberRow[] = []
    const emitted = new Set<number>()
    let currentStep = 0

    const flushProcess = (closed: boolean, attachLiveTail = false): void => {
      if (pendingProcess.length === 0 && !attachLiveTail) return
      const firstKey = pendingProcess[0]?.key ?? `live:${group.turn}`
      const { summary, errorCount } = summarizeProcessMembers(
        pendingProcess,
        closed,
        attachLiveTail ? liveTail : null,
      )
      entries.push({
        kind: 'process-group',
        key: `pg:${group.turn}:${firstKey}`,
        members: pendingProcess,
        closed,
        summary,
        errorCount,
        hasLiveTail: attachLiveTail,
      })
      pendingProcess = []
    }

    for (const event of group.events) {
      if (replacedSeqs.value.has(event.seq)) continue
      if (event.type === 'session/end-seed') {
        flushProcess(true)
        entries.push({ key: `seed:${event.seq}`, kind: 'seed' })
        continue
      }
      if (event.type === 'step/start') {
        const step = (event.data as { step?: unknown }).step
        if (typeof step === 'number') currentStep = step
        if (stepCount > 1 && isVerbose.value) {
          flushProcess(true)
          entries.push({
            key: `step:${event.seq}`,
            kind: 'step',
            step: typeof step === 'number' ? step : undefined,
          })
        }
        continue
      }
      if (event.type === 'assistant/attempt') {
        if (emitted.has(currentStep)) continue
        emitted.add(currentStep)
        const attempts = attemptsByStep.get(currentStep) ?? []
        if (attempts.length === 0) continue
        const attemptNode: NodeDescriptor = {
          kind: 'assistant/attempt',
          component: RetryRow,
          key: `attempt:${group.turn}:${currentStep}`,
          props: {
            attempts,
            turnStartTime: group.startTime,
            fatal: group.endReason?.kind === 'error',
          },
        }
        pendingProcess.push({ key: attemptNode.key, node: attemptNode })
        continue
      }
      if (event.type === 'tool/result') {
        const callId = resultCallId(event)
        if (callId !== null && callIds.value.has(callId)) continue
      }
      if (event.type === 'system/message' && !showSystemMessages.value && !isVerbose.value) {
        continue
      }
      const node = resolveNode(event, {
        resultFor: (callId) => resultIndex.value.get(callId) ?? null,
        running: running.value,
        compactionFor: (compactionId) => compactionFacts.value.get(compactionId) ?? null,
      })
      if (node === null) continue

      const assistantSplit = splitAssistantEvent(event, node)
      if (assistantSplit !== null) {
        if (assistantSplit.hasReasoning) {
          pendingProcess.push({
            key: `${node.key}:reasoning`,
            node,
            groupPart: 'reasoning',
          })
        }
        if (assistantSplit.hasReply) {
          flushProcess(true)
          entries.push({
            kind: 'node',
            key: `${node.key}:response`,
            node,
            groupPart: 'response',
          })
        }
        continue
      }

      if (isProcessNodeKind(node.kind)) {
        pendingProcess.push({ key: node.key, node })
      } else {
        flushProcess(true)
        entries.push({ kind: 'node', key: node.key, node })
      }
    }

    flushProcess(!turnOpen || isGroupedReasoningTurn, attachLiveTail)

    // Determine whole-Turn TurnProcessBar placement & folding eligibility
    // (mirrors official `ChatNodeSeat.tsx` + `TurnProcessNodeView.tsx`).
    const firstNonUserIndex = entries.findIndex(
      (entry) => !(entry.kind === 'node' && entry.node.kind === 'user/message'),
    )
    const hasProcessEntries = entries.some((entry) => entry.kind === 'process-group')
    const hasAssistantReply = entries.some(
      (entry) =>
        entry.kind === 'node' &&
        entry.node.kind === 'assistant/message' &&
        entry.groupPart === 'response',
    )
    const canFoldTurn =
      !group.preamble &&
      policy.value.foldCompletedTurns &&
      group.endReason?.kind === 'completed' &&
      hasProcessEntries &&
      hasAssistantReply
    const showTurnProcessBar = canFoldTurn && firstNonUserIndex !== -1
    const turnBarOpen = !canFoldTurn || isTurnProcessOpen(group.turn)

    return {
      ...group,
      entries,
      grouped,
      firstNonUserIndex,
      canFoldTurn,
      showTurnProcessBar,
      turnBarOpen,
      durationMs: group.endTime !== null ? group.endTime - group.startTime : null,
      stepCount,
      assistantText: turnAssistantText(group.events),
      tokens: turnTokens(group.events),
    }
  }).filter((group) => {
    if (group.preamble && group.entries.length === 0) return false
    if (group.entries.length > 0) return true
    if (group.endReason === null) return true
    return group.endReason.kind !== 'completed'
  }),
)

const navigatorTurns = computed(() =>
  turns.value.filter((group) => !group.preamble),
)

const showRail = computed(() => navigatorTurns.value.length > 1 || hasMoreEvents.value)

const pendingMessage = computed<Message | null>(() => {
  const pending = pendingUser.value
  if (pending === null) return null
  return {
    id: `pending-${pending.time}`,
    role: 'user',
    content: [{ type: 'text', text: pending.text }],
    source: { kind: 'user' },
  }
})

function turnError(reason: TurnEndReason | null): { message: string; code: string } | null {
  if (reason === null || reason.kind !== 'error') return null
  return { message: reason.error.message, code: reason.error.code }
}

const streaming = computed(() => live.value.active || live.value.ended)
const disconnected = computed(
  () => connectionState.value === 'reconnecting' || connectionState.value === 'closed',
)

const hasLiveOutput = computed(
  () => live.value.text !== '' || live.value.reasoning !== '' || live.value.toolCalls.length > 0,
)

const hasLiveProcessContent = computed(
  () => live.value.reasoning !== '' || live.value.toolCalls.length > 0,
)

const latestUserKey = computed<string | null>(() => {
  if (pendingMessage.value !== null) return null
  for (let i = groupsWithRows.value.length - 1; i >= 0; i -= 1) {
    const entries = groupsWithRows.value[i]!.entries
    for (let j = entries.length - 1; j >= 0; j -= 1) {
      const entry = entries[j]!
      if (entry.kind === 'node' && entry.node.kind === 'user/message') return entry.key
    }
  }
  return null
})

function nodeBindProps(entry: Extract<SegmentedFlowEntry, { kind: 'node' }>): Record<string, unknown> {
  const base = entry.groupPart ? { ...entry.node.props, groupPart: entry.groupPart } : entry.node.props
  if (entry.node.kind === 'user/message' && entry.key === latestUserKey.value) {
    return { ...base, alwaysShowActions: true }
  }
  return base
}

const runningStartTime = computed<number | undefined>(() => {
  if (latestOpenTurn.value !== null) {
    const openGroup = turns.value.find((g) => !g.preamble && g.turn === latestOpenTurn.value)
    if (openGroup && openGroup.startTime > 0) return openGroup.startTime
  }
  if (pendingUser.value !== null) return pendingUser.value.time
  if (live.value.startedAt > 0) return live.value.startedAt
  return undefined
})

const showRunningDivider = computed<boolean>(() => {
  if (pendingMessage.value !== null) return false
  if (streaming.value && !liveTailAbsorbed.value && hasLiveOutput.value) return true
  const lastGroup = groupsWithRows.value.at(-1)
  if (!lastGroup) return false
  const lastEntry = lastGroup.entries.at(-1)
  if (!lastEntry) return false
  if (lastEntry.kind === 'process-group') return true
  if (lastEntry.kind === 'node') return lastEntry.node.kind !== 'user/message'
  return true
})

async function scrollToEnd(): Promise<void> {
  await nextTick()
  const element = scrollEl.value
  if (element === null) return
  element.scrollTop = element.scrollHeight
  stick.value = true
}

function onScroll(): void {
  const element = scrollEl.value
  if (element === null) return
  const distance = element.scrollHeight - element.scrollTop - element.clientHeight
  stick.value = distance < 80
  updateActiveTurn(element)
}

function updateActiveTurn(element: HTMLElement): void {
  const middle = element.getBoundingClientRect().top + element.clientHeight * 0.35
  let current: number | null = null
  for (const group of groups.value) {
    const anchor = element.querySelector<HTMLElement>(`[data-turn="${group.turn}"]`)
    if (anchor === null) continue
    if (anchor.getBoundingClientRect().top <= middle) current = group.turn
  }
  activeTurn.value = current
}

function jumpTo(turn: number): void {
  const element = scrollEl.value
  if (element === null) return
  const target = element.querySelector<HTMLElement>(`[data-turn="${turn}"]`)
  if (target === null) return
  target.scrollIntoView({ behavior: 'smooth', block: 'start' })
}

function turnLabel(group: { turn: number; preamble: boolean }): string {
  return group.preamble ? '前置上下文' : `第 ${group.turn} 轮`
}

function handleOpenFile(path: string): void {
  if (sessionId.value) {
    dockStore.openResource(sessionId.value, path)
  }
}

function handleForkAtTurn(turn: number): void {
  void store.forkCurrentSession({ upToTurn: turn })
}

function handleOpenParent(parentId: string): void {
  void store.openSession(parentId)
}

watch(
  () => [events.value.length, live.value.text.length, live.value.reasoning.length],
  async () => {
    if (!stick.value || !preferences.autoScroll) return
    await scrollToEnd()
  },
)

watch(
  () => pendingUser.value,
  async (value) => {
    if (value !== null) await scrollToEnd()
  },
)

onMounted(() => {
  void scrollToEnd()
  ticker = setInterval(() => {
    if (streaming.value) now.value = Date.now()
  }, 250)
})

onBeforeUnmount(() => {
  if (ticker !== null) clearInterval(ticker)
})
</script>

<template>
  <div class="flow">
    <TurnNavigator
      v-if="showRail"
      :turns="navigatorTurns"
      :active-turn="activeTurn"
      :has-more="hasMoreEvents"
      :loading-older="loadingOlderEvents"
      @jump="jumpTo"
      @load-older="store.loadOlderEvents()"
    />

    <div ref="scrollEl" class="flow__scroll" @scroll.passive="onScroll">
      <div class="flow__column">
        <button
          v-if="hasMoreEvents"
          type="button"
          class="flow__load-older"
          :disabled="loadingOlderEvents"
          @click="store.loadOlderEvents()"
        >
          {{ loadingOlderEvents ? '正在加载更早历史…' : '加载更早的对话记录' }}
        </button>

        <div v-if="loading" class="flow__hint">载入事件与消息…</div>

        <div v-if="loadError !== null && events.length === 0" class="flow__error">
          <Icon name="warning" :size="16" />
          <div>
            <strong>会话读取失败</strong>
            <p>{{ loadError }}</p>
          </div>
        </div>

        <div v-if="events.length === 0 && !loading && loadError === null && pendingMessage === null" class="flow__empty">
          <h2>开始一段新对话</h2>
          <p>
            在下方输入框中键入你的问题或任务，输入 <code>/</code> 可调用斜杠命令，输入 <code>@</code> 可引用工作区文件。
          </p>
        </div>

        <section
          v-for="group in groupsWithRows"
          :key="group.turn"
          class="turn"
          :data-turn="group.turn"
          :data-open="group.endReason === null || undefined"
        >
          <header v-if="isVerbose" class="turn__head">
            <span class="turn__num">{{ turnLabel(group) }}</span>
            <span class="turn__time">{{ formatClock(group.startTime) }}</span>
            <span class="sep-dot" aria-hidden="true" />
            <span class="turn__steps">{{ group.entries.length }} 项</span>
            <template v-if="group.stepCount > 1">
              <span class="sep-dot" aria-hidden="true" />
              <span class="turn__steps">{{ group.stepCount }} 步</span>
            </template>
            <span v-if="!group.preamble && group.endReason === null && running" class="turn__live">进行中</span>
            <span
              v-else-if="group.endReason !== null && group.endReason.kind !== 'completed'"
              class="turn__end"
              :class="isFailureReason(group.endReason) ? 'turn__end--failed' : undefined"
            >
              {{ group.endReason.kind }}
            </span>
            <span v-if="group.endTime !== null" class="turn__duration">
              {{ formatDuration(group.endTime - group.startTime) }}
            </span>
          </header>

          <div class="turn__body">
            <template v-for="(entry, entryIndex) in group.entries" :key="entry.key">
              <TurnProcessBar
                v-if="group.showTurnProcessBar && entryIndex === group.firstNonUserIndex"
                :turn="group.turn"
                :open="group.turnBarOpen"
                :can-collapse="group.canFoldTurn"
                :end-reason="group.endReason"
                :duration-ms="group.durationMs"
                @toggle="toggleTurnProcess(group.turn)"
              />

              <SeedDivider
                v-if="entry.kind === 'seed'"
                :parent-session="header?.parentSession ?? null"
                @open-parent="handleOpenParent"
              />
              <div v-else-if="entry.kind === 'step'" class="step" :data-step="entry.step">
                <span class="step__rule" aria-hidden="true" />
                <span class="step__label">step {{ entry.step ?? '?' }}</span>
              </div>
              <ProcessGroup
                v-else-if="entry.kind === 'process-group' && group.turnBarOpen"
                :summary="entry.summary"
                :closed="entry.closed"
                :grouped="group.grouped"
                :live-process-detail="policy.liveProcessDetail"
                :error-count="entry.errorCount"
                :expandable="entry.members.length > 0 || (entry.hasLiveTail === true && hasLiveProcessContent)"
              >
                <div
                  v-for="member in entry.members"
                  :key="member.key"
                  class="node"
                  :data-node-kind="member.node.kind"
                >
                  <component
                    :is="member.node.component"
                    v-bind="member.groupPart ? { ...member.node.props, groupPart: member.groupPart } : member.node.props"
                  />
                </div>
                <StreamingAssistant
                  v-if="entry.hasLiveTail && streaming"
                  :text="''"
                  :reasoning="live.reasoning"
                  :tool-calls="groupedLiveReasoning ? [] : live.toolCalls"
                  :started-at="live.startedAt"
                  :ended="live.ended"
                  :now="now"
                />
              </ProcessGroup>
              <div
                v-else-if="entry.kind === 'node'"
                class="node"
                :data-node-kind="entry.node.kind"
              >
                <component
                  :is="entry.node.component"
                  v-bind="nodeBindProps(entry)"
                />
              </div>
            </template>

            <div v-if="group.entries.length === 0 && group.endReason !== null" class="turn__placeholder">该轮次只有生命周期事件。</div>

            <WorkspaceChangesCard
              v-if="!group.preamble"
              :events="group.events"
              :session-id="sessionId"
              @open-file="handleOpenFile"
            />

            <div v-if="turnError(group.endReason) !== null" class="turn__failure">
              <Icon name="warning" :size="13" />
              <span>{{ turnError(group.endReason)?.message }}</span>
              <code>{{ turnError(group.endReason)?.code }}</code>
            </div>
            <div v-else-if="group.endReason?.kind === 'aborted'" class="turn__failure turn__failure--muted">
              <Icon name="stop" :size="13" />
              <span>本轮已被中断</span>
            </div>

            <TurnFooter
              v-if="!group.preamble && group.endReason?.kind === 'completed' && group.assistantText"
              :turn="group.turn"
              :assistant-text="group.assistantText"
              :duration-ms="group.endTime !== null ? group.endTime - group.startTime : null"
              :tokens="group.tokens"
              :model="sessionModel.model"
              @quote="emit('quote', $event)"
              @fork="handleForkAtTurn"
            />
          </div>
        </section>

        <div v-if="pendingMessage !== null" class="pending">
          <MessageItem :message="pendingMessage" pending />
        </div>

        <StreamingAssistant
          v-if="streaming && !liveTailAbsorbed"
          :text="live.text"
          :reasoning="groupedLiveReasoning ? '' : live.reasoning"
          :tool-calls="live.toolCalls"
          :started-at="live.startedAt"
          :ended="live.ended"
          :now="now"
        />

        <RunningStatus
          v-if="running || pendingMessage !== null"
          :start-time="runningStartTime"
          :paused="disconnected"
          :show-divider="showRunningDivider"
        />
      </div>

      <button v-if="!stick" type="button" class="flow__to-bottom" title="回到底部" @click="scrollToEnd">
        <Icon name="arrowDown" :size="15" />
      </button>
    </div>
  </div>
</template>

<style scoped>
.flow {
  display: flex;
  flex: 1;
  min-height: 0;
  position: relative;
}

.flow__scroll {
  position: relative;
  flex: 1;
  min-width: 0;
  overflow-y: auto;
  padding: 20px calc(var(--dsh-composer-side-clearance, 24px) + 16px) 24px;
}

/* 1:1 port of ChatView.module.css .column: centered on the exact same width axis as Composer. */
.flow__column {
  width: 100%;
  max-width: var(--dsh-chat-content-width, 780px);
  margin: 0 auto;
  display: flex;
  flex-direction: column;
  gap: 18px;
}

.flow__load-older {
  align-self: center;
  height: 28px;
  padding: 0 14px;
  border-radius: 999px;
  border: 1px solid var(--border-base);
  background: var(--bg-panel);
  color: var(--text-secondary);
  font-size: var(--text-xs);
}

.flow__load-older:hover:not(:disabled) {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.flow__hint {
  font-size: var(--text-xs);
  color: var(--text-muted);
  text-align: center;
}

.flow__error {
  display: flex;
  gap: 8px;
  padding: 10px 12px;
  border-radius: var(--radius-sm);
  border: 1px solid color-mix(in srgb, var(--danger) 30%, transparent);
  background: var(--danger-soft);
  color: var(--danger);
  font-size: var(--text-sm);
}

.flow__error p {
  margin: 2px 0 0;
  font-family: var(--font-mono);
  font-size: var(--text-xs);
}

.flow__empty {
  padding: 48px 0 24px;
  color: var(--text-secondary);
}

.flow__empty h2 {
  margin: 0 0 8px;
  font-size: var(--text-lg);
  color: var(--text-primary);
}

.flow__empty p {
  margin: 0;
  max-width: 60ch;
  font-size: var(--text-sm);
  line-height: 1.8;
}

.flow__empty code {
  padding: 1px 5px;
  border-radius: var(--radius-xs);
  background: var(--bg-code);
  border: 1px solid var(--border-subtle);
  font-size: var(--text-xs);
}

.turn {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.turn__head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 0 0 2px;
  color: var(--text-muted);
  font-family: var(--font-mono);
  font-size: 10.5px;
  letter-spacing: 0.02em;
}

.turn__num {
  color: var(--text-secondary);
  font-weight: 600;
}

.turn__duration {
  margin-left: auto;
}

.turn__live {
  color: var(--accent-text);
}

.turn__end {
  color: var(--warning);
}

.turn__end--failed {
  color: var(--danger);
}

.turn__body {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.node {
  min-width: 0;
}

/* Process rows sit 4px apart; user bubbles and assistant prose take 12px separation
   (1:1 port of ChatView.module.css L87-108). */
.node[data-node-kind='user/message'] {
  margin-bottom: 10px;
}

.node[data-node-kind='assistant/message'] {
  margin-top: 8px;
  margin-bottom: 4px;
}

.node[data-node-kind='assistant/message']:first-child {
  margin-top: 0;
}

.step {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 2px 0 0;
  margin-bottom: 2px;
}

.step__rule {
  flex: none;
  width: 14px;
  height: 1px;
  background: var(--border-strong);
}

.step__label {
  flex: none;
  font-family: var(--font-mono);
  font-size: 10.5px;
  letter-spacing: 0.02em;
  color: var(--text-muted);
}

.turn__placeholder {
  color: var(--text-muted);
  font-size: var(--text-xs);
}

.turn__failure {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 6px 10px;
  border-radius: var(--radius-sm);
  background: var(--danger-soft);
  color: var(--danger);
  font-size: var(--text-xs);
}

.turn__failure code {
  margin-left: auto;
  opacity: 0.8;
}

.turn__failure--muted {
  background: var(--bg-tool);
  color: var(--text-muted);
}

.pending {
  display: flex;
  flex-direction: column;
}

.flow__to-bottom {
  position: sticky;
  bottom: 12px;
  left: 100%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  border-radius: 50%;
  border: 1px solid var(--border-base);
  background: var(--bg-elevated);
  color: var(--text-secondary);
  box-shadow: var(--shadow-panel);
}

.flow__to-bottom:hover {
  color: var(--text-primary);
}
</style>
