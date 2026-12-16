<script setup lang="ts">
/**
 * Structured Composer — 1:1 Vue 3 port of DeepSeek Harness `ui-conversation` InputBar.
 *
 * Features:
 * - Auto-growing textarea with IME guard & Enter / Shift+Enter
 * - `/` SlashCommandPalette with live fuzzy filtering & direct execution
 * - `@` MentionPalette querying session workspace files
 * - ArrowUp / ArrowDown prompt history navigation
 * - Image & file attachment upload (button, paste, drag-and-drop) + AttachmentGallery lightbox
 * - Quote preview chip from TurnFooter
 * - ModelPicker + PermissionPresetPicker + Queue-while-running + Stop
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import { useSessionStore } from '@/stores/session'
import { useInteractionStore } from '@/stores/interaction'
import { usePreferencesStore } from '@/stores/preferences'
import { useContextPluginStore } from '@/stores/contextPlugin'
import { sessionGoal, type SessionGoal } from '@/api/http'
import { executeSlashCommand } from '@/api/phase4'
import type { SessionContextDetailPayload } from '@/api/contextInsights'
import AgentPanel from './AgentPanel.vue'
import ModelPicker from './ModelPicker.vue'
import { observeControlRow } from './controlRowLayout'
import PermissionPresetPicker from '@/components/interaction/PermissionPresetPicker.vue'
import AttachmentGallery from '@/components/interaction/AttachmentGallery.vue'
import SlashCommandPalette, { type UnifiedCommandItem } from '@/components/interaction/SlashCommandPalette.vue'
import MentionPalette from '@/components/interaction/MentionPalette.vue'
import Icon from '@/components/common/Icon.vue'

const props = withDefaults(
  defineProps<{
    quotedText?: string | null
  }>(),
  {
    quotedText: null,
  },
)

const emit = defineEmits<{
  'clear-quote': []
}>()

const store = useSessionStore()
const interaction = useInteractionStore()
const preferences = usePreferencesStore()
const contextPlugin = useContextPluginStore()
const { sessionId, running, sending, sendError, status, draftPrompt, draftSeq, draftCwd } = storeToRefs(store)
const { commands } = storeToRefs(interaction)

const draft = ref(draftPrompt.value || '')
const composerCard = ref<HTMLElement | null>(null)
const composerBar = ref<HTMLElement | null>(null)
const textarea = ref<HTMLTextAreaElement | null>(null)
let disposeControlRow: (() => void) | null = null
const fileInput = ref<HTMLInputElement | null>(null)
const permPickerRef = ref<{ openMenu?: () => void } | null>(null)
const modelPickerRef = ref<{ openPicker?: (view?: 'root' | 'model' | 'effort') => void } | null>(null)
const dragOver = ref(false)
let dragDepth = 0
const commandNotice = ref<string | null>(null)
const plusMenuOpen = ref(false)
const planToggling = ref(false)
const MAX_HEIGHT = 220

const goal = ref<SessionGoal | null>(null)
const changingGoal = ref(false)
let goalRequest = 0

async function refreshGoal(): Promise<void> {
  const sid = sessionId.value
  const request = ++goalRequest
  if (!sid) return
  try {
    const current = await sessionGoal(sid)
    if (request === goalRequest) goal.value = current
  } catch (error) {
    if (request === goalRequest) commandNotice.value = String(error)
  }
}

watch(sessionId, () => {
  goal.value = null
  void refreshGoal()
}, { immediate: true })
watch(running, (active) => {
  if (!active) void refreshGoal()
})

let goalTimer: number | undefined
watch(() => goal.value?.armed, armed => {
  window.clearInterval(goalTimer)
  if (armed) goalTimer = window.setInterval(() => { if (!changingGoal.value) void refreshGoal() }, 1800)
})
onBeforeUnmount(() => window.clearInterval(goalTimer))

async function changeGoal(action: 'pause' | 'resume' | 'clear'): Promise<void> {
  const sid = sessionId.value
  if (!sid || !goal.value || changingGoal.value) return
  changingGoal.value = true
  goalRequest++
  commandNotice.value = null
  try {
    const updated = await sessionGoal(sid, { action, updatedAt: goal.value.updatedAt })
    if (sessionId.value === sid) {
      goalRequest++
      goal.value = updated
    }
  } catch (error) {
    if (sessionId.value === sid) {
      commandNotice.value = error instanceof Error ? error.message : String(error)
      await refreshGoal()
    }
  } finally {
    changingGoal.value = false
  }
}

const activePlan = computed(() => (sessionId.value ? interaction.planOf(sessionId.value) : null))
const isPlanActive = computed(
  () =>
    activePlan.value?.status === 'active' ||
    activePlan.value?.status === 'drafting' ||
    activePlan.value?.status === 'awaiting_approval',
)

async function ensureSession(): Promise<string | null> {
  if (sessionId.value) return sessionId.value
  return await store.createNewSession(draftCwd.value ?? store.cwd ?? undefined)
}

async function togglePlanMode(): Promise<void> {
  if (planToggling.value) return
  plusMenuOpen.value = false
  planToggling.value = true
  commandNotice.value = null
  try {
    const sid = await ensureSession()
    if (!sid) return
    const nextArg = isPlanActive.value ? 'off' : 'on'
    const res = await executeSlashCommand(sid, 'plan', nextArg)
    await interaction.loadSessionInteractions(sid)
    if (res.message) commandNotice.value = res.message
  } catch (err) {
    commandNotice.value = err instanceof Error ? err.message : '切换计划模式失败'
  } finally {
    planToggling.value = false
  }
}

function togglePlusMenu(): void {
  const next = !plusMenuOpen.value
  plusMenuOpen.value = next
  if (next) {
    slashSelectedIndex.value = 0
    dismissedSlashDraft.value = null
    textarea.value?.focus()
  }
}

async function dispatchUnifiedItem(item: UnifiedCommandItem): Promise<void> {
  const name = item.name.toLowerCase()
  plusMenuOpen.value = false
  dismissedSlashDraft.value = null

  // If opened by typing `/...`, strip the triggering token cleanly (mirrors `consumeVia`).
  if (slashQuery.value !== null) {
    draft.value = ''
  }

  // Commands expecting trailing arguments claim the input box (`leadingClaim` in `ui-commands/service.ts`).
  if (item.requiresArgs || name === 'goal' || name === 'feedback' || name === 'fork') {
    draft.value = `/${name} `
    await nextTick()
    resize()
    textarea.value?.focus()
    const end = draft.value.length
    textarea.value?.setSelectionRange(end, end)
    return
  }

  // Action / popup / bare host commands run immediately (`ui-commands/service.ts` L255–278).
  if (name === 'file') {
    fileInput.value?.click()
    return
  }
  if (name === 'plan') {
    await togglePlanMode()
    return
  }
  if (name === 'context') {
    const sid = await ensureSession()
    if (sid) {
      try {
        const res = await executeSlashCommand(sid, 'context', '')
        contextPlugin.openContextModal(sid, res.data as SessionContextDetailPayload | undefined)
        commandNotice.value = res.message || null
      } catch {
        contextPlugin.openContextModal(sid)
      }
    }
    return
  }
  if (name === 'compact') {
    const sid = await ensureSession()
    if (!sid) return
    const ok = await store.compactNow()
    commandNotice.value = ok ? '上下文压缩已完成' : (store.compact.error ?? '当前没有可压缩的内容')
    return
  }
  if (name === 'permission') {
    const sid = await ensureSession()
    if (sid) {
      await nextTick()
      permPickerRef.value?.openMenu?.()
    }
    return
  }
  if (name === 'model') {
    modelPickerRef.value?.openPicker?.('model')
    return
  }
  if (name === 'export') {
    if (sessionId.value) {
      if (await store.exportCurrent()) commandNotice.value = '已开始下载当前会话日志'
    } else {
      commandNotice.value = '当前为空白会话，暂无可导出的日志'
    }
    return
  }
  if (name === 'clear') {
    store.startDraftSession({ cwd: draftCwd.value ?? store.cwd ?? null, prompt: '' })
    return
  }

  const sid = await ensureSession()
  if (!sid) return
  try {
    const res = await executeSlashCommand(sid, name, '')
    commandNotice.value = res.message || `/${name} 已执行`
    await interaction.loadSessionInteractions(sid)
  } catch (err) {
    commandNotice.value = err instanceof Error ? err.message : String(err)
  }
}

function onComposerPointerDown(event: PointerEvent): void {
  if (!commandMenuOpen.value) return
  const target = event.target as Element | null
  if (!target) return
  if (target.closest('[data-trigger-menu]') || target.closest('.composer__card')) return
  plusMenuOpen.value = false
  if (slashQuery.value !== null) {
    dismissedSlashDraft.value = draft.value
  }
}

// Prompt history per browser session
const promptHistory = ref<string[]>([])
const historyCursor = ref<number>(-1)

// Unified trigger palette state (shared by `+` launcher and `/` typing)
const slashSelectedIndex = ref(0)
const dismissedSlashDraft = ref<string | null>(null)
const mentionSelectedIndex = ref(0)
const slashPaletteRef = ref<{ filteredItems?: UnifiedCommandItem[] } | null>(null)
const mentionPaletteRef = ref<{ filteredItems?: { kind: 'file' | 'session'; label: string; value: string }[] } | null>(null)

const attachmentKey = computed(() => sessionId.value ?? '__draft__')
const draftAttachments = computed(() => interaction.attachmentsBySession[attachmentKey.value] ?? [])

const slashQuery = computed<string | null>(() => {
  const val = draft.value
  if (!val.startsWith('/')) return null
  // URL carve-out matching `ui-input-trigger/src/core/detect.ts`
  if (val.startsWith('//')) return null
  const firstLine = val.split('\n')[0] ?? ''
  if (firstLine.includes(' ') || firstLine.includes('\t')) return null
  return firstLine.slice(1)
})

const slashOpen = computed(
  () => slashQuery.value !== null && dismissedSlashDraft.value !== draft.value,
)

const commandMenuOpen = computed(() => plusMenuOpen.value || slashOpen.value)
const commandMenuQuery = computed(() => (slashOpen.value ? (slashQuery.value ?? '') : ''))

const mentionMatch = computed<{ start: number; query: string } | null>(() => {
  const el = textarea.value
  const pos = el?.selectionStart ?? draft.value.length
  const prefix = draft.value.slice(0, pos)
  const m = /(?:^|\s)@([^\s@]*)$/u.exec(prefix)
  if (!m) return null
  const query = m[1] ?? ''
  return { start: pos - query.length - 1, query }
})
const mentionOpen = computed(() => !slashOpen.value && mentionMatch.value !== null && sessionId.value !== null)

watch(slashQuery, () => {
  slashSelectedIndex.value = 0
  if (plusMenuOpen.value && slashQuery.value !== null) {
    // Once typing `/` after opening via `+`, hand off cleanly to `/` tracking.
    plusMenuOpen.value = false
  }
})
watch(draft, (val) => {
  if (dismissedSlashDraft.value !== null && dismissedSlashDraft.value !== val) {
    dismissedSlashDraft.value = null
  }
  if (plusMenuOpen.value && val.trim() !== '' && !val.startsWith('/')) {
    plusMenuOpen.value = false
  }
})
watch(
  () => mentionMatch.value?.query,
  () => {
    mentionSelectedIndex.value = 0
  },
)

const submitting = ref(false)
const canSend = computed(
  () =>
    !submitting.value && !sending.value &&
    (draft.value.trim() !== '' || draftAttachments.value.length > 0),
)

const placeholder = computed(() => {
  if (running.value) return '模型正在运行，可继续发送排队或点停止中断…'
  return '描述你想要构建的内容，/ 调用指令，@ 文件或对话'
})

function resize(): void {
  const element = textarea.value
  if (element === null) return
  element.style.height = 'auto'
  element.style.height = `${Math.min(element.scrollHeight, MAX_HEIGHT)}px`
  element.style.overflowY = element.scrollHeight > MAX_HEIGHT ? 'auto' : 'hidden'
}

watch(draftSeq, async () => {
  if (draftPrompt.value !== '') {
    draft.value = draftPrompt.value
    store.clearDraftPrompt()
    await nextTick()
    resize()
    textarea.value?.focus()
    const end = draft.value.length
    textarea.value?.setSelectionRange(end, end)
  } else {
    draft.value = ''
    await nextTick()
    resize()
    textarea.value?.focus()
  }
})

watch(draft, async () => {
  await nextTick()
  resize()
})

onMounted(() => {
  if (draftPrompt.value !== '') {
    draft.value = draftPrompt.value
    store.clearDraftPrompt()
  }
  resize()
  if (composerBar.value !== null) {
    disposeControlRow = observeControlRow(composerBar.value)
  }
  textarea.value?.focus()
  void interaction.loadCommands()
  window.addEventListener('pointerdown', onComposerPointerDown, true)
  document.addEventListener('paste', onDocumentPaste)
  document.addEventListener('dragenter', onDocDragEnter)
  document.addEventListener('dragover', onDocDragOver)
  document.addEventListener('dragleave', onDocDragLeave)
  document.addEventListener('drop', onDocDrop)
  window.addEventListener('dragend', resetDragOverlay)
})

onBeforeUnmount(() => {
  disposeControlRow?.()
  disposeControlRow = null
  window.removeEventListener('pointerdown', onComposerPointerDown, true)
  document.removeEventListener('paste', onDocumentPaste)
  document.removeEventListener('dragenter', onDocDragEnter)
  document.removeEventListener('dragover', onDocDragOver)
  document.removeEventListener('dragleave', onDocDragLeave)
  document.removeEventListener('drop', onDocDrop)
  window.removeEventListener('dragend', resetDragOverlay)
})

function selectUnifiedCommand(item: UnifiedCommandItem): void {
  void dispatchUnifiedItem(item)
}

function selectMention(item: { kind: 'file' | 'session'; label: string; value: string }): void {
  const match = mentionMatch.value
  if (!match) return
  const pos = textarea.value?.selectionStart ?? draft.value.length
  const before = draft.value.slice(0, match.start)
  const after = draft.value.slice(pos)
  const value = item.kind === 'file' && /\s/u.test(item.value) ? `"${item.value}"` : item.value
  draft.value = `${before}@${value} ${after}`
  void nextTick(() => {
    if (textarea.value) {
      const nextPos = before.length + value.length + 2
      textarea.value.focus()
      textarea.value.setSelectionRange(nextPos, nextPos)
    }
  })
}

/**
 * 1:1 port of `ui-conversation/src/client/input/file-intake.ts:clipboardFiles`.
 * Reads `transfer.items` first (supporting clipboard screenshots & Explorer file copies)
 * and falls back to `transfer.files` when `items` yields no files.
 */
function clipboardFiles(transfer: DataTransfer): { files: File[]; directories: Set<File> } {
  const files: File[] = []
  const directories = new Set<File>()
  if (transfer.items && transfer.items.length > 0) {
    for (const item of Array.from(transfer.items)) {
      if (item.kind !== 'file') continue
      const file = item.getAsFile()
      if (file === null) continue
      files.push(file)
      const withEntry = item as DataTransferItem & { webkitGetAsEntry?: () => { isDirectory?: boolean } | null }
      if (typeof withEntry.webkitGetAsEntry === 'function' && withEntry.webkitGetAsEntry()?.isDirectory === true) {
        directories.add(file)
      }
    }
  }
  if (files.length === 0 && transfer.files && transfer.files.length > 0) {
    files.push(...Array.from(transfer.files))
  }
  return { files, directories }
}

/** 1:1 port of `ui-attachment/src/client/drop-events.ts:droppedDirectories`. */
function droppedDirectories(dataTransfer: DataTransfer, files: readonly File[]): Set<File> {
  const directories = new Set<File>()
  if (!dataTransfer.items) return directories
  let fileIndex = 0
  for (const item of Array.from(dataTransfer.items)) {
    if (item.kind !== 'file') continue
    const file = files[fileIndex++]
    const withEntry = item as DataTransferItem & { webkitGetAsEntry?: () => { isDirectory?: boolean } | null }
    if (typeof withEntry.webkitGetAsEntry !== 'function') continue
    if (withEntry.webkitGetAsEntry()?.isDirectory !== true) continue
    if (file !== undefined) directories.add(file)
  }
  return directories
}

const EDITABLE_SELECTOR = 'input, textarea, select, [contenteditable]:not([contenteditable="false"])'

function isComposerAddressable(): boolean {
  const card = composerCard.value
  if (!card || !card.isConnected) return false
  if (card.closest('[inert], [hidden]') !== null) return false
  const modals = Array.from(document.querySelectorAll('[role="dialog"][aria-modal="true"]'))
  const foreground = modals.at(-1)
  if (foreground && !foreground.contains(card)) return false
  return true
}

async function handleFiles(files: FileList | File[], directories?: ReadonlySet<File>): Promise<void> {
  const arr = Array.from(files)
  if (arr.length === 0) return
  const validFiles: File[] = []
  let skippedDirectories = 0
  for (const file of arr) {
    if (directories?.has(file)) {
      skippedDirectories += 1
      continue
    }
    validFiles.push(file)
  }
  if (skippedDirectories > 0) {
    commandNotice.value = '暂不支持直接拖入或粘贴文件夹，请选择图片或文件'
  }
  if (validFiles.length === 0) return

  const key = attachmentKey.value
  const failures: string[] = []
  for (const file of validFiles) {
    const result = await interaction.addDraftAttachment(key, file)
    if (result.failed) {
      failures.push(result.error || `${result.filename} 上传失败`)
    }
  }
  if (failures.length > 0) {
    commandNotice.value = failures[0] ?? '附件上传失败'
  }
  textarea.value?.focus()
}

function onFileChange(event: Event): void {
  const input = event.target as HTMLInputElement
  if (input.files && input.files.length > 0) {
    void handleFiles(input.files)
    input.value = ''
  }
}

/** 1:1 port of `ui-conversation/src/client/input/editor/keymap.ts` PASTE_COMMAND. */
function onPaste(event: ClipboardEvent): void {
  const clipboardData = event.clipboardData
  if (!clipboardData) return
  const { files, directories } = clipboardFiles(clipboardData)
  if (files.length === 0) return
  void handleFiles(files, directories.size === 0 ? undefined : directories)
  const text = clipboardData.getData('text/plain')
  if (text === '') {
    event.preventDefault()
  }
}

/**
 * 1:1 port of `ui-conversation/src/client/input/file-intake.ts` document paste router:
 * allows pasting screenshots anywhere on the page outside other editable controls.
 */
function onDocumentPaste(event: ClipboardEvent): void {
  if (event.defaultPrevented || !event.clipboardData) return
  const firstTarget = event.composedPath()[0] as Partial<Element> | undefined
  if (firstTarget?.closest?.(EDITABLE_SELECTOR) != null) return
  if (!isComposerAddressable()) return
  const { files, directories } = clipboardFiles(event.clipboardData)
  if (files.length === 0) return
  event.preventDefault()
  void handleFiles(files, directories.size === 0 ? undefined : directories)
}

function isFileDrag(event: DragEvent): DataTransfer | null {
  const dt = event.dataTransfer
  if (!dt || !Array.from(dt.types).includes('Files')) return null
  if (!isComposerAddressable()) return null
  return dt
}

function resetDragOverlay(): void {
  dragDepth = 0
  dragOver.value = false
}

/** 1:1 port of `ui-attachment/src/client/drop-events.ts`. */
function onDocDragEnter(event: DragEvent): void {
  if (isFileDrag(event) === null) return
  event.preventDefault()
  dragDepth += 1
  dragOver.value = true
}

function onDocDragOver(event: DragEvent): void {
  const dt = isFileDrag(event)
  if (dt === null) return
  event.preventDefault()
  dt.dropEffect = 'copy'
}

function onDocDragLeave(event: DragEvent): void {
  if (isFileDrag(event) === null) return
  dragDepth = Math.max(0, dragDepth - 1)
  if (dragDepth === 0) dragOver.value = false
  const leftViewport =
    event.clientX <= 0 ||
    event.clientY <= 0 ||
    event.clientX >= window.innerWidth ||
    event.clientY >= window.innerHeight
  if ((event.target === document.documentElement || event.target === document.body) && leftViewport) {
    resetDragOverlay()
  }
}

function onDocDrop(event: DragEvent): void {
  const dt = isFileDrag(event)
  if (dt === null) return
  event.preventDefault()
  resetDragOverlay()
  const files = Array.from(dt.files)
  if (files.length > 0) {
    void handleFiles(files, droppedDirectories(dt, files))
  }
}

async function tryRunSlashCommand(raw: string): Promise<boolean> {
  const trimmed = raw.trim()
  if (!trimmed.startsWith('/')) return false
  const sid = sessionId.value
  if (!sid) return false
  const [head, ...rest] = trimmed.slice(1).split(/\s+/u)
  const name = (head ?? '').toLowerCase()
  const args = rest.join(' ')
  if (!name) return false

  commandNotice.value = null
  if (name === 'clear') {
    await store.createNewSession(store.cwd ?? undefined)
    return true
  }
  if (name === 'export') {
    if (await store.exportCurrent()) commandNotice.value = '已开始下载会话 JSONL 导出文件'
    return true
  }
  if (name === 'fork') {
    if (await store.forkCurrentSession({ title: args || undefined })) {
      commandNotice.value = '已从当前对话创建分支会话'
    }
    return true
  }
  if (name === 'context') {
    try {
      const res = await executeSlashCommand(sid, 'context', args)
      const data = res.data as SessionContextDetailPayload | undefined
      contextPlugin.openContextModal(sid, data)
      commandNotice.value = res.message || null
    } catch {
      contextPlugin.openContextModal(sid)
    }
    return true
  }
  if (name === 'compact') {
    const ok = await store.compactNow()
    commandNotice.value = ok ? '上下文压缩已完成' : (store.compact.error ?? '当前没有可压缩的内容')
    return true
  }
  try {
    const res = await executeSlashCommand(sid, name, args)
    if (name === 'goal' && res.ok) await refreshGoal()
    commandNotice.value = res.message || `/${name} 已执行`
    await interaction.loadSessionInteractions(sid)
    return true
  } catch (err) {
    // Unknown command or non-slash text falls back to ordinary user message.
    if (commands.value.some((c) => c.name.replace(/^\//u, '') === name)) {
      commandNotice.value = err instanceof Error ? err.message : String(err)
      return true
    }
    return false
  }
}

async function submit(): Promise<void> {
  if (!canSend.value) return
  submitting.value = true
  try {
    await submitDraft()
  } finally {
    submitting.value = false
  }
}

async function submitDraft(): Promise<void> {
  const currentAttachments = [...draftAttachments.value]
  if (currentAttachments.some((a) => a.uploading)) {
    commandNotice.value = '附件仍在上传中，请稍候再发送'
    return
  }
  const failedAttachment = currentAttachments.find(
    (a) => a.failed || a.localOnly || !a.id || a.id.startsWith('local-'),
  )
  if (failedAttachment) {
    commandNotice.value =
      failedAttachment.error || `附件「${failedAttachment.filename}」上传失败，请重试或移除后再发送`
    return
  }

  let sid = sessionId.value
  if (!sid) {
    sid = await store.createNewSession(draftCwd.value ?? store.cwd ?? undefined)
    if (!sid) return
  }
  const rawText = draft.value
  const quotePrefix = props.quotedText?.trim()
    ? `> ${props.quotedText.trim().split('\n').join('\n> ')}\n\n`
    : ''

  if (rawText.trim().startsWith('/') && currentAttachments.length === 0) {
    draft.value = ''
    const handled = await tryRunSlashCommand(rawText)
    if (handled) {
      await nextTick()
      resize()
      return
    }
    draft.value = rawText
  }

  const finalText = quotePrefix + rawText
  const attachmentIds = currentAttachments.map((a) => a.id)
  if (rawText.trim()) {
    promptHistory.value = [rawText.trim(), ...promptHistory.value.filter((h) => h !== rawText.trim())].slice(0, 40)
    historyCursor.value = -1
  }

  draft.value = ''
  commandNotice.value = null
  await nextTick()
  resize()

  const accepted = await store.sendMessage(finalText, 'next-turn', attachmentIds)
  if (accepted) {
    for (const id of attachmentIds) interaction.removeDraftAttachment(sid, id)
    emit('clear-quote')
  } else if (!draft.value) {
    draft.value = rawText
  }
}

async function stop(): Promise<void> {
  await store.interrupt()
}

// Guard against browsers / WebView drivers that still emit `keypress` or `beforeinput`
// (`insertLineBreak`) after `keydown` called `preventDefault()` on Enter.
let suppressLineBreakUntil = 0

function armSuppressLineBreak(): void {
  suppressLineBreakUntil = Date.now() + 80
}

function onKeypress(event: KeyboardEvent): void {
  if (event.key === 'Enter' && Date.now() <= suppressLineBreakUntil) {
    event.preventDefault()
  }
}

function onBeforeInput(event: InputEvent): void {
  if (
    (event.inputType === 'insertLineBreak' || event.data === '\n' || event.data === '\r') &&
    Date.now() <= suppressLineBreakUntil
  ) {
    event.preventDefault()
  }
}

function onKeydown(event: KeyboardEvent): void {
  if (event.isComposing || event.keyCode === 229) return

  if (commandMenuOpen.value) {
    const list = slashPaletteRef.value?.filteredItems ?? []
    if (event.key === 'ArrowDown') {
      if (list.length > 0) {
        event.preventDefault()
        slashSelectedIndex.value = (slashSelectedIndex.value + 1) % list.length
        return
      }
    }
    if (event.key === 'ArrowUp') {
      if (list.length > 0) {
        event.preventDefault()
        slashSelectedIndex.value = (slashSelectedIndex.value - 1 + list.length) % list.length
        return
      }
    }
    if ((event.key === 'Tab' && !event.shiftKey) || (event.key === 'Enter' && !event.shiftKey)) {
      const idx = list.length > 0 ? ((slashSelectedIndex.value % list.length) + list.length) % list.length : -1
      const picked = idx >= 0 ? list[idx] : undefined
      if (picked) {
        event.preventDefault()
        event.stopPropagation()
        if (event.key === 'Enter') armSuppressLineBreak()
        selectUnifiedCommand(picked)
        return
      }
    }
    if (event.key === 'Escape' || (event.key === 'Tab' && event.shiftKey)) {
      event.preventDefault()
      plusMenuOpen.value = false
      if (slashQuery.value !== null) {
        dismissedSlashDraft.value = draft.value
      }
      return
    }
  }

  if (mentionOpen.value) {
    const list = mentionPaletteRef.value?.filteredItems ?? []
    if (event.key === 'ArrowDown') {
      event.preventDefault()
      if (list.length > 0) mentionSelectedIndex.value = (mentionSelectedIndex.value + 1) % list.length
      return
    }
    if (event.key === 'ArrowUp') {
      event.preventDefault()
      if (list.length > 0) mentionSelectedIndex.value = (mentionSelectedIndex.value - 1 + list.length) % list.length
      return
    }
    if (event.key === 'Tab' || (event.key === 'Enter' && !event.shiftKey)) {
      const picked = list[mentionSelectedIndex.value]
      if (picked) {
        event.preventDefault()
        if (event.key === 'Enter') armSuppressLineBreak()
        selectMention(picked)
        return
      }
    }
  }

  // Prompt history on Up/Down when input is empty or already navigating history.
  if (event.key === 'ArrowUp' && (draft.value === '' || historyCursor.value >= 0) && promptHistory.value.length > 0) {
    event.preventDefault()
    const next = Math.min(promptHistory.value.length - 1, historyCursor.value + 1)
    historyCursor.value = next
    draft.value = promptHistory.value[next] ?? ''
    return
  }
  if (event.key === 'ArrowDown' && historyCursor.value >= 0) {
    event.preventDefault()
    const next = historyCursor.value - 1
    historyCursor.value = next
    draft.value = next >= 0 ? (promptHistory.value[next] ?? '') : ''
    return
  }

  if (event.key === 'Enter') {
    if (!preferences.sendOnEnter) {
      if (event.ctrlKey || event.metaKey) {
        event.preventDefault()
        armSuppressLineBreak()
        void submit()
      }
      return
    }
    if (event.shiftKey) return
    event.preventDefault()
    armSuppressLineBreak()
    void submit()
  }
}
</script>

<template>
  <div
    class="composer"
    :data-drag-over="dragOver || undefined"
  >
    <div v-if="sendError !== null" class="composer__error" role="alert">
      <Icon name="warning" :size="13" />
      <span>{{ sendError }}</span>
    </div>

    <div v-if="commandNotice !== null" class="composer__notice">
      <span>{{ commandNotice }}</span>
      <button type="button" class="composer__notice-close" @click="commandNotice = null">
        <Icon name="x" :size="12" />
      </button>
    </div>

    <AgentPanel v-if="sessionId" :key="sessionId" :sid="sessionId" />
    <div v-if="goal" class="composer__notice goal-bar">
      <span class="ellipsis" :title="goal.objective">
        {{ goal.status === 'paused' ? '目标已暂停' : goal.status === 'achieved' ? '目标已完成' :
          goal.status === 'blocked' ? (goal.blocker === 'round-limit' ? '轮次耗尽' : '受阻 · ' + goal.blocker) :
          goal.armed ? '自动推进中' : '等待启动' }} · {{ goal.rounds }}/{{ goal.maxRounds }} · {{ goal.objective }}
      </span>
      <button v-if="goal.status !== 'achieved' && (goal.armed || goal.rounds < goal.maxRounds)" type="button" :disabled="changingGoal" @click="changeGoal(goal.armed ? 'pause' : 'resume')">
        {{ goal.armed ? '暂停目标' : '恢复目标' }}
      </button>
      <button type="button" :disabled="changingGoal" @click="changeGoal('clear')">清除目标</button>
    </div>

    <div v-if="quotedText" class="composer__quote">
      <span class="composer__quote-text ellipsis">引用：{{ quotedText }}</span>
      <button type="button" class="composer__notice-close" title="移除引用" @click="emit('clear-quote')">
        <Icon name="x" :size="12" />
      </button>
    </div>

    <div class="composer__palettes">
      <!-- Unified trigger menu shared by `+` launcher and `/` typing (1:1 `ui-input-trigger` MenuView) -->
      <SlashCommandPalette
        ref="slashPaletteRef"
        :open="commandMenuOpen"
        :query="commandMenuQuery"
        :commands="commands"
        :selected-index="slashSelectedIndex"
        :is-plan-active="isPlanActive"
        :context-plugin-enabled="contextPlugin.enabled"
        @select="selectUnifiedCommand"
        @hover="slashSelectedIndex = $event"
      />
      <MentionPalette
        ref="mentionPaletteRef"
        :open="mentionOpen"
        :query="mentionMatch?.query ?? ''"
        :session-id="sessionId"
        :selected-index="mentionSelectedIndex"
        @select="selectMention"
        @close="mentionSelectedIndex = 0"
      />
    </div>

    <div ref="composerCard" class="composer__card" data-composer-card :data-running="running || undefined">
      <AttachmentGallery
        v-if="draftAttachments.length > 0"
        :attachments="draftAttachments"
        @remove="interaction.removeDraftAttachment(attachmentKey, $event)"
        @retry="interaction.retryDraftAttachment(attachmentKey, $event)"
      />

      <ul v-if="store.queuedMessages.length" class="composer__queue" aria-label="排队消息">
        <li v-for="message in store.queuedMessages" :key="message.id">
          <span>排队中</span>
          <template v-for="(block, index) in message.content" :key="index">
            {{ block.type === 'text' ? block.text : block.type === 'image' || block.type === 'file' ? block.attachment.name : '' }}
          </template>
        </li>
      </ul>

      <textarea
        ref="textarea"
        v-model="draft"
        class="composer__input"
        rows="2"
        :placeholder="placeholder"
        aria-label="消息输入框"
        spellcheck="false"
        @keydown="onKeydown"
        @keypress="onKeypress"
        @beforeinput="onBeforeInput"
        @paste="onPaste"
      />

      <div ref="composerBar" class="composer__bar">
        <div class="composer__left">
          <button
            type="button"
            class="composer__add-btn"
            :class="{ 'is-open': plusMenuOpen }"
            title="添加文件或调用指令"
            aria-label="添加文件或调用指令"
            :aria-expanded="plusMenuOpen"
            @mousedown.prevent
            @click="togglePlusMenu"
          >
            <Icon name="plus" :size="16" />
          </button>
          <input
            ref="fileInput"
            type="file"
            multiple
            class="composer__file-input"
            @change="onFileChange"
          />
          <PermissionPresetPicker ref="permPickerRef" :session-id="sessionId ?? '__draft__'" />
          <button
            v-if="isPlanActive"
            type="button"
            class="composer__plan-chip"
            :disabled="planToggling"
            title="点击退出计划模式"
            @click="togglePlanMode"
          >
            <svg class="composer__plan-rest" width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <rect x="3" y="2.5" width="10" height="11" rx="1.6" />
              <path d="M5.5 6h5M5.5 8.5h5M5.5 11h3" />
            </svg>
            <span class="composer__plan-close" aria-hidden="true">×</span>
            <span class="composer__plan-label">计划模式</span>
          </button>
          <span v-if="running && preferences.workDetailsMode === 'verbose'" class="composer__state">
            turn {{ status.turn }} · step {{ status.step }}
          </span>
        </div>

        <div class="composer__right">
          <ModelPicker ref="modelPickerRef" />

          <button
            v-if="running && (draft.trim() !== '' || draftAttachments.length > 0)"
            type="button"
            class="composer__action"
            :disabled="!canSend"
            title="排队发送 (Enter)"
            aria-label="排队发送"
            @click="submit"
          >
            <Icon name="send" :size="15" />
          </button>
          <button
            v-if="running"
            type="button"
            class="composer__action composer__action--stop"
            title="停止当前轮次"
            aria-label="停止当前轮次"
            @click="stop"
          >
            <Icon name="stop" :size="14" />
          </button>
          <button
            v-else
            type="button"
            class="composer__action"
            :disabled="!canSend || sending"
            :title="canSend ? '发送 (Enter)' : '输入内容或附件后发送'"
            aria-label="发送"
            @click="submit"
          >
            <Icon name="send" :size="15" />
          </button>
        </div>
      </div>
    </div>

    <Teleport to="body">
      <div v-if="dragOver" class="composer-drop-mask" role="status" aria-live="polite">
        <div class="composer-drop-mask__box">
          <div class="composer-drop-mask__title">松开鼠标即可添加到对话</div>
          <div class="composer-drop-mask__desc">支持截图、PNG / JPEG / WebP / GIF 图片与常见文件</div>
        </div>
      </div>
    </Teleport>
  </div>
</template>

<style scoped>
.composer__queue { margin: 0; padding: 6px 12px; list-style: none; overflow-wrap: anywhere; }
.composer__queue li span { margin-right: 8px; opacity: .65; }
.composer {
  position: relative;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
  width: 100%;
  padding: 0 var(--dsh-composer-side-clearance, 24px) 4px;
  box-sizing: border-box;
}

.composer > * {
  width: 100%;
  max-width: var(--dsh-composer-card-max-width, 812px);
}

.composer[data-drag-over] .composer__card {
  border-color: var(--dsw-alias-state-business-primary, var(--accent));
  box-shadow: 0 0 0 2px var(--accent-soft);
}

.composer-drop-mask {
  position: fixed;
  inset: 0;
  z-index: 1900;
  display: grid;
  place-items: center;
  background: rgb(255 255 255 / 78%);
  backdrop-filter: blur(4px);
  pointer-events: none;
}

:global(html[data-theme='dark']) .composer-drop-mask {
  background: rgb(15 17 21 / 78%);
}

.composer-drop-mask__box {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  padding: 28px 36px;
  border: 1.5px dashed var(--dsw-alias-state-business-primary, var(--accent));
  border-radius: 18px;
  background: var(--dsw-alias-bg-layer-2, var(--bg-elevated));
  box-shadow: var(--dsw-elevation-panel, var(--shadow-pop));
  text-align: center;
}

.composer-drop-mask__title {
  font-size: 16px;
  font-weight: 500;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.composer-drop-mask__desc {
  font-size: 12.5px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.composer__palettes {
  position: relative;
  width: 100%;
}

.composer__plus-menu {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 8px;
  z-index: 65;
  max-height: min(330px, 44vh);
  overflow-y: auto;
  padding: 6px;
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  border-radius: 16px;
  background: var(--dsw-specific-input-major, var(--bg-elevated));
  box-shadow: var(--dsw-elevation-panel, var(--shadow-pop));
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.composer__plus-group {
  padding: 5px 10px 3px;
  font-size: 12px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.composer__plus-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  height: 32px;
  padding: 0 10px;
  border: 0;
  border-radius: 10px;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 13.5px;
  text-align: left;
  cursor: pointer;
}

.composer__plus-item:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.composer__plus-main {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex: none;
}

.composer__plus-main svg {
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.composer__plus-title {
  font-weight: 500;
}

.composer__plus-tag {
  font-size: 12.5px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.composer__plus-desc {
  font-size: 12.5px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.composer__plan-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 26px;
  padding: 0 10px;
  border: 0;
  border-radius: 999px;
  background: var(--accent-soft, rgb(65 118 230 / 12%));
  color: var(--dsw-alias-state-business-primary, #4176e6);
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
}

.composer__plan-close {
  display: none;
  font-size: 14px;
  line-height: 1;
}

.composer__plan-label {
  display: var(--dsh-composer-perm-text-display, inline);
  white-space: nowrap;
}

.composer__plan-chip:hover .composer__plan-rest {
  display: none;
}

.composer__plan-chip:hover .composer__plan-close {
  display: inline;
}

.composer__error {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 6px 12px;
  border-radius: var(--dsw-radius-md, 10px);
  background: var(--danger-soft);
  color: var(--danger);
  font-size: var(--text-xs);
  font-family: var(--font-mono);
}

.composer__notice,
.composer__quote {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 6px 12px;
  border-radius: var(--dsw-radius-md, 10px);
  border: 0.5px solid var(--border-subtle);
  background: var(--bg-panel);
  color: var(--text-secondary);
  font-size: var(--text-xs);
}

.composer__quote {
  border-left: 3px solid var(--accent);
}

.composer__quote-text {
  min-width: 0;
  flex: 1;
}

.composer__notice-close {
  color: var(--text-muted);
  display: inline-flex;
  align-items: center;
}

/* 1:1 port of InputBar.module.css .card (exact 3080 geometry: 742px, 116px height, 28px radius) */
.composer__card {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 12px 14px 10px;
  border-radius: var(--dsw-radius-panel, 28px);
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  background: var(--dsw-specific-input-major, var(--bg-elevated));
  box-shadow: var(--dsw-elevation-soft, 0 4px 20px rgb(0 0 0 / 5%));
  transition: border-color var(--transition-fast), box-shadow var(--transition-fast);
}

.composer__card:focus-within {
  border-color: var(--dsw-alias-border-l4, var(--border-strong));
}

.composer__input {
  flex: 1;
  width: 100%;
  min-height: 52px;
  max-height: 220px;
  padding: 2px 4px 0 4px;
  border: none;
  outline: none;
  resize: none;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: var(--dsh-content-font-size, 14px);
  line-height: calc(24px + var(--dsh-content-font-delta, 0px));
  text-align: left;
}

.composer__input::placeholder {
  color: var(--dsw-alias-label-caption, var(--text-muted));
}

.composer__bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  /* 1:1 port of InputBar.module.css .row: size container + content-measured two-stage collapse. */
  flex-wrap: wrap;
  gap: 8px 12px;
  padding: 2px 0 0;
  min-width: 0;
  min-height: 32px;
  container-type: inline-size;
}

.composer__bar[data-model-compact] {
  --dsh-composer-model-text-display: none;
  --dsh-composer-model-icon-display: inline-flex;
}

.composer__bar[data-perm-compact] {
  --dsh-composer-perm-text-display: none;
}

.composer__left,
.composer__right {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.composer__right {
  flex: none;
  margin-left: auto;
}

@container (max-width: 560px) {
  .composer__left,
  .composer__right {
    gap: 8px;
  }
}

/* 1:1 port of InputBar.module.css .add */
.composer__add-btn {
  display: grid;
  place-items: center;
  flex: none;
  width: 32px;
  height: 32px;
  border: none;
  border-radius: 999px;
  background: var(--dsw-specific-selector, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  cursor: pointer;
  transition: background var(--transition-fast);
}

.composer__add-btn:hover:not(:disabled) {
  background: var(--dsw-alias-interactive-bg-hover-solid, var(--bg-active));
}

.composer__file-input {
  display: none;
}

.composer__state {
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

/* 1:1 port of InputBar.module.css .primary */
.composer__action {
  display: grid;
  place-items: center;
  width: 32px;
  height: 32px;
  flex: none;
  border: none;
  border-radius: 999px;
  background: var(--dsw-alias-button-info-fill, var(--accent));
  color: var(--dsw-alias-label-on-color, #fff);
  cursor: pointer;
  transition: background var(--transition-fast), opacity var(--transition-fast);
}

.composer__action:hover:not(:disabled) {
  background: var(--dsw-alias-button-info-hover, var(--accent-hover));
}

.composer__action:disabled {
  opacity: 0.35;
  cursor: default;
}

.composer__action--stop {
  background: var(--danger);
}

.goal-bar span { flex: 1; min-width: 0; }
.goal-bar button {
  flex: none;
  padding: 2px 5px;
  border: 0;
  background: transparent;
  color: inherit;
  cursor: pointer;
}
.goal-bar button:hover { text-decoration: underline; }
</style>
