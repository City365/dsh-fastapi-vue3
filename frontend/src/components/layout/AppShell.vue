<script setup lang="ts">
/**
 * Three-column shell: draggable sidebar (collapsible to 56px rail / mobile modal
 * drawer) | main | draggable right DockKit workbench (1-2 split panes + fullscreen).
 *
 * 1:1 Vue 3 port of DeepSeek Harness `ui-layout`'s `AppFrame` + `ui-sidebar-right`.
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { storeToRefs } from 'pinia'
import { useSessionStore } from '@/stores/session'
import { importSessionLog } from '@/api/http'
import { useInteractionStore } from '@/stores/interaction'
import { useCatalogStore } from '@/stores/catalog'
import { useSettingsStore } from '@/stores/settings'
import { useWorkspaceStore } from '@/stores/workspace'
import { useDockStore } from '@/stores/dock'
import { usePreferencesStore, type WorkDetailsMode } from '@/stores/preferences'
import { useContextPluginStore } from '@/stores/contextPlugin'
import { useConversationViewStore, type ConversationViewId } from '@/stores/conversationView'
import { usePluginHostStore } from '@/stores/pluginHost'
import { useResponsive, useShortcuts, useThemeRuntime } from '@/core'
import WorkspaceTree from '@/components/sidebar/WorkspaceTree.vue'
import DockWorkbench from '@/components/dock/DockWorkbench.vue'
import OnboardingModal from '@/components/onboarding/OnboardingModal.vue'
import SettingsModal, { type SettingsTabId } from '@/components/settings/SettingsModal.vue'
import ContextModal from '@/components/context/ContextModal.vue'
import SecretMaskToggle from '@/components/common/SecretMaskToggle.vue'
import Icon from '@/components/common/Icon.vue'

const FISH_LOGO_VIEWBOX = '0 0 23.16 17.04'
const FISH_LOGO_PATH =
  'M22.9168 1.43018C22.6713 1.31018 22.5658 1.53918 22.4223 1.65519C22.3733 1.69269 22.3318 1.74169 22.2903 1.78669C21.9317 2.1697 21.5127 2.42121 20.9657 2.39121C20.1657 2.34621 19.4827 2.59771 18.8787 3.20973C18.7502 2.45521 18.3236 2.0047 17.6746 1.71569C17.3351 1.56568 16.9916 1.41518 16.7536 1.08867C16.5876 0.856163 16.5421 0.597155 16.4591 0.341647C16.4061 0.187643 16.3536 0.0301382 16.1761 0.00363739C15.9836 -0.0263635 15.9081 0.135141 15.8326 0.270145C15.5306 0.822162 15.4136 1.43018 15.4251 2.0462C15.4516 3.43174 16.0366 4.53527 17.1991 5.3203C17.3311 5.4103 17.3651 5.5003 17.3236 5.63181C17.2441 5.90231 17.1501 6.16482 17.0671 6.43533C17.0141 6.60784 16.9351 6.64584 16.7501 6.57033C16.1121 6.30383 15.5611 5.90931 15.074 5.4328C14.2475 4.63328 13.5 3.75075 12.568 3.05973C12.349 2.89822 12.13 2.74822 11.9034 2.60522C10.9524 1.68169 12.028 0.923165 12.277 0.833162C12.5375 0.739159 12.3675 0.41615 11.5259 0.42015C10.6844 0.42365 9.91439 0.705658 8.93286 1.08117C8.78935 1.13767 8.63835 1.17867 8.48384 1.21267C7.59332 1.04367 6.66829 1.00617 5.70226 1.11517C3.88321 1.31768 2.43016 2.1777 1.36213 3.64575C0.0790928 5.4103 -0.222916 7.41536 0.146595 9.50642C0.535106 11.7105 1.66014 13.535 3.38869 14.9616C5.18125 16.4406 7.24581 17.1657 9.60138 17.0266C11.0319 16.9441 12.6245 16.7526 14.421 15.2321C14.874 15.4576 15.3496 15.5476 16.1381 15.6151C16.7456 15.6716 17.3306 15.5851 17.7836 15.4911C18.4931 15.3411 18.4441 14.6841 18.1876 14.5636C16.1081 13.595 16.5646 13.9891 16.1496 13.67C17.2061 12.42 18.8202 10.1979 19.3182 7.17235C19.3672 6.83834 19.4297 6.36783 19.4222 6.09732C19.4182 5.93231 19.4562 5.86831 19.6447 5.84931C20.1657 5.78931 20.6712 5.64681 21.1357 5.3913C22.4833 4.65528 23.0268 3.44624 23.1548 1.9972C23.1738 1.77569 23.1508 1.54668 22.9168 1.43018ZM11.1749 14.4736C9.15936 12.889 8.18184 12.3675 7.77832 12.39C7.40081 12.4125 7.46881 12.8445 7.55182 13.126C7.63882 13.404 7.75182 13.5955 7.91033 13.8396C8.01983 14.0011 8.09533 14.2411 7.80083 14.4216C7.15181 14.8231 6.02327 14.2866 5.97027 14.2601C4.65673 13.4865 3.5587 12.4655 2.78467 11.069C2.03715 9.72493 1.60314 8.28289 1.53164 6.74384C1.51264 6.37233 1.62214 6.24082 1.99215 6.17332C2.47916 6.08332 2.98118 6.06432 3.46769 6.13582C5.52476 6.43633 7.27581 7.35586 8.74385 8.8129C9.58188 9.64243 10.2159 10.634 10.8689 11.6025C11.5634 12.631 12.3105 13.611 13.262 14.4146C13.598 14.6961 13.866 14.9101 14.1225 15.0681C13.349 15.1546 12.058 15.1731 11.1749 14.4746L11.1749 14.4736ZM12.141 8.25988C12.141 8.09488 12.273 7.96338 12.439 7.96338C12.4765 7.96338 12.5105 7.97088 12.541 7.98188C12.5825 7.99688 12.6205 8.01938 12.6505 8.05338C12.7035 8.10588 12.7335 8.18088 12.7335 8.25988C12.7335 8.42489 12.6015 8.55639 12.4355 8.55639C12.2695 8.55639 12.141 8.42489 12.141 8.25988ZM15.1415 9.79893C14.949 9.87793 14.7565 9.94544 14.5715 9.95294C14.2845 9.96794 13.9715 9.85143 13.8015 9.70893C13.5375 9.48742 13.3485 9.36342 13.2695 8.97691C13.2355 8.8119 13.2545 8.55639 13.2845 8.40989C13.3525 8.09438 13.277 7.89187 13.0545 7.70787C12.8735 7.55786 12.643 7.51636 12.39 7.51636C12.2955 7.51636 12.209 7.47486 12.1445 7.44136C12.039 7.38886 11.9519 7.25735 12.035 7.09585C12.0615 7.04335 12.19 6.91584 12.22 6.89334C12.5635 6.69784 12.9595 6.76184 13.326 6.90834C13.6655 7.04735 13.9225 7.30236 14.292 7.66287C14.6695 8.09838 14.7375 8.21838 14.9525 8.54539C15.1225 8.8009 15.277 9.06341 15.3831 9.36392C15.4471 9.55142 15.3641 9.70493 15.1415 9.79893Z'

const LEFT_WIDTH_KEY = 'dsh.layout.leftWidth'
const RIGHT_WIDTH_KEY = 'dsh.layout.rightWidth'
const LEFT_MIN = 264
const LEFT_MAX = 420
const LEFT_DEFAULT = 280
const RIGHT_MIN = 300
const RIGHT_MAX = 960
const RIGHT_DEFAULT = 460
/** 极窄桌面下工作台还能勉强保留的最小宽度（低于它就交给移动端抽屉）。 */
const RIGHT_FLOOR = 240
/** 中间列期望的最小宽度：工作台按这个底线先让步。 */
const CENTER_MIN = 400
/** 窗口继续变窄时中间列允许压缩到的宽度（不再靠溢出换空间）。 */
const CENTER_SOFT_MIN = 320

const router = useRouter()
const sessionStore = useSessionStore()
const interactionStore = useInteractionStore()
const catalogStore = useCatalogStore()
const settingsStore = useSettingsStore()
const workspaceStore = useWorkspaceStore()
const dockStore = useDockStore()
const preferences = usePreferencesStore()
const contextPlugin = useContextPluginStore()
const conversationView = useConversationViewStore()
const pluginHost = usePluginHostStore()
const { workDetailsMode } = storeToRefs(preferences)

const headerMoreOpen = ref(false)
const viewsMoreOpen = ref(false)

const PRESET_LABELS: Record<string, string> = {
  standard: '标准模式',
  default: '标准模式',
  ptc: 'PTC 模式',
  minimal: '极简模式',
  cordis: '创造模式',
}

const activeModeLabel = computed(() => {
  const sessionPreset = header.value?.agentPreset
  if (typeof sessionPreset === 'string' && sessionPreset.trim() !== '') {
    const k = sessionPreset.trim().toLowerCase()
    return PRESET_LABELS[k] ?? sessionPreset
  }
  const stored =
    typeof window !== 'undefined' ? window.localStorage.getItem('dsh.activePreset.v1') : null
  const key = (sessionStore.draftPreset || stored || 'standard').toLowerCase()
  return PRESET_LABELS[key] ?? '标准模式'
})

const activeSessionSubagentCount = computed(() => {
  if (!sessionId.value) return 0
  const det = contextPlugin.detailBySession[sessionId.value]
  return det?.fleet.subagents.length ?? 0
})

const parentSubagentSessionId = computed<string | null>(() => {
  const h = header.value
  if (!h || h.origin !== 'subagent' || !h.parentSession) return null
  return h.parentSession
})

async function returnToParentSession(): Promise<void> {
  const pid = parentSubagentSessionId.value
  if (!pid) return
  await sessionStore.openSession(pid)
  conversationView.setActiveView(pid, 'fleet')
}

const allConversationViews = computed(() =>
  conversationView.getViews(contextPlugin.enabled, pluginHost.dynamicConversationViews),
)
const visibleConversationViews = computed(() =>
  allConversationViews.value.filter((v) => v.fixed || conversationView.isPinned(v.id)),
)
const activeConversationView = computed<ConversationViewId>(() =>
  conversationView.getActiveView(sessionId.value, contextPlugin.enabled),
)
const activeViewInMore = computed(
  () => !visibleConversationViews.value.some((v) => v.id === activeConversationView.value),
)

function selectConversationView(id: ConversationViewId): void {
  viewsMoreOpen.value = false
  conversationView.setActiveView(sessionId.value, id)
}

function setWorkDetailsMode(mode: WorkDetailsMode): void {
  preferences.setWorkDetailsMode(mode)
}

const {
  sessions,
  sessionId,
  currentSummary,
  sessionModel,
  loading,
  running,
  loadError,
  sessionsError,
  header,
  title,
  usageReport,
  usageError,
  compactionTotals,
} = storeToRefs(sessionStore)

watch(
  () => [sessionId.value, running.value] as const,
  ([id, isRunning], prev) => {
    if (!id || !contextPlugin.enabled) return
    const changedSession = !prev || prev[0] !== id
    const turnFinished = Boolean(prev && prev[1] && !isRunning)
    if (changedSession || turnFinished) {
      void contextPlugin.loadSessionDetail(id)
    }
  },
  { immediate: true },
)
const { provider, model } = storeToRefs(settingsStore)
const { activeWorkspace } = storeToRefs(workspaceStore)

useThemeRuntime()
const shortcuts = useShortcuts()
const responsive = useResponsive()

function readStoredNumber(key: string, fallback: number, min: number, max: number): number {
  try {
    const raw = window.localStorage.getItem(key)
    if (raw === null) return fallback
    const parsed = Number(raw)
    if (!Number.isFinite(parsed)) return fallback
    return Math.max(min, Math.min(max, Math.round(parsed)))
  } catch {
    return fallback
  }
}

const leftWidth = ref<number>(readStoredNumber(LEFT_WIDTH_KEY, LEFT_DEFAULT, LEFT_MIN, LEFT_MAX))
const rightWidth = ref<number>(
  readStoredNumber(RIGHT_WIDTH_KEY, RIGHT_DEFAULT, RIGHT_MIN, RIGHT_MAX),
)
const sidebarCollapsed = ref<boolean>(false)
const mobileDrawerOpen = ref<boolean>(false)
const draggingSide = ref<'left' | 'right' | null>(null)
const onboardingOpen = ref<boolean>(false)
const settingsOpen = ref<boolean>(false)
const settingsInitialTab = ref<SettingsTabId>('general')
const navMoreOpen = ref<boolean>(false)
const footerMoreOpen = ref<boolean>(false)
const importOpen = ref(false)
const importLog = ref<File | null>(null)
const importFiles = ref<File[]>([])
const importBusy = ref(false)
const importError = ref<string | null>(null)

function openSessionImport(): void {
  footerMoreOpen.value = false
  importLog.value = null
  importFiles.value = []
  importError.value = null
  importOpen.value = true
}

function selectImportFiles(event: Event, kind: 'log' | 'attachments'): void {
  const files = Array.from((event.target as HTMLInputElement).files ?? [])
  if (kind === 'log') importLog.value = files[0] ?? null
  else importFiles.value = files
}

async function submitSessionImport(): Promise<void> {
  if (!importLog.value || importBusy.value) return
  importBusy.value = true
  importError.value = null
  try {
    const session = await importSessionLog(importLog.value, importFiles.value, activeWorkspace.value?.rootPath)
    importOpen.value = false
    await sessionStore.refreshSessions()
    await sessionStore.openSession(session.header.id)
    await router.push('/')
  } catch (error) {
    importError.value = error instanceof Error ? error.message : '会话导入失败'
  } finally {
    importBusy.value = false
  }
}

function openSettingsTab(tab: SettingsTabId = 'general'): void {
  navMoreOpen.value = false
  footerMoreOpen.value = false
  settingsInitialTab.value = tab
  settingsOpen.value = true
}

function navigatePanel(path: string): void {
  navMoreOpen.value = false
  mobileDrawerOpen.value = false
  void router.push(path)
}

function startCreatorSession(): void {
  navMoreOpen.value = false
  mobileDrawerOpen.value = false
  sessionStore.startDraftSession({
    cwd: activeWorkspace.value?.rootPath ?? null,
    preset: 'cordis',
    prompt: '创建一个带左侧栏入口的 DSH 插件。',
  })
  void router.push('/')
}

const feedbackOpen = ref(false)
const feedbackText = ref('')
const feedbackSent = ref(false)

function openFeedback(): void {
  footerMoreOpen.value = false
  feedbackSent.value = false
  feedbackText.value = ''
  feedbackOpen.value = true
}

function submitFeedback(): void {
  if (!feedbackText.value.trim()) return
  feedbackSent.value = true
  window.setTimeout(() => {
    feedbackOpen.value = false
  }, 900)
}

const currentPath = computed(() => router.currentRoute.value.path)

const isGlobalPanel = computed(
  () =>
    currentPath.value === '/plugins' ||
    currentPath.value === '/automations' ||
    currentPath.value.startsWith('/plugin/') ||
    currentPath.value === '/context-insights' ||
    pluginHost.sidebarPanels.some((panel) => panel.route === currentPath.value),
)

const isBlankHome = computed(
  () =>
    currentPath.value === '/' &&
    (sessionId.value === null || (sessionStore.events.length === 0 && !sessionStore.running)),
)

function onShellPointerDown(event: PointerEvent): void {
  const target = event.target as Element | null
  if (!target) return
  if (navMoreOpen.value && !target.closest('.sidebar__more-anchor')) {
    navMoreOpen.value = false
  }
  if (footerMoreOpen.value && !target.closest('.sidebar__footer-anchor')) {
    footerMoreOpen.value = false
  }
  if (headerMoreOpen.value && !target.closest('.conv-header__more-anchor')) {
    headerMoreOpen.value = false
  }
  if (viewsMoreOpen.value && !target.closest('.conv-tabs__more-anchor')) {
    viewsMoreOpen.value = false
  }
}

// 窄屏自动折叠侧栏，窗口重新变宽时自动展开——只回滚「自动折起来」的那次，
// 用户手动收起的状态不会被布局抢回去。
const collapseReason = ref<'user' | 'auto' | null>(null)

function setSidebarCollapsed(next: boolean, reason: 'user' | 'auto' = 'user'): void {
  sidebarCollapsed.value = next
  collapseReason.value = next ? reason : reason === 'auto' ? null : 'user'
}

function expandSidebar(): void {
  setSidebarCollapsed(false)
}

function collapseSidebar(): void {
  setSidebarCollapsed(true)
}

function toggleSidebar(): void {
  if (responsive.isMobile.value) {
    mobileDrawerOpen.value = !mobileDrawerOpen.value
    return
  }
  setSidebarCollapsed(!sidebarCollapsed.value)
}

watch(
  () => responsive.isCompact.value,
  (compact) => {
    if (compact && !sidebarCollapsed.value) {
      setSidebarCollapsed(true, 'auto')
      return
    }
    if (!compact && sidebarCollapsed.value && collapseReason.value === 'auto') {
      setSidebarCollapsed(false, 'auto')
    }
  },
  { immediate: true },
)

const activeDockSessionId = computed(() => sessionId.value ?? '__global__')
const dockSurface = computed(() => dockStore.ensureSession(activeDockSessionId.value))
const dockExpanded = computed(() => dockSurface.value.expanded)
/** Mirror `ui-sidebar-right/SidebarRight.tsx`: below 768px an open right panel takes over fullscreen. */
const dockAutoFullscreen = computed(() => dockExpanded.value && responsive.isMobile.value)
const dockFullscreen = computed(
  () => dockExpanded.value && (dockSurface.value.fullscreen || dockAutoFullscreen.value),
)

// Mirror `ui-layout/stores.ts`: opening the right panel on a narrow frame collapses an expanded sidebar.
watch(dockExpanded, (expanded) => {
  if (!expanded) return
  if (responsive.isMobile.value) {
    mobileDrawerOpen.value = false
    return
  }
  if (responsive.isCompact.value && !sidebarCollapsed.value) {
    setSidebarCollapsed(true, 'auto')
  }
})

watch(dockAutoFullscreen, (autoFs) => {
  if (autoFs) mobileDrawerOpen.value = false
})

function toggleDock(): void {
  dockStore.toggleExpanded(activeDockSessionId.value)
}

function openDockKind(kind: 'files' | 'terminal' | 'info' | 'usage'): void {
  dockStore.openTab(activeDockSessionId.value, { kind })
  if (kind === 'usage') void sessionStore.refreshInsights()
}

/** Boot state: the error banner only appears after a completed failed probe. */
const bootTried = ref(false)
const bootHealthy = ref(false)
const bootError = ref<string | null>(null)
const retrying = ref(false)

const backendDown = computed(
  () => bootTried.value && !bootHealthy.value && sessions.value.length === 0,
)

const asideStats = computed(() => [
  { label: '轮次', value: String(currentSummary.value?.turnCount ?? 0) },
  { label: '事件', value: String(currentSummary.value?.eventCount ?? 0) },
  { label: '模型', value: (sessionId.value ? sessionModel.value.model : model.value) || '—' },
])

async function boot(): Promise<void> {
  if (retrying.value) return
  retrying.value = true
  try {
    await Promise.allSettled([
      settingsStore.load(),
      catalogStore.load(true),
      sessionStore.refreshSessions(),
      workspaceStore.loadWorkspaces(),
      workspaceStore.loadOpenInApps(),
      contextPlugin.loadConfig(),
      pluginHost.load(),
    ])
    bootHealthy.value = sessionsError.value === null
    bootError.value = sessionsError.value
    bootTried.value = true
  } finally {
    retrying.value = false
  }
}

function createSession(cwd?: string): void {
  const targetCwd = cwd && cwd.trim() !== '' ? cwd : activeWorkspace.value?.rootPath ?? null
  mobileDrawerOpen.value = false
  sessionStore.startDraftSession({ cwd: targetCwd, prompt: '' })
  if (router.currentRoute.value.path !== '/') void router.push('/')
}

function handleOpenSession(id: string): void {
  mobileDrawerOpen.value = false
  void sessionStore.openSession(id).then(() => {
    if (router.currentRoute.value.path !== '/') void router.push('/')
  })
}

function handleRenameSession(id: string, nextTitle: string): void {
  void sessionStore.renameSessionById(id, nextTitle)
}

function handleDeleteSession(id: string): void {
  void sessionStore.removeSession(id)
}

function handleExportSession(id: string): void {
  void sessionStore.exportSessionById(id)
}

function handleForkSession(): void {
  void sessionStore.forkCurrentSession()
}

// ---------------------------------------------------------------------------
// Drag resize handles (left sidebar & right workbench)
// ---------------------------------------------------------------------------

function startResize(side: 'left' | 'right', event: PointerEvent): void {
  event.preventDefault()
  draggingSide.value = side
  const startX = event.clientX
  // 右侧从「当前渲染宽度」起拖，避免偏好值大于可用宽度时第一下就跳变。
  const startWidth = side === 'left' ? leftWidth.value : dockColumnWidth.value

  const onMove = (moveEvent: PointerEvent): void => {
    const viewport = window.innerWidth || 1280
    if (side === 'left') {
      const maxLeft = Math.max(
        LEFT_MIN,
        Math.min(LEFT_MAX, viewport - CENTER_SOFT_MIN - (dockExpanded.value ? RIGHT_MIN : 0)),
      )
      const next = Math.max(LEFT_MIN, Math.min(maxLeft, startWidth + (moveEvent.clientX - startX)))
      leftWidth.value = Math.round(next)
    } else {
      const leftOccupied = sidebarTrack.value
      const maxRight = Math.max(
        RIGHT_FLOOR,
        Math.min(RIGHT_MAX, Math.floor(viewport * 0.7), viewport - leftOccupied - CENTER_SOFT_MIN),
      )
      const next = Math.max(
        RIGHT_MIN,
        Math.min(maxRight, startWidth - (moveEvent.clientX - startX)),
      )
      rightWidth.value = Math.round(next)
    }
  }

  const onUp = (): void => {
    draggingSide.value = null
    window.removeEventListener('pointermove', onMove)
    window.removeEventListener('pointerup', onUp)
    try {
      window.localStorage.setItem(LEFT_WIDTH_KEY, String(leftWidth.value))
      window.localStorage.setItem(RIGHT_WIDTH_KEY, String(rightWidth.value))
    } catch {
      // Ignore storage quota / private-mode rejections.
    }
  }

  window.addEventListener('pointermove', onMove)
  window.addEventListener('pointerup', onUp)
}

/** 左侧栏实际占位：收起时完全隐藏（0px），展开和新建按钮移至左上角。 */
const sidebarTrack = computed<number>(() =>
  sidebarCollapsed.value ? 0 : Math.max(LEFT_MIN, Math.min(LEFT_MAX, leftWidth.value)),
)

const showLeadingControls = computed<boolean>(
  () => responsive.isMobile.value || sidebarCollapsed.value,
)

/**
 * 右侧工作台实际渲染宽度。
 *
 * `rightWidth` 是用户偏好（拖动后持久化，最大 960px）。窗口变窄时偏好值不能直接
 * 当成网格轨道，否则三条轨道之和会超过视口，工作台被挤出窗口右侧、内容在窗口边缘
 * 被切断。这里按「中间列 400 → 320 → 工作台 240」的顺序让步，轨道之和永远 <= 视口。
 */
const dockColumnWidth = computed<number>(() => {
  const viewport = responsive.viewportWidth.value || 1280
  if (responsive.isMobile.value) return 0
  const prefer = Math.max(RIGHT_MIN, Math.min(RIGHT_MAX, rightWidth.value))
  const left = sidebarTrack.value
  // 优先保住中间列 400px：工作台先让到 300px。
  const roomKeepingCenter = viewport - left - CENTER_MIN
  if (roomKeepingCenter >= prefer) return Math.round(prefer)
  if (roomKeepingCenter >= RIGHT_MIN) return Math.round(roomKeepingCenter)
  // 还留不住 400：中间列压到 320，工作台取剩下的（不低于 240）。
  const roomSoft = Math.max(RIGHT_FLOOR, viewport - left - CENTER_SOFT_MIN)
  return Math.round(Math.min(prefer, roomSoft))
})

const shellGridStyle = computed<Record<string, string>>(() => {
  if (responsive.isMobile.value) {
    return { gridTemplateColumns: 'minmax(0, 1fr)' }
  }
  const leftTrack = sidebarCollapsed.value
    ? '0px'
    : `${sidebarTrack.value}px`
  if (!dockExpanded.value) {
    return { gridTemplateColumns: `${leftTrack} minmax(0, 1fr) 0px` }
  }
  if (dockFullscreen.value) {
    return { gridTemplateColumns: `${leftTrack} 0px minmax(0, 1fr)` }
  }
  // minmax(0, 1fr)：中间列吸收剩余空间，绝不拖动整条网格溢出视口。
  return { gridTemplateColumns: `${leftTrack} minmax(0, 1fr) ${dockColumnWidth.value}px` }
})

const heartTimer = ref<ReturnType<typeof setInterval> | null>(null)
const shortcutDisposers: Array<() => void> = []

const activeSessionKey = 'dsh.activeSessionId'
watch(sessionId, (id) => {
  try {
    if (id) window.sessionStorage.setItem(activeSessionKey, id)
    else window.sessionStorage.removeItem(activeSessionKey)
  } catch {
    // Storage may be disabled in this browser.
  }
}, { flush: 'sync' })

function handlePluginSessionLink(event: MessageEvent): void {
  if (event.origin !== window.location.origin || event.data?.type !== 'dsh:open-session') return
  const frame = Array.from(document.querySelectorAll('iframe')).find(
    item => item.contentWindow === event.source && new URL(item.src).pathname.startsWith('/api/plugins/'),
  )
  const id = event.data.sessionId
  if (frame && typeof id === 'string' && id.trim()) handleOpenSession(id)
}

onMounted(() => {
  window.addEventListener('message', handlePluginSessionLink)
  try {
    const saved = window.sessionStorage.getItem(activeSessionKey)
    if (saved && !sessionId.value) void sessionStore.openSession(saved)
  } catch {
    // Start on the draft when tab storage is unavailable.
  }
  void boot()
  window.addEventListener('pointerdown', onShellPointerDown, true)
  try {
    if (window.localStorage.getItem('dsh.onboarding.done') !== '1' && sessions.value.length === 0) {
      // Only show onboarding once boot confirms a brand-new environment.
      window.setTimeout(() => {
        if (bootHealthy.value && sessions.value.length === 0 && !settingsStore.hasKey) {
          onboardingOpen.value = true
        }
      }, 900)
    }
  } catch {
    // ignore
  }
  shortcutDisposers.push(
    shortcuts.register({
      id: 'layout.toggleSidebar',
      label: '切换左侧栏',
      binding: 'Mod+B',
      category: '导航',
      allowInInput: true,
      handler: () => {
        toggleSidebar()
      },
    }),
    shortcuts.register({
      id: 'layout.toggleDock',
      label: '切换右侧工作台',
      binding: 'Mod+J',
      category: '导航',
      allowInInput: true,
      handler: () => toggleDock(),
    }),
    shortcuts.register({
      id: 'session.new',
      label: '新建会话',
      binding: 'Mod+N',
      category: '会话',
      handler: () => createSession(),
    }),
    shortcuts.register({
      id: 'settings.open',
      label: '打开设置',
      binding: 'Mod+,',
      category: '导航',
      handler: () => {
        settingsOpen.value = true
      },
    }),
  )
  // A cached list must still notice a backend that comes up later.
  heartTimer.value = setInterval(() => {
    if (!bootHealthy.value) void boot()
  }, 8000)
})

onBeforeUnmount(() => {
  window.removeEventListener('message', handlePluginSessionLink)
  window.removeEventListener('pointerdown', onShellPointerDown, true)
  for (const dispose of shortcutDisposers) dispose()
  shortcutDisposers.length = 0
  if (heartTimer.value !== null) clearInterval(heartTimer.value)
  sessionStore.disconnect()
})
</script>

<template>
  <div
    class="shell"
    :style="shellGridStyle"
    :data-sidebar-collapsed="sidebarCollapsed || undefined"
    :data-aside-open="dockExpanded || undefined"
    :data-dock-fullscreen="dockFullscreen || undefined"
    :data-mobile="responsive.isMobile.value || undefined"
    :data-resizing="draggingSide || undefined"
  >
    <div
      v-if="responsive.isMobile.value && mobileDrawerOpen"
      class="shell__backdrop"
      @click="mobileDrawerOpen = false"
    />

    <aside
      v-if="(!responsive.isMobile.value && !sidebarCollapsed) || (responsive.isMobile.value && mobileDrawerOpen)"
      class="shell__sidebar"
      :class="{ 'shell__sidebar--drawer': responsive.isMobile.value }"
    >
      <header class="sidebar__brand">
        <button type="button" class="brand__btn" title="新建会话" @click="createSession()">
          <svg
            class="brand__whale"
            width="23"
            height="17"
            :viewBox="FISH_LOGO_VIEWBOX"
            fill="currentColor"
            aria-hidden="true"
          >
            <path :d="FISH_LOGO_PATH" />
          </svg>
          <span class="brand__wordmark">DeepSeek Harness</span>
        </button>
        <button
          type="button"
          class="icon-btn"
          title="收起侧栏 (Ctrl+B)"
          @click="responsive.isMobile.value ? (mobileDrawerOpen = false) : collapseSidebar()"
        >
          <Icon name="panel" :size="15" />
        </button>
      </header>

      <div class="sidebar__actions">
        <button type="button" class="new-session" @click="createSession()">
          <svg
            width="15"
            height="15"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            stroke-width="1.8"
            stroke-linecap="round"
            stroke-linejoin="round"
            aria-hidden="true"
          >
            <circle cx="12" cy="12" r="9" />
            <path d="M12 8v8M8 12h8" />
          </svg>
          <span>新建会话</span>
        </button>
      </div>

      <nav class="sidebar__nav" aria-label="全局面板">
        <button
          type="button"
          class="sidebar__nav-item"
          :class="{ 'sidebar__nav-item--active': currentPath === '/plugins' }"
          :aria-current="currentPath === '/plugins' ? 'page' : undefined"
          @click="navigatePanel('/plugins')"
        >
          <svg
            class="sidebar__nav-glyph"
            width="16"
            height="16"
            viewBox="0 0 16 16"
            fill="none"
            stroke="currentColor"
            stroke-width="1.3"
            stroke-linecap="round"
            stroke-linejoin="round"
            aria-hidden="true"
          >
            <path
              d="M6.2 3.2a1.45 1.45 0 1 1 2.9 0h2.15a1 1 0 0 1 1 1v2.15a1.45 1.45 0 1 1 0 2.9v2.15a1 1 0 0 1-1 1H9.1a1.45 1.45 0 1 0-2.9 0H4.05a1 1 0 0 1-1-1V9.25a1.45 1.45 0 1 0 0-2.9V4.2a1 1 0 0 1 1-1H6.2Z"
            />
          </svg>
          <span>插件</span>
        </button>

        <button
          type="button"
          class="sidebar__nav-item"
          :class="{ 'sidebar__nav-item--active': currentPath === '/automations' }"
          :aria-current="currentPath === '/automations' ? 'page' : undefined"
          @click="navigatePanel('/automations')"
        >
          <svg
            class="sidebar__nav-glyph"
            width="16"
            height="16"
            viewBox="0 0 16 16"
            fill="none"
            stroke="currentColor"
            stroke-width="1.3"
            stroke-linecap="round"
            stroke-linejoin="round"
            aria-hidden="true"
          >
            <circle cx="8" cy="8" r="5.75" />
            <path d="M8 4.85V8l2.15 1.45" />
          </svg>
          <span>自动化任务</span>
        </button>

        <!-- Dynamic plugin-registered sidebar panels ("万物皆可插件") -->
        <button
          v-for="panel in pluginHost.sidebarPanels"
          :key="`${panel.pluginId}:${panel.id}`"
          type="button"
          class="sidebar__nav-item"
          :class="{ 'sidebar__nav-item--active': currentPath === panel.route }"
          :aria-current="currentPath === panel.route ? 'page' : undefined"
          :title="panel.pluginName"
          @click="navigatePanel(panel.route)"
        >
          <span
            v-if="panel.iconSvg"
            class="sidebar__nav-glyph sidebar__plugin-icon"
            aria-hidden="true"
            v-html="panel.iconSvg"
          />
          <Icon v-else name="layers" :size="16" class="sidebar__nav-glyph" />
          <span>{{ panel.label }}</span>
        </button>

        <div class="sidebar__more-anchor">
          <button
            type="button"
            class="sidebar__nav-item"
            aria-haspopup="menu"
            :aria-expanded="navMoreOpen"
            @click="navMoreOpen = !navMoreOpen"
          >
            <svg
              class="sidebar__nav-glyph"
              width="16"
              height="16"
              viewBox="0 0 16 16"
              fill="none"
              stroke="currentColor"
              stroke-width="1.3"
              stroke-linecap="round"
              stroke-linejoin="round"
              aria-hidden="true"
            >
              <rect x="2.4" y="2.4" width="4.4" height="4.4" rx="1" />
              <rect x="2.4" y="9.2" width="4.4" height="4.4" rx="1" />
              <rect x="9.2" y="9.2" width="4.4" height="4.4" rx="1" />
              <path d="M11.4 2.5v4.2M9.3 4.6h4.2" />
            </svg>
            <span>更多</span>
          </button>

          <div v-if="navMoreOpen" class="sidebar__popover" role="menu">
            <button type="button" class="sidebar__popover-item" role="menuitem" @click="navigatePanel('/plugins')">
              <span class="sidebar__popover-row">
                <svg width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M6.2 3.2a1.45 1.45 0 1 1 2.9 0h2.15a1 1 0 0 1 1 1v2.15a1.45 1.45 0 1 1 0 2.9v2.15a1 1 0 0 1-1 1H9.1a1.45 1.45 0 1 0-2.9 0H4.05a1 1 0 0 1-1-1V9.25a1.45 1.45 0 1 0 0-2.9V4.2a1 1 0 0 1 1-1H6.2Z" />
                </svg>
                <span>浏览更多插件</span>
              </span>
            </button>
            <button type="button" class="sidebar__popover-item" role="menuitem" @click="startCreatorSession">
              <span class="sidebar__popover-row">
                <svg width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" aria-hidden="true">
                  <path d="M8 3.25v9.5M3.25 8h9.5" />
                </svg>
                <span>创建你的插件</span>
              </span>
            </button>
          </div>
        </div>
      </nav>

      <WorkspaceTree
        :sessions="sessions"
        :active-session-id="currentPath === '/' ? sessionId : null"
        :show-draft="currentPath === '/' && sessionId === null"
        :loading="sessionStore.sessionsLoading"
        @open-session="handleOpenSession"
        @create-session="createSession"
        @rename-session="handleRenameSession"
        @delete-session="handleDeleteSession"
        @export-session="handleExportSession"
      />

      <footer class="sidebar__footer">
        <div class="sidebar__footer-anchor">
          <button
            type="button"
            class="sidebar__link"
            aria-haspopup="menu"
            :aria-expanded="footerMoreOpen"
            @click="footerMoreOpen = !footerMoreOpen"
          >
            <span class="sidebar__more-dots" aria-hidden="true">···</span>
            <span>更多</span>
          </button>

          <div v-if="footerMoreOpen" class="sidebar__popover sidebar__popover--up" role="menu">
            <button type="button" class="sidebar__popover-item" role="menuitem" @click="openSettingsTab('general')">
              <span class="sidebar__popover-row">
                <Icon name="settings" :size="15" />
                <span>设置</span>
              </span>
              <span class="sidebar__popover-kbd">Ctrl + Alt + ,</span>
            </button>
            <button type="button" class="sidebar__popover-item" role="menuitem" @click="openSessionImport">
              <span class="sidebar__popover-row">
                <Icon name="file" :size="15" />
                <span>导入会话 JSONL</span>
              </span>
            </button>
            <button type="button" class="sidebar__popover-item" role="menuitem" @click="openFeedback">
              <span class="sidebar__popover-row">
                <svg width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="m14 2-6.5 6.5M14 2l-4.2 12-2.3-5.5L2 6.2 14 2Z" />
                </svg>
                <span>意见反馈</span>
              </span>
            </button>
            <button type="button" class="sidebar__popover-item" role="menuitem" @click="openSettingsTab('models')">
              <span class="sidebar__popover-row">
                <svg width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <circle cx="8" cy="5.2" r="2.7" />
                  <path d="M3 13.5c.8-2.4 2.7-3.6 5-3.6s4.2 1.2 5 3.6" />
                </svg>
                <span>登录</span>
              </span>
            </button>
          </div>
        </div>
      </footer>

      <div
        v-if="!responsive.isMobile.value"
        class="resize-handle resize-handle--right"
        role="separator"
        aria-orientation="vertical"
        aria-label="调整左侧栏宽度"
        @pointerdown="startResize('left', $event)"
      />
    </aside>

    <main v-show="!dockFullscreen" class="shell__main">
      <header
        v-if="!isGlobalPanel"
        class="conv-header"
        :class="{ 'conv-header--blank': isBlankHome }"
      >
        <div class="conv-header__title-row">
          <div class="conv-header__cluster">
            <div v-if="showLeadingControls" class="leading-controls" data-shell-leading>
              <button
                type="button"
                class="icon-btn"
                data-sidebar-opener
                title="展开侧栏 (Ctrl+B)"
                aria-label="展开侧栏"
                @click="responsive.isMobile.value ? (mobileDrawerOpen = true) : expandSidebar()"
              >
                <Icon name="panel" :size="16" />
              </button>
              <button
                type="button"
                class="icon-btn"
                data-new-session-leading
                title="新建会话 (Ctrl+N)"
                aria-label="新建会话"
                @click="createSession()"
              >
                <svg
                  width="16"
                  height="16"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="1.8"
                  stroke-linecap="round"
                  stroke-linejoin="round"
                  aria-hidden="true"
                >
                  <circle cx="12" cy="12" r="9" />
                  <path d="M12 8v8M8 12h8" />
                </svg>
              </button>
            </div>

            <template v-if="!isBlankHome">
              <button
                v-if="parentSubagentSessionId"
                type="button"
                class="conv-header__meta conv-header__meta--btn"
                title="返回父主控会话"
                @click="returnToParentSession"
              >
                <span>← 返回主会话</span>
              </button>

              <span class="conv-header__title ellipsis" :title="title">{{ title }}</span>

              <div class="conv-header__badges">
                <span
                  v-if="sessionId && interactionStore.teamModeOf(sessionId)"
                  class="conv-header__meta conv-header__meta--team"
                  title="当前会话已开启智能体团队协作模式"
                >
                  <Icon name="users" :size="13" />
                  <span>智能体团队</span>
                </span>

                <span class="conv-header__meta">
                  <svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                    <circle cx="8" cy="4.4" r="2" />
                    <circle cx="4.3" cy="11.2" r="2" />
                    <circle cx="11.7" cy="11.2" r="2" />
                    <path d="M6.7 6 5.2 9.4M9.3 6l1.5 3.4M6.3 11.2h3.4" />
                  </svg>
                  <span>{{ activeModeLabel }}</span>
                </span>

                <button
                  v-if="activeSessionSubagentCount > 0 && contextPlugin.enabled"
                  type="button"
                  class="conv-header__meta conv-header__meta--btn"
                  title="查看子智能体与编队网络"
                  @click="selectConversationView('fleet')"
                >
                  <span>{{ activeSessionSubagentCount }} 个子智能体</span>
                </button>
              </div>
            </template>
          </div>

          <div class="conv-header__utilities">
            <template v-if="!isBlankHome">
              <button
                type="button"
                class="icon-btn"
                title="工作区文件"
                aria-label="工作区文件"
                @click="openDockKind('files')"
              >
                <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                  <path d="M2 4.5A1.5 1.5 0 0 1 3.5 3h2.6l1.3 1.4h5.1A1.5 1.5 0 0 1 14 5.9v5.6a1.5 1.5 0 0 1-1.5 1.5h-9A1.5 1.5 0 0 1 2 11.5v-7Z" fill="#f5c451" stroke="#d99f26" stroke-width="0.8" />
                </svg>
              </button>

              <div class="conv-header__more-anchor">
                <button
                  type="button"
                  class="icon-btn"
                  title="更多会话操作"
                  aria-label="更多会话操作"
                  aria-haspopup="menu"
                  :aria-expanded="headerMoreOpen"
                  @click="headerMoreOpen = !headerMoreOpen"
                >
                  <span class="conv-header__dots" aria-hidden="true">···</span>
                </button>

                <div v-if="headerMoreOpen" class="conv-popover conv-popover--right" role="menu">
                  <div class="conv-popover__label">工作细节展示</div>
                  <div class="conv-popover__seg">
                    <button
                      v-for="opt in [
                        { id: 'compact', label: '简洁' },
                        { id: 'standard', label: '标准' },
                        { id: 'detailed', label: '详细' },
                        { id: 'verbose', label: '完整' },
                      ] as const"
                      :key="opt.id"
                      type="button"
                      class="conv-popover__seg-btn"
                      :class="{ 'is-active': workDetailsMode === opt.id }"
                      @click="setWorkDetailsMode(opt.id)"
                    >
                      {{ opt.label }}
                    </button>
                  </div>

                  <div class="conv-popover__sep" />

                  <div class="conv-popover__inline-row">
                    <span>密钥遮罩</span>
                    <SecretMaskToggle />
                  </div>

                  <button
                    type="button"
                    class="conv-popover__item"
                    role="menuitem"
                    @click="headerMoreOpen = false; openDockKind('terminal')"
                  >
                    <Icon name="terminal" :size="14" />
                    <span>打开交互终端</span>
                  </button>
                  <button
                    type="button"
                    class="conv-popover__item"
                    role="menuitem"
                    @click="headerMoreOpen = false; handleForkSession()"
                  >
                    <Icon name="layers" :size="14" />
                    <span>创建分支会话</span>
                  </button>
                  <button
                    type="button"
                    class="conv-popover__item"
                    role="menuitem"
                    @click="headerMoreOpen = false; sessionStore.exportCurrent()"
                  >
                    <Icon name="file" :size="14" />
                    <span>导出 JSONL 日志</span>
                  </button>
                </div>
              </div>
            </template>

            <button
              type="button"
              class="icon-btn"
              :title="dockExpanded ? '收起右侧工作台 (Ctrl+J)' : '展开右侧工作台 (Ctrl+J)'"
              :data-active="dockExpanded || undefined"
              @click="toggleDock"
            >
              <Icon name="panel" :size="15" />
            </button>
          </div>
        </div>

        <!-- Row 2: Conversation View Tabs (1:1 port of ConversationSessionHeader `.tabs`) -->
        <div v-if="!isBlankHome && sessionId !== null" class="conv-tabs">
          <div class="conv-tabs__list" role="tablist" aria-label="会话视图" data-conversation-tabs="">
            <button
              v-for="tab in visibleConversationViews"
              :key="tab.id"
              type="button"
              role="tab"
              class="conv-tabs__tab"
              :class="{ 'is-active': activeConversationView === tab.id }"
              :aria-selected="activeConversationView === tab.id"
              @click="selectConversationView(tab.id)"
            >
              <span class="conv-tabs__label">{{ tab.label }}</span>
            </button>
          </div>

          <div class="conv-tabs__more-anchor">
            <button
              type="button"
              class="conv-tabs__more"
              :class="{ 'is-active': activeViewInMore }"
              title="管理会话视图标签"
              aria-label="更多视图"
              aria-haspopup="menu"
              :aria-expanded="viewsMoreOpen"
              @click="viewsMoreOpen = !viewsMoreOpen"
            >
              <span aria-hidden="true">···</span>
            </button>

            <div v-if="viewsMoreOpen" class="conv-popover conv-popover--left" role="menu">
              <div class="conv-popover__label">会话视图</div>
              <div
                v-for="viewItem in allConversationViews.filter((v) => !v.fixed)"
                :key="viewItem.id"
                class="conv-popover__view-row"
              >
                <button
                  type="button"
                  class="conv-popover__view-open"
                  :class="{ 'is-active': activeConversationView === viewItem.id }"
                  role="menuitem"
                  @click="selectConversationView(viewItem.id)"
                >
                  <span>{{ viewItem.label }}</span>
                  <span v-if="activeConversationView === viewItem.id" class="conv-popover__check">✓</span>
                </button>
                <button
                  type="button"
                  class="conv-popover__pin"
                  :title="conversationView.isPinned(viewItem.id) ? '移出标签栏' : '固定到标签栏'"
                  @click.stop="conversationView.togglePin(viewItem.id)"
                >
                  {{ conversationView.isPinned(viewItem.id) ? '已固定' : '固定' }}
                </button>
              </div>
            </div>
          </div>
        </div>
      </header>

      <div v-else-if="showLeadingControls" class="global-leading-bar">
        <div class="leading-controls" data-shell-leading>
          <button
            type="button"
            class="icon-btn"
            data-sidebar-opener
            title="展开侧栏 (Ctrl+B)"
            aria-label="展开侧栏"
            @click="responsive.isMobile.value ? (mobileDrawerOpen = true) : expandSidebar()"
          >
            <Icon name="panel" :size="16" />
          </button>
          <button
            type="button"
            class="icon-btn"
            data-new-session-leading
            title="新建会话 (Ctrl+N)"
            aria-label="新建会话"
            @click="createSession()"
          >
            <svg
              width="16"
              height="16"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-width="1.8"
              stroke-linecap="round"
              stroke-linejoin="round"
              aria-hidden="true"
            >
              <circle cx="12" cy="12" r="9" />
              <path d="M12 8v8M8 12h8" />
            </svg>
          </button>
        </div>
      </div>

      <div class="main__body">
        <div v-if="backendDown" class="boot-error" role="alert">
          <Icon name="warning" :size="22" />
          <h2 class="boot-error__title">后端未连接</h2>
          <p class="boot-error__text">
            {{ sessionsError ?? bootError ?? '127.0.0.1:8770 上没有响应。' }}
          </p>
          <p class="boot-error__hint">
            启动后端：<code>uvicorn dsh.server.app:app --port 8770</code>；Vite dev server
            已把 <code>/api</code> 代理到该端口。
          </p>
          <div class="boot-error__actions">
            <button type="button" class="button button--primary" :disabled="retrying" @click="boot">
              {{ retrying ? '重试中…' : '重试连接' }}
            </button>
            <button type="button" class="button" @click="router.push('/settings')">打开设置</button>
          </div>
        </div>

        <div v-else-if="loadError !== null && sessions.length === 0" class="boot-error" role="alert">
          <Icon name="warning" :size="22" />
          <h2 class="boot-error__title">会话读取失败</h2>
          <p class="boot-error__text">{{ loadError }}</p>
          <button type="button" class="button button--primary" @click="boot">重试</button>
        </div>

        <router-view v-else v-slot="{ Component }">
          <component :is="Component" :key="sessionId ?? 'none'" />
        </router-view>

        <div v-if="loading" class="main__loading" aria-live="polite">载入会话快照…</div>
      </div>
    </main>

    <aside
      v-if="dockExpanded"
      class="shell__dock"
      :class="{
        'shell__dock--fullscreen': dockFullscreen,
        'shell__dock--overlay': responsive.isMobile.value,
      }"
      aria-label="右侧工作台"
    >
      <div
        v-if="!dockFullscreen && !responsive.isMobile.value"
        class="resize-handle resize-handle--left"
        role="separator"
        aria-orientation="vertical"
        aria-label="调整右侧工作台宽度"
        @pointerdown="startResize('right', $event)"
      />
      <DockWorkbench
        :session-id="activeDockSessionId"
        :auto-fullscreen="dockAutoFullscreen"
        :usage-report="usageReport"
        :usage-error="usageError"
        :compaction="compactionTotals"
        @request-usage="sessionStore.refreshInsights()"
      >
        <template #info>
          <div class="aside__info">
            <dl class="aside__dl">
              <div class="aside__row">
                <dt>标题</dt>
                <dd class="ellipsis" :title="title">{{ title }}</dd>
              </div>
              <div class="aside__row">
                <dt>会话 ID</dt>
                <dd class="aside__mono ellipsis" :title="header?.id">{{ header?.id ?? '—' }}</dd>
              </div>
              <div class="aside__row">
                <dt>工作目录</dt>
                <dd class="aside__mono ellipsis" :title="header?.cwd ?? ''">{{ header?.cwd ?? '—' }}</dd>
              </div>
              <div v-if="header?.parentSession" class="aside__row">
                <dt>来源分支</dt>
                <dd class="aside__mono ellipsis" :title="header.parentSession">{{ header.parentSession }}</dd>
              </div>
              <div v-for="stat in asideStats" :key="stat.label" class="aside__row">
                <dt>{{ stat.label }}</dt>
                <dd class="aside__mono ellipsis">{{ stat.value }}</dd>
              </div>
            </dl>

            <div class="aside__section">
              <span class="aside__section-title">会话操作</span>
              <div class="aside__actions">
                <button
                  type="button"
                  class="aside__action"
                  :disabled="sessionId === null"
                  title="从当前会话创建分支副本"
                  @click="handleForkSession"
                >
                  <Icon name="layers" :size="13" />
                  创建分支
                </button>
                <button
                  type="button"
                  class="aside__action"
                  :disabled="sessionId === null"
                  title="下载会话日志（JSONL）"
                  @click="sessionStore.exportCurrent()"
                >
                  <Icon name="file" :size="13" />
                  导出 JSONL
                </button>
                <button
                  type="button"
                  class="aside__action"
                  :disabled="sessionId === null"
                  title="重新拉取快照并重连会话流"
                  @click="sessionStore.openSession(sessionId as string)"
                >
                  <Icon name="refresh" :size="13" />
                  重新载入
                </button>
              </div>
            </div>

            <div class="aside__section">
              <span class="aside__section-title">可用工具 ({{ catalogStore.tools.length }})</span>
              <ul class="aside__tools">
                <li v-for="tool in catalogStore.tools" :key="tool.name" class="aside__tool" :title="tool.description">
                  <code>{{ tool.name }}</code>
                </li>
                <li v-if="catalogStore.tools.length === 0" class="aside__empty">目录未加载</li>
              </ul>
            </div>
          </div>
        </template>
      </DockWorkbench>
    </aside>

    <OnboardingModal :open="onboardingOpen" @close="onboardingOpen = false" @completed="onboardingOpen = false" />
    <SettingsModal :open="settingsOpen" :initial-tab="settingsInitialTab" @close="settingsOpen = false" />
    <ContextModal />

    <div v-if="importOpen" class="feedback-backdrop" @click.self="!importBusy && (importOpen = false)">
      <form class="feedback-modal" role="dialog" aria-modal="true" aria-label="导入会话 JSONL"
        @submit.prevent="submitSessionImport" @keydown.esc="!importBusy && (importOpen = false)">
        <header class="feedback-modal__head">
          <h2>导入会话 JSONL</h2>
        </header>
        <div class="feedback-modal__body session-import-fields">
          <label>
            <span>会话日志</span>
            <input type="file" accept=".jsonl,.zstd" required :disabled="importBusy"
              @change="selectImportFiles($event, 'log')" />
          </label>
          <label>
            <span>原始附件（如有）</span>
            <input type="file" multiple :disabled="importBusy" @change="selectImportFiles($event, 'attachments')" />
          </label>
          <p>导入后会在当前工作区创建新会话。跨实例导入时，请同时选择日志引用的附件文件。</p>
          <p v-if="importError" role="alert">{{ importError }}</p>
        </div>
        <footer class="feedback-modal__foot">
          <button type="button" class="button" :disabled="importBusy" @click="importOpen = false">取消</button>
          <button type="submit" class="button button--primary" :disabled="importBusy || !importLog">
            {{ importBusy ? '正在导入…' : '导入会话' }}
          </button>
        </footer>
      </form>
    </div>

    <div v-if="feedbackOpen" class="feedback-backdrop" @click.self="feedbackOpen = false">
      <div class="feedback-modal" role="dialog" aria-modal="true" aria-label="意见反馈">
        <header class="feedback-modal__head">
          <h2>意见反馈</h2>
          <button type="button" class="icon-btn" aria-label="关闭" @click="feedbackOpen = false">×</button>
        </header>
        <div class="feedback-modal__body">
          <textarea
            v-model="feedbackText"
            rows="4"
            class="feedback-modal__input"
            placeholder="描述你遇到的问题或功能建议…"
          />
          <p v-if="feedbackSent" class="feedback-modal__ok">感谢反馈，已记录。</p>
        </div>
        <footer class="feedback-modal__foot">
          <button type="button" class="button" @click="feedbackOpen = false">取消</button>
          <button type="button" class="button button--primary" :disabled="!feedbackText.trim()" @click="submitFeedback">
            提交反馈
          </button>
        </footer>
      </div>
    </div>
  </div>
</template>

<style scoped>
.shell {
  position: relative;
  display: grid;
  height: 100vh;
  overflow: hidden;
  background: var(--bg-base);
}

.shell[data-resizing] {
  user-select: none;
  cursor: col-resize;
}

.shell__backdrop {
  position: fixed;
  inset: 0;
  z-index: 40;
  background: rgba(0, 0, 0, 0.45);
  backdrop-filter: blur(2px);
}

.shell__rail {
  grid-column: 1;
}

.shell__sidebar {
  position: relative;
  grid-column: 1;
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  gap: 6px;
  border-right: none;
  background: var(--dsw-specific-sidebar-fill, var(--chrome-bg));
  padding-bottom: 6px;
}

.shell__sidebar--drawer {
  position: fixed;
  inset-block: 0;
  left: 0;
  width: min(300px, 85vw);
  z-index: 50;
  box-shadow: 0 12px 36px rgba(0, 0, 0, 0.4);
}

.resize-handle {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 6px;
  cursor: col-resize;
  z-index: 20;
  transition: background var(--transition-fast);
}

.resize-handle:hover {
  background: color-mix(in srgb, var(--accent) 45%, transparent);
}

.resize-handle--right {
  right: -3px;
}

.resize-handle--left {
  left: -3px;
}

.sidebar__brand {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  height: 44px;
  padding: 10px 10px 4px 14px;
}

.brand__btn {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  cursor: pointer;
}

.brand__whale {
  flex: none;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.brand__wordmark {
  font-family: 'Montserrat', var(--dsw-font-family, var(--font-ui));
  font-size: 15px;
  font-weight: 500;
  letter-spacing: -0.01em;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.sidebar__actions {
  display: flex;
  align-items: center;
  padding: 4px 12px 4px;
}

.new-session {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  width: 100%;
  height: 38px;
  border-radius: var(--dsw-radius-md, 12px);
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  background: var(--dsw-specific-input-major, #ffffff);
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 14px;
  font-weight: 400;
  box-shadow: 0 1px 2px rgb(0 0 0 / 4%);
  transition: background-color 120ms ease, border-color 120ms ease;
}

.new-session:hover {
  background: var(--dsw-alias-button-floating-hover, var(--bg-hover));
}

.sidebar__nav {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 2px 8px 4px;
}

.sidebar__nav-item {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  height: 34px;
  padding: 0 10px;
  border-radius: var(--dsw-radius-md, 10px);
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 14px;
  line-height: 20px;
  font-weight: 400;
  text-align: left;
  transition: background-color 100ms ease;
}

.sidebar__nav-glyph {
  flex: none;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.sidebar__plugin-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 16px;
  height: 16px;
}

.sidebar__plugin-icon :deep(svg) {
  width: 16px;
  height: 16px;
  display: block;
}

.sidebar__nav-item:hover,
.sidebar__nav-item--active {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.sidebar__nav-item--active .sidebar__nav-glyph {
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.sidebar__more-anchor,
.sidebar__footer-anchor {
  position: relative;
  width: 100%;
}

.sidebar__popover {
  position: absolute;
  top: calc(100% + 4px);
  left: 0;
  z-index: 60;
  min-width: 184px;
  padding: 4px;
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  border-radius: 10px;
  background: var(--dsw-alias-bg-elevated, var(--bg-elevated));
  box-shadow: var(--shadow-pop);
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.sidebar__popover--up {
  top: auto;
  bottom: calc(100% + 6px);
}

.sidebar__popover-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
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

.sidebar__popover-item:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.sidebar__popover-row {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.feedback-backdrop {
  position: fixed;
  inset: 0;
  z-index: 95;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--bg-mask);
}

.feedback-modal {
  width: min(440px, calc(100vw - 32px));
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  border-radius: 14px;
  background: var(--dsw-alias-bg-base, var(--bg-base));
  box-shadow: var(--shadow-pop);
  overflow: hidden;
}

.feedback-modal__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 14px 18px;
  border-bottom: 0.5px solid var(--dsw-alias-border-l4, var(--border-subtle));
}

.feedback-modal__head h2 {
  margin: 0;
  font-size: 15px;
  font-weight: 500;
}

.session-import-fields { display: grid; gap: 12px; }
.session-import-fields label { display: grid; gap: 6px; }
.session-import-fields [role="alert"] { color: var(--danger, #b42318); overflow-wrap: anywhere; }

.feedback-modal__body {
  padding: 16px 18px;
}

.feedback-modal__input {
  width: 100%;
  box-sizing: border-box;
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  border-radius: 10px;
  background: var(--dsw-alias-bg-base, var(--bg-base));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 13px;
  padding: 10px 12px;
  outline: none;
}

.feedback-modal__ok {
  margin: 8px 0 0;
  font-size: 12px;
  color: var(--success);
}

.feedback-modal__foot {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  padding: 12px 18px;
  border-top: 0.5px solid var(--dsw-alias-border-l4, var(--border-subtle));
}

.sidebar__popover-kbd {
  font-size: 11px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.sidebar__popover-sep {
  height: 0.5px;
  margin: 4px 6px;
  background: var(--dsw-alias-border-l3, var(--border-subtle));
}

.sidebar__footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  padding: 4px 8px 4px;
  border-top: none;
}

.sidebar__link {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  height: 32px;
  padding: 0 10px;
  border-radius: var(--dsw-radius-md, 12px);
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 14px;
}

.sidebar__more-dots {
  font-size: 13px;
  letter-spacing: 1px;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.sidebar__link:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.bar__details-select {
  height: 26px;
  padding: 0 8px;
  border-radius: var(--radius-sm);
  border: none;
  background: transparent;
  color: var(--text-secondary);
  font-size: 12px;
  cursor: pointer;
}

.bar__details-select:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.shell__main {
  grid-column: 2;
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  background: var(--bg-document);
}

/* 手机端是单列网格：主列直接铺满，不再被 grid-column: 2 撑出隐式列。 */
.shell[data-mobile] .shell__main {
  grid-column: 1 / -1;
}

/* 1:1 port of DeepSeek Harness ConversationRoot.module.css (.header + .titleRow + .tabs) */
.conv-header {
  display: flex;
  flex-direction: column;
  flex: none;
  box-sizing: border-box;
  min-height: 76px;
  padding: 10px 20px 0 20px;
  border-bottom: 0.5px solid var(--dsw-alias-border-l3, var(--border-subtle));
  background: var(--dsw-alias-bg-base, var(--bg-document));
}

.conv-header--blank {
  min-height: 44px;
  padding: 8px 14px 0 16px;
  border-bottom: none;
}

.conv-header__title-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  min-height: 30px;
}

.conv-header__cluster {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
  flex: 1;
}

/* 1:1 port of HeaderLeadingControls.module.css: expand-sidebar + new-chat controls in top-left */
.leading-controls {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex: none;
}

.global-leading-bar {
  display: flex;
  align-items: center;
  flex: none;
  min-height: 44px;
  padding: 8px 14px 0 16px;
  background: var(--dsw-alias-bg-base, var(--bg-document));
  box-sizing: border-box;
}

.conv-header__title {
  min-width: 0;
  max-width: 380px;
  font-size: 14px;
  font-weight: 500;
  line-height: 20px;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.conv-header__badges {
  display: flex;
  align-items: center;
  gap: 12px;
  flex: none;
}

.conv-header__meta {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12.5px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  white-space: nowrap;
}

.conv-header__meta--btn {
  border: 0;
  background: transparent;
  padding: 2px 6px;
  border-radius: 6px;
  cursor: pointer;
}

.conv-header__meta--btn:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.conv-header__utilities {
  display: flex;
  align-items: center;
  gap: 4px;
  flex: none;
}

.conv-header__dots {
  font-size: 13px;
  letter-spacing: 1px;
  line-height: 1;
}

.conv-header__more-anchor,
.conv-tabs__more-anchor {
  position: relative;
}

.conv-tabs {
  position: relative;
  z-index: 1;
  display: flex;
  align-items: flex-start;
  gap: 20px;
  margin-top: 10px;
  padding-left: 4px;
}

.conv-tabs__list {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 28px;
  min-height: 25px;
}

.conv-tabs__tab {
  position: relative;
  display: inline-flex;
  align-items: center;
  min-height: 35px;
  margin: -10px -8px 0;
  padding: 10px 8px 9px;
  border: 0;
  background: transparent;
  font-size: 13px;
  line-height: 16px;
  font-weight: 500;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  cursor: pointer;
  transition: color 120ms ease;
}

.conv-tabs__tab:hover {
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.conv-tabs__tab::after {
  content: '';
  position: absolute;
  left: 8px;
  right: 8px;
  bottom: -1px;
  height: 2px;
  border-radius: 2px;
  background: transparent;
}

.conv-tabs__tab.is-active {
  color: var(--dsw-alias-state-business-primary, var(--accent, #4176e6));
}

.conv-tabs__tab.is-active::after {
  background: var(--dsw-alias-state-business-primary, var(--accent, #4176e6));
}

.conv-tabs__label {
  display: block;
  max-width: 88px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.conv-tabs__more {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 22px;
  margin-top: -3px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 13px;
  letter-spacing: 1px;
  cursor: pointer;
}

.conv-tabs__more:hover,
.conv-tabs__more[aria-expanded='true'] {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.conv-tabs__more.is-active {
  color: var(--dsw-alias-state-business-primary, var(--accent, #4176e6));
}

.conv-popover {
  position: absolute;
  top: calc(100% + 6px);
  z-index: 140;
  min-width: 220px;
  padding: 6px;
  border-radius: 12px;
  border: 1px solid var(--border-base, var(--border-subtle));
  background: var(--bg-elevated, #ffffff);
  box-shadow: var(--shadow-pop, 0 8px 28px rgb(0 0 0 / 12%));
}

.conv-popover--right {
  right: 0;
}

.conv-popover--left {
  left: 0;
}

.conv-popover__label {
  padding: 4px 8px 6px;
  font-size: 11.5px;
  font-weight: 500;
  color: var(--text-muted);
}

.conv-popover__seg {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 2px;
  padding: 2px;
  border-radius: 8px;
  background: var(--bg-sunken, #f1f3f5);
}

.conv-popover__seg-btn {
  border: 0;
  background: transparent;
  border-radius: 6px;
  padding: 4px 6px;
  font-size: 12px;
  color: var(--text-secondary);
  cursor: pointer;
}

.conv-popover__seg-btn.is-active {
  background: var(--bg-elevated, #ffffff);
  color: var(--text-primary);
  font-weight: 500;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.06);
}

.conv-popover__sep {
  height: 1px;
  margin: 6px 4px;
  background: var(--border-subtle);
}

.conv-popover__inline-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 4px 8px;
  font-size: 12.5px;
  color: var(--text-primary);
}

.conv-popover__item {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 7px 8px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--text-primary);
  font-size: 12.5px;
  text-align: left;
  cursor: pointer;
}

.conv-popover__item:hover {
  background: var(--bg-hover);
}

.conv-popover__view-row {
  display: flex;
  align-items: center;
  gap: 4px;
}

.conv-popover__view-open {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 6px 8px;
  border: 0;
  border-radius: 7px;
  background: transparent;
  color: var(--text-primary);
  font-size: 12.5px;
  cursor: pointer;
}

.conv-popover__view-open:hover {
  background: var(--bg-hover);
}

.conv-popover__view-open.is-active {
  color: var(--dsw-alias-state-business-primary, #4176e6);
  font-weight: 500;
}

.conv-popover__check {
  font-size: 12px;
}

.conv-popover__pin {
  border: 0;
  background: transparent;
  color: var(--text-muted);
  font-size: 11px;
  padding: 4px 7px;
  border-radius: 6px;
  cursor: pointer;
}

.conv-popover__pin:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.main__body {
  position: relative;
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
}

.main__loading {
  position: absolute;
  inset-inline: 0;
  top: 12px;
  text-align: center;
  font-size: var(--text-xs);
  color: var(--text-muted);
}

.shell__dock {
  position: relative;
  grid-column: 3;
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  border-left: 1px solid var(--border-subtle);
  background: var(--bg-panel);
}

.shell__dock--fullscreen {
  border-left: none;
}

/* 手机端：工作台不再挤进单列网格，而是盖在会话之上的浮层。 */
.shell__dock--overlay {
  position: fixed;
  inset: 0;
  z-index: 55;
  width: 100%;
  border-left: none;
  box-shadow: 0 12px 36px rgba(0, 0, 0, 0.28);
}

.icon-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  border-radius: var(--radius-sm);
  color: var(--text-secondary);
  transition: background var(--transition-fast), color var(--transition-fast);
}

.icon-btn:hover,
.icon-btn[data-active] {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.boot-error {
  margin: auto;
  max-width: 520px;
  padding: var(--space-6);
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: var(--space-2);
  border: 1px solid var(--border-base);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
  color: var(--text-secondary);
}

.boot-error :deep(.icon) {
  color: var(--warning);
}

.boot-error__title {
  margin: 0;
  font-size: var(--text-lg);
  color: var(--text-primary);
}

.boot-error__text {
  margin: 0;
  font-size: var(--text-sm);
  color: var(--danger);
  font-family: var(--font-mono);
}

.boot-error__hint {
  margin: 0;
  font-size: var(--text-sm);
  line-height: 1.7;
}

.boot-error__hint code {
  padding: 1px 5px;
  border-radius: var(--radius-xs);
  background: var(--bg-code);
  border: 1px solid var(--border-subtle);
}

.boot-error__actions {
  display: flex;
  gap: var(--space-2);
  margin-top: var(--space-2);
}

.button {
  height: 30px;
  padding: 0 12px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-base);
  background: var(--bg-elevated);
  color: var(--text-primary);
  font-size: var(--text-sm);
}

.button:hover {
  background: var(--bg-hover);
}

.button--primary {
  background: var(--accent);
  border-color: var(--accent);
  color: #fff;
}

.button--primary:hover {
  background: var(--accent-hover);
}

.aside__info {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  padding: 12px 0;
  overflow-y: auto;
}

.aside__dl {
  margin: 0;
  padding: 0 14px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.aside__row {
  display: flex;
  gap: var(--space-2);
  font-size: var(--text-xs);
  line-height: 1.5;
}

.aside__row dt {
  flex: none;
  width: 64px;
  color: var(--text-muted);
}

.aside__row dd {
  margin: 0;
  min-width: 0;
  color: var(--text-secondary);
}

.aside__mono {
  font-family: var(--font-mono);
}

.aside__section {
  padding: 0 14px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.aside__section-title {
  font-size: var(--text-xs);
  color: var(--text-muted);
  text-transform: uppercase;
  letter-spacing: 0.6px;
}

.aside__tools {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.aside__tool code {
  display: inline-block;
  padding: 1px 6px;
  border-radius: var(--radius-xs);
  border: 1px solid var(--border-subtle);
  background: var(--bg-tool);
  color: var(--text-secondary);
  font-size: var(--text-xs);
}

.aside__empty {
  font-size: var(--text-xs);
  color: var(--text-muted);
}

.aside__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.aside__action {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 26px;
  padding: 0 9px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-base);
  color: var(--text-secondary);
  font-size: var(--text-xs);
}

.aside__action:hover:not(:disabled) {
  background: var(--bg-hover);
  color: var(--text-primary);
}
</style>
