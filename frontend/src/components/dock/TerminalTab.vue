<script setup lang="ts">
/**
 * Persistent interactive terminal tab — Vue 3 port of DeepSeek Harness
 * `ui-sidebar-terminal`.
 *
 * Creates or attaches to a session terminal at
 * `/api/sessions/{id}/terminals/{tid}/ws`, renders a dark monospace viewport
 * (`data-terminal-surface`) with safe ANSI SGR color parsing and control
 * sequence stripping, command history, Ctrl+C interrupt, Clear, Reconnect,
 * and Kill controls.
 */
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import {
  createTerminal,
  deleteTerminal,
  terminalWsUrl,
  type TerminalInfo,
} from '@/api/workspace'
import Icon from '@/components/common/Icon.vue'

const MAX_BUFFER_CHARS = 180_000

const props = withDefaults(
  defineProps<{
    sessionId: string
    terminalId?: string
  }>(),
  {
    terminalId: undefined,
  },
)

const emit = defineEmits<{
  created: [info: TerminalInfo]
  exited: [exitCode: number | null]
}>()

type SocketStatus = 'idle' | 'creating' | 'connecting' | 'open' | 'exited' | 'closed' | 'error'

interface AnsiStyle {
  fg: string | null
  bg: string | null
  bold: boolean
  dim: boolean
  italic: boolean
  underline: boolean
}

interface AnsiSegment {
  text: string
  style: AnsiStyle
}

const ANSI_FG: Record<number, string> = {
  30: '#4b5263',
  31: '#f25a5a',
  32: '#4ed17e',
  33: '#f7ad31',
  34: '#60a5fa',
  35: '#c084fc',
  36: '#38bdf8',
  37: '#e5e7eb',
  90: '#7f848e',
  91: '#ff7b7b',
  92: '#6ee7a0',
  93: '#fcd34d',
  94: '#93c5fd',
  95: '#d8b4fe',
  96: '#67e8f9',
  97: '#ffffff',
}

const ANSI_BG: Record<number, string> = {
  40: '#1f232a',
  41: 'rgb(242 90 90 / 24%)',
  42: 'rgb(78 209 126 / 22%)',
  43: 'rgb(247 173 49 / 22%)',
  44: 'rgb(96 165 250 / 22%)',
  45: 'rgb(192 132 252 / 22%)',
  46: 'rgb(56 189 248 / 22%)',
  47: 'rgb(229 231 235 / 18%)',
}

function emptyStyle(): AnsiStyle {
  return { fg: null, bg: null, bold: false, dim: false, italic: false, underline: false }
}

/**
 * Strip non-SGR escape sequences (OSC, cursor moves, carriage resets) and
 * convert SGR (`\x1b[...m`) into styled segments without using `v-html`.
 */
function parseAnsi(raw: string): AnsiSegment[] {
  // Normalize CRLF -> LF, strip OSC (`\x1b]...\x07` or `\x1b]...\x1b\\`), and non-m CSI codes.
  const cleaned = raw
    .replace(/\r\n/g, '\n')
    .replace(/\r/g, '\n')
    .replace(/\u001b\][^\u0007\u001b]*(?:\u0007|\u001b\\)/g, '')
    .replace(/\u001b\[[0-9;?]*[A-LN-Za-z]/g, '')
    .replace(/\u001b[()][0-9A-Za-z]/g, '')

  const segments: AnsiSegment[] = []
  const sgrRegex = /\u001b\[([0-9;]*)m/g
  let cursor = 0
  let style = emptyStyle()
  let match: RegExpExecArray | null

  while ((match = sgrRegex.exec(cleaned)) !== null) {
    if (match.index > cursor) {
      segments.push({
        text: cleaned.slice(cursor, match.index),
        style: { ...style },
      })
    }
    const rawCodes = match[1] ?? ''
    const codes = rawCodes === '' ? [0] : rawCodes.split(';').map((part) => Number.parseInt(part, 10))
    for (const code of codes) {
      if (Number.isNaN(code) || code === 0) {
        style = emptyStyle()
      } else if (code === 1) {
        style.bold = true
      } else if (code === 2) {
        style.dim = true
      } else if (code === 3) {
        style.italic = true
      } else if (code === 4) {
        style.underline = true
      } else if (code === 22) {
        style.bold = false
        style.dim = false
      } else if (code === 23) {
        style.italic = false
      } else if (code === 24) {
        style.underline = false
      } else if (code === 39) {
        style.fg = null
      } else if (code === 49) {
        style.bg = null
      } else if (ANSI_FG[code] !== undefined) {
        style.fg = ANSI_FG[code]!
      } else if (ANSI_BG[code] !== undefined) {
        style.bg = ANSI_BG[code]!
      }
    }
    cursor = match.index + match[0].length
  }

  if (cursor < cleaned.length) {
    segments.push({ text: cleaned.slice(cursor), style: { ...style } })
  }
  return segments
}

const activeTerminalId = ref<string | null>(props.terminalId ?? null)
const terminalMeta = ref<TerminalInfo | null>(null)
const status = ref<SocketStatus>('idle')
const errorMessage = ref<string | null>(null)
const exitCode = ref<number | null>(null)
const rawOutput = ref('')
const commandInput = ref('')
const history = ref<string[]>([])
const historyIndex = ref(-1)
const stickToBottom = ref(true)

const viewportRef = ref<HTMLElement | null>(null)
const inputRef = ref<HTMLInputElement | null>(null)

let socket: WebSocket | null = null
let disposed = false

const renderedSegments = computed<AnsiSegment[]>(() => parseAnsi(rawOutput.value))

const statusLabel = computed(() => {
  switch (status.value) {
    case 'creating':
      return '启动中…'
    case 'connecting':
      return '连接中…'
    case 'open':
      return '已连接'
    case 'exited':
      return exitCode.value === null ? '已退出' : `已退出 (${exitCode.value})`
    case 'error':
      return '连接异常'
    case 'closed':
      return '已断开'
    default:
      return '未连接'
  }
})

function appendOutput(chunk: string): void {
  if (chunk === '') return
  let next = rawOutput.value + chunk
  if (next.length > MAX_BUFFER_CHARS) {
    next = next.slice(next.length - MAX_BUFFER_CHARS)
  }
  rawOutput.value = next
  if (stickToBottom.value) {
    void nextTick(() => {
      const el = viewportRef.value
      if (el) el.scrollTop = el.scrollHeight
    })
  }
}

function onViewportScroll(): void {
  const el = viewportRef.value
  if (!el) return
  stickToBottom.value = el.scrollHeight - el.scrollTop - el.clientHeight < 28
}

function closeSocketOnly(): void {
  if (socket !== null) {
    const closing = socket
    socket = null
    if (closing.readyState === WebSocket.OPEN || closing.readyState === WebSocket.CONNECTING) {
      closing.close()
    }
  }
}

function sendFrame(payload: Record<string, unknown>): boolean {
  if (socket === null || socket.readyState !== WebSocket.OPEN) return false
  socket.send(JSON.stringify(payload))
  return true
}

function connectSocket(terminalId: string): void {
  closeSocketOnly()
  if (disposed) return
  status.value = 'connecting'
  errorMessage.value = null
  exitCode.value = null

  let ws: WebSocket
  try {
    ws = new WebSocket(terminalWsUrl(props.sessionId, terminalId))
  } catch (err) {
    status.value = 'error'
    errorMessage.value = err instanceof Error ? err.message : '无法创建终端连接'
    return
  }
  socket = ws

  ws.addEventListener('open', () => {
    if (socket !== ws) return
    status.value = 'open'
    errorMessage.value = null
    void nextTick(() => inputRef.value?.focus())
  })

  ws.addEventListener('message', (event: MessageEvent<string>) => {
    if (socket !== ws) return
    const raw = typeof event.data === 'string' ? event.data : ''
    if (raw === '') return
    try {
      const parsed: unknown = JSON.parse(raw)
      if (typeof parsed === 'object' && parsed !== null) {
        const frame = parsed as Record<string, unknown>
        const type = typeof frame.type === 'string' ? frame.type : ''
        if (type === 'output' || type === 'data' || type === 'stdout' || type === 'stderr' || type === 'snapshot' || type === 'history') {
          if (typeof frame.data === 'string') appendOutput(frame.data)
          else if (typeof frame.text === 'string') appendOutput(frame.text)
          return
        }
        if (type === 'exit' || type === 'closed') {
          const code = typeof frame.exitCode === 'number' ? frame.exitCode : null
          exitCode.value = code
          status.value = 'exited'
          appendOutput(`\n[进程已退出${code === null ? '' : `，退出码 ${code}`}]\n`)
          emit('exited', code)
          return
        }
        if (type === 'error') {
          const nested =
            typeof frame.error === 'object' && frame.error !== null
              ? (frame.error as Record<string, unknown>).message
              : undefined
          const msg =
            typeof nested === 'string'
              ? nested
              : typeof frame.message === 'string'
                ? frame.message
                : '终端发生错误'
          errorMessage.value = msg
          appendOutput(`\n[错误] ${msg}\n`)
          return
        }
        if (type === 'ping') {
          sendFrame({ type: 'pong' })
          return
        }
        if (type === 'pong') return
      }
    } catch {
      // Plain text terminal chunk.
    }
    appendOutput(raw)
  })

  ws.addEventListener('close', () => {
    if (socket !== ws) return
    socket = null
    if (status.value !== 'exited') {
      status.value = 'closed'
    }
  })

  ws.addEventListener('error', () => {
    if (socket !== ws) return
    status.value = 'error'
    errorMessage.value = '终端 WebSocket 连接中断'
  })
}

async function ensureAndConnect(forceNew = false): Promise<void> {
  if (!props.sessionId || disposed) return
  closeSocketOnly()
  errorMessage.value = null

  if (!forceNew && activeTerminalId.value) {
    connectSocket(activeTerminalId.value)
    return
  }

  status.value = 'creating'
  try {
    const info = await createTerminal(props.sessionId, { cols: 100, rows: 28 })
    if (disposed) return
    terminalMeta.value = info
    activeTerminalId.value = info.id
    emit('created', info)
    connectSocket(info.id)
  } catch (err) {
    if (disposed) return
    status.value = 'error'
    errorMessage.value = err instanceof Error ? err.message : '创建终端失败'
  }
}

function submitCommand(): void {
  const cmd = commandInput.value
  commandInput.value = ''
  historyIndex.value = -1
  if (cmd.trim() !== '') {
    history.value = [...history.value.slice(-49), cmd]
  }
  sendFrame({ type: 'input', data: `${cmd}\n` })
}

function onInputKeydown(event: KeyboardEvent): void {
  if (event.key === 'ArrowUp') {
    if (history.value.length === 0) return
    event.preventDefault()
    const nextIdx = historyIndex.value === -1 ? history.value.length - 1 : Math.max(0, historyIndex.value - 1)
    historyIndex.value = nextIdx
    commandInput.value = history.value[nextIdx] ?? ''
  } else if (event.key === 'ArrowDown') {
    if (historyIndex.value === -1) return
    event.preventDefault()
    if (historyIndex.value >= history.value.length - 1) {
      historyIndex.value = -1
      commandInput.value = ''
    } else {
      historyIndex.value += 1
      commandInput.value = history.value[historyIndex.value] ?? ''
    }
  } else if (event.ctrlKey && (event.key === 'c' || event.key === 'C') && commandInput.value === '') {
    event.preventDefault()
    sendInterrupt()
  }
}

function sendInterrupt(): void {
  sendFrame({ type: 'input', data: '\u0003' })
}

function clearBuffer(): void {
  rawOutput.value = ''
}

function reconnect(): void {
  if (status.value === 'exited' || activeTerminalId.value === null) {
    void ensureAndConnect(true)
  } else {
    connectSocket(activeTerminalId.value)
  }
}

async function killTerminal(): Promise<void> {
  const tid = activeTerminalId.value
  closeSocketOnly()
  if (tid) {
    try {
      await deleteTerminal(props.sessionId, tid)
    } catch {
      // Best-effort server cleanup.
    }
  }
  status.value = 'exited'
  appendOutput('\n[终端已终止]\n')
}

function segmentInlineStyle(style: AnsiStyle): Record<string, string> {
  const out: Record<string, string> = {}
  if (style.fg) out.color = style.fg
  if (style.bg) out.backgroundColor = style.bg
  if (style.bold) out.fontWeight = '600'
  if (style.dim) out.opacity = '0.65'
  if (style.italic) out.fontStyle = 'italic'
  if (style.underline) out.textDecoration = 'underline'
  return out
}

watch(
  [() => props.sessionId, () => props.terminalId],
  ([, nextTid]) => {
    if (nextTid && nextTid !== activeTerminalId.value) {
      activeTerminalId.value = nextTid
    }
    void ensureAndConnect(false)
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  disposed = true
  closeSocketOnly()
})
</script>

<template>
  <div class="term-tab">
    <header class="term-tab__bar">
      <div class="term-tab__status">
        <span class="term-tab__dot" :class="`is-${status}`" aria-hidden="true" />
        <span class="term-tab__status-label">{{ statusLabel }}</span>
        <span v-if="terminalMeta?.shell" class="term-tab__meta ellipsis">{{ terminalMeta.shell }}</span>
        <span v-else-if="activeTerminalId" class="term-tab__meta ellipsis">{{ activeTerminalId.slice(0, 8) }}</span>
      </div>

      <div class="term-tab__actions">
        <button
          type="button"
          class="term-tab__btn"
          :disabled="status !== 'open'"
          title="发送中断信号 (Ctrl+C)"
          @click="sendInterrupt"
        >
          Ctrl+C
        </button>
        <button type="button" class="term-tab__btn" title="清空屏幕输出" @click="clearBuffer">
          清空
        </button>
        <button type="button" class="term-tab__btn" title="重新连接终端" @click="reconnect">
          <Icon name="refresh" :size="11" />
          重连
        </button>
        <button
          type="button"
          class="term-tab__btn term-tab__btn--danger"
          :disabled="activeTerminalId === null"
          title="终止终端进程"
          @click="killTerminal"
        >
          终止
        </button>
      </div>
    </header>

    <div v-if="errorMessage !== null" class="term-tab__error" role="alert">
      <Icon name="warning" :size="13" />
      <span>{{ errorMessage }}</span>
    </div>

    <div
      ref="viewportRef"
      class="term-tab__viewport"
      data-terminal-surface
      @scroll.passive="onViewportScroll"
      @click="inputRef?.focus()"
    >
      <pre v-if="renderedSegments.length > 0" class="term-tab__pre"><span
        v-for="(seg, idx) in renderedSegments"
        :key="idx"
        :style="segmentInlineStyle(seg.style)"
      >{{ seg.text }}</span></pre>
      <div v-else class="term-tab__placeholder">
        {{ status === 'open' ? '终端已就绪，在下方输入命令并按回车执行…' : statusLabel }}
      </div>
    </div>

    <form class="term-tab__input-row" @submit.prevent="submitCommand">
      <span class="term-tab__prompt" aria-hidden="true">$</span>
      <input
        ref="inputRef"
        v-model="commandInput"
        type="text"
        class="term-tab__input"
        :disabled="status !== 'open'"
        placeholder="输入命令后按 Enter 发送（↑/↓ 切换历史）…"
        autocomplete="off"
        spellcheck="false"
        aria-label="终端命令输入"
        @keydown="onInputKeydown"
      />
      <button type="submit" class="term-tab__send" :disabled="status !== 'open'">
        运行
      </button>
    </form>
  </div>
</template>

<style scoped>
.term-tab {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  background: #121418;
  color: #e6e9ef;
}

.term-tab__bar {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 6px 10px;
  border-bottom: 1px solid rgb(255 255 255 / 8%);
  background: #181b21;
}

.term-tab__status {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  font-size: 11.5px;
}

.term-tab__dot {
  flex: none;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #6b7280;
}

.term-tab__dot.is-open {
  background: var(--dsw-static-green-400, #4ed17e);
}

.term-tab__dot.is-connecting,
.term-tab__dot.is-creating {
  background: var(--dsw-static-amber-400, #f7ad31);
}

.term-tab__dot.is-error {
  background: var(--dsw-static-red-400, #f25a5a);
}

.term-tab__status-label {
  flex: none;
  color: #d1d5db;
}

.term-tab__meta {
  font-family: var(--dsh-font-family-terminal, var(--ds-font-family-code, var(--font-mono)));
  font-size: 11px;
  color: #8b949e;
}

.term-tab__actions {
  display: flex;
  align-items: center;
  gap: 4px;
  flex: none;
}

.term-tab__btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 22px;
  padding: 0 7px;
  border-radius: 5px;
  border: 1px solid rgb(255 255 255 / 12%);
  background: rgb(255 255 255 / 4%);
  color: #cbd5e1;
  font-size: 11px;
  cursor: pointer;
}

.term-tab__btn:hover:not(:disabled) {
  background: rgb(255 255 255 / 11%);
  color: #fff;
}

.term-tab__btn:disabled {
  opacity: 0.4;
  cursor: default;
}

.term-tab__btn--danger {
  color: #fca5a5;
  border-color: rgb(242 90 90 / 28%);
}

.term-tab__btn--danger:hover:not(:disabled) {
  background: rgb(242 90 90 / 18%);
  color: #fecaca;
}

.term-tab__error {
  flex: none;
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 6px 10px;
  background: rgb(242 90 90 / 14%);
  color: #fca5a5;
  font-size: 11.5px;
}

.term-tab__viewport {
  flex: 1;
  min-height: 0;
  overflow: auto;
  padding: 10px 12px;
  font-family: var(--dsh-font-family-terminal, var(--ds-font-family-code, var(--font-mono)));
  font-size: var(--dsh-terminal-font-size, 13px);
  line-height: 1.55;
  cursor: text;
}

.term-tab__pre {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
  font: inherit;
}

.term-tab__placeholder {
  color: #6e7681;
  font-size: 12px;
}

.term-tab__input-row {
  flex: none;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 7px 10px;
  border-top: 1px solid rgb(255 255 255 / 9%);
  background: #161920;
}

.term-tab__prompt {
  flex: none;
  color: var(--dsw-static-deepseek-400, #7aaaff);
  font-family: var(--dsh-font-family-terminal, var(--ds-font-family-code, var(--font-mono)));
  font-weight: 600;
  font-size: 13px;
  user-select: none;
}

.term-tab__input {
  flex: 1;
  min-width: 0;
  border: none;
  background: transparent;
  color: #f3f4f6;
  font-family: var(--dsh-font-family-terminal, var(--ds-font-family-code, var(--font-mono)));
  font-size: var(--dsh-terminal-font-size, 13px);
}

.term-tab__input::placeholder {
  color: #6b7280;
}

.term-tab__input:focus {
  outline: none;
}

.term-tab__send {
  flex: none;
  height: 24px;
  padding: 0 10px;
  border-radius: 5px;
  border: none;
  background: var(--dsw-static-deepseek-500, #4176e6);
  color: #fff;
  font-size: 11.5px;
  font-weight: 500;
  cursor: pointer;
}

.term-tab__send:hover:not(:disabled) {
  background: var(--dsw-static-deepseek-450, #5686fe);
}

.term-tab__send:disabled {
  opacity: 0.4;
  cursor: default;
}

.ellipsis {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
