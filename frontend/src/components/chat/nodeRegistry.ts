/**
 * Conversation-node registry: `event.type` → Vue component + props.
 *
 * Port of `register-node-renderers.ts`. The React client registers keyed
 * renderers into the `conversation.chat.node` slot; the Vue client keeps the same
 * mapping as data, so `ChatFlow.vue` renders an ordered `v-for` over resolved
 * descriptors and a new event type only needs one entry here.
 *
 * `assistant/attempt` is the one type that is registered but never rendered as
 * its own DOM node: it is process evidence, so the flow aggregates attempts per
 * `(turn, step)` into one row (see `attemptEntry`). The React Chat view hides
 * attempts the same way (`visibleAssistantEvent()` returns false for them).
 */
import type { Component } from 'vue'
import type {
  AssistantMessageData,
  ContentBlock,
  DeveloperMessageData,
  LlmFailure,
  SessionEvent,
  SystemMessageData,
  ToolCallData,
  ToolResultData,
  UserMessage,
} from '@/api/types'
import { asRecord } from '@/api/types'
import type { CompactionFacts } from '@/stores/session'
import MessageItem from './MessageItem.vue'
import ReasoningRow from './ReasoningRow.vue'
import ContextRow from './ContextRow.vue'
import ToolCard from '@/components/tools/ToolCard.vue'

/** Node kinds that own a renderer component. */
export type RenderKind =
  | 'user/message'
  | 'assistant/message'
  | 'tool/call'
  | 'tool/result'
  | 'system/message'
  | 'developer/message'
  | 'reasoning'
  | 'compaction'
  | 'context-injection'

/** Registered but aggregated by the flow instead of rendered per event. */
export type AttemptKind = 'assistant/attempt'

/** Every node kind the registry knows about. */
export type NodeKind = RenderKind | AttemptKind

/** A resolved row: which component, which props, which identity. */
export interface NodeDescriptor {
  kind: NodeKind
  component: Component
  props: Record<string, unknown>
  /** Stable render key (`<seq>` keeps rows anchored to the log). */
  key: string
  /** Set when the row must animate as live output. */
  live?: boolean
}

/**
 * Event type → node kind. Event types absent from this table are not rows:
 * `turn/start`, `step/start`, `request/header`, `session/end-seed`, and the like
 * only carry lifecycle facts the flow uses for grouping.
 */
export const NODE_EVENT_KINDS: Readonly<Record<string, NodeKind>> = {
  'user/message': 'user/message',
  'assistant/message': 'assistant/message',
  'assistant/attempt': 'assistant/attempt',
  'tool/call': 'tool/call',
  'tool/result': 'tool/result',
  'system/message': 'system/message',
  'developer/message': 'developer/message',
  reasoning: 'reasoning',
  compaction: 'compaction',
  'context-injection': 'context-injection',
}

/** Node kind → renderer component (the `conversation.chat.node` seat). */
export const NODE_COMPONENTS: Readonly<Record<RenderKind, Component>> = {
  'user/message': MessageItem,
  'assistant/message': MessageItem,
  'tool/call': ToolCard,
  'tool/result': ToolCard,
  'system/message': ContextRow,
  'developer/message': ContextRow,
  reasoning: ReasoningRow,
  compaction: ContextRow,
  'context-injection': ContextRow,
}

/** What the flow knows that a single event does not. */
export interface NodeLookup {
  /** The `tool/result` payload paired with a `callId`, when it already arrived. */
  resultFor(callId: string): ToolResultData | null
  /** Whether the session is currently running (pending tool rows read as live). */
  running: boolean
  /** Compaction facts for a `compact-checkpoint` source, keyed by `compactionId`. */
  compactionFor?(compactionId: string): CompactionFacts | null
}

/** One failed model attempt inside a `(turn, step)`; the flow aggregates these. */
export interface AttemptEntry {
  /** 1-based ordinal inside its step. */
  index: number
  seq: number
  time: number
  failure: LlmFailure | null
}

/**
 * Failure facts of one `assistant/attempt`.
 *
 * The attempt carries its raw stream; the last `finish` chunk names why it
 * committed nothing (`reason.kind` is `error` or `aborted`).
 * @param event - the `assistant/attempt` event.
 * @returns the failure, or `null` when the stream records none.
 */
export function attemptFailure(event: SessionEvent): LlmFailure | null {
  const stream = asRecord(event.data).stream
  if (!Array.isArray(stream)) return null
  for (let index = stream.length - 1; index >= 0; index -= 1) {
    const chunk = asRecord(asRecord(stream[index]).chunk)
    if (chunk.type !== 'finish') continue
    const reason = asRecord(chunk.reason)
    const failure = asRecord(reason.failure)
    if (typeof failure.message === 'string' && typeof failure.code === 'string') {
      return failure as unknown as LlmFailure
    }
  }
  return null
}

/**
 * Project one attempt into the flow's aggregate entry.
 * @param event - the `assistant/attempt` event.
 * @param index - 1-based ordinal of this attempt inside its step.
 * @returns the entry the aggregated row lists.
 */
export function attemptEntry(event: SessionEvent, index: number): AttemptEntry {
  return { index, seq: event.seq, time: event.time, failure: attemptFailure(event) }
}

/** Whether this event type produces a visible row. */
export function isRenderableEvent(event: SessionEvent): boolean {
  return NODE_EVENT_KINDS[event.type] !== undefined
}

function textBlocksOf(value: unknown): ContentBlock[] {
  const content = asRecord(value).content
  if (!Array.isArray(content)) return []
  return content as ContentBlock[]
}

/**
 * Resolve one event into a descriptor, or `null` when it is not a row.
 * @param event - the durable session event.
 * @param lookup - paired result + running posture from the flow.
 * @returns the descriptor the flow renders, or `null`.
 */
export function resolveNode(event: SessionEvent, lookup: NodeLookup): NodeDescriptor | null {
  const kind = NODE_EVENT_KINDS[event.type]
  if (kind === undefined) return null
  // Attempts are process evidence: the flow aggregates them per (turn, step)
  // through `attemptEntry`, so a single attempt never becomes a DOM node.
  if (kind === 'assistant/attempt') return null
  const component = NODE_COMPONENTS[kind]
  const key = `${event.type}:${event.seq}`

  switch (kind) {
    case 'user/message': {
      const message = event.data as unknown as UserMessage
      const source = message.source as { kind?: string; compactionId?: string; round?: number }
      if (source?.kind === 'agent-instructions' || source?.kind === 'session-reference' || source?.kind === 'ptc-mode' || source?.kind === 'tool-jobs' || source?.kind === 'goal' || source?.kind === 'subagent-settled' || source?.kind === 'runtime-context' || source?.kind === 'time-context' || source?.kind === 'skill-catalog') {
        return {
          kind: 'context-injection',
          component: NODE_COMPONENTS['context-injection'],
          key,
          props: {
            title: source.kind === 'agent-instructions' ? '工作区指令' : source.kind === 'session-reference' ? '引用会话快照' : source.kind === 'ptc-mode' ? 'PTC 运行环境' : source.kind === 'tool-jobs' ? '后台任务通知' : source.kind === 'goal' ? `自动推进 · 第 ${source.round} 轮`
              : source.kind === 'subagent-settled' ? '子智能体通知' : '注入上下文',
            content: message.content,
            producer: source.kind,
            form: source.kind,
          },
        }
      }
      const time = typeof message.time === 'number' ? message.time : event.time
      // A checkpoint is not human input: the flow renders it as a compaction card.
      const checkpoint =
        source?.kind === 'compact-checkpoint' && typeof source.compactionId === 'string'
          ? lookup.compactionFor?.(source.compactionId) ?? null
          : null
      return {
        kind,
        component,
        key,
        props: checkpoint === null ? { message, time } : { message, time, checkpoint },
      }
    }

    case 'assistant/message': {
      const data = event.data as unknown as AssistantMessageData
      return {
        kind,
        component,
        key,
        props: { message: data.message, interrupted: data.interrupted === true },
      }
    }

    case 'tool/call': {
      const call = event.data as unknown as ToolCallData
      const result = lookup.resultFor(call.callId)
      return {
        kind,
        component,
        key,
        props: { call, result, running: result === null && lookup.running },
      }
    }

    case 'tool/result': {
      const data = event.data as unknown as ToolResultData
      return { kind, component, key, props: { result: data, running: false } }
    }

    case 'system/message': {
      const data = event.data as unknown as SystemMessageData
      return {
        kind,
        component,
        key,
        props: {
          title: '系统提示',
          content: data.message.content,
          producer: data.message.source?.kind === 'system-prompt' ? 'system-prompt' : 'system',
          form: 'system-prompt',
        },
      }
    }

    case 'developer/message': {
      const data = event.data as unknown as DeveloperMessageData
      return {
        kind,
        component,
        key,
        props: { title: '开发者消息', content: data.message.content, producer: 'developer' },
      }
    }

    case 'reasoning': {
      const text = asRecord(event.data).text
      return {
        kind,
        component,
        key,
        props: { text: typeof text === 'string' ? text : '', running: false },
      }
    }

    case 'compaction': {
      const record = asRecord(event.data)
      return {
        kind,
        component,
        key,
        props: {
          title: '上下文压缩',
          content: textBlocksOf(event.data),
          producer: typeof record.kind === 'string' ? record.kind : 'compaction',
          form: 'compaction',
        },
      }
    }

    case 'context-injection': {
      const record = asRecord(event.data)
      return {
        kind,
        component,
        key,
        props: {
          title: '注入上下文',
          content: textBlocksOf(event.data),
          producer: typeof record.producer === 'string' ? record.producer : null,
          form: typeof record.form === 'string' ? record.form : null,
        },
      }
    }

    default:
      return null
  }
}
