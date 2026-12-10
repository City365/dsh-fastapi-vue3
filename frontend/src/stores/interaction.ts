/**
 * Interaction store — Vue 3 port of DeepSeek Harness Phase 4 interactive controls:
 * permission presets, tool approval queue, user questions, plan mode banners,
 * composer draft attachments, slash commands, and secret masking.
 */
import { defineStore } from 'pinia'
import { ref } from 'vue'
import { ApiError } from '@/api/http'
import {
  answerQuestion,
  attachmentUrl,
  decideSessionPlan,
  executeSlashCommand,
  getSessionPermission,
  getSessionPlan,
  getSessionTeamMode,
  listPendingApprovals,
  listPendingQuestions,
  listSlashCommands,
  resolveApproval,
  setSessionPermission,
  setSessionTeamMode,
  updateSessionPlan,
  uploadAttachment,
  type ApprovalDecision,
  type PendingApproval,
  type PendingQuestion,
  type PermissionPreset,
  type PlanDecision,
  type QuestionAnswers,
  type SessionPlan,
  type SlashCommandInfo,
  type SlashCommandResult,
} from '@/api/phase4'

const SECRET_MASK_STORAGE_KEY = 'dsh.secretMask'

export interface DraftAttachment {
  id: string
  filename: string
  mediaType: string
  sizeBytes: number
  width?: number
  height?: number
  previewUrl?: string
  url?: string
  localOnly?: boolean
  uploading?: boolean
  failed?: boolean
  error?: string
  sourceFile?: File
}

const FALLBACK_COMMANDS: SlashCommandInfo[] = [
  { name: 'plan', description: '进入或查看当前会话的计划模式', argsHint: '[任务目标]', category: '工作流' },
  { name: 'compact', description: '手动压缩当前会话上下文以释放空间', category: '会话' },
  { name: 'permission', description: '切换会话权限预设（read-only / workspace-write / danger-full-access）', argsHint: '<预设>', category: '安全' },
  { name: 'clear', description: '清空当前草稿并开始新的任务思路', category: '会话' },
  { name: 'help', description: '查看可用斜杠命令与快捷操作说明', category: '帮助' },
]

function loadSecretMask(): boolean {
  if (typeof window === 'undefined') return false
  try {
    return window.localStorage.getItem(SECRET_MASK_STORAGE_KEY) === 'true'
  } catch {
    return false
  }
}

function persistSecretMask(enabled: boolean): void {
  if (typeof window !== 'undefined') {
    try {
      window.localStorage.setItem(SECRET_MASK_STORAGE_KEY, enabled ? 'true' : 'false')
    } catch {
      // Ignore storage quota / privacy mode failures.
    }
  }
  syncSecretMaskAttribute(enabled)
}

function syncSecretMaskAttribute(enabled: boolean): void {
  if (typeof document !== 'undefined') {
    document.documentElement.dataset.secretMask = enabled ? 'true' : 'false'
  }
}

function readFileAsDataUrl(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => {
      if (typeof reader.result === 'string') {
        resolve(reader.result)
      } else {
        reject(new Error('无法读取附件内容'))
      }
    }
    reader.onerror = () => reject(reader.error ?? new Error('读取附件失败'))
    reader.readAsDataURL(file)
  })
}

function extractBase64Payload(dataUrl: string): string {
  const commaIdx = dataUrl.indexOf(',')
  return commaIdx >= 0 ? dataUrl.slice(commaIdx + 1) : dataUrl
}

const MIME_BY_EXT: Record<string, string> = {
  png: 'image/png',
  jpg: 'image/jpeg',
  jpeg: 'image/jpeg',
  webp: 'image/webp',
  gif: 'image/gif',
  bmp: 'image/bmp',
  svg: 'image/svg+xml',
  pdf: 'application/pdf',
  txt: 'text/plain',
  md: 'text/markdown',
  json: 'application/json',
  csv: 'text/csv',
}

const EXT_BY_MIME: Record<string, string> = {
  'image/png': 'png',
  'image/jpeg': 'jpg',
  'image/webp': 'webp',
  'image/gif': 'gif',
  'image/bmp': 'bmp',
  'image/svg+xml': 'svg',
  'application/pdf': 'pdf',
}

function inferAttachmentMediaType(file: File): string {
  const raw = (file.type || '').trim().toLowerCase()
  if (raw && raw !== 'application/octet-stream') return raw
  const dot = file.name.lastIndexOf('.')
  if (dot >= 0 && dot < file.name.length - 1) {
    const ext = file.name.slice(dot + 1).toLowerCase()
    const guessed = MIME_BY_EXT[ext]
    if (guessed) return guessed
  }
  return raw || 'application/octet-stream'
}

function normalizeAttachmentFilename(file: File, mediaType: string): string {
  const trimmed = (file.name || '').trim()
  if (trimmed) return trimmed
  const ext = EXT_BY_MIME[mediaType.toLowerCase()] ?? 'bin'
  return mediaType.toLowerCase().startsWith('image/') ? `screenshot.${ext}` : `attachment.${ext}`
}

function createLocalAttachmentId(): string {
  const rand = Math.random().toString(36).slice(2, 8)
  return `local-${Date.now()}-${rand}`
}

export const useInteractionStore = defineStore('interaction', () => {
  const permissionBySession = ref<Record<string, PermissionPreset>>({})
  const teamModeBySession = ref<Record<string, boolean>>({})
  const approvalsBySession = ref<Record<string, PendingApproval[]>>({})
  const questionsBySession = ref<Record<string, PendingQuestion[]>>({})
  const planBySession = ref<Record<string, SessionPlan | null>>({})
  const attachmentsBySession = ref<Record<string, DraftAttachment[]>>({})
  const commands = ref<SlashCommandInfo[]>([])
  const commandsLoaded = ref(false)
  const loadingBySession = ref<Record<string, boolean>>({})
  const submittingIds = ref<Record<string, boolean>>({})
  const lastError = ref<string | null>(null)

  const secretMask = ref<boolean>(loadSecretMask())
  syncSecretMaskAttribute(secretMask.value)

  // -------------------------------------------------------------------------
  // Per-session accessors
  // -------------------------------------------------------------------------

  function permissionOf(sessionId: string): PermissionPreset {
    return permissionBySession.value[sessionId] ?? 'workspace-write'
  }

  function teamModeOf(sessionId: string): boolean {
    return Boolean(teamModeBySession.value[sessionId] ?? false)
  }

  function approvalsOf(sessionId: string): PendingApproval[] {
    return approvalsBySession.value[sessionId] ?? []
  }

  function questionsOf(sessionId: string): PendingQuestion[] {
    return questionsBySession.value[sessionId] ?? []
  }

  function planOf(sessionId: string): SessionPlan | null {
    return planBySession.value[sessionId] ?? null
  }

  function attachmentsOf(sessionId: string): DraftAttachment[] {
    return attachmentsBySession.value[sessionId] ?? []
  }

  function isSubmitting(key: string): boolean {
    return Boolean(submittingIds.value[key])
  }

  function setSubmitting(key: string, busy: boolean): void {
    const next = { ...submittingIds.value }
    if (busy) next[key] = true
    else delete next[key]
    submittingIds.value = next
  }

  // -------------------------------------------------------------------------
  // Loading
  // -------------------------------------------------------------------------

  async function loadSessionInteractions(sessionId: string): Promise<void> {
    if (!sessionId) return
    loadingBySession.value = { ...loadingBySession.value, [sessionId]: true }
    try {
      const [permRes, approvalRes, questionRes, planRes, teamRes] = await Promise.allSettled([
        getSessionPermission(sessionId),
        listPendingApprovals(sessionId),
        listPendingQuestions(sessionId),
        getSessionPlan(sessionId),
        getSessionTeamMode(sessionId),
      ])
      if (permRes.status === 'fulfilled') {
        permissionBySession.value = {
          ...permissionBySession.value,
          [sessionId]: permRes.value.preset,
        }
      }
      if (approvalRes.status === 'fulfilled') {
        approvalsBySession.value = {
          ...approvalsBySession.value,
          [sessionId]: approvalRes.value,
        }
      }
      if (questionRes.status === 'fulfilled') {
        questionsBySession.value = {
          ...questionsBySession.value,
          [sessionId]: questionRes.value,
        }
      }
      if (planRes.status === 'fulfilled') {
        planBySession.value = {
          ...planBySession.value,
          [sessionId]: planRes.value,
        }
      }
      if (teamRes.status === 'fulfilled') {
        teamModeBySession.value = {
          ...teamModeBySession.value,
          [sessionId]: teamRes.value.enabled,
        }
      }
    } finally {
      loadingBySession.value = { ...loadingBySession.value, [sessionId]: false }
    }
  }

  async function loadCommands(force = false): Promise<SlashCommandInfo[]> {
    if (commandsLoaded.value && !force && commands.value.length > 0) {
      return commands.value
    }
    try {
      const list = await listSlashCommands()
      commands.value = list.length > 0 ? list : [...FALLBACK_COMMANDS]
      commandsLoaded.value = true
      return commands.value
    } catch {
      if (commands.value.length === 0) {
        commands.value = [...FALLBACK_COMMANDS]
      }
      commandsLoaded.value = true
      return commands.value
    }
  }

  // -------------------------------------------------------------------------
  // Permission preset
  // -------------------------------------------------------------------------

  async function setPermission(sessionId: string, preset: PermissionPreset): Promise<void> {
    if (!sessionId) return
    const previous = permissionOf(sessionId)
    permissionBySession.value = { ...permissionBySession.value, [sessionId]: preset }
    lastError.value = null
    setSubmitting(`perm:${sessionId}`, true)
    try {
      const updated = await setSessionPermission(sessionId, preset)
      permissionBySession.value = { ...permissionBySession.value, [sessionId]: updated.preset }
    } catch (error) {
      if (error instanceof ApiError && error.status !== 404) {
        permissionBySession.value = { ...permissionBySession.value, [sessionId]: previous }
        lastError.value = error.message
        throw error
      }
      // Keep local selection gracefully when backend route is temporarily unreachable.
    } finally {
      setSubmitting(`perm:${sessionId}`, false)
    }
  }

  async function setTeamMode(sessionId: string, enabled: boolean): Promise<boolean> {
    if (!sessionId) return enabled
    if (sessionId === '__draft__') {
      teamModeBySession.value = { ...teamModeBySession.value, __draft__: enabled }
      return enabled
    }
    const previous = teamModeOf(sessionId)
    teamModeBySession.value = { ...teamModeBySession.value, [sessionId]: enabled }
    lastError.value = null
    setSubmitting(`team:${sessionId}`, true)
    try {
      const updated = await setSessionTeamMode(sessionId, enabled)
      teamModeBySession.value = { ...teamModeBySession.value, [sessionId]: updated.enabled }
      return updated.enabled
    } catch (error) {
      teamModeBySession.value = { ...teamModeBySession.value, [sessionId]: previous }
      lastError.value = error instanceof Error ? error.message : '更新智能体团队协作状态失败'
      throw error
    } finally {
      setSubmitting(`team:${sessionId}`, false)
    }
  }

  // -------------------------------------------------------------------------
  // Tool approvals
  // -------------------------------------------------------------------------

  async function decideApproval(
    sessionId: string,
    approvalId: string,
    decision: ApprovalDecision,
    note?: string,
  ): Promise<void> {
    if (!sessionId || !approvalId) return
    const submitKey = `approval:${approvalId}`
    setSubmitting(submitKey, true)
    lastError.value = null
    try {
      await resolveApproval(sessionId, approvalId, decision, note)
      const current = approvalsOf(sessionId)
      approvalsBySession.value = {
        ...approvalsBySession.value,
        [sessionId]: current.filter((item) => item.id !== approvalId),
      }
    } catch (error) {
      if (error instanceof ApiError) {
        lastError.value = error.message
        throw error
      }
      // Remove locally on offline preview if backend is not listening.
      const current = approvalsOf(sessionId)
      approvalsBySession.value = {
        ...approvalsBySession.value,
        [sessionId]: current.filter((item) => item.id !== approvalId),
      }
    } finally {
      setSubmitting(submitKey, false)
    }
  }

  // -------------------------------------------------------------------------
  // User questions
  // -------------------------------------------------------------------------

  async function submitQuestionAnswers(
    sessionId: string,
    questionId: string,
    answers: QuestionAnswers,
  ): Promise<void> {
    if (!sessionId || !questionId) return
    const submitKey = `question:${questionId}`
    setSubmitting(submitKey, true)
    lastError.value = null
    try {
      await answerQuestion(sessionId, questionId, answers, false)
      const current = questionsOf(sessionId)
      questionsBySession.value = {
        ...questionsBySession.value,
        [sessionId]: current.filter((item) => item.id !== questionId),
      }
    } catch (error) {
      if (error instanceof ApiError) {
        lastError.value = error.message
        throw error
      }
      const current = questionsOf(sessionId)
      questionsBySession.value = {
        ...questionsBySession.value,
        [sessionId]: current.filter((item) => item.id !== questionId),
      }
    } finally {
      setSubmitting(submitKey, false)
    }
  }

  async function dismissQuestion(sessionId: string, questionId: string): Promise<void> {
    if (!sessionId || !questionId) return
    const submitKey = `question:${questionId}`
    setSubmitting(submitKey, true)
    lastError.value = null
    try {
      await answerQuestion(sessionId, questionId, {}, true)
      const current = questionsOf(sessionId)
      questionsBySession.value = {
        ...questionsBySession.value,
        [sessionId]: current.filter((item) => item.id !== questionId),
      }
    } catch (error) {
      if (error instanceof ApiError) {
        lastError.value = error.message
        throw error
      }
      const current = questionsOf(sessionId)
      questionsBySession.value = {
        ...questionsBySession.value,
        [sessionId]: current.filter((item) => item.id !== questionId),
      }
    } finally {
      setSubmitting(submitKey, false)
    }
  }

  // -------------------------------------------------------------------------
  // Plan mode
  // -------------------------------------------------------------------------

  async function decidePlan(
    sessionId: string,
    decision: PlanDecision,
    feedback?: string,
  ): Promise<void> {
    if (!sessionId) return
    const submitKey = `plan:${sessionId}`
    setSubmitting(submitKey, true)
    lastError.value = null
    try {
      const updated = await decideSessionPlan(sessionId, decision, feedback)
      planBySession.value = { ...planBySession.value, [sessionId]: updated }
    } catch (error) {
      if (error instanceof ApiError) {
        lastError.value = error.message
        throw error
      }
      const existing = planOf(sessionId)
      if (existing) {
        const nextStatus =
          decision === 'approve'
            ? 'approved'
            : decision === 'revise'
              ? 'active'
              : 'rejected'
        planBySession.value = {
          ...planBySession.value,
          [sessionId]: {
            ...existing,
            active: decision === 'revise',
            status: nextStatus,
            feedback,
          },
        }
      }
    } finally {
      setSubmitting(submitKey, false)
    }
  }

  async function savePlanContent(sessionId: string, content: string): Promise<void> {
    if (!sessionId) return
    const submitKey = `plan:${sessionId}`
    setSubmitting(submitKey, true)
    try {
      const updated = await updateSessionPlan(sessionId, content)
      planBySession.value = { ...planBySession.value, [sessionId]: updated }
    } finally {
      setSubmitting(submitKey, false)
    }
  }

  async function runSlashCommand(
    sessionId: string,
    name: string,
    args?: string,
  ): Promise<SlashCommandResult> {
    const result = await executeSlashCommand(sessionId, name, args)
    // Refresh session interaction state after commands like /plan or /permission.
    if (name === 'plan' || name === 'permission') {
      void loadSessionInteractions(sessionId)
    }
    return result
  }

  // -------------------------------------------------------------------------
  // Draft attachments
  // -------------------------------------------------------------------------

  async function addDraftAttachment(sessionId: string, file: File): Promise<DraftAttachment> {
    const key = sessionId || '__draft__'
    const mediaType = inferAttachmentMediaType(file)
    const filename = normalizeAttachmentFilename(file, mediaType)
    const dataUrl = await readFileAsDataUrl(file)
    const dataBase64 = extractBase64Payload(dataUrl)
    const isImage = mediaType.startsWith('image/')
    const tempId = createLocalAttachmentId()

    const optimistic: DraftAttachment = {
      id: tempId,
      filename,
      mediaType,
      sizeBytes: file.size,
      previewUrl: isImage ? dataUrl : undefined,
      uploading: true,
      failed: false,
      sourceFile: file,
    }

    const existing = attachmentsBySession.value[key] ?? []
    attachmentsBySession.value = {
      ...attachmentsBySession.value,
      [key]: [...existing, optimistic],
    }

    try {
      const uploaded = await uploadAttachment({
        filename,
        mediaType,
        dataBase64,
      })
      const persisted: DraftAttachment = {
        id: uploaded.id,
        filename: uploaded.filename || filename,
        mediaType: uploaded.mediaType || mediaType,
        sizeBytes: uploaded.sizeBytes ?? file.size,
        width: uploaded.width,
        height: uploaded.height,
        previewUrl: isImage ? dataUrl : undefined,
        url: uploaded.url ?? attachmentUrl(uploaded.id),
        localOnly: false,
        uploading: false,
        failed: false,
      }
      attachmentsBySession.value = {
        ...attachmentsBySession.value,
        [key]: (attachmentsBySession.value[key] ?? []).map((item) =>
          item.id === tempId ? persisted : item,
        ),
      }
      return persisted
    } catch (err) {
      const message = err instanceof Error ? err.message : '附件上传失败'
      const fallback: DraftAttachment = {
        ...optimistic,
        localOnly: true,
        uploading: false,
        failed: true,
        error: message,
      }
      attachmentsBySession.value = {
        ...attachmentsBySession.value,
        [key]: (attachmentsBySession.value[key] ?? []).map((item) =>
          item.id === tempId ? fallback : item,
        ),
      }
      return fallback
    }
  }

  async function retryDraftAttachment(sessionId: string, attachmentId: string): Promise<DraftAttachment | null> {
    const key = sessionId || '__draft__'
    const current = attachmentsBySession.value[key] ?? []
    const target = current.find((item) => item.id === attachmentId)
    if (!target || !target.sourceFile) return null
    const file = target.sourceFile
    const mediaType = inferAttachmentMediaType(file)
    const filename = target.filename || normalizeAttachmentFilename(file, mediaType)
    const isImage = mediaType.startsWith('image/')

    attachmentsBySession.value = {
      ...attachmentsBySession.value,
      [key]: current.map((item) =>
        item.id === attachmentId ? { ...item, uploading: true, failed: false, error: undefined } : item,
      ),
    }

    try {
      const dataUrl = target.previewUrl ?? (await readFileAsDataUrl(file))
      const dataBase64 = extractBase64Payload(dataUrl)
      const uploaded = await uploadAttachment({
        filename,
        mediaType,
        dataBase64,
      })
      const persisted: DraftAttachment = {
        id: uploaded.id,
        filename: uploaded.filename || filename,
        mediaType: uploaded.mediaType || mediaType,
        sizeBytes: uploaded.sizeBytes ?? file.size,
        width: uploaded.width,
        height: uploaded.height,
        previewUrl: isImage ? dataUrl : undefined,
        url: uploaded.url ?? attachmentUrl(uploaded.id),
        localOnly: false,
        uploading: false,
        failed: false,
      }
      attachmentsBySession.value = {
        ...attachmentsBySession.value,
        [key]: (attachmentsBySession.value[key] ?? []).map((item) =>
          item.id === attachmentId ? persisted : item,
        ),
      }
      return persisted
    } catch (err) {
      const message = err instanceof Error ? err.message : '附件上传失败'
      const failed: DraftAttachment = {
        ...target,
        localOnly: true,
        uploading: false,
        failed: true,
        error: message,
      }
      attachmentsBySession.value = {
        ...attachmentsBySession.value,
        [key]: (attachmentsBySession.value[key] ?? []).map((item) =>
          item.id === attachmentId ? failed : item,
        ),
      }
      return failed
    }
  }

  function moveDraftAttachments(fromSessionId: string, toSessionId: string): void {
    const fromKey = fromSessionId || '__draft__'
    const toKey = toSessionId || '__draft__'
    if (fromKey === toKey) return
    const moving = attachmentsBySession.value[fromKey]
    if (!moving || moving.length === 0) return
    const next = { ...attachmentsBySession.value }
    const existing = next[toKey] ?? []
    next[toKey] = [...existing, ...moving]
    delete next[fromKey]
    attachmentsBySession.value = next
  }

  function removeDraftAttachment(sessionId: string, attachmentId: string): void {
    const key = sessionId || '__draft__'
    const current = attachmentsBySession.value[key]
    if (!current) return
    attachmentsBySession.value = {
      ...attachmentsBySession.value,
      [key]: current.filter((item) => item.id !== attachmentId),
    }
  }

  function clearDraftAttachments(sessionId: string): void {
    const key = sessionId || '__draft__'
    if (!(key in attachmentsBySession.value)) return
    const next = { ...attachmentsBySession.value }
    delete next[key]
    attachmentsBySession.value = next
  }

  // -------------------------------------------------------------------------
  // Secret mask
  // -------------------------------------------------------------------------

  function setSecretMask(enabled: boolean): void {
    secretMask.value = enabled
    persistSecretMask(enabled)
  }

  function toggleSecretMask(): void {
    setSecretMask(!secretMask.value)
  }

  // -------------------------------------------------------------------------
  // Real-time event ingestion helpers (for WS / SSE bridges)
  // -------------------------------------------------------------------------

  function upsertApproval(sessionId: string, approval: PendingApproval): void {
    const current = approvalsOf(sessionId)
    const exists = current.some((item) => item.id === approval.id)
    approvalsBySession.value = {
      ...approvalsBySession.value,
      [sessionId]: exists
        ? current.map((item) => (item.id === approval.id ? approval : item))
        : [...current, approval],
    }
  }

  function removeApproval(sessionId: string, approvalId: string): void {
    const current = approvalsOf(sessionId)
    approvalsBySession.value = {
      ...approvalsBySession.value,
      [sessionId]: current.filter((item) => item.id !== approvalId),
    }
  }

  function upsertQuestion(sessionId: string, question: PendingQuestion): void {
    const current = questionsOf(sessionId)
    const exists = current.some((item) => item.id === question.id)
    questionsBySession.value = {
      ...questionsBySession.value,
      [sessionId]: exists
        ? current.map((item) => (item.id === question.id ? question : item))
        : [...current, question],
    }
  }

  function removeQuestion(sessionId: string, questionId: string): void {
    const current = questionsOf(sessionId)
    questionsBySession.value = {
      ...questionsBySession.value,
      [sessionId]: current.filter((item) => item.id !== questionId),
    }
  }

  function setPlanState(sessionId: string, plan: SessionPlan | null): void {
    planBySession.value = { ...planBySession.value, [sessionId]: plan }
  }

  return {
    permissionBySession,
    teamModeBySession,
    approvalsBySession,
    questionsBySession,
    planBySession,
    attachmentsBySession,
    commands,
    commandsLoaded,
    loadingBySession,
    submittingIds,
    lastError,
    secretMask,
    permissionOf,
    teamModeOf,
    approvalsOf,
    questionsOf,
    planOf,
    attachmentsOf,
    isSubmitting,
    loadSessionInteractions,
    loadCommands,
    setPermission,
    setTeamMode,
    decideApproval,
    submitQuestionAnswers,
    dismissQuestion,
    decidePlan,
    savePlanContent,
    runSlashCommand,
    addDraftAttachment,
    retryDraftAttachment,
    moveDraftAttachments,
    removeDraftAttachment,
    clearDraftAttachments,
    setSecretMask,
    toggleSecretMask,
    upsertApproval,
    removeApproval,
    upsertQuestion,
    removeQuestion,
    setPlanState,
  }
})
