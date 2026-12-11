/**
 * Session WebSocket client: connect, heartbeat, reconnect, framed dispatch.
 *
 * Wire contract (`docs/03-WIRE-API.md` §2): the server greets with one
 * `{type:'snapshot'}` frame, then streams `event`, `stream`, `status` and
 * `error` frames. The client may send `ping`, `pong`, `message`, `interrupt`.
 */
import type { ClientFrame, ServerFrame } from './types'

/** Observable lifecycle of one session socket. */
export type ConnectionState = 'idle' | 'connecting' | 'open' | 'reconnecting' | 'closed'

/** Why the socket cycle reported a state change, kept human-readable for the shell. */
export interface ConnectionDetail {
  code: number | null
  reason: string
}

export interface SessionConnectionHandlers {
  /** One decoded server frame, in arrival order. */
  onFrame(frame: ServerFrame): void
  /** Every lifecycle transition, including the first connect attempt. */
  onState(state: ConnectionState, detail?: ConnectionDetail): void
}

/** Client heartbeat period; the server pings every 25s, so 20s keeps the socket warm. */
const HEARTBEAT_MS = 20_000
/** A socket silent for this long is considered dead and is replaced. */
const SILENCE_TIMEOUT_MS = 55_000
const RECONNECT_BASE_MS = 600
const RECONNECT_MAX_MS = 10_000

/** Build the absolute WebSocket URL for a session stream under the current origin. */
export function sessionStreamUrl(sessionId: string): string {
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${protocol}//${window.location.host}/api/sessions/${encodeURIComponent(sessionId)}/stream`
}

/**
 * One reconnectable WebSocket bound to a single session.
 *
 * Close is terminal: `close()` stops the retry loop and suppresses further
 * state reports, so a navigation away never resurrects the socket.
 */
export class SessionConnection {
  readonly sessionId: string
  #handlers: SessionConnectionHandlers
  #socket: WebSocket | null = null
  #state: ConnectionState = 'idle'
  #attempt = 0
  #retryTimer: ReturnType<typeof setTimeout> | null = null
  #heartbeatTimer: ReturnType<typeof setInterval> | null = null
  #lastFrameAt = 0
  #stopped = false

  constructor(sessionId: string, handlers: SessionConnectionHandlers) {
    this.sessionId = sessionId
    this.#handlers = handlers
  }

  get state(): ConnectionState {
    return this.#state
  }

  /** Open the socket (idempotent while connecting or open). */
  connect(): void {
    if (this.#stopped || this.#socket !== null) return
    this.#setState(this.#attempt === 0 ? 'connecting' : 'reconnecting')
    let socket: WebSocket
    try {
      socket = new WebSocket(sessionStreamUrl(this.sessionId))
    } catch {
      this.#scheduleReconnect({ code: null, reason: 'socket construction failed' })
      return
    }
    this.#socket = socket
    this.#lastFrameAt = Date.now()

    socket.addEventListener('open', () => {
      this.#attempt = 0
      this.#lastFrameAt = Date.now()
      this.#setState('open')
      this.#startHeartbeat()
    })
    socket.addEventListener('message', (event: MessageEvent<string>) => {
      if (this.#socket !== socket || this.#stopped) return
      this.#lastFrameAt = Date.now()
      const frame = decodeFrame(event.data)
      if (frame === null) return
      if (frame.type === 'ping') {
        this.send({ type: 'pong' })
        return
      }
      this.#handlers.onFrame(frame)
    })
    socket.addEventListener('close', (event: CloseEvent) => {
      this.#teardownTimers()
      this.#socket = null
      if (this.#stopped) return
      this.#scheduleReconnect({ code: event.code, reason: event.reason })
    })
    socket.addEventListener('error', () => {
      // A failed handshake (backend down) also fires `close`; retrying is owned there.
    })
  }

  /** Send one client frame when the socket is open. */
  send(frame: ClientFrame): boolean {
    const socket = this.#socket
    if (socket === null || socket.readyState !== WebSocket.OPEN) return false
    socket.send(JSON.stringify(frame))
    return true
  }

  /** Stop retrying and close the socket for good. */
  close(): void {
    this.#stopped = true
    this.#teardownTimers()
    if (this.#retryTimer !== null) {
      clearTimeout(this.#retryTimer)
      this.#retryTimer = null
    }
    const socket = this.#socket
    this.#socket = null
    if (socket !== null && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) {
      socket.close()
    }
    this.#setState('closed')
  }

  #setState(state: ConnectionState, detail?: ConnectionDetail): void {
    if (this.#state === state) return
    this.#state = state
    this.#handlers.onState(state, detail)
  }

  #scheduleReconnect(detail: ConnectionDetail): void {
    if (this.#stopped) return
    this.#attempt += 1
    this.#setState('reconnecting', detail)
    const backoff = Math.min(RECONNECT_MAX_MS, RECONNECT_BASE_MS * 2 ** Math.min(this.#attempt, 5))
    const delay = backoff / 2 + Math.random() * (backoff / 2)
    this.#retryTimer = setTimeout(() => {
      this.#retryTimer = null
      this.connect()
    }, delay)
  }

  #startHeartbeat(): void {
    this.#teardownTimers()
    this.#heartbeatTimer = setInterval(() => {
      if (Date.now() - this.#lastFrameAt > SILENCE_TIMEOUT_MS) {
        // Force the reconnect path: a silent socket is indistinguishable from a dead one.
        this.#socket?.close(4000, 'heartbeat timeout')
        return
      }
      this.send({ type: 'ping' })
    }, HEARTBEAT_MS)
  }

  #teardownTimers(): void {
    if (this.#heartbeatTimer !== null) {
      clearInterval(this.#heartbeatTimer)
      this.#heartbeatTimer = null
    }
  }
}

function decodeFrame(raw: unknown): ServerFrame | null {
  if (typeof raw !== 'string') return null
  try {
    const parsed: unknown = JSON.parse(raw)
    if (typeof parsed !== 'object' || parsed === null) return null
    const type = (parsed as { type?: unknown }).type
    if (typeof type !== 'string') return null
    return parsed as ServerFrame
  } catch {
    return null
  }
}
