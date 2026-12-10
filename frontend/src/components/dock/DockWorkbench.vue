<script setup lang="ts">
/**
 * Right-sidebar DockKit workbench — 1:1 Vue 3 port of DeepSeek Harness
 * `ui-dockkit` + `ui-sidebar-right`.
 *
 * Renders 1 or 2 horizontal split panes with a draggable hairline divider,
 * 38px/28px tab capsule strip, `+` guide button, split/fullscreen/collapse
 * strip chrome, 600ms reveal flash glow (`--dsw-specific-sidebar-right-flash`),
 * Guide landing view, and delegates tab bodies to FilesTab, DocumentPreviewTab,
 * TerminalTab, UsagePanel, and the `#info` slot.
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import type { UsageReport } from '@/api/types'
import type { TerminalInfo } from '@/api/workspace'
import { useDockStore, type DockPane, type DockTab, type DockTabKind } from '@/stores/dock'
import { useSessionStore } from '@/stores/session'
import { useContextPluginStore } from '@/stores/contextPlugin'
import Icon, { type IconName } from '@/components/common/Icon.vue'
import ContextIcon from '@/components/context/ContextIcon.vue'
import ContextTab from '@/components/context/ContextTab.vue'
import UsagePanel from '@/views/UsagePanel.vue'
import FilesTab from './FilesTab.vue'
import DocumentPreviewTab from './DocumentPreviewTab.vue'
import TerminalTab from './TerminalTab.vue'
import TrajectoryTab from './TrajectoryTab.vue'

interface GuideEntry {
  kind: Exclude<DockTabKind, 'guide' | 'document'>
  icon: IconName
  title: string
  description: string
}

const GUIDE_ENTRIES: readonly GuideEntry[] = [
  {
    kind: 'files',
    icon: 'file',
    title: '文件浏览器',
    description: '浏览当前工作区目录树并预览源码、Markdown 与图片',
  },
  {
    kind: 'terminal',
    icon: 'terminal',
    title: '交互终端',
    description: '在会话工作目录中启动持久终端并实时查看输出',
  },
  {
    kind: 'info',
    icon: 'layers',
    title: '会话信息',
    description: '查看会话元数据、工作目录、模型路由与可用工具',
  },
  {
    kind: 'usage',
    icon: 'clock',
    title: '用量统计',
    description: '查看每轮 Token 消耗、缓存命中率与上下文压缩节省',
  },
  {
    kind: 'trajectory',
    icon: 'search',
    title: '轨迹检查器',
    description: '按序审查会话事件流、Surface 变更与原始 JSON 载荷',
  },
]

const props = withDefaults(
  defineProps<{
    sessionId: string
    autoFullscreen?: boolean
    usageReport?: UsageReport | null
    usageError?: string | null
    usageLoading?: boolean
    compaction?: { count: number; shadowedTokens: number; summaryTokens: number; savedTokens: number } | null
  }>(),
  {
    autoFullscreen: false,
    usageReport: undefined,
    usageError: undefined,
    usageLoading: false,
    compaction: undefined,
  },
)

const emit = defineEmits<{
  'request-usage': []
}>()

const dockStore = useDockStore()
const sessionStore = useSessionStore()
const contextPlugin = useContextPluginStore()

const visibleGuideEntries = computed<readonly GuideEntry[]>(() => {
  if (!contextPlugin.enabled) return GUIDE_ENTRIES
  return [
    {
      kind: 'context',
      icon: 'layers',
      title: '上下文 (dsh-context)',
      description: '实时检视当前会话的上下文构成、演变趋势、浏览器、文件与命令活动',
    },
    ...GUIDE_ENTRIES,
  ]
})
const {
  header,
  title: sessionTitle,
  sessionModel,
  currentSummary,
  usageReport: storeUsageReport,
  usageError: storeUsageError,
  compactionTotals: storeCompaction,
} = storeToRefs(sessionStore)

const surface = computed(() => dockStore.ensureSession(props.sessionId))
const isSplit = computed(() => surface.value.panes.length === 2)
const effectiveFullscreen = computed(() => surface.value.fullscreen || props.autoFullscreen)

function handleToggleFullscreen(): void {
  // Mirror `ui-sidebar-right/SidebarRight.tsx`: while autoFullscreen holds (<768px),
  // exiting fullscreen closes the right panel to return to the conversation.
  if (props.autoFullscreen) {
    dockStore.toggleExpanded(props.sessionId, false)
    return
  }
  dockStore.toggleFullscreen(props.sessionId)
}

const effectiveUsageReport = computed(() =>
  props.usageReport !== undefined ? props.usageReport : storeUsageReport.value,
)
const effectiveUsageError = computed(() =>
  props.usageError !== undefined ? props.usageError : storeUsageError.value,
)
const effectiveCompaction = computed(() =>
  props.compaction !== undefined ? props.compaction : storeCompaction.value,
)

const splitContainerRef = ref<HTMLElement | null>(null)
const draggingDivider = ref(false)

/**
 * 实测工作台宽度。分屏状态存在 store 里（跟随会话持久化），但工作台被窗口挤窄时
 * 两栏各剩几十像素就没法读了，所以按实测宽度临时只渲染当前活动分栏。
 */
const workbenchWidth = ref(0)
const SPLIT_MIN_PANE = 280
let widthObserver: ResizeObserver | null = null

const splitVisible = computed(
  () => isSplit.value && workbenchWidth.value >= SPLIT_MIN_PANE * 2 + 1,
)

const activePane = computed<DockPane>(() => {
  const panes = surface.value.panes
  return panes.find((p) => p.id === surface.value.activePaneId) ?? panes[0]!
})

const renderedPanes = computed<readonly DockPane[]>(() =>
  splitVisible.value ? surface.value.panes : [activePane.value],
)

function measureWidth(): void {
  const el = splitContainerRef.value
  if (el === null) return
  workbenchWidth.value = Math.round(el.getBoundingClientRect().width)
}

function activeTabOf(pane: DockPane): DockTab | null {
  if (pane.activeTabId !== null) {
    const found = pane.tabs.find((t) => t.id === pane.activeTabId)
    if (found) return found
  }
  return pane.tabs[0] ?? null
}

function tabIcon(kind: DockTabKind): IconName {
  switch (kind) {
    case 'files':
      return 'file'
    case 'document':
      return 'file'
    case 'terminal':
      return 'terminal'
    case 'usage':
      return 'clock'
    case 'info':
      return 'layers'
    case 'guide':
    default:
      return 'search'
  }
}

function tabLine(tab: DockTab): number | undefined {
  const val = tab.params?.line
  return typeof val === 'number' && Number.isFinite(val) ? val : undefined
}

function tabRevealNonce(tab: DockTab): number | undefined {
  const val = tab.params?.revealNonce
  return typeof val === 'number' && Number.isFinite(val) ? val : undefined
}

function isQuietLoneGuide(pane: DockPane, tab: DockTab): boolean {
  return !isSplit.value && pane.tabs.length === 1 && tab.kind === 'guide'
}

function openGuideTab(paneId: string): void {
  dockStore.openTab(props.sessionId, { kind: 'guide', paneId })
}

function launchFromGuide(paneId: string, entry: GuideEntry): void {
  dockStore.openTab(props.sessionId, {
    kind: entry.kind,
    title: entry.kind === 'terminal' ? '终端' : entry.kind === 'context' ? '上下文' : entry.title,
    paneId,
  })
  if (entry.kind === 'usage') {
    emit('request-usage')
  }
}

function selectTab(paneId: string, tab: DockTab): void {
  dockStore.focusTab(props.sessionId, paneId, tab.id)
  if (tab.kind === 'usage') {
    emit('request-usage')
  }
}

function onTerminalCreated(paneId: string, tabId: string, info: TerminalInfo): void {
  dockStore.updateTabAddress(props.sessionId, paneId, tabId, info.id)
  if (info.title && info.title.trim() !== '') {
    dockStore.updateTabTitle(props.sessionId, paneId, tabId, info.title)
  }
}

function paneStyle(index: number): Record<string, string> {
  if (!splitVisible.value) return { flex: '1 1 auto' }
  if (index === 0) return { flex: `0 0 ${surface.value.splitRatio}%` }
  return { flex: '1 1 0' }
}

function startDividerDrag(event: PointerEvent): void {
  const container = splitContainerRef.value
  if (!container) return
  event.preventDefault()
  const target = event.currentTarget as HTMLElement | null
  target?.setPointerCapture?.(event.pointerId)
  draggingDivider.value = true

  const updateFromClientX = (clientX: number): void => {
    const rect = container.getBoundingClientRect()
    if (rect.width <= 0) return
    const ratio = ((clientX - rect.left) / rect.width) * 100
    dockStore.setSplitRatio(props.sessionId, ratio)
  }

  const onMove = (moveEvent: PointerEvent): void => {
    updateFromClientX(moveEvent.clientX)
  }

  const onEnd = (): void => {
    draggingDivider.value = false
    window.removeEventListener('pointermove', onMove)
    window.removeEventListener('pointerup', onEnd)
    window.removeEventListener('pointercancel', onEnd)
  }

  window.addEventListener('pointermove', onMove)
  window.addEventListener('pointerup', onEnd)
  window.addEventListener('pointercancel', onEnd)
}

watch(
  () => surface.value.panes.map((p) => activeTabOf(p)?.kind),
  (kinds) => {
    if (surface.value.expanded && kinds.includes('usage')) {
      emit('request-usage')
    }
  },
)

onMounted(() => {
  measureWidth()
  const el = splitContainerRef.value
  if (el === null || typeof ResizeObserver === 'undefined') return
  widthObserver = new ResizeObserver(() => measureWidth())
  widthObserver.observe(el)
})

onBeforeUnmount(() => {
  widthObserver?.disconnect()
  widthObserver = null
})
</script>

<template>
  <section
    v-if="surface.expanded"
    class="dock-workbench"
    :class="{ 'dock-workbench--fullscreen': effectiveFullscreen, 'is-dragging': draggingDivider }"
    :data-sidebar-right-panel="effectiveFullscreen ? 'fullscreen' : 'dock'"
    aria-label="右侧工作台"
  >
    <div ref="splitContainerRef" class="dock-split">
      <template v-for="(pane, paneIdx) in renderedPanes" :key="pane.id">
        <div
          v-if="paneIdx === 1"
          class="dock-divider"
          role="separator"
          aria-orientation="vertical"
          aria-label="调整分屏宽度"
          @pointerdown="startDividerDrag"
          @dblclick="dockStore.setSplitRatio(sessionId, 50)"
        />

        <div
          class="dock-pane"
          :class="{ 'dock-pane--active': surface.activePaneId === pane.id }"
          :style="paneStyle(paneIdx)"
          data-dockkit-pane
          :data-sidebar-right-flash="surface.flashPaneId === pane.id ? surface.flashParity : undefined"
          @pointerdown="dockStore.focusPane(sessionId, pane.id)"
        >
          <header class="dock-strip">
            <div class="dock-strip__tabs" role="tablist">
              <template v-for="(tab, tabIdx) in pane.tabs" :key="tab.id">
                <span
                  v-if="tabIdx > 0"
                  class="dock-strip__slot"
                  :class="{
                    'is-hidden':
                      pane.activeTabId === tab.id || pane.activeTabId === pane.tabs[tabIdx - 1]?.id,
                  }"
                  aria-hidden="true"
                />

                <div
                  class="dock-tab"
                  :class="{
                    'dock-tab--active': pane.activeTabId === tab.id,
                    'dock-tab--quiet': isQuietLoneGuide(pane, tab),
                  }"
                  role="tab"
                  tabindex="0"
                  :aria-selected="pane.activeTabId === tab.id"
                  :title="tab.address ?? tab.title"
                  @click="selectTab(pane.id, tab)"
                  @keydown.enter.prevent="selectTab(pane.id, tab)"
                  @keydown.space.prevent="selectTab(pane.id, tab)"
                >
                  <span class="dock-tab__title">
                    <ContextIcon v-if="tab.kind === 'context'" :size="13" class="dock-tab__icon" />
                    <Icon v-else :name="tabIcon(tab.kind)" :size="13" class="dock-tab__icon" />
                    <span class="dock-tab__label">{{ tab.title }}</span>
                  </span>

                  <button
                    v-if="!isQuietLoneGuide(pane, tab)"
                    type="button"
                    class="dock-tab__close"
                    title="关闭标签"
                    aria-label="关闭标签"
                    @click.stop="dockStore.closeTab(sessionId, pane.id, tab.id)"
                  >
                    <Icon name="x" :size="11" />
                  </button>
                </div>
              </template>
            </div>

            <button
              type="button"
              class="dock-icon-btn"
              title="新建标签页"
              aria-label="新建标签页"
              @click="openGuideTab(pane.id)"
            >
              <Icon name="plus" :size="14" />
            </button>

            <span class="dock-strip__fill" aria-hidden="true" />

            <div v-if="paneIdx === renderedPanes.length - 1" class="dock-strip__chrome">
              <button
                v-if="!isSplit"
                type="button"
                class="dock-icon-btn"
                title="左右分屏"
                aria-label="左右分屏"
                @click="dockStore.splitPane(sessionId)"
              >
                <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <rect x="3" y="4" width="18" height="16" rx="2" />
                  <path d="M12 4v16" />
                </svg>
              </button>
              <button
                v-else
                type="button"
                class="dock-icon-btn"
                :title="splitVisible ? '合并分屏' : '工作台太窄，已临时合并（点击合并分屏）'"
                aria-label="合并分屏"
                @click="dockStore.closeSplit(sessionId)"
              >
                <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <rect x="3" y="4" width="18" height="16" rx="2" />
                  <path d="M9 12h6" />
                </svg>
              </button>

              <button
                type="button"
                class="dock-icon-btn"
                :title="effectiveFullscreen ? (autoFullscreen ? '返回对话' : '退出全屏') : '全屏展开工作台'"
                :aria-label="effectiveFullscreen ? (autoFullscreen ? '返回对话' : '退出全屏') : '全屏展开工作台'"
                @click="handleToggleFullscreen"
              >
                <svg v-if="!effectiveFullscreen" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7" />
                </svg>
                <svg v-else width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M4 14h6v6M20 10h-6V4M14 10l7-7M10 14l-7 7" />
                </svg>
              </button>

              <button
                type="button"
                class="dock-icon-btn"
                title="收起右侧工作台"
                aria-label="收起右侧工作台"
                @click="dockStore.toggleExpanded(sessionId, false)"
              >
                <Icon name="panel" :size="15" />
              </button>
            </div>
          </header>

          <div class="dock-pane__body">
            <template v-for="tab in [activeTabOf(pane)]" :key="tab?.id ?? 'empty'">
              <div v-if="tab === null || tab.kind === 'guide'" class="dock-guide">
                <div class="dock-guide__hero" aria-hidden="true">
                  <svg width="56" height="56" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.25" stroke-linecap="round" stroke-linejoin="round">
                    <circle cx="12" cy="12" r="9.5" />
                    <polygon points="16.24 7.76 14.12 14.12 7.76 16.24 9.88 9.88 16.24 7.76" />
                  </svg>
                </div>

                <button
                  v-for="entry in visibleGuideEntries"
                  :key="entry.kind"
                  type="button"
                  class="dock-guide__card"
                  @click="launchFromGuide(pane.id, entry)"
                >
                  <span class="dock-guide__card-icon">
                    <ContextIcon v-if="entry.kind === 'context'" :size="18" />
                    <Icon v-else :name="entry.icon" :size="18" />
                  </span>
                  <span class="dock-guide__card-text">
                    <span class="dock-guide__card-title">{{ entry.title }}</span>
                    <span class="dock-guide__card-desc">{{ entry.description }}</span>
                  </span>
                </button>
              </div>

              <ContextTab v-else-if="tab.kind === 'context'" />

              <FilesTab v-else-if="tab.kind === 'files'" :session-id="sessionId" />

              <DocumentPreviewTab
                v-else-if="tab.kind === 'document'"
                :session-id="sessionId"
                :path="tab.address ?? ''"
                :line="tabLine(tab)"
                :reveal-nonce="tabRevealNonce(tab)"
              />

              <TerminalTab
                v-else-if="tab.kind === 'terminal'"
                :session-id="sessionId"
                :terminal-id="tab.address"
                @created="onTerminalCreated(pane.id, tab.id, $event)"
              />

              <TrajectoryTab v-else-if="tab.kind === 'trajectory'" :session-id="sessionId" />

              <div v-else-if="tab.kind === 'usage'" class="dock-scroll-pad">
                <UsagePanel
                  :report="effectiveUsageReport"
                  :error="effectiveUsageError"
                  :loading="usageLoading"
                  :compaction="effectiveCompaction"
                />
              </div>

              <div v-else-if="tab.kind === 'info'" class="dock-scroll-pad">
                <slot name="info">
                  <dl class="dock-info">
                    <div class="dock-info__row">
                      <dt>标题</dt>
                      <dd class="ellipsis" :title="sessionTitle">{{ sessionTitle }}</dd>
                    </div>
                    <div class="dock-info__row">
                      <dt>会话 ID</dt>
                      <dd class="dock-info__mono ellipsis" :title="header?.id ?? sessionId">
                        {{ header?.id ?? sessionId }}
                      </dd>
                    </div>
                    <div class="dock-info__row">
                      <dt>工作目录</dt>
                      <dd class="dock-info__mono ellipsis" :title="header?.cwd ?? ''">
                        {{ header?.cwd ?? '—' }}
                      </dd>
                    </div>
                    <div class="dock-info__row">
                      <dt>模型</dt>
                      <dd class="dock-info__mono ellipsis">
                        {{ sessionModel.provider }}/{{ sessionModel.model }}
                      </dd>
                    </div>
                    <div class="dock-info__row">
                      <dt>轮次 / 事件</dt>
                      <dd class="dock-info__mono">
                        {{ currentSummary?.turnCount ?? 0 }} 轮 · {{ currentSummary?.eventCount ?? 0 }} 事件
                      </dd>
                    </div>
                  </dl>
                </slot>
              </div>
            </template>
          </div>
        </div>
      </template>
    </div>
  </section>
</template>

<style scoped>
.dock-workbench {
  display: flex;
  flex-direction: column;
  width: 100%;
  height: 100%;
  min-width: 0;
  min-height: 0;
  background: var(--dsw-alias-bg-base, var(--bg-panel));
  border-left: 0.5px solid var(--dsw-alias-border-l4, var(--border-base));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.dock-workbench--fullscreen {
  position: fixed;
  inset: 0;
  z-index: 60;
  border-left: none;
}

.dock-workbench.is-dragging {
  user-select: none;
  cursor: col-resize;
}

.dock-split {
  display: flex;
  flex: 1 1 auto;
  flex-direction: row;
  min-width: 0;
  min-height: 0;
}

/* 0.5px hairline divider with 8px pointer hit overhang, matching DSH dockkit.module.css */
.dock-divider {
  position: relative;
  z-index: 5;
  flex: none;
  width: 0;
  cursor: col-resize;
  touch-action: none;
}

.dock-divider::before,
.dock-divider::after {
  content: '';
  position: absolute;
  top: 0;
  bottom: 0;
}

.dock-divider::before {
  left: -0.25px;
  width: 0.5px;
  background: var(--dsw-alias-border-l4, var(--border-base));
}

.dock-divider::after {
  left: -4px;
  right: -4px;
  opacity: 0;
  background: linear-gradient(
      to bottom,
      transparent,
      var(--dsw-alias-label-caption, var(--text-muted)) 50%,
      transparent
    )
    center / 1px 100% no-repeat;
  transition: opacity 120ms ease-out;
}

.dock-divider:hover::after,
.dock-workbench.is-dragging .dock-divider::after {
  opacity: 1;
}

.dock-pane {
  position: relative;
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
  background: var(--dsw-alias-bg-base, var(--bg-base));
}

/* 600ms reveal flash glow matching DSH SidebarRight.module.css */
.dock-pane[data-sidebar-right-flash] {
  --sidebar-right-flash-color: var(--dsw-specific-sidebar-right-flash, var(--accent));
  --sidebar-right-flash-ring: color-mix(in srgb, var(--sidebar-right-flash-color) 48%, transparent);
  --sidebar-right-flash-near: color-mix(in srgb, var(--sidebar-right-flash-color) 16%, transparent);
  --sidebar-right-flash-far: color-mix(in srgb, var(--sidebar-right-flash-color) 10%, transparent);
}

.dock-pane[data-sidebar-right-flash]::after {
  content: '';
  position: absolute;
  inset: 0;
  z-index: 7;
  pointer-events: none;
  --sidebar-right-flash-from:
    inset 0 0 0 1px var(--sidebar-right-flash-ring),
    inset 0 2px 4px 0 var(--sidebar-right-flash-near),
    inset 0 0 10px 0 var(--sidebar-right-flash-far);
  --sidebar-right-flash-to:
    inset 0 0 0 1px transparent, inset 0 2px 4px 0 transparent, inset 0 0 10px 0 transparent;
  animation-duration: 600ms;
  animation-timing-function: var(--ds-ease-in-out, cubic-bezier(0.4, 0, 0.2, 1));
}

.dock-pane[data-sidebar-right-flash='odd']::after {
  animation-name: dockFlashOdd;
}

.dock-pane[data-sidebar-right-flash='even']::after {
  animation-name: dockFlashEven;
}

@keyframes dockFlashOdd {
  from {
    box-shadow: var(--sidebar-right-flash-from);
  }
  to {
    box-shadow: var(--sidebar-right-flash-to);
  }
}

@keyframes dockFlashEven {
  from {
    box-shadow: var(--sidebar-right-flash-from);
  }
  to {
    box-shadow: var(--sidebar-right-flash-to);
  }
}

@media (prefers-reduced-motion: reduce) {
  .dock-pane[data-sidebar-right-flash]::after {
    animation-timing-function: step-end;
  }
}

/* 38px/28px tab capsule strip matching DSH dockkit.module.css */
.dock-strip {
  display: flex;
  flex: none;
  align-items: center;
  gap: 4px;
  height: 38px;
  box-sizing: border-box;
  padding: 6px 6px 4px 10px;
  border-bottom: 0.5px solid var(--dsw-alias-border-l1, var(--border-subtle));
  background: var(--dsw-alias-bg-base, var(--bg-panel));
}

.dock-strip__tabs {
  display: flex;
  flex: 0 1 auto;
  align-items: center;
  min-width: 0;
  overflow-x: auto;
  overflow-y: hidden;
  scrollbar-width: none;
}

.dock-strip__tabs::-webkit-scrollbar {
  display: none;
}

.dock-strip__slot {
  display: flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 8px;
  height: 28px;
}

.dock-strip__slot::before {
  content: '';
  width: 0.5px;
  height: 14px;
  background: var(--dsw-alias-border-l4, var(--border-base));
}

.dock-strip__slot.is-hidden::before {
  background: transparent;
}

.dock-tab {
  position: relative;
  display: flex;
  flex: 0 1 auto;
  align-items: center;
  min-width: 76px;
  max-width: 170px;
  height: 28px;
  padding: 0 10px;
  border-radius: var(--dsw-radius-sm, 8px);
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-size: var(--dsh-content-font-size-secondary, 13px);
  line-height: 1;
  white-space: nowrap;
  cursor: pointer;
  user-select: none;
  transition: background 120ms ease, color 120ms ease;
}

.dock-tab:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.dock-tab--active {
  color: var(--dsw-alias-label-primary, var(--text-primary));
  background: var(--dsw-alias-markdown-tag, var(--bg-active));
}

.dock-tab--quiet,
.dock-tab--quiet:hover {
  color: var(--dsw-alias-label-primary, var(--text-primary));
  background: transparent;
  cursor: default;
}

.dock-tab__title {
  display: flex;
  flex: 1 1 auto;
  align-items: center;
  gap: 5px;
  min-width: 0;
  overflow: hidden;
  line-height: 1.4;
  mask-image: linear-gradient(to right, black calc(100% - 14px), transparent);
}

.dock-tab:not(.dock-tab--quiet):hover .dock-tab__title,
.dock-tab:not(.dock-tab--quiet):focus-within .dock-tab__title,
.dock-tab--active:not(.dock-tab--quiet) .dock-tab__title {
  mask-image: linear-gradient(to right, black calc(100% - 28px), transparent calc(100% - 12px));
}

.dock-tab__icon {
  flex: none;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.dock-tab--active .dock-tab__icon {
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.dock-tab__label {
  overflow: hidden;
  white-space: nowrap;
}

.dock-tab__close {
  position: absolute;
  top: 4px;
  right: 4px;
  display: flex;
  align-items: center;
  justify-content: center;
  width: 20px;
  height: 20px;
  padding: 0;
  border: none;
  border-radius: var(--dsw-radius-sm, 8px);
  background: transparent;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  opacity: 0;
  pointer-events: none;
  cursor: pointer;
}

.dock-tab:hover .dock-tab__close,
.dock-tab:focus-within .dock-tab__close,
.dock-tab--active .dock-tab__close {
  opacity: 1;
  pointer-events: auto;
}

.dock-tab__close:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.dock-strip__fill {
  flex: 1 1 0;
  min-width: 0;
}

.dock-strip__chrome {
  display: flex;
  flex: none;
  align-items: center;
  gap: 2px;
}

.dock-icon-btn {
  display: inline-flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  padding: 0;
  border: none;
  border-radius: var(--dsw-radius-sm, 8px);
  background: transparent;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  cursor: pointer;
}

.dock-icon-btn:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.dock-pane__body {
  position: relative;
  flex: 1 1 auto;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

/* Guide landing view matching DSH GuideBody.module.css */
.dock-guide {
  flex: 1 1 auto;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: safe center;
  gap: 12px;
  padding: 18px 24px;
  overflow-x: hidden;
  overflow-y: auto;
}

.dock-guide::after {
  content: '';
  flex: 0 1 8%;
}

.dock-guide__hero {
  display: flex;
  margin-bottom: 14px;
  color: var(--dsw-specific-guide-hero, var(--text-muted));
}

.dock-guide__card {
  display: flex;
  align-items: center;
  gap: 14px;
  box-sizing: border-box;
  width: 380px;
  max-width: 100%;
  min-height: 56px;
  padding: 14px 20px;
  border-radius: var(--dsw-radius-xl, 20px);
  border: 0.5px solid var(--dsw-alias-border-l3, var(--border-base));
  background: var(--dsw-alias-bg-layer-1, var(--bg-elevated));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  text-align: left;
  cursor: pointer;
  transition: background 140ms ease, border-color 140ms ease;
}

.dock-guide__card:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  border-color: var(--dsw-alias-border-l4, var(--border-strong));
}

.dock-guide__card-icon {
  display: flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.dock-guide__card-text {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
}

.dock-guide__card-title {
  overflow: hidden;
  font-size: 14px;
  line-height: 1.4;
  white-space: nowrap;
  text-overflow: ellipsis;
}

.dock-guide__card-desc {
  display: -webkit-box;
  overflow: hidden;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 11.5px;
  line-height: 1.45;
  white-space: normal;
  overflow-wrap: anywhere;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  line-clamp: 2;
}

.dock-scroll-pad {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding-top: 12px;
}

.dock-info {
  margin: 0;
  padding: 0 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.dock-info__row {
  display: flex;
  gap: 10px;
  font-size: 12px;
  line-height: 1.5;
}

.dock-info__row dt {
  flex: none;
  width: 72px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.dock-info__row dd {
  margin: 0;
  min-width: 0;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.dock-info__mono {
  font-family: var(--ds-font-family-code, var(--font-mono));
}

.ellipsis {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
