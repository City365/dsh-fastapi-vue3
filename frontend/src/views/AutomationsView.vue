<script setup lang="ts">
/**
 * Global Automations (自动化任务) full-canvas page — 1:1 Vue 3 port of
 * DeepSeek Harness `packages/client/ui-schedule/src/client/TaskManagerPage.tsx`,
 * `TaskDetail.tsx`, `TaskEditorFields.tsx`, `ScheduleEmptyIllustration.tsx`,
 * `ScheduleRecommendations.tsx`, and `RecommendationArtwork.tsx`.
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { storeToRefs } from 'pinia'
import {
  clearEndedSchedules,
  createSchedule,
  deleteSchedule,
  listScheduleDeliveries,
  listSchedules,
  runScheduleNow,
  updateSchedule,
  type ScheduleDelivery,
  type ScheduleRecord,
  type ScheduleTargetKind,
} from '@/api/phase6'
import { useSessionStore } from '@/stores/session'
import { useWorkspaceStore } from '@/stores/workspace'

type StatusFilter = 'active' | 'paused' | 'ended' | 'all'
type RepeatMode = 'once' | 'daily' | 'weekdays' | 'weekly' | 'monthly' | 'hourly' | 'minutely' | 'advanced'

interface RecommendationItem {
  readonly id:
    | 'dailyBrief'
    | 'weeklyReview'
    | 'issueScan'
    | 'pluginCompat'
    | 'topicTracking'
    | 'branchCleanup'
    | 'weather'
    | 'workout'
  readonly title: string
  readonly description: string
  readonly schedule: string
  readonly repeat: RepeatMode
  readonly time: string
  readonly weekdays?: readonly number[]
  readonly prompt: string
}

const RECOMMENDATIONS: readonly RecommendationItem[] = [
  {
    id: 'dailyBrief',
    title: '每日简报',
    description: '汇总工作区最近的变化和待跟进的事，列出今天先做什么。',
    schedule: '工作日 9:00',
    repeat: 'weekdays',
    time: '09:00:00',
    prompt:
      '每个工作日 9:00 查看当前工作区过去 24 小时的变化，列出需要我跟进的事和今天先做的事；工作区是代码仓库时，也看新提交、待我评审的 PR 和失败的 CI。',
  },
  {
    id: 'weeklyReview',
    title: '每周回顾',
    description: '回顾自己这周在工作区做的事，列出没收尾的事和下周先做什么。',
    schedule: '周五 16:00',
    repeat: 'weekly',
    weekdays: [5],
    time: '16:00:00',
    prompt:
      '每周五 16:00 回顾我这一周在当前工作区做了什么，列出还没收尾的事和下周先做的事；工作区是代码仓库时，只看我这周的提交，以及我提的、这周合入或还开着的 PR。只在这里汇总，不改工作区里的文件。',
  },
  {
    id: 'issueScan',
    title: 'Issue 扫描',
    description: '把新开的 issue 分成 bug、需求、提问，标出重复的和需要回复的。',
    schedule: '工作日 10:00',
    repeat: 'weekdays',
    time: '10:00:00',
    prompt:
      '每个工作日 10:00 扫描当前工作区仓库新开的 issue，分成 bug、需求、提问，标出重复的和需要我回复的，只在这里汇总，不在 GitHub 上回复。',
  },
  {
    id: 'pluginCompat',
    title: '插件兼容检查',
    description: 'DSH 出新版本时，检查已装的插件和自己做的插件要不要改。',
    schedule: '每天 10:00',
    repeat: 'daily',
    time: '10:00:00',
    prompt:
      '每天 10:00 检查 DSH 有没有新版本；有的话读这个版本的升级指引，逐个检查我装的非官方插件和自己做的插件会不会受影响，列出要改的地方和改法。',
  },
  {
    id: 'topicTracking',
    title: '主题和论文追踪',
    description: '搜索关注主题的新消息和 arXiv 新论文，各列几条要点。',
    schedule: '每天 9:00',
    repeat: 'daily',
    time: '09:00:00',
    prompt: '每天 9:00 搜索我关注主题的新消息和 arXiv 新论文，各列几条要点。',
  },
  {
    id: 'branchCleanup',
    title: '分支和 worktree 清理',
    description: '列出 PR 已合并或关闭的本地分支和 worktree，确认后再删。',
    schedule: '周五 17:00',
    repeat: 'weekly',
    weekdays: [5],
    time: '17:00:00',
    prompt: '每周五 17:00 列出当前工作区里 PR 已合并或关闭的本地分支和 worktree，我确认后再删。',
  },
  {
    id: 'weather',
    title: '天气和出行',
    description: '今天和接下来三天的天气，要带伞或加衣时提一句。',
    schedule: '每天 7:30',
    repeat: 'daily',
    time: '07:30:00',
    prompt: '每天 7:30 告诉我所在城市今天和接下来三天的天气，要带伞、加衣或出行受影响时单独提一句。',
  },
  {
    id: 'workout',
    title: '一周运动计划',
    description: '按目标和每周能练的日子排好下周的运动计划。',
    schedule: '周日 20:00',
    repeat: 'weekly',
    weekdays: [0],
    time: '20:00:00',
    prompt: '每周日 20:00 按我的目标和每周能练的日子排好下周的运动计划，运行时不再问我。',
  },
]

const STATUS_TABS: ReadonlyArray<{ id: StatusFilter; label: string }> = [
  { id: 'active', label: '已开启' },
  { id: 'paused', label: '已暂停' },
  { id: 'ended', label: '已结束' },
  { id: 'all', label: '全部' },
]

const REPEAT_OPTIONS: ReadonlyArray<{ id: RepeatMode; label: string }> = [
  { id: 'once', label: '仅一次' },
  { id: 'daily', label: '每天' },
  { id: 'weekdays', label: '周一至周五' },
  { id: 'weekly', label: '每周' },
  { id: 'monthly', label: '每月' },
  { id: 'hourly', label: '每 N 小时' },
  { id: 'minutely', label: '每 N 分钟' },
  { id: 'advanced', label: '自定义' },
]

const WEEKDAY_OPTIONS: ReadonlyArray<{ id: number; label: string }> = [
  { id: 1, label: '一' },
  { id: 2, label: '二' },
  { id: 3, label: '三' },
  { id: 4, label: '四' },
  { id: 5, label: '五' },
  { id: 6, label: '六' },
  { id: 0, label: '日' },
]

function systemTimeZoneLabel(): string {
  try {
    const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || 'Asia/Shanghai'
    const offsetMin = -new Date().getTimezoneOffset()
    const sign = offsetMin >= 0 ? '+' : '-'
    const abs = Math.abs(offsetMin)
    const hh = String(Math.floor(abs / 60)).padStart(2, '0')
    const mm = String(abs % 60).padStart(2, '0')
    return `UTC${sign}${hh}:${mm} · ${tz}（系统）`
  } catch {
    return 'UTC+08:00 · Asia/Shanghai（系统）'
  }
}

function defaultDateStr(): string {
  const d = new Date(Date.now() + 60 * 60 * 1000)
  const y = d.getFullYear()
  const m = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${y}-${m}-${day}`
}

function defaultTimeStr(): string {
  const d = new Date(Date.now() + 60 * 60 * 1000)
  const hh = String(d.getHours()).padStart(2, '0')
  const mm = String(d.getMinutes()).padStart(2, '0')
  return `${hh}:${mm}:00`
}

const router = useRouter()
const sessionStore = useSessionStore()
const workspaceStore = useWorkspaceStore()
const { workspaces, activeWorkspace } = storeToRefs(workspaceStore)

const records = ref<ScheduleRecord[]>([])
const loading = ref(false)
const loadError = ref<string | null>(null)
const statusFilter = ref<StatusFilter>('active')
const search = ref('')
const selectedId = ref<string | null>(null)
const detailTab = ref<'rule' | 'records'>('rule')
const createMenuOpen = ref(false)
const moreMenuOpen = ref(false)
const createPanelOpen = ref(false)
const openRuleMenu = ref<'target' | 'cwd' | 'repeat' | 'zone' | null>(null)

// Editor form state (1:1 port of TaskEditorFields.tsx)
const formTitle = ref('')
const formPrompt = ref('')
const formTarget = ref<ScheduleTargetKind>('new_once')
const formCwd = ref('')
const formRepeat = ref<RepeatMode>('once')
const formDate = ref(defaultDateStr())
const formTime = ref(defaultTimeStr())
const formWeekdays = ref<number[]>([1])
const formMonthDay = ref(1)
const formInterval = ref(1)
const formCustomCron = ref('0 9 * * 1-5')
const formZone = ref(systemTimeZoneLabel())

const saving = ref(false)
const saveError = ref<string | null>(null)
const actionBusyId = ref<string | null>(null)
const now = ref(Date.now())
let clock: number | undefined
const deliveries = ref<ScheduleDelivery[]>([])
const historyBefore = ref<number | null>(null)
const historyTruncated = ref(false)
const historyLoading = ref(false)
const historyError = ref<string | null>(null)
const historyRetryBefore = ref<number | null>(null)
let historyRequest: AbortController | undefined
let initialTiming = ''

function timingSignature(): string {
  return JSON.stringify([
    formRepeat.value, formDate.value, formTime.value, formWeekdays.value,
    formMonthDay.value, formInterval.value, formCustomCron.value, formZone.value,
  ])
}

const zoneOptions = computed(() => {
  const sys = systemTimeZoneLabel()
  const extras = ['UTC+08:00 · Asia/Shanghai', 'UTC+00:00 · UTC', 'UTC-05:00 · America/New_York', 'UTC+09:00 · Asia/Tokyo']
  return [sys, ...extras.filter((z) => z !== sys)]
})

const workspaceOptions = computed(() => [
  { value: '', label: '默认工作区' },
  ...workspaces.value.map((w) => ({
    value: w.rootPath,
    label: w.name?.trim() || w.rootPath,
  })),
])

function mapRecordStatus(rec: ScheduleRecord): 'active' | 'paused' | 'ended' {
  if (rec.status === 'completed') return 'ended'
  return rec.status
}

function recordTitle(rec: ScheduleRecord): string {
  if (rec.title && rec.title.trim() !== '') return rec.title.trim()
  const firstLine = rec.prompt.trim().split(/\r?\n/u)[0] ?? ''
  return firstLine.length > 48 ? `${firstLine.slice(0, 48)}…` : firstLine || '未命名自动化任务'
}

function formatTrigger(rec: ScheduleRecord): string {
  if (rec.cronExpression) return `周期 (${rec.cronExpression})`
  if (rec.delaySeconds != null) return `仅一次`
  return '手动触发'
}

function formatNextRun(ts: number | null | undefined): string {
  if (!ts) return '—'
  try {
    return new Date(ts).toLocaleString('zh-CN', {
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
    })
  } catch {
    return '—'
  }
}

function statusLabel(status: 'active' | 'paused' | 'ended'): string {
  if (status === 'active') return '已开启'
  if (status === 'paused') return '已暂停'
  return '已结束'
}

const endedCount = computed(() => records.value.filter((r) => mapRecordStatus(r) === 'ended').length)

const filteredRows = computed(() => {
  const q = search.value.trim().toLowerCase()
  return records.value
    .filter((rec) => {
      const mapped = mapRecordStatus(rec)
      if (statusFilter.value !== 'all' && mapped !== statusFilter.value) return false
      if (!q) return true
      return (
        recordTitle(rec).toLowerCase().includes(q) ||
        rec.prompt.toLowerCase().includes(q) ||
        (rec.cronExpression ?? '').toLowerCase().includes(q)
      )
    })
    .sort((a, b) => (a.nextRunAt ?? Number.MAX_SAFE_INTEGER) - (b.nextRunAt ?? Number.MAX_SAFE_INTEGER))
})

const selectedRecord = computed(() => records.value.find((r) => r.id === selectedId.value) ?? null)
const hasDetails = computed(() => selectedRecord.value !== null || createPanelOpen.value)
const canSubmit = computed(() =>
  formTitle.value.trim() !== '' && formPrompt.value.trim() !== '' && !saving.value && !actionBusyId.value,
)
const runCooldownUntil = computed(() => (selectedRecord.value?.lastRunAt ?? 0) + 60_000)
const runCoolingDown = computed(() => now.value < runCooldownUntil.value)
const targetSessionId = computed(() =>
  (selectedRecord.value?.targetKind === 'new'
    ? selectedRecord.value.lastDelivery?.targetSessionId
    : selectedRecord.value?.sessionId) || '',
)
const editorDirty = computed(() => {
  const record = selectedRecord.value
  return record !== null && (
    formTitle.value.trim() !== (record.title ?? '') || formPrompt.value.trim() !== record.prompt ||
    formCwd.value.trim() !== (record.cwd ?? '') || formTarget.value !== record.targetKind ||
    timingSignature() !== initialTiming
  )
})

const showRecommendations = computed(
  () =>
    !loading.value &&
    filteredRows.value.length === 0 &&
    search.value.trim() === '' &&
    (statusFilter.value === 'active' || statusFilter.value === 'all'),
)

const emptyTitle = computed(() => {
  if (search.value.trim() !== '') return '没有匹配的自动化任务'
  if (statusFilter.value === 'paused') return '没有已暂停的自动化任务'
  if (statusFilter.value === 'ended') return '没有已结束的自动化任务'
  if (statusFilter.value === 'active') return '没有已开启的自动化任务'
  return '还没有自动化任务'
})

function buildTimingPayload(): { cronExpression?: string; delaySeconds?: number } | { error: string } {
  const timeParts = formTime.value.split(':')
  const hh = Number(timeParts[0] ?? '9')
  const mm = Number(timeParts[1] ?? '0')

  if (formRepeat.value === 'once') {
    const targetMs = Date.parse(`${formDate.value}T${formTime.value.length === 5 ? `${formTime.value}:00` : formTime.value}`)
    if (!Number.isFinite(targetMs)) return { error: '请选择有效的日期和时间。' }
    const diffSec = Math.max(5, Math.round((targetMs - Date.now()) / 1000))
    return { delaySeconds: diffSec }
  }
  if (formRepeat.value === 'daily') {
    return { cronExpression: `${mm} ${hh} * * *` }
  }
  if (formRepeat.value === 'weekdays') {
    return { cronExpression: `${mm} ${hh} * * 1-5` }
  }
  if (formRepeat.value === 'weekly') {
    if (formWeekdays.value.length === 0) return { error: '请至少选择一个星期。' }
    const dow = [...formWeekdays.value].sort((a, b) => a - b).join(',')
    return { cronExpression: `${mm} ${hh} * * ${dow}` }
  }
  if (formRepeat.value === 'monthly') {
    const dom = Math.max(1, Math.min(31, Math.round(formMonthDay.value || 1)))
    return { cronExpression: `${mm} ${hh} ${dom} * *` }
  }
  if (formRepeat.value === 'hourly') {
    const step = Math.max(1, Math.min(23, Math.round(formInterval.value || 1)))
    return { cronExpression: `0 */${step} * * *` }
  }
  if (formRepeat.value === 'minutely') {
    const step = Math.max(1, Math.min(59, Math.round(formInterval.value || 1)))
    return { cronExpression: `*/${step} * * * *` }
  }
  const cron = formCustomCron.value.trim()
  if (!cron) return { error: '请填写有效的 5 段 Cron 表达式。' }
  return { cronExpression: cron }
}

function hydrateTimingFromRecord(rec: ScheduleRecord): void {
  if (!rec.cronExpression) {
    formRepeat.value = 'once'
    const dt = rec.nextRunAt ? new Date(rec.nextRunAt) : new Date(Date.now() + 3600_000)
    formDate.value = `${dt.getFullYear()}-${String(dt.getMonth() + 1).padStart(2, '0')}-${String(dt.getDate()).padStart(2, '0')}`
    formTime.value = `${String(dt.getHours()).padStart(2, '0')}:${String(dt.getMinutes()).padStart(2, '0')}:00`
    return
  }
  const parts = rec.cronExpression.trim().split(/\s+/u)
  formCustomCron.value = rec.cronExpression
  if (parts.length === 5) {
    const [m, h, dom, mon, dow] = parts
    if (mon === '*' && dom === '*' && /^\d+$/u.test(m!) && /^\d+$/u.test(h!)) {
      formTime.value = `${h!.padStart(2, '0')}:${m!.padStart(2, '0')}:00`
      if (dow === '*') {
        formRepeat.value = 'daily'
        return
      }
      if (dow === '1-5') {
        formRepeat.value = 'weekdays'
        return
      }
      if (/^[0-7](,[0-7])*$/u.test(dow!)) {
        formRepeat.value = 'weekly'
        formWeekdays.value = dow!.split(',').map((d) => (Number(d) === 7 ? 0 : Number(d)))
        return
      }
    }
  }
  formRepeat.value = 'advanced'
}

async function load(): Promise<void> {
  loading.value = true
  loadError.value = null
  try {
    records.value = await listSchedules('all')
    if (selectedId.value !== null && !records.value.some((r) => r.id === selectedId.value)) {
      selectedId.value = null
    }
  } catch (err) {
    loadError.value = err instanceof Error ? err.message : '加载自动化任务失败'
  } finally {
    loading.value = false
  }
}

function openManualCreate(preset?: RecommendationItem): void {
  createMenuOpen.value = false
  selectedId.value = null
  createPanelOpen.value = true
  detailTab.value = 'rule'
  saveError.value = null
  formTarget.value = 'new_once'
  formCwd.value = activeWorkspace.value?.rootPath ?? ''
  formZone.value = systemTimeZoneLabel()
  if (preset) {
    formTitle.value = preset.title
    formPrompt.value = preset.prompt
    formRepeat.value = preset.repeat
    formTime.value = preset.time
    formWeekdays.value = preset.weekdays ? [...preset.weekdays] : [1, 2, 3, 4, 5]
  } else {
    formTitle.value = ''
    formPrompt.value = ''
    formRepeat.value = 'once'
    formDate.value = defaultDateStr()
    formTime.value = defaultTimeStr()
    formWeekdays.value = [1]
    formMonthDay.value = 1
    formInterval.value = 1
    formCustomCron.value = '0 9 * * 1-5'
  }
}

function selectRow(rec: ScheduleRecord): void {
  createPanelOpen.value = false
  selectedId.value = rec.id
  detailTab.value = 'rule'
  saveError.value = null
  formTitle.value = rec.title ?? ''
  formPrompt.value = rec.prompt
  formCwd.value = rec.cwd ?? ''
  formTarget.value = rec.targetKind
  hydrateTimingFromRecord(rec)
  initialTiming = timingSignature()
}

function closeDetails(): void {
  selectedId.value = null
  createPanelOpen.value = false
  saveError.value = null
}

function toggleWeekday(day: number): void {
  if (formWeekdays.value.includes(day)) {
    formWeekdays.value = formWeekdays.value.filter((d) => d !== day)
  } else {
    formWeekdays.value = [...formWeekdays.value, day]
  }
}

const targetLabel = computed(() =>
  formTarget.value === 'session' ? '当前关联会话'
    : formTarget.value === 'new' ? '每次新建独立会话' : '新建会话并复用',
)

const cwdLabel = computed(
  () => workspaceOptions.value.find((w) => w.value === formCwd.value)?.label ?? '默认工作区',
)

const repeatLabel = computed(
  () => REPEAT_OPTIONS.find((r) => r.id === formRepeat.value)?.label ?? '仅一次',
)

async function startChatCreate(): Promise<void> {
  createMenuOpen.value = false
  sessionStore.startDraftSession({
    cwd: activeWorkspace.value?.rootPath ?? null,
    prompt: '请根据需求创建一个自动化任务。',
  })
  await router.push('/')
}

async function submitForm(): Promise<void> {
  if (!canSubmit.value) return
  const timing = createPanelOpen.value || timingSignature() !== initialTiming ? buildTimingPayload() : {}
  if ('error' in timing) {
    saveError.value = timing.error
    return
  }

  saving.value = true
  saveError.value = null
  try {
    const payload = {
      title: formTitle.value.trim(),
      prompt: formPrompt.value.trim(),
      cwd: formCwd.value.trim() || null,
      targetKind: formTarget.value,
      ...timing,
    }
    if (createPanelOpen.value) {
      const created = await createSchedule(payload)
      records.value = [...records.value, created]
      createPanelOpen.value = false
      selectRow(created)
      if (statusFilter.value === 'paused' || statusFilter.value === 'ended') {
        statusFilter.value = 'active'
      }
    } else if (selectedRecord.value) {
      const updated = await updateSchedule(selectedRecord.value.id, payload)
      records.value = records.value.map((r) => (r.id === updated.id ? updated : r))
      if (selectedId.value === updated.id) selectRow(updated)
    }
  } catch (err) {
    saveError.value = err instanceof Error ? err.message : '保存失败'
  } finally {
    saving.value = false
  }
}

async function loadHistory(before: number | null = null): Promise<void> {
  const id = selectedId.value
  if (!id) return

  historyRequest?.abort()
  const request = new AbortController()
  historyRequest = request
  historyLoading.value = true
  historyError.value = null
  historyRetryBefore.value = before
  try {
    const page = await listScheduleDeliveries(id, before, request.signal)
    if (request.signal.aborted || selectedId.value !== id || detailTab.value !== 'records') return
    deliveries.value = before === null ? page.deliveries : [...deliveries.value, ...page.deliveries]
    historyBefore.value = page.nextBefore
    historyTruncated.value = page.historyTruncated
  } catch (err) {
    if (!request.signal.aborted) historyError.value = err instanceof Error ? err.message : '加载投递记录失败'
  } finally {
    if (historyRequest === request) historyLoading.value = false
  }
}

watch([selectedId, detailTab], ([id, tab]) => {
  historyRequest?.abort()
  deliveries.value = []
  historyBefore.value = null
  historyTruncated.value = false
  historyLoading.value = false
  historyError.value = null
  if (id && tab === 'records') void loadHistory()
})

async function handleRunNow(rec: ScheduleRecord): Promise<void> {
  if (actionBusyId.value || saving.value || editorDirty.value || runCoolingDown.value) return
  actionBusyId.value = rec.id
  saveError.value = null
  try {
    const updated = await runScheduleNow(rec.id)
    records.value = records.value.map((r) => (r.id === updated.id ? updated : r))
    if (selectedId.value === rec.id) {
      if (detailTab.value === 'records') await loadHistory()
      else detailTab.value = 'records'
    }
  } catch (err) {
    if (selectedId.value === rec.id) saveError.value = err instanceof Error ? err.message : '投递失败'
  } finally {
    actionBusyId.value = null
  }
}

async function openDeliverySession(id: string): Promise<void> {
  if (!id) return
  await sessionStore.openSession(id)
  if (sessionStore.sessionId === id) await router.push('/')
  else saveError.value = '投递会话已不可用。'
}

async function togglePause(rec: ScheduleRecord): Promise<void> {
  if (actionBusyId.value) return
  actionBusyId.value = rec.id
  try {
    const nextStatus = rec.status === 'active' ? 'paused' : 'active'
    const updated = await updateSchedule(rec.id, { status: nextStatus })
    records.value = records.value.map((r) => (r.id === updated.id ? updated : r))
  } catch (err) {
    saveError.value = err instanceof Error ? err.message : '更新状态失败'
  } finally {
    actionBusyId.value = null
  }
}

async function handleDelete(rec: ScheduleRecord): Promise<void> {
  if (actionBusyId.value) return
  actionBusyId.value = rec.id
  try {
    await deleteSchedule(rec.id)
    records.value = records.value.filter((r) => r.id !== rec.id)
    if (selectedId.value === rec.id) selectedId.value = null
  } catch (err) {
    saveError.value = err instanceof Error ? err.message : '删除失败'
  } finally {
    actionBusyId.value = null
  }
}

async function handleClearEnded(): Promise<void> {
  moreMenuOpen.value = false
  try {
    await clearEndedSchedules()
    await load()
  } catch (err) {
    loadError.value = err instanceof Error ? err.message : '清理失败'
  }
}

function onDocPointerDown(event: PointerEvent): void {
  const target = event.target as Element | null
  if (!target) return
  if (createMenuOpen.value && !target.closest('.am-create-group')) createMenuOpen.value = false
  if (moreMenuOpen.value && !target.closest('.am-more-wrap')) moreMenuOpen.value = false
  if (openRuleMenu.value && !target.closest('.am-dd-wrap')) openRuleMenu.value = null
}

function onKeyDown(event: KeyboardEvent): void {
  if (event.key === 'Escape') {
    if (createMenuOpen.value) {
      createMenuOpen.value = false
      return
    }
    if (moreMenuOpen.value) {
      moreMenuOpen.value = false
      return
    }
    if (hasDetails.value) closeDetails()
  }
}

onMounted(() => {
  void load()
  clock = window.setInterval(() => { now.value = Date.now() }, 1000)
  window.addEventListener('pointerdown', onDocPointerDown, true)
  window.addEventListener('keydown', onKeyDown)
})

onBeforeUnmount(() => {
  historyRequest?.abort()
  window.clearInterval(clock)
  window.removeEventListener('pointerdown', onDocPointerDown, true)
  window.removeEventListener('keydown', onKeyDown)
})
</script>

<template>
  <section class="am-page" :class="{ 'am-page--details': hasDetails }" aria-label="自动化任务">
    <div class="am-list-pane">
      <div class="am-scroll">
        <div class="am-content">
          <div class="am-heading">
            <h1>自动化任务</h1>
            <div class="am-create-group" role="group" aria-label="新建自动化任务">
              <button type="button" class="am-create-primary" @click="startChatCreate">
                <svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true">
                  <path d="M8 3.25v9.5M3.25 8h9.5" />
                </svg>
                <span>新建</span>
              </button>
              <button
                type="button"
                class="am-create-more"
                aria-label="选择创建方式"
                aria-haspopup="menu"
                :aria-expanded="createMenuOpen"
                @click="createMenuOpen = !createMenuOpen"
              >
                <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M4.25 6.25 8 10l3.75-3.75" />
                </svg>
              </button>
              <div v-if="createMenuOpen" class="am-menu" role="menu">
                <button type="button" class="am-menu-item" role="menuitem" @click="startChatCreate">
                  <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                    <path d="M3 4.25A1.75 1.75 0 0 1 4.75 2.5h6.5A1.75 1.75 0 0 1 13 4.25v5.5a1.75 1.75 0 0 1-1.75 1.75H6.8L3.75 13.75V11.5h-.25A1.5 1.5 0 0 1 2 10V4.25Z" />
                  </svg>
                  <span>在会话中创建</span>
                </button>
                <button type="button" class="am-menu-item" role="menuitem" @click="openManualCreate()">
                  <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                    <path d="M11.2 2.5 13.5 4.8 5.8 12.5 2.5 13.5l1-3.3 7.7-7.7Z" />
                  </svg>
                  <span>手动创建</span>
                </button>
              </div>
            </div>
          </div>

          <div class="am-filters">
            <div class="am-filter-tabs" role="group" aria-label="状态筛选">
              <button
                v-for="tab in STATUS_TABS"
                :key="tab.id"
                type="button"
                class="am-filter-tab"
                :class="{ 'is-active': statusFilter === tab.id }"
                :aria-pressed="statusFilter === tab.id"
                @click="statusFilter = tab.id"
              >
                {{ tab.label }}
              </button>
            </div>
          </div>

          <div class="am-search-tools">
            <div class="am-search-field">
              <svg class="am-search-icon" width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" aria-hidden="true">
                <circle cx="7.25" cy="7.25" r="4.75" />
                <path d="m10.75 10.75 3 3" />
              </svg>
              <input v-model="search" type="search" class="am-search-input" placeholder="搜索自动化任务" aria-label="搜索自动化任务" />
              <button v-if="search !== ''" type="button" class="am-search-clear" aria-label="清空搜索" @click="search = ''">×</button>
            </div>
            <div v-if="statusFilter !== 'active' && endedCount > 0" class="am-more-wrap">
              <button type="button" class="am-more-btn" title="更多操作" aria-label="更多操作" @click="moreMenuOpen = !moreMenuOpen">···</button>
              <div v-if="moreMenuOpen" class="am-menu" role="menu">
                <button type="button" class="am-menu-item is-danger" role="menuitem" @click="handleClearEnded">
                  清空已结束任务 ({{ endedCount }})
                </button>
              </div>
            </div>
          </div>

          <div v-if="loadError" class="am-notice" role="alert">
            <p>{{ loadError }}</p>
            <button type="button" class="am-btn-outline" @click="load">重试</button>
          </div>

          <div class="am-list" :class="{ 'am-list--recommendations': showRecommendations }">
            <div v-if="!loading && filteredRows.length === 0" class="am-empty" role="status">
              <svg class="am-empty-illustration" width="170" height="170" viewBox="0 0 170 170" fill="none" aria-hidden="true">
                <path d="M163.819 97.9382C163.819 126.572 144.48 135.329 115.847 135.329C87.2129 135.329 60.1276 126.572 60.1276 97.9382C60.1276 69.3047 101.003 46.0927 129.637 46.0927C158.27 46.0927 163.819 69.3047 163.819 97.9382Z" fill="var(--dsw-alias-illustration-background, #eef3fb)" />
                <path d="M9.49521 88.6735C20.8278 111.218 39.5801 110.429 62.2137 99.0519C84.8474 87.6748 102.791 70.018 91.4589 47.4731C80.1263 24.9282 38.6291 22.8935 15.9955 34.2706C-6.63818 45.6478 -1.83735 66.1286 9.49521 88.6735Z" fill="var(--dsw-alias-illustration-background, #eef3fb)" />
                <path d="M25.2636 34.442C24.727 29.8132 28.0445 25.6258 32.6733 25.0893L101.373 17.126C106.002 16.5895 110.189 19.9069 110.726 24.5358L120.107 105.466C120.643 110.095 117.326 114.282 112.697 114.818L43.9972 122.782C39.3684 123.318 35.181 120.001 34.6445 115.372L25.2636 34.442Z" fill="var(--dsw-alias-illustration-backing, #dde5f2)" />
                <path d="M40.169 25.1368C40.169 20.477 43.9466 16.6995 48.6064 16.6995H117.766C122.426 16.6995 126.204 20.477 126.204 25.1368V106.609C126.204 111.268 122.426 115.046 117.766 115.046H48.6064C43.9466 115.046 40.169 111.268 40.169 106.609V25.1368Z" fill="var(--dsw-alias-illustration-surface, #f7f9fc)" />
                <path d="M110.258 44.9883V50.3516H72.0831V44.9883H110.258Z" fill="var(--dsw-alias-illustration-detail, #c5d0e0)" />
                <path d="M110.258 63.2803V68.6436H72.0831V63.2803H110.258Z" fill="var(--dsw-alias-illustration-detail, #c5d0e0)" />
                <path d="M91.171 81.5713V86.9346H72.0831V81.5713H91.171Z" fill="var(--dsw-alias-illustration-detail, #c5d0e0)" />
                <path d="M56.1124 43.4998H64.0964V51.4838H56.1124V43.4998Z" fill="var(--dsw-alias-illustration-detail, #c5d0e0)" />
                <path d="M56.1124 61.97H64.0964V69.954H56.1124V61.97Z" fill="var(--dsw-alias-illustration-detail, #c5d0e0)" />
                <path d="M56.1124 80.2607H64.0964V88.2448H56.1124V80.2607Z" fill="var(--dsw-alias-illustration-detail, #c5d0e0)" />
                <path d="M126.205 148.002C126.205 149.615 105.321 150.923 79.5592 150.923C53.7973 150.923 32.9132 149.615 32.9132 148.002C32.9132 146.388 53.7973 145.08 79.5592 145.08C105.321 145.08 126.205 146.388 126.205 148.002Z" fill="var(--dsw-alias-illustration-shadow, #e8edf5)" />
                <path d="M149.05 98.8527C149.05 112.66 137.857 123.853 124.05 123.853C110.242 123.853 99.0496 112.66 99.0496 98.8527C99.0496 85.0455 110.242 73.8527 124.05 73.8527C137.857 73.8527 149.05 85.0455 149.05 98.8527Z" fill="var(--dsw-alias-illustration-detail, #c5d0e0)" />
                <path d="M144.192 98.8529C144.192 109.978 135.174 118.997 124.049 118.997C112.923 118.997 103.905 109.978 103.905 98.8529C103.905 87.7278 112.923 78.709 124.049 78.709C135.174 78.709 144.192 87.7278 144.192 98.8529Z" fill="var(--dsw-alias-illustration-inset, #ffffff)" />
                <path d="M125.124 86.7281L125.123 99.2824L134.923 104.132L132.824 108.375L122.76 103.395C121.309 102.677 120.39 101.197 120.39 99.5782L120.389 86.7275L125.124 86.7281Z" fill="var(--dsw-alias-illustration-detail, #c5d0e0)" />
              </svg>
              <h2>{{ emptyTitle }}</h2>
              <button type="button" class="am-btn-outline am-empty-action" @click="openManualCreate()">
                新建自动化任务
              </button>
            </div>

            <section v-if="showRecommendations" class="am-recs" aria-label="推荐">
              <h2 class="am-recs-heading">推荐</h2>
              <ul class="am-rec-grid">
                <li v-for="rec in RECOMMENDATIONS" :key="rec.id">
                  <button type="button" class="am-rec" @click="openManualCreate(rec)">
                    <span class="am-tile" aria-hidden="true">
                      <svg class="am-tile-glyph" width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.25" stroke-linecap="round" stroke-linejoin="round">
                        <template v-if="rec.id === 'dailyBrief'">
                          <path data-fill="" d="M5 14A5 5 0 0 1 15 14Z" />
                          <path d="M2.5 14H17.5" /><path d="M6.5 17H13.5" /><path d="M10 4.75V6.75" /><path d="M3.92 7.92L5.19 9.19" /><path d="M16.08 7.92L14.81 9.19" />
                        </template>
                        <template v-else-if="rec.id === 'weeklyReview'">
                          <path data-fill="" d="M5 4.5H15A2 2 0 0 1 17 6.5V15A2 2 0 0 1 15 17H5A2 2 0 0 1 3 15V6.5A2 2 0 0 1 5 4.5Z" />
                          <path d="M3 8.5H17" /><path d="M7 2.75V6" /><path d="M13 2.75V6" /><path d="M7.5 12.75L9.25 14.5L12.75 11" />
                        </template>
                        <template v-else-if="rec.id === 'issueScan'">
                          <circle data-fill="" cx="10" cy="10" r="7" />
                          <circle cx="10" cy="10" r="1.75" fill="currentColor" stroke="none" />
                        </template>
                        <template v-else-if="rec.id === 'pluginCompat'">
                          <path data-fill="" d="M4.5 6.5H7A2 2 0 1 1 11 6.5H13.5A1 1 0 0 1 14.5 7.5V10A2 2 0 1 1 14.5 14V16.5A1 1 0 0 1 13.5 17.5H4.5A1 1 0 0 1 3.5 16.5V7.5A1 1 0 0 1 4.5 6.5Z" />
                          <path d="M6.5 12.25L8.25 14L11.5 10.5" />
                        </template>
                        <template v-else-if="rec.id === 'topicTracking'">
                          <path data-fill="" d="M4.5 3.5H15.5A2 2 0 0 1 17.5 5.5V14.5A2 2 0 0 1 15.5 16.5H4.5A2 2 0 0 1 2.5 14.5V5.5A2 2 0 0 1 4.5 3.5Z" />
                          <path data-fill="" d="M5.5 6.75H9.25V10.25H5.5Z" />
                          <path d="M11.75 7H14.5" /><path d="M11.75 10H14.5" /><path d="M5.5 13.25H14.5" />
                        </template>
                        <template v-else-if="rec.id === 'branchCleanup'">
                          <circle data-fill="" cx="6" cy="4.5" r="2" /><circle data-fill="" cx="6" cy="15.5" r="2" /><circle data-fill="" cx="14" cy="6.5" r="2" />
                          <path d="M6 6.5V13.5" /><path d="M14 8.5V9A4.5 4.5 0 0 1 9.5 13.5H6" />
                        </template>
                        <template v-else-if="rec.id === 'weather'">
                          <path d="M10.43 8.12A3 3 0 1 0 6.62 10.37" /><path d="M7.5 1.9V3.1" /><path d="M1.9 7.5H3.1" /><path d="M3.54 3.54L4.39 4.39" /><path d="M11.46 3.54L10.61 4.39" /><path d="M3.54 11.46L4.39 10.61" />
                          <path data-fill="" d="M7 16.5H14.5A3 3 0 0 0 14.5 10.5A4.5 4.5 0 0 0 6.2 12.4A2.1 2.1 0 0 0 7 16.5Z" />
                        </template>
                        <template v-else>
                          <path d="M7.5 10H12.5" />
                          <path data-fill="" d="M6 4.5H7.5V15.5H6A1.5 1.5 0 0 1 4.5 14V6A1.5 1.5 0 0 1 6 4.5Z" />
                          <path data-fill="" d="M14 4.5H12.5V15.5H14A1.5 1.5 0 0 0 15.5 14V6A1.5 1.5 0 0 0 14 4.5Z" />
                          <path d="M4.5 7H3A1 1 0 0 0 2 8V12A1 1 0 0 0 3 13H4.5" /><path d="M15.5 7H17A1 1 0 0 1 18 8V12A1 1 0 0 1 17 13H15.5" />
                        </template>
                      </svg>
                      <svg class="am-tile-plus" width="18" height="18" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round">
                        <path d="M8 3.25v9.5M3.25 8h9.5" />
                      </svg>
                    </span>
                    <span class="am-rec-content">
                      <span class="am-rec-title">{{ rec.title }}</span>
                      <span class="am-rec-desc">{{ rec.description }}</span>
                      <span class="am-rec-when">
                        <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                          <circle cx="8" cy="8" r="6" /><path d="M8 4.75V8l2.25 1.5" />
                        </svg>
                        {{ rec.schedule }}
                      </span>
                    </span>
                  </button>
                </li>
              </ul>
            </section>

            <ul v-if="filteredRows.length > 0" class="am-rows" aria-label="自动化任务列表">
              <li v-for="rec in filteredRows" :key="rec.id">
                <button
                  type="button"
                  class="am-row"
                  :class="{ 'is-selected': selectedId === rec.id, 'is-ended': mapRecordStatus(rec) === 'ended' }"
                  @click="selectRow(rec)"
                >
                  <svg class="am-row-glyph" width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                    <circle cx="8" cy="8" r="6" /><path d="M8 4.75V8l2.25 1.5" />
                  </svg>
                  <span class="am-row-content">
                    <span class="am-row-title">{{ recordTitle(rec) }}</span>
                    <span class="am-row-summary">
                      <span class="am-meta">{{ statusLabel(mapRecordStatus(rec)) }}</span>
                      <span class="am-meta">{{ formatTrigger(rec) }}</span>
                      <span v-if="rec.nextRunAt" class="am-meta">下次执行 {{ formatNextRun(rec.nextRunAt) }}</span>
                    </span>
                  </span>
                </button>
              </li>
            </ul>
          </div>
        </div>
      </div>
    </div>

    <!-- Right Split Detail / Manual Create Panel (1:1 port of step_118_shot_2_orig_auto_detail.png) -->
    <aside v-if="hasDetails" class="am-detail" aria-label="自动化任务详情">
      <header class="am-detail-header">
        <div class="am-detail-head-left">
          <h2 v-if="createPanelOpen">手动创建</h2>
          <div v-else class="am-detail-tabs" role="tablist">
            <button type="button" role="tab" class="am-detail-tab" :class="{ 'is-active': detailTab === 'rule' }" @click="detailTab = 'rule'">
              规则
            </button>
            <button type="button" role="tab" class="am-detail-tab" :class="{ 'is-active': detailTab === 'records' }" @click="detailTab = 'records'">
              运行记录 ({{ selectedRecord?.runCount ?? 0 }})
            </button>
          </div>
        </div>
        <div class="am-detail-actions">
          <button
            v-if="selectedRecord"
            type="button"
            class="am-btn-outline"
            :disabled="Boolean(actionBusyId) || saving || editorDirty || runCoolingDown"
            :title="runCoolingDown ? `可在 ${new Date(runCooldownUntil).toLocaleTimeString()} 后再次投递` : editorDirty ? '请先保存修改' : undefined"
            @click="handleRunNow(selectedRecord)"
          >
            立即执行
          </button>
          <button
            v-if="selectedRecord && mapRecordStatus(selectedRecord) !== 'ended'"
            type="button"
            class="am-btn-outline"
            :disabled="actionBusyId === selectedRecord.id"
            @click="togglePause(selectedRecord)"
          >
            {{ selectedRecord.status === 'active' ? '暂停' : '恢复' }}
          </button>
          <button
            v-if="selectedRecord"
            type="button"
            class="am-btn-outline is-danger"
            :disabled="actionBusyId === selectedRecord.id"
            @click="handleDelete(selectedRecord)"
          >
            删除
          </button>
          <button type="button" class="am-close-btn" aria-label="关闭创建页" @click="closeDetails">×</button>
        </div>
      </header>

      <div v-if="detailTab === 'rule' || createPanelOpen" class="am-detail-scroll">
        <label class="am-field">
          <span class="am-field-label">自动化任务名称</span>
          <input v-model="formTitle" type="text" maxlength="120" class="am-input" placeholder="例如：每日阅读摘要" />
        </label>

        <label class="am-field">
          <span class="am-field-label">自动化任务内容</span>
          <textarea
            v-model="formPrompt"
            rows="4"
            class="am-textarea"
            placeholder="说明任务内容和预期结果&#10;例如：汇总阅读清单中的新文章，并附原文链接"
          />
        </label>

        <!-- Grouped card 1: 执行位置 + 关联工作区 -->
        <div class="am-rule-card">
          <div class="am-rule-row">
            <span class="am-rule-label">执行位置</span>
            <div class="am-dd-wrap">
              <button
                type="button"
                class="am-dd-trigger"
                :aria-expanded="openRuleMenu === 'target'"
                @click="openRuleMenu = openRuleMenu === 'target' ? null : 'target'"
              >
                <span>{{ targetLabel }}</span>
                <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true">
                  <path d="M4.25 6.25 8 10l3.75-3.75" stroke-linecap="round" stroke-linejoin="round" />
                </svg>
              </button>
              <div v-if="openRuleMenu === 'target'" class="am-dd-menu" role="menu">
                <button
                  v-if="selectedRecord?.targetKind === 'session'"
                  type="button"
                  class="am-dd-item"
                  :class="{ 'is-active': formTarget === 'session' }"
                  role="menuitem"
                  @click="formTarget = 'session'; openRuleMenu = null"
                >
                  <span>当前关联会话</span>
                  <span v-if="formTarget === 'session'">✓</span>
                </button>
                <button
                  type="button"
                  class="am-dd-item"
                  :class="{ 'is-active': formTarget === 'new_once' }"
                  role="menuitem"
                  @click="formTarget = 'new_once'; openRuleMenu = null"
                >
                  <span>新建会话并复用</span>
                  <span v-if="formTarget === 'new_once'">✓</span>
                </button>
                <button
                  type="button"
                  class="am-dd-item"
                  :class="{ 'is-active': formTarget === 'new' }"
                  role="menuitem"
                  @click="formTarget = 'new'; openRuleMenu = null"
                >
                  <span>每次新建独立会话</span>
                  <span v-if="formTarget === 'new'">✓</span>
                </button>
              </div>
            </div>
          </div>

          <div class="am-rule-row">
            <span class="am-rule-label">关联工作区</span>
            <div class="am-dd-wrap">
              <button
                type="button"
                class="am-dd-trigger"
                :aria-expanded="openRuleMenu === 'cwd'"
                @click="openRuleMenu = openRuleMenu === 'cwd' ? null : 'cwd'"
              >
                <span class="am-dd-text">{{ cwdLabel }}</span>
                <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true">
                  <path d="M4.25 6.25 8 10l3.75-3.75" stroke-linecap="round" stroke-linejoin="round" />
                </svg>
              </button>
              <div v-if="openRuleMenu === 'cwd'" class="am-dd-menu" role="menu">
                <button
                  v-for="ws in workspaceOptions"
                  :key="ws.value"
                  type="button"
                  class="am-dd-item"
                  :class="{ 'is-active': formCwd === ws.value }"
                  role="menuitem"
                  @click="formCwd = ws.value; openRuleMenu = null"
                >
                  <span>{{ ws.label }}</span>
                  <span v-if="formCwd === ws.value">✓</span>
                </button>
              </div>
            </div>
          </div>
        </div>

        <!-- Section: 运行时间 -->
        <section class="am-field">
          <h3 class="am-field-label">运行时间</h3>
          <div class="am-rule-card">
            <div class="am-rule-row">
              <span class="am-rule-label">重复</span>
              <div class="am-dd-wrap">
                <button
                  type="button"
                  class="am-dd-trigger"
                  :aria-expanded="openRuleMenu === 'repeat'"
                  @click="openRuleMenu = openRuleMenu === 'repeat' ? null : 'repeat'"
                >
                  <span>{{ repeatLabel }}</span>
                  <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true">
                    <path d="M4.25 6.25 8 10l3.75-3.75" stroke-linecap="round" stroke-linejoin="round" />
                  </svg>
                </button>
                <div v-if="openRuleMenu === 'repeat'" class="am-dd-menu" role="menu">
                  <button
                    v-for="opt in REPEAT_OPTIONS"
                    :key="opt.id"
                    type="button"
                    class="am-dd-item"
                    :class="{ 'is-active': formRepeat === opt.id }"
                    role="menuitem"
                    @click="formRepeat = opt.id; openRuleMenu = null"
                  >
                    <span>{{ opt.label }}</span>
                    <span v-if="formRepeat === opt.id">✓</span>
                  </button>
                </div>
              </div>
            </div>

            <div v-if="formRepeat === 'hourly' || formRepeat === 'minutely'" class="am-rule-row">
              <span class="am-rule-label">间隔</span>
              <div class="am-stepper">
                <button type="button" class="am-step-btn" @click="formInterval = Math.max(1, formInterval - 1)">−</button>
                <span class="am-step-val">{{ formInterval }} {{ formRepeat === 'hourly' ? '小时' : '分钟' }}</span>
                <button type="button" class="am-step-btn" @click="formInterval = formInterval + 1">+</button>
              </div>
            </div>

            <div v-if="formRepeat === 'weekly'" class="am-rule-row">
              <span class="am-rule-label">星期</span>
              <div class="am-weekdays">
                <button
                  v-for="wd in WEEKDAY_OPTIONS"
                  :key="wd.id"
                  type="button"
                  class="am-wd-pill"
                  :class="{ 'is-on': formWeekdays.includes(wd.id) }"
                  @click="toggleWeekday(wd.id)"
                >
                  {{ wd.label }}
                </button>
              </div>
            </div>

            <div v-if="formRepeat === 'monthly'" class="am-rule-row">
              <span class="am-rule-label">每月第几天</span>
              <div class="am-stepper">
                <button type="button" class="am-step-btn" @click="formMonthDay = Math.max(1, formMonthDay - 1)">−</button>
                <span class="am-step-val">{{ formMonthDay }} 日</span>
                <button type="button" class="am-step-btn" @click="formMonthDay = Math.min(31, formMonthDay + 1)">+</button>
              </div>
            </div>

            <div v-if="formRepeat === 'once'" class="am-rule-row">
              <span class="am-rule-label">日期</span>
              <input v-model="formDate" type="date" class="am-rule-native-input" aria-label="日期" />
            </div>

            <div
              v-if="formRepeat !== 'advanced' && formRepeat !== 'hourly' && formRepeat !== 'minutely'"
              class="am-rule-row"
            >
              <span class="am-rule-label">时间</span>
              <input v-model="formTime" type="time" step="1" class="am-rule-native-input" aria-label="时间" />
            </div>

            <div class="am-rule-row">
              <span class="am-rule-label">时区</span>
              <div class="am-dd-wrap">
                <button
                  type="button"
                  class="am-dd-trigger"
                  :aria-expanded="openRuleMenu === 'zone'"
                  @click="openRuleMenu = openRuleMenu === 'zone' ? null : 'zone'"
                >
                  <span class="am-dd-text">{{ formZone }}</span>
                  <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true">
                    <path d="M4.25 6.25 8 10l3.75-3.75" stroke-linecap="round" stroke-linejoin="round" />
                  </svg>
                </button>
                <div v-if="openRuleMenu === 'zone'" class="am-dd-menu am-dd-menu--up" role="menu">
                  <button
                    v-for="z in zoneOptions"
                    :key="z"
                    type="button"
                    class="am-dd-item"
                    :class="{ 'is-active': formZone === z }"
                    role="menuitem"
                    @click="formZone = z; openRuleMenu = null"
                  >
                    <span>{{ z }}</span>
                    <span v-if="formZone === z">✓</span>
                  </button>
                </div>
              </div>
            </div>
          </div>
        </section>

        <label v-if="formRepeat === 'advanced'" class="am-field">
          <span class="am-field-label">自定义 Cron 表达式（分 时 日 月 周）</span>
          <input v-model="formCustomCron" type="text" class="am-input am-mono" placeholder="0 9 * * 1-5" />
        </label>

        <div v-if="selectedRecord" class="am-rule-row">
          <span class="am-rule-label">{{ selectedRecord.targetKind === 'new' ? '最近运行会话' : '关联会话' }}</span>
          <button v-if="targetSessionId" type="button" class="am-btn-outline" @click="openDeliverySession(targetSessionId)">
            打开会话
          </button>
          <span v-else>待创建</span>
        </div>
      </div>

      <!-- Delivery Records Tab for Existing Tasks -->
      <div v-else class="am-detail-scroll">
        <div class="am-rule-row">
          <p>记录显示指令已投递到会话。</p>
          <button type="button" class="am-btn-outline" :disabled="historyLoading" @click="loadHistory()">
            刷新记录
          </button>
        </div>
        <p v-if="historyLoading" role="status">正在加载投递记录…</p>
        <div v-if="historyError" role="alert">
          <p>{{ historyError }}</p>
          <button type="button" class="am-btn-outline" @click="loadHistory(historyRetryBefore)">
            重试
          </button>
        </div>
        <p v-else-if="!historyLoading && !deliveries.length">暂无运行记录</p>
        <div v-for="delivery in deliveries" :key="delivery.messageId || delivery.deliveredAt" class="am-rule-card am-delivery-record">
          <div class="am-rule-row">
            <time>{{ new Date(delivery.deliveredAt).toLocaleString() }}</time>
            <button
              type="button"
              class="am-btn-outline"
              :disabled="!delivery.targetSessionId"
              @click="openDeliverySession(delivery.targetSessionId)"
            >
              打开投递会话
            </button>
          </div>
          <p v-if="delivery.prompt" class="am-delivery-prompt">{{ delivery.prompt }}</p>
          <p v-else>未保存本次指令</p>
        </div>
        <button
          v-if="historyBefore !== null && !historyError"
          type="button"
          class="am-btn-outline"
          :disabled="historyLoading"
          @click="loadHistory(historyBefore)"
        >
          加载更多
        </button>
        <p v-if="historyBefore === null && historyTruncated && deliveries.length">更早的投递记录已清理。</p>
      </div>

      <p v-if="saveError" role="alert" class="am-save-error">{{ saveError }}</p>
      <footer v-if="detailTab === 'rule' || createPanelOpen" class="am-detail-footer">
        <button type="button" class="am-btn-ghost" @click="closeDetails">放弃</button>
        <button type="button" class="am-btn-primary" :disabled="!canSubmit" @click="submitForm">
          {{ saving ? '保存中…' : createPanelOpen ? '创建' : '保存更改' }}
        </button>
      </footer>
    </aside>
  </section>
</template>

<style scoped>
.am-page {
  display: flex;
  height: 100%;
  min-width: 0;
  min-height: 0;
  background: var(--dsw-alias-bg-base, var(--bg-base));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 14px;
  line-height: 22px;
}

.am-list-pane {
  display: flex;
  flex: 1 1 0;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
}

.am-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
}

.am-content {
  display: flex;
  flex-direction: column;
  min-height: 100%;
  box-sizing: border-box;
  width: 100%;
  max-width: 960px;
  margin: 0 auto;
  padding: 24px clamp(24px, 4vw, 48px) 48px;
}

.am-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 18px;
}

.am-heading h1 {
  margin: 0;
  font-size: 20px;
  line-height: 28px;
  font-weight: 500;
}

.am-create-group {
  position: relative;
  display: inline-flex;
  align-items: stretch;
  border-radius: 8px;
}

.am-create-primary,
.am-create-more {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 32px;
  border: 0;
  background: var(--dsw-alias-button-primary-bg, #181a1f);
  color: var(--dsw-alias-button-primary-text, #ffffff);
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
}

.am-create-primary {
  gap: 6px;
  padding: 0 12px;
  border-radius: 8px 0 0 8px;
}

.am-create-more {
  width: 28px;
  padding: 0;
  border-left: 1px solid rgb(255 255 255 / 16%);
  border-radius: 0 8px 8px 0;
}

.am-menu {
  position: absolute;
  top: calc(100% + 6px);
  right: 0;
  z-index: 40;
  min-width: 160px;
  padding: 4px;
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  border-radius: 10px;
  background: var(--dsw-alias-bg-elevated, var(--bg-elevated));
  box-shadow: var(--shadow-pop);
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.am-menu-item {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 7px 10px;
  border: 0;
  border-radius: 7px;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 13px;
  text-align: left;
  cursor: pointer;
}

.am-menu-item:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.am-menu-item.is-danger {
  color: var(--danger);
}

.am-filters {
  margin-bottom: 12px;
}

.am-filter-tabs {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.am-filter-tab {
  height: 28px;
  padding: 0 12px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 13px;
  cursor: pointer;
}

.am-filter-tab.is-active {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-weight: 500;
}

.am-search-tools {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 16px;
}

.am-search-field {
  position: relative;
  display: flex;
  align-items: center;
  flex: 1;
  min-width: 0;
  height: 36px;
  border: 0.5px solid var(--dsw-alias-border-l3, var(--border-base));
  border-radius: 12px;
  background: var(--dsw-alias-bg-base, var(--bg-base));
  padding: 0 12px;
  gap: 8px;
}

.am-search-icon {
  flex: none;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.am-search-input {
  flex: 1;
  min-width: 0;
  border: 0;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 13px;
  outline: none;
}

.am-search-clear {
  border: 0;
  background: transparent;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  cursor: pointer;
}

.am-more-wrap {
  position: relative;
}

.am-more-btn {
  width: 36px;
  height: 36px;
  border: 0.5px solid var(--dsw-alias-border-l3, var(--border-base));
  border-radius: 10px;
  background: transparent;
  cursor: pointer;
}

.am-notice {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 16px;
  padding: 12px 14px;
  border-radius: 10px;
  background: var(--dsw-specific-sidebar-fill, var(--bg-panel));
  font-size: 13px;
}

.am-notice p {
  flex: 1;
  margin: 0;
}

.am-list {
  display: flex;
  flex-direction: column;
  flex: 1 0 auto;
}

.am-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: 48px 20px;
  text-align: center;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.am-empty-illustration {
  flex: none;
  width: 110px;
  height: auto;
  margin-bottom: 12px;
}

.am-empty h2 {
  margin: 0 0 8px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 14px;
  font-weight: 400;
}

.am-empty-action {
  margin-top: 16px;
}

.am-btn-outline {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 32px;
  padding: 0 14px;
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  border-radius: 8px;
  background: var(--dsw-alias-bg-base, var(--bg-base));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
}

.am-btn-outline:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.am-btn-outline.is-danger {
  color: var(--danger);
}

.am-btn-ghost {
  height: 32px;
  padding: 0 14px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-size: 13px;
  cursor: pointer;
}

.am-btn-ghost:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.am-btn-primary {
  height: 32px;
  padding: 0 16px;
  border: 0;
  border-radius: 8px;
  background: var(--dsw-alias-button-primary-bg, #181a1f);
  color: var(--dsw-alias-button-primary-text, #ffffff);
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
}

.am-btn-primary:disabled {
  background: var(--dsw-alias-border-l2, #a5a9b1);
  cursor: default;
}

/* Recommendations */
.am-recs {
  container-type: inline-size;
  margin-top: 8px;
}

.am-recs-heading {
  margin: 0 0 6px;
  padding: 0 12px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 13px;
  font-weight: 500;
}

.am-rec-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 4px 16px;
  margin: 0;
  padding: 0;
  list-style: none;
}

@container (max-width: 600px) {
  .am-rec-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}

.am-rec {
  display: flex;
  align-items: flex-start;
  gap: 14px;
  width: 100%;
  padding: 12px;
  border: 0;
  border-radius: 10px;
  background: transparent;
  color: inherit;
  text-align: left;
  cursor: pointer;
}

.am-rec:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.am-tile {
  display: flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  border-radius: 8px;
  background: var(--dsw-alias-illustration-background, #eef4ff);
  color: var(--dsw-alias-state-business-primary, #4176e6);
}

.am-tile :deep([data-fill]) {
  fill: currentColor;
  fill-opacity: 0.16;
}

.am-tile-plus {
  display: none;
}

.am-rec:hover .am-tile-glyph {
  display: none;
}

.am-rec:hover .am-tile-plus {
  display: block;
}

.am-rec-content {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-width: 0;
}

.am-rec-title {
  font-size: 14px;
  font-weight: 500;
  line-height: 22px;
}

.am-rec-desc {
  margin-top: 2px;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-size: 13px;
  line-height: 20px;
}

.am-rec-when {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 6px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 13px;
}

/* Task rows */
.am-rows {
  display: flex;
  flex-direction: column;
  gap: 2px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.am-row {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  width: 100%;
  padding: 10px 8px;
  border: 0;
  border-radius: 10px;
  background: transparent;
  color: inherit;
  text-align: left;
  cursor: pointer;
}

.am-row:hover,
.am-row.is-selected {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.am-row-glyph {
  flex: none;
  margin-top: 3px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.am-row-content {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-width: 0;
}

.am-row-title {
  font-weight: 500;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.am-row-summary {
  margin-top: 2px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 13px;
}

.am-meta + .am-meta::before {
  content: ' · ';
  padding: 0 2px;
}

/* Right Split Detail / Manual Create Panel (47% width matching TaskManagerPage.module.css) */
.am-detail {
  display: flex;
  flex: 0 0 47%;
  max-width: 600px;
  flex-direction: column;
  min-width: 340px;
  min-height: 0;
  border-left: 0.5px solid var(--dsw-alias-border-l4, var(--border-subtle));
  background: var(--dsw-alias-bg-base, var(--bg-base));
}

.am-detail-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  height: 48px;
  padding: 0 20px 0 24px;
  border-bottom: 0.5px solid var(--dsw-alias-border-l4, var(--border-subtle));
}

.am-detail-header h2 {
  margin: 0;
  font-size: 14px;
  font-weight: 500;
}

.am-detail-tabs {
  display: inline-flex;
  gap: 18px;
}

.am-detail-tab {
  position: relative;
  height: 48px;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 14px;
  cursor: pointer;
}

.am-detail-tab.is-active {
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-weight: 500;
}

.am-detail-tab.is-active::after {
  content: '';
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  height: 2px;
  background: var(--dsw-alias-label-primary, var(--text-primary));
}

.am-detail-actions {
  display: flex;
  align-items: center;
  gap: 6px;
}

.am-close-btn {
  width: 28px;
  height: 28px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-size: 20px;
  line-height: 1;
  cursor: pointer;
}

.am-close-btn:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.am-detail-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 20px 24px;
  display: flex;
  flex-direction: column;
  gap: 18px;
}

.am-field {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.am-field-label {
  margin: 0;
  font-size: 13px;
  font-weight: 500;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.am-input,
.am-textarea {
  width: 100%;
  box-sizing: border-box;
  border: 0.5px solid var(--dsw-alias-border-l3, var(--border-base));
  border-radius: 10px;
  background: var(--dsw-alias-bg-base, var(--bg-base));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 13px;
  line-height: 20px;
  padding: 9px 12px;
  outline: none;
}

.am-input:focus,
.am-textarea:focus {
  border-color: var(--dsw-alias-state-business-primary, var(--accent));
}

.am-rule-card {
  border: 0.5px solid var(--dsw-alias-border-l3, var(--border-base));
  border-radius: 12px;
  background: var(--dsw-alias-bg-base, var(--bg-base));
  overflow: visible;
}

.am-rule-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  min-height: 44px;
  padding: 6px 14px;
  font-size: 13px;
}

.am-rule-row + .am-rule-row {
  border-top: 0.5px solid var(--dsw-alias-border-l4, var(--border-subtle));
}

.am-rule-label {
  flex: none;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.am-dd-wrap {
  position: relative;
  display: inline-flex;
  align-items: center;
  min-width: 0;
}

.am-dd-trigger {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: 280px;
  padding: 4px 6px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 13px;
  cursor: pointer;
}

.am-dd-trigger:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.am-dd-trigger svg {
  flex: none;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.am-dd-text {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.am-dd-menu {
  position: absolute;
  top: calc(100% + 4px);
  right: 0;
  z-index: 50;
  min-width: 184px;
  max-height: 240px;
  overflow-y: auto;
  padding: 4px;
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  border-radius: 10px;
  background: var(--dsw-alias-bg-elevated, var(--bg-elevated));
  box-shadow: var(--shadow-pop);
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.am-dd-menu--up {
  top: auto;
  bottom: calc(100% + 4px);
}

.am-dd-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  min-height: 32px;
  padding: 4px 10px;
  border: 0;
  border-radius: 7px;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 13px;
  text-align: left;
  cursor: pointer;
}

.am-dd-item:hover,
.am-dd-item.is-active {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.am-rule-native-input {
  border: 0;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 13px;
  font-family: inherit;
  text-align: right;
  outline: none;
  cursor: pointer;
}

.am-stepper {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.am-step-btn {
  width: 24px;
  height: 24px;
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  border-radius: 6px;
  background: transparent;
  color: inherit;
  cursor: pointer;
}

.am-step-val {
  min-width: 48px;
  text-align: center;
  font-size: 13px;
}

.am-weekdays {
  display: inline-flex;
  gap: 4px;
}

.am-wd-pill {
  width: 26px;
  height: 26px;
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  border-radius: 6px;
  background: transparent;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-size: 12px;
  cursor: pointer;
}

.am-wd-pill.is-on {
  border-color: var(--dsw-alias-state-business-primary, #4176e6);
  background: var(--dsw-alias-state-business-primary, #4176e6);
  color: #ffffff;
}

.am-mono {
  font-family: var(--font-mono);
}

.am-save-error {
  margin: 0;
  color: var(--danger);
  font-size: 12px;
}

.am-detail-footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  padding: 16px 24px;
  border-top: 0.5px solid var(--dsw-alias-border-l4, var(--border-subtle));
}
.am-delivery-record { margin-block: 10px; padding: 10px 12px; }
.am-delivery-prompt { white-space: pre-wrap; overflow-wrap: anywhere; margin-block: 6px; }
</style>
