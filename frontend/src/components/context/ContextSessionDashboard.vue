<script setup lang="ts">
/**
 * 1:1 Bento Dashboard for `dsh-context` (v0.81.0).
 *
 * Mirrors the official `dsh-context` 2-column Bento layout:
 * - Row 1: 上下文统计 (5 KPI tiles + 2×2 breakdown) | 插件信息
 * - Row 2: Token 统计 (SVG Donut Ring + legend) | 耗时统计 (SVG Donut Ring + timeline bar)
 * - Row 3: [当前上下文 + 上下文追踪 (SVG Stacked Area/Bar Chart + Step Brief)] | 上下文浏览器
 * - Row 4: 上下文事件 | 文件活动
 * - Row 5: 命令执行 (left summary + program frequency bars | right scrollable command log)
 * - Fleet view: Agent 协作网络 + 子智能体 + 团队任务板
 */
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import Icon from '@/components/common/Icon.vue'
import ContextIcon from './ContextIcon.vue'
import { useContextPluginStore } from '@/stores/contextPlugin'
import { useSessionStore } from '@/stores/session'
import { useConversationViewStore } from '@/stores/conversationView'

const props = withDefaults(
  defineProps<{
    sessionId: string | null
    compact?: boolean
    forcedSubTab?: 'context' | 'fleet' | null
    hideSubTabs?: boolean
  }>(),
  { compact: false, forcedSubTab: null, hideSubTabs: false },
)

const router = useRouter()
const contextPlugin = useContextPluginStore()
const sessionStore = useSessionStore()
const conversationView = useConversationViewStore()

async function openSubagentSession(sub: Record<string, unknown>): Promise<void> {
  const childId = String(sub.sessionId || sub.id || '').trim()
  if (!childId) return
  conversationView.setActiveView(childId, 'chat')
  await sessionStore.openSession(childId)
  if (router.currentRoute.value.path !== '/') {
    await router.push('/')
  }
}

function subagentStatusLabel(status: unknown): string {
  const s = String(status || 'completed')
  if (s === 'running') return '运行中'
  if (s === 'completed') return '已完成'
  if (s === 'failed') return '失败'
  if (s === 'stopped') return '已停止'
  return s
}

const localSubTab = ref<'context' | 'fleet'>(props.forcedSubTab ?? 'context')
const activeSubTab = computed<'context' | 'fleet'>({
  get: () => props.forcedSubTab ?? localSubTab.value,
  set: (v) => {
    localSubTab.value = v
  },
})

const trendMode = ref<'total' | 'delta'>('total')
const trendChartType = ref<'area' | 'bar'>('area')
const selectedStepIdx = ref<number | null>(null)
const browserSearch = ref('')
const fileSearch = ref('')
const fileSort = ref<'ops' | 'diff'>('ops')
const openSections = ref<Record<string, boolean>>({
  systemPrompt: false,
  toolDefinitions: false,
  userMessages: false,
  injectedContext: false,
  assistantMessages: false,
  toolResults: false,
})
const expandedItems = ref<Record<string, boolean>>({})
const assistantFilter = ref<'all' | 'thinking' | 'tools' | 'answer'>('all')
const eventFilter = ref<'all' | 'inject' | 'compact' | 'prune' | 'switch' | 'mode'>('all')
const fileFilter = ref<'all' | 'read' | 'write' | 'search' | 'image'>('all')
const cmdStatusFilter = ref<'all' | 'ok' | 'failed'>('all')
const cmdProgramFilter = ref<string | null>(null)

const detail = computed(() =>
  props.sessionId ? contextPlugin.detailBySession[props.sessionId] ?? null : null,
)
const loading = computed(() =>
  props.sessionId ? Boolean(contextPlugin.detailLoading[props.sessionId]) : false,
)
const errorText = computed(() =>
  props.sessionId ? contextPlugin.detailError[props.sessionId] ?? null : null,
)

watch(
  () => props.sessionId,
  (sid) => {
    selectedStepIdx.value = null
    if (sid) void contextPlugin.loadSessionDetail(sid)
  },
  { immediate: true },
)

const activeStep = computed(() => {
  const list = detail.value?.trend ?? []
  if (!list.length) return null
  if (selectedStepIdx.value !== null) {
    return list.find((s) => s.stepIndex === selectedStepIdx.value) ?? list[list.length - 1]
  }
  return list[list.length - 1]
})

const maxTrendValue = computed(() => {
  const list = detail.value?.trend ?? []
  if (!list.length) return 1
  if (trendMode.value === 'delta') {
    return Math.max(1, ...list.map((s) => Math.abs(s.deltaTokens)))
  }
  return Math.max(1, ...list.map((s) => s.totalTokens))
})

// ---- Row 1 aggregate helpers ----
const compactionCount = computed(
  () => (detail.value?.events ?? []).filter((e) => e.kind === 'compact' || e.kind === 'prune').length,
)
const injectCount = computed(
  () => (detail.value?.events ?? []).filter((e) => e.kind === 'inject').length,
)
const switchCount = computed(
  () => (detail.value?.events ?? []).filter((e) => e.kind === 'switch' || e.kind === 'mode').length,
)
const fileStats = computed(() => {
  const files = detail.value?.fileActivity ?? []
  let read = 0
  let write = 0
  let search = 0
  let image = 0
  let added = 0
  let removed = 0
  for (const f of files) {
    read += f.readCount
    write += f.writeCount
    search += f.searchCount
    image += f.imageCount
    added += f.addedLines
    removed += f.removedLines
  }
  return { totalFiles: files.length, read, write, search, image, added, removed }
})

const topToolBreakdown = computed(() => {
  const counts: Record<string, number> = {}
  for (const tr of detail.value?.browser.toolResults ?? []) {
    counts[tr.toolName] = (counts[tr.toolName] ?? 0) + 1
  }
  return Object.entries(counts)
    .map(([name, count]) => ({ name, count }))
    .sort((a, b) => b.count - a.count)
})

const avgStepMs = computed(() => {
  const d = detail.value
  if (!d || !d.stats.steps) return 0
  return Math.round(d.timing.totalMs / d.stats.steps)
})

// ---- SVG Donut Ring Helper ----
interface DonutArc {
  id: string
  label: string
  value: number
  pct: number
  color: string
  dashArray: string
  dashOffset: number
}

const DONUT_R = 42
const DONUT_C = 2 * Math.PI * DONUT_R

function buildDonutArcs(
  slices: Array<{ id: string; label: string; value: number; color: string }>,
): DonutArc[] {
  const total = slices.reduce((acc, s) => acc + Math.max(0, s.value), 0)
  if (total <= 0) return []
  let offset = 0
  return slices
    .filter((s) => s.value > 0)
    .map((s) => {
      const ratio = s.value / total
      const segLen = Math.max(1.5, ratio * DONUT_C)
      const arc: DonutArc = {
        id: s.id,
        label: s.label,
        value: s.value,
        pct: Math.round(ratio * 1000) / 10,
        color: s.color,
        dashArray: `${segLen} ${DONUT_C - segLen}`,
        dashOffset: -offset,
      }
      offset += segLen
      return arc
    })
}

const tokenDonutArcs = computed<DonutArc[]>(() => {
  const cats = detail.value?.currentContext.categories ?? []
  return buildDonutArcs(
    cats.map((c) => ({ id: c.id, label: c.label, value: c.tokens, color: c.color })),
  )
})

const timingSlices = computed(() => {
  const t = detail.value?.timing
  if (!t) return []
  const total = Math.max(1, t.totalMs)
  return [
    { id: 'model', label: '模型推理', value: t.modelMs, pct: Math.round((t.modelMs / total) * 1000) / 10, color: '#3b82f6' },
    { id: 'tool', label: '工具执行', value: t.toolMs, pct: Math.round((t.toolMs / total) * 1000) / 10, color: '#10b981' },
    { id: 'overhead', label: '调度开销', value: t.overheadMs, pct: Math.round((t.overheadMs / total) * 1000) / 10, color: '#8b5cf6' },
  ]
})

const timingDonutArcs = computed<DonutArc[]>(() => buildDonutArcs(timingSlices.value))

// ---- SVG Stacked Area Chart for Context Trend ----
const AREA_W = 520
const AREA_H = 144
const AREA_PAD_L = 44
const AREA_PAD_R = 12
const AREA_PAD_T = 12
const AREA_PAD_B = 22

const AREA_SERIES: ReadonlyArray<{ key: keyof NonNullable<typeof detail.value>['trend'][number]['categories']; color: string; label: string }> = [
  { key: 'systemPrompt', color: '#6366f1', label: '系统提示词' },
  { key: 'toolDefinitions', color: '#4f46e5', label: '工具定义' },
  { key: 'userMessages', color: '#3b82f6', label: '用户消息' },
  { key: 'injectedContext', color: '#c45fa0', label: '注入上下文' },
  { key: 'assistant', color: '#f59e0b', label: '助手回复' },
  { key: 'toolResults', color: '#14b8a6', label: '工具结果' },
]

const stackedAreaData = computed(() => {
  const list = detail.value?.trend ?? []
  if (list.length === 0) return { polygons: [], points: [], maxY: 1, yTicks: [] as Array<{ y: number; label: string }> }
  const plotW = AREA_W - AREA_PAD_L - AREA_PAD_R
  const plotH = AREA_H - AREA_PAD_T - AREA_PAD_B

  const stepTotals = list.map((s) =>
    AREA_SERIES.reduce((acc, ser) => acc + Math.max(0, s.categories[ser.key] ?? 0), 0),
  )
  const maxY = Math.max(100, ...stepTotals, ...list.map((s) => s.totalTokens))

  const xAt = (i: number) =>
    list.length === 1
      ? AREA_PAD_L + plotW * 0.5
      : AREA_PAD_L + (i / (list.length - 1)) * plotW
  const yAt = (v: number) => AREA_PAD_T + plotH - (Math.min(v, maxY) / maxY) * plotH

  const cumulative: number[][] = list.map(() => [0])
  for (let i = 0; i < list.length; i++) {
    let sum = 0
    for (const ser of AREA_SERIES) {
      sum += Math.max(0, list[i]!.categories[ser.key] ?? 0)
      cumulative[i]!.push(sum)
    }
  }

  const polygons = AREA_SERIES.map((ser, sIdx) => {
    const topPts = list.map((_, i) => `${xAt(i).toFixed(1)},${yAt(cumulative[i]![sIdx + 1]!).toFixed(1)}`)
    const botPts = list
      .map((_, i) => `${xAt(i).toFixed(1)},${yAt(cumulative[i]![sIdx]!).toFixed(1)}`)
      .reverse()
    return {
      key: ser.key,
      color: ser.color,
      d: `M ${topPts.join(' L ')} L ${botPts.join(' L ')} Z`,
    }
  })

  const points = list.map((s, i) => ({
    stepIndex: s.stepIndex,
    x: xAt(i),
    y: yAt(stepTotals[i]!),
    compacted: s.compacted,
  }))

  const yTicks = [0, 0.5, 1].map((frac) => ({
    y: AREA_PAD_T + plotH * (1 - frac),
    label: fmtTokens(Math.round(maxY * frac)),
  }))

  return { polygons, points, maxY, yTicks }
})

// ---- Filters ----
const queryLower = computed(() => browserSearch.value.trim().toLowerCase())

const filteredSystem = computed(() => {
  const list = detail.value?.browser.systemPrompt ?? []
  if (!queryLower.value) return list
  return list.filter(
    (x) =>
      x.title.toLowerCase().includes(queryLower.value) ||
      x.content.toLowerCase().includes(queryLower.value),
  )
})

const filteredTools = computed(() => {
  const list = detail.value?.browser.toolDefinitions ?? []
  if (!queryLower.value) return list
  return list.filter(
    (x) =>
      x.name.toLowerCase().includes(queryLower.value) ||
      x.source.toLowerCase().includes(queryLower.value),
  )
})

const filteredUsers = computed(() => {
  const list = detail.value?.browser.userMessages ?? []
  if (!queryLower.value) return list
  return list.filter((x) => x.content.toLowerCase().includes(queryLower.value))
})

const filteredInjected = computed(() => {
  const list = detail.value?.browser.injectedContext ?? []
  if (!queryLower.value) return list
  return list.filter(
    (x) =>
      x.source.toLowerCase().includes(queryLower.value) ||
      x.content.toLowerCase().includes(queryLower.value),
  )
})

const filteredAssistants = computed(() => {
  const list = detail.value?.browser.assistantMessages ?? []
  return list.filter((item) => {
    if (assistantFilter.value === 'thinking' && !item.hasThinking) return false
    if (assistantFilter.value === 'tools' && !item.hasTools) return false
    if (assistantFilter.value === 'answer' && !item.hasAnswer) return false
    if (!queryLower.value) return true
    const hay = `${item.reasoning} ${item.answer} ${item.toolCalls.join(' ')}`.toLowerCase()
    return hay.includes(queryLower.value)
  })
})

const filteredToolResults = computed(() => {
  const list = detail.value?.browser.toolResults ?? []
  if (!queryLower.value) return list
  return list.filter(
    (x) =>
      x.toolName.toLowerCase().includes(queryLower.value) ||
      x.output.toLowerCase().includes(queryLower.value),
  )
})

const filteredEvents = computed(() => {
  const list = detail.value?.events ?? []
  if (eventFilter.value === 'all') return list
  return list.filter((e) => e.kind === eventFilter.value)
})

const filteredFiles = computed(() => {
  const list = detail.value?.fileActivity ?? []
  const fq = fileSearch.value.trim().toLowerCase()
  const out = list.filter((f) => {
    if (fileFilter.value === 'read' && f.readCount <= 0) return false
    if (fileFilter.value === 'write' && f.writeCount <= 0) return false
    if (fileFilter.value === 'search' && f.searchCount <= 0) return false
    if (fileFilter.value === 'image' && f.imageCount <= 0) return false
    if (fq && !f.path.toLowerCase().includes(fq)) return false
    return true
  })
  return [...out].sort((a, b) => {
    if (fileSort.value === 'diff') {
      return b.addedLines + b.removedLines - (a.addedLines + a.removedLines)
    }
    return (
      b.readCount + b.writeCount + b.searchCount + b.imageCount -
      (a.readCount + a.writeCount + a.searchCount + a.imageCount)
    )
  })
})

const filteredCommands = computed(() => {
  const list = detail.value?.commands.runs ?? []
  return list.filter((r) => {
    if (cmdStatusFilter.value === 'ok' && !r.ok) return false
    if (cmdStatusFilter.value === 'failed' && r.ok) return false
    if (cmdProgramFilter.value && r.program !== cmdProgramFilter.value) return false
    return true
  })
})

const totalCmdDurationMs = computed(() =>
  (detail.value?.commands.runs ?? []).reduce((acc, r) => acc + (r.durationMs || 0), 0),
)

const maxProgramCount = computed(() =>
  Math.max(1, ...(detail.value?.commands.topPrograms ?? []).map((p) => p.count)),
)

function catTokens(id: string): number {
  return detail.value?.currentContext.categories.find((c) => c.id === id)?.tokens ?? 0
}

function catRatio(id: string): number {
  return detail.value?.currentContext.categories.find((c) => c.id === id)?.ratio ?? 0
}

function fmtTokens(n: number): string {
  if (!n) return '0'
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`
  return String(Math.round(n))
}

function fmtUsd(v: number): string {
  if (!v) return '$0.00'
  if (v < 0.01) return `$${v.toFixed(4)}`
  return `$${v.toFixed(2)}`
}

function fmtCny(usd: number): string {
  const cny = usd * 7.25
  if (!cny) return '¥0.00'
  if (cny < 0.01) return `¥${cny.toFixed(4)}`
  return `¥${cny.toFixed(2)}`
}

function fmtMs(ms: number): string {
  if (!ms) return '0ms'
  if (ms < 1000) return `${ms}ms`
  const s = ms / 1000
  if (s < 60) return `${s.toFixed(1)}s`
  return `${Math.floor(s / 60)}m ${Math.round(s % 60)}s`
}

function fmtClock(ts: number): string {
  if (!ts) return ''
  const d = new Date(ts)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

function toggleSection(key: string): void {
  openSections.value = { ...openSections.value, [key]: !openSections.value[key] }
}

function toggleItem(id: string): void {
  expandedItems.value = { ...expandedItems.value, [id]: !expandedItems.value[id] }
}

function refresh(): void {
  if (props.sessionId) void contextPlugin.loadSessionDetail(props.sessionId)
}

function openPluginSettings(): void {
  void router.push({ path: '/plugins', query: { plugin: 'dsh-context' } })
}
</script>

<template>
  <div class="bento" :class="{ 'is-compact': compact }">
    <!-- Optional top subbar (shown in Dock / Modal; hidden in main header-tab view unless refreshing) -->
    <div v-if="!hideSubTabs" class="bento__subbar">
      <div class="bento__tabs" role="tablist">
        <button
          type="button"
          role="tab"
          class="bento__tab"
          :class="{ 'is-active': activeSubTab === 'context' }"
          :aria-selected="activeSubTab === 'context'"
          @click="activeSubTab = 'context'"
        >
          <ContextIcon :size="14" />
          <span>上下文</span>
        </button>
        <button
          type="button"
          role="tab"
          class="bento__tab"
          :class="{ 'is-active': activeSubTab === 'fleet' }"
          :aria-selected="activeSubTab === 'fleet'"
          @click="activeSubTab = 'fleet'"
        >
          <Icon name="layers" :size="14" />
          <span>编队 Fleet</span>
        </button>
      </div>
      <div class="bento__subbar-right">
        <span v-if="detail" class="bento__model-chip">{{ detail.session.provider }} · {{ detail.session.model }}</span>
        <button type="button" class="bento__icon-btn" :disabled="!sessionId || loading" title="刷新" @click="refresh">
          <Icon name="refresh" :size="13" :class="{ 'is-spin': loading }" />
        </button>
      </div>
    </div>

    <div v-if="!sessionId" class="bento__empty">
      <ContextIcon :size="30" />
      <p>当前尚未选择会话。发送第一条消息或在左侧选择一个历史会话后，即可实时查看上下文全景仪表盘。</p>
    </div>

    <div v-else-if="errorText" class="bento__error" role="alert">
      {{ errorText }}
    </div>

    <div v-else-if="loading && !detail" class="bento__empty">
      正在分析会话上下文日志…
    </div>

    <!-- ==================== CONTEXT BENTO DASHBOARD ==================== -->
    <div v-else-if="detail && activeSubTab === 'context'" class="bento__scroll">
      <div class="bento__container">
        <!-- ROW 1: 上下文统计 (3fr) + 插件信息 (1fr) -->
        <div class="bento__row-top">
          <section class="bcard">
            <div class="bcard__head">
              <h3 class="bcard__title">
                <Icon name="layers" :size="14" />
                <span>上下文统计</span>
              </h3>
              <button
                type="button"
                class="bento__mini-refresh"
                :disabled="loading"
                title="重新统计"
                @click="refresh"
              >
                <Icon name="refresh" :size="12" :class="{ 'is-spin': loading }" />
                <span>刷新</span>
              </button>
            </div>

            <!-- 5 gray KPI tiles -->
            <div class="stat-tiles">
              <div class="stat-tile">
                <div class="stat-tile__val">{{ detail.stats.turns }}</div>
                <div class="stat-tile__lbl">轮次</div>
              </div>
              <div class="stat-tile">
                <div class="stat-tile__val">{{ detail.stats.steps }}</div>
                <div class="stat-tile__lbl">步骤</div>
              </div>
              <div class="stat-tile">
                <div class="stat-tile__val">{{ compactionCount }}</div>
                <div class="stat-tile__lbl">压缩次数</div>
              </div>
              <div class="stat-tile">
                <div class="stat-tile__val">{{ fileStats.totalFiles }}</div>
                <div class="stat-tile__lbl">活跃文件</div>
              </div>
              <div class="stat-tile stat-tile--wide">
                <div class="stat-tile__lbl">上下文事件</div>
                <div class="stat-tile__badges">
                  <span class="pill pill--green">注入 {{ injectCount }}</span>
                  <span class="pill pill--amber">压缩 {{ compactionCount }}</span>
                  <span class="pill pill--blue">切换 {{ switchCount }}</span>
                </div>
              </div>
            </div>

            <!-- 2x2 summary breakdown -->
            <div class="stat-subgrid">
              <div class="stat-subblock">
                <div class="stat-subblock__head">
                  <span>输入输出</span>
                  <strong>{{ detail.stats.userInputs + detail.browser.assistantMessages.length + fileStats.read + fileStats.write }}</strong>
                </div>
                <div class="stat-subblock__items">
                  <span><i class="dot" style="background:#3b82f6" />用户 {{ detail.stats.userInputs }}</span>
                  <span><i class="dot" style="background:#f59e0b" />回复 {{ detail.browser.assistantMessages.length }}</span>
                  <span><i class="dot" style="background:#10b981" />读取 {{ fileStats.read }}</span>
                  <span><i class="dot" style="background:#ef4444" />写入 {{ fileStats.write }}</span>
                  <span><i class="dot" style="background:#8b5cf6" />搜索 {{ fileStats.search }}</span>
                </div>
              </div>

              <div class="stat-subblock">
                <div class="stat-subblock__head">
                  <span>工具调用</span>
                  <strong>{{ detail.stats.toolCalls }}</strong>
                </div>
                <div class="stat-subblock__items">
                  <span v-for="t in topToolBreakdown.slice(0, 5)" :key="t.name">
                    <i class="dot" style="background:#6366f1" />{{ t.name }} <b>{{ t.count }}</b>
                  </span>
                  <span v-if="!topToolBreakdown.length" class="muted">暂无工具调用</span>
                </div>
              </div>

              <div class="stat-subblock">
                <div class="stat-subblock__head">
                  <span>命令执行</span>
                  <strong>{{ detail.commands.total }}</strong>
                </div>
                <div class="stat-subblock__items">
                  <span v-for="p in detail.commands.topPrograms.slice(0, 4)" :key="p.program">
                    <i class="dot" style="background:#14b8a6" />{{ p.program }} <b>{{ p.count }}</b>
                  </span>
                  <span v-if="!detail.commands.topPrograms.length" class="muted">暂无命令执行</span>
                </div>
              </div>

              <div class="stat-subblock">
                <div class="stat-subblock__head">
                  <span>编队与成本</span>
                  <strong>
                    {{ fmtTokens(detail.fleet.totals?.totalTokens ?? detail.stats.billedTokens) }} /
                    {{ fmtCny(detail.fleet.totals?.estimatedCostUsd ?? detail.stats.estimatedCostUsd) }}
                  </strong>
                </div>
                <div class="stat-subblock__items">
                  <span>主控 Agent ×1 · {{ fmtTokens(detail.stats.billedTokens) }} / {{ fmtUsd(detail.stats.estimatedCostUsd) }}</span>
                  <span>
                    子 Agent ×{{ detail.fleet.subagents.length }}
                    <template v-if="detail.fleet.totals && detail.fleet.totals.subagentTokens > 0">
                      · {{ fmtTokens(detail.fleet.totals.subagentTokens) }} / {{ fmtUsd(detail.fleet.totals.subagentCostUsd) }}
                    </template>
                  </span>
                </div>
              </div>
            </div>
          </section>

          <section v-if="!compact" class="bcard bcard--info">
            <div class="bcard__head">
              <h3 class="bcard__title">
                <ContextIcon :size="14" />
                <span>插件信息</span>
              </h3>
              <span class="muted-xs">原生适配</span>
            </div>
            <dl class="plugin-meta">
              <div class="plugin-meta__row">
                <dt>插件</dt>
                <dd><strong>dsh-context (v{{ contextPlugin.version }})</strong></dd>
              </div>
              <div class="plugin-meta__row">
                <dt>模型</dt>
                <dd class="mono">{{ detail.session.model }}</dd>
              </div>
              <div class="plugin-meta__row">
                <dt>来源</dt>
                <dd class="mono">bowenliang123/dsh-context</dd>
              </div>
              <div class="plugin-meta__row">
                <dt>插件设置</dt>
                <dd>
                  <button type="button" class="link-btn" @click="openPluginSettings">
                    打开插件设置
                  </button>
                </dd>
              </div>
            </dl>
          </section>
        </div>

        <!-- ROW 2: Token 统计 (Donut) + 耗时统计 (Donut + Timeline) -->
        <div class="bento__row-2col">
          <section class="bcard">
            <div class="bcard__head">
              <h3 class="bcard__title">
                <Icon name="clock" :size="14" />
                <span>Token 统计</span>
              </h3>
              <span class="bcard__meta-strong">缓存命中 {{ detail.stats.cacheHitRate }}%</span>
            </div>

            <div class="donut-layout">
              <div class="donut-wrap">
                <svg viewBox="0 0 120 120" class="donut-svg" aria-label="Token 构成环形图">
                  <circle cx="60" cy="60" :r="DONUT_R" fill="none" stroke="var(--bg-sunken, #edf0f5)" stroke-width="13" />
                  <circle
                    v-for="arc in tokenDonutArcs"
                    :key="arc.id"
                    cx="60"
                    cy="60"
                    :r="DONUT_R"
                    fill="none"
                    :stroke="arc.color"
                    stroke-width="13"
                    :stroke-dasharray="arc.dashArray"
                    :stroke-dashoffset="arc.dashOffset"
                    transform="rotate(-90 60 60)"
                  />
                </svg>
                <div class="donut-center">
                  <strong>{{ fmtTokens(detail.stats.billedTokens) }}</strong>
                  <span>计费 Token</span>
                </div>
              </div>

              <div class="donut-legend">
                <div v-for="cat in detail.currentContext.categories" :key="cat.id" class="dleg-item">
                  <div class="dleg-item__top">
                    <span class="dot" :style="{ backgroundColor: cat.color }" />
                    <span class="dleg-item__name">{{ cat.label }}</span>
                    <strong class="dleg-item__pct">{{ cat.ratio }}%</strong>
                  </div>
                  <div class="dleg-item__sub">~{{ fmtTokens(cat.tokens) }}</div>
                </div>
                <div class="dleg-item">
                  <div class="dleg-item__top">
                    <span class="dot" style="background:#10b981" />
                    <span class="dleg-item__name">缓存读取</span>
                    <strong class="dleg-item__pct">{{ detail.stats.cacheHitRate }}%</strong>
                  </div>
                  <div class="dleg-item__sub">{{ fmtTokens(detail.stats.cacheReadTokens) }} / {{ fmtTokens(detail.stats.inputTokens) }}</div>
                </div>
              </div>
            </div>
          </section>

          <section class="bcard">
            <div class="bcard__head">
              <h3 class="bcard__title">
                <Icon name="clock" :size="14" />
                <span>耗时统计</span>
              </h3>
              <span class="bcard__meta-strong">单步均值 {{ fmtMs(avgStepMs) }}</span>
            </div>

            <div class="donut-layout">
              <div class="donut-wrap">
                <svg viewBox="0 0 120 120" class="donut-svg" aria-label="耗时构成环形图">
                  <circle cx="60" cy="60" :r="DONUT_R" fill="none" stroke="var(--bg-sunken, #edf0f5)" stroke-width="13" />
                  <circle
                    v-for="arc in timingDonutArcs"
                    :key="arc.id"
                    cx="60"
                    cy="60"
                    :r="DONUT_R"
                    fill="none"
                    :stroke="arc.color"
                    stroke-width="13"
                    :stroke-dasharray="arc.dashArray"
                    :stroke-dashoffset="arc.dashOffset"
                    transform="rotate(-90 60 60)"
                  />
                </svg>
                <div class="donut-center">
                  <strong>{{ fmtMs(detail.timing.totalMs) }}</strong>
                  <span>总耗时</span>
                </div>
              </div>

              <div class="donut-legend donut-legend--single">
                <div v-for="t in timingSlices" :key="t.id" class="dleg-item">
                  <div class="dleg-item__top">
                    <span class="dot" :style="{ backgroundColor: t.color }" />
                    <span class="dleg-item__name">{{ t.label }}</span>
                    <strong class="dleg-item__pct">{{ t.pct }}%</strong>
                  </div>
                  <div class="dleg-item__sub">{{ fmtMs(t.value) }}</div>
                </div>
              </div>
            </div>

            <div class="timing-bar">
              <div
                v-for="t in timingSlices"
                :key="t.id"
                class="timing-bar__seg"
                :style="{ width: `${t.pct}%`, backgroundColor: t.color }"
                :title="`${t.label}: ${fmtMs(t.value)} (${t.pct}%)`"
              />
            </div>
          </section>
        </div>

        <!-- ROW 3: [当前上下文 + 上下文追踪] | 上下文浏览器 -->
        <div class="bento__row-2col bento__row-stretch">
          <div class="bento__col-stack">
            <!-- 当前上下文 -->
            <section class="bcard">
              <div class="bcard__head">
                <h3 class="bcard__title">
                  <Icon name="layers" :size="14" />
                  <span>当前上下文</span>
                </h3>
                <span class="muted-xs mono">{{ detail.session.provider }} · {{ detail.session.model }}</span>
              </div>

              <div class="occ-headline">
                <div>
                  <div class="occ-headline__sub">窗口占用</div>
                  <div class="occ-headline__main">
                    <strong>{{ fmtTokens(detail.currentContext.totalTokens) }}</strong>
                    <span> / {{ fmtTokens(detail.currentContext.contextLimit) }}</span>
                  </div>
                </div>
                <div class="occ-headline__right">
                  <strong>{{ detail.currentContext.occupancyPct }}%</strong>
                  <span>含预留 {{ fmtTokens(detail.currentContext.reserveTokens) }}</span>
                </div>
              </div>

              <div class="seg-bar seg-bar--lg">
                <div
                  v-for="cat in detail.currentContext.categories"
                  :key="cat.id"
                  class="seg-bar__piece"
                  :style="{
                    width: `${Math.max(cat.tokens > 0 ? 1.5 : 0, Math.min(100, (cat.tokens / Math.max(1, detail.currentContext.contextLimit)) * 100))}%`,
                    backgroundColor: cat.color,
                  }"
                  :title="`${cat.label}: ${fmtTokens(cat.tokens)} (${cat.ratio}%)`"
                />
              </div>

              <div class="cat-grid3">
                <div v-for="cat in detail.currentContext.categories" :key="cat.id" class="cat-cell">
                  <span class="dot" :style="{ backgroundColor: cat.color }" />
                  <span class="cat-cell__name">{{ cat.label }}</span>
                  <span class="cat-cell__val">~{{ fmtTokens(cat.tokens) }} <em>{{ cat.ratio }}%</em></span>
                </div>
              </div>
            </section>

            <!-- 上下文追踪 (SVG Stacked Area / Bar + Step Brief) -->
            <section class="bcard">
              <div class="bcard__head">
                <h3 class="bcard__title">
                  <Icon name="clock" :size="14" />
                  <span>上下文追踪</span>
                </h3>
                <div class="seg-switches">
                  <div class="mini-seg">
                    <button type="button" :class="{ 'is-active': trendChartType === 'area' }" @click="trendChartType = 'area'">面积</button>
                    <button type="button" :class="{ 'is-active': trendChartType === 'bar' }" @click="trendChartType = 'bar'">柱状</button>
                  </div>
                  <div class="mini-seg">
                    <button type="button" :class="{ 'is-active': trendMode === 'total' }" @click="trendMode = 'total'">总量</button>
                    <button type="button" :class="{ 'is-active': trendMode === 'delta' }" @click="trendMode = 'delta'">增量</button>
                  </div>
                </div>
              </div>

              <!-- Stacked Area SVG Chart -->
              <div v-if="detail.trend.length && trendChartType === 'area' && trendMode === 'total'" class="area-wrap">
                <svg :viewBox="`0 0 ${AREA_W} ${AREA_H}`" class="area-svg">
                  <g v-for="tick in stackedAreaData.yTicks" :key="tick.label">
                    <line
                      :x1="AREA_PAD_L"
                      :x2="AREA_W - AREA_PAD_R"
                      :y1="tick.y"
                      :y2="tick.y"
                      stroke="var(--border-subtle, #e5e7eb)"
                      stroke-dasharray="3 3"
                    />
                    <text :x="AREA_PAD_L - 6" :y="tick.y + 3" text-anchor="end" class="area-tick">{{ tick.label }}</text>
                  </g>

                  <path
                    v-for="poly in stackedAreaData.polygons"
                    :key="poly.key"
                    :d="poly.d"
                    :fill="poly.color"
                    fill-opacity="0.82"
                  />

                  <g v-for="pt in stackedAreaData.points" :key="pt.stepIndex">
                    <line
                      v-if="activeStep?.stepIndex === pt.stepIndex"
                      :x1="pt.x"
                      :x2="pt.x"
                      :y1="AREA_PAD_T"
                      :y2="AREA_H - AREA_PAD_B"
                      stroke="#111827"
                      stroke-width="1.2"
                      stroke-dasharray="2 2"
                    />
                    <circle
                      :cx="pt.x"
                      :cy="pt.y"
                      :r="activeStep?.stepIndex === pt.stepIndex ? 4 : 2.5"
                      :fill="pt.compacted ? '#ef4444' : '#ffffff'"
                      :stroke="activeStep?.stepIndex === pt.stepIndex ? '#111827' : '#4f46e5'"
                      stroke-width="1.5"
                      class="area-dot"
                      @click="selectedStepIdx = pt.stepIndex"
                    />
                  </g>
                </svg>
                <div class="area-steps">
                  <button
                    v-for="step in detail.trend"
                    :key="step.stepIndex"
                    type="button"
                    class="area-step-btn"
                    :class="{ 'is-active': activeStep?.stepIndex === step.stepIndex, 'is-compacted': step.compacted }"
                    @click="selectedStepIdx = step.stepIndex"
                  >
                    #{{ step.stepIndex }}
                  </button>
                </div>
              </div>

              <!-- Stacked Bar fallback / Delta mode -->
              <div v-else-if="detail.trend.length" class="bar-trend">
                <button
                  v-for="step in detail.trend"
                  :key="step.stepIndex"
                  type="button"
                  class="bar-trend__col"
                  :class="{ 'is-active': activeStep?.stepIndex === step.stepIndex }"
                  @click="selectedStepIdx = step.stepIndex"
                >
                  <div class="bar-trend__track">
                    <div
                      class="bar-trend__fill"
                      :class="{ 'is-neg': trendMode === 'delta' && step.deltaTokens < 0, 'is-compacted': step.compacted }"
                      :style="{
                        height: `${Math.max(
                          10,
                          Math.round(
                            ((trendMode === 'total' ? step.totalTokens : Math.abs(step.deltaTokens)) / maxTrendValue) * 100,
                          ),
                        )}%`,
                      }"
                    />
                  </div>
                  <span>#{{ step.stepIndex }}</span>
                </button>
              </div>
              <p v-else class="muted">当前会话尚未产生模型步骤。</p>

              <!-- Step Brief -->
              <div v-if="activeStep" class="step-brief">
                <div class="step-brief__head">
                  <strong>第 {{ activeStep.turn }} 轮 · 第 {{ activeStep.stepIndex }} 步</strong>
                  <span class="pill pill--dark">实际 {{ fmtTokens(activeStep.actualPrompt) }}</span>
                  <span class="pill">输出 {{ fmtTokens(activeStep.actualOutput) }}</span>
                  <span v-if="activeStep.actualCache" class="pill pill--green">
                    缓存 {{ Math.round((activeStep.actualCache / Math.max(1, activeStep.actualPrompt)) * 100) }}%
                  </span>
                  <span v-if="activeStep.compacted" class="pill pill--amber">已压缩</span>
                </div>
                <div class="step-brief__row"><span class="step-brief__tag">用户</span><p>{{ activeStep.brief.user }}</p></div>
                <div class="step-brief__row"><span class="step-brief__tag">输入</span><p>{{ activeStep.brief.input }}</p></div>
                <div class="step-brief__row"><span class="step-brief__tag">响应</span><p>{{ activeStep.brief.response }}</p></div>
              </div>
            </section>
          </div>

          <!-- 右侧：上下文浏览器 -->
          <section class="bcard bcard--browser">
            <div class="bcard__head">
              <h3 class="bcard__title">
                <Icon name="search" :size="14" />
                <span>上下文浏览器</span>
              </h3>
              <label class="inline-search">
                <Icon name="search" :size="12" />
                <input v-model="browserSearch" type="text" placeholder="搜索提示词、工具或消息…" />
              </label>
            </div>

            <div class="browser-bar-head">
              <span>当前 · 下一次请求</span>
              <span>当前合计 <strong>~{{ fmtTokens(detail.currentContext.totalTokens) }}</strong> · 窗口 {{ fmtTokens(detail.currentContext.contextLimit) }}</span>
            </div>
            <div class="seg-bar">
              <div
                v-for="cat in detail.currentContext.categories"
                :key="cat.id"
                class="seg-bar__piece"
                :style="{ width: `${cat.ratio}%`, backgroundColor: cat.color }"
              />
            </div>

            <div class="acc-list">
              <!-- System Prompt -->
              <div class="acc">
                <button type="button" class="acc__head" @click="toggleSection('systemPrompt')">
                  <Icon :name="openSections.systemPrompt ? 'chevronDown' : 'chevronRight'" :size="13" />
                  <span class="dot" style="background:#6277ba" />
                  <span class="acc__name">系统提示词</span>
                  <span class="acc__cnt">{{ filteredSystem.length }} 项</span>
                  <span class="acc__tok">~{{ fmtTokens(catTokens('systemPrompt')) }} <em>{{ catRatio('systemPrompt') }}%</em></span>
                </button>
                <div v-if="openSections.systemPrompt" class="acc__body">
                  <div v-for="item in filteredSystem" :key="item.id" class="bitem">
                    <button type="button" class="bitem__head" @click="toggleItem(item.id)">
                      <span>{{ item.title }}</span>
                      <span class="muted-xs">{{ fmtTokens(item.tokens) }} tok</span>
                    </button>
                    <pre v-if="expandedItems[item.id]" class="bitem__code">{{ item.content }}</pre>
                  </div>
                  <p v-if="!filteredSystem.length" class="muted">无匹配系统提示词</p>
                </div>
              </div>

              <!-- Tool Definitions -->
              <div class="acc">
                <button type="button" class="acc__head" @click="toggleSection('toolDefinitions')">
                  <Icon :name="openSections.toolDefinitions ? 'chevronDown' : 'chevronRight'" :size="13" />
                  <span class="dot" style="background:#4a5699" />
                  <span class="acc__name">工具定义</span>
                  <span class="acc__cnt">{{ filteredTools.length }} 项</span>
                  <span class="acc__tok">~{{ fmtTokens(catTokens('toolDefinitions')) }} <em>{{ catRatio('toolDefinitions') }}%</em></span>
                </button>
                <div v-if="openSections.toolDefinitions" class="acc__body">
                  <div v-for="t in filteredTools" :key="t.id" class="bitem">
                    <button type="button" class="bitem__head" @click="toggleItem(t.id)">
                      <span class="mono">{{ t.name }}</span>
                      <span class="bitem__right">
                        <span class="pill">{{ t.source }}</span>
                        <span class="muted-xs">{{ fmtTokens(t.tokens) }} tok</span>
                      </span>
                    </button>
                    <pre v-if="expandedItems[t.id]" class="bitem__code">{{ t.schemaJson }}</pre>
                  </div>
                  <p v-if="!filteredTools.length" class="muted">无匹配工具定义</p>
                </div>
              </div>

              <!-- User Messages -->
              <div class="acc">
                <button type="button" class="acc__head" @click="toggleSection('userMessages')">
                  <Icon :name="openSections.userMessages ? 'chevronDown' : 'chevronRight'" :size="13" />
                  <span class="dot" style="background:#3b82f6" />
                  <span class="acc__name">用户消息</span>
                  <span class="acc__cnt">{{ filteredUsers.length }} 项</span>
                  <span class="acc__tok">~{{ fmtTokens(catTokens('userMessages')) }} <em>{{ catRatio('userMessages') }}%</em></span>
                </button>
                <div v-if="openSections.userMessages" class="acc__body">
                  <div v-for="u in filteredUsers" :key="u.id" class="bitem">
                    <button type="button" class="bitem__head" @click="toggleItem(u.id)">
                      <span class="ellipsis">T{{ u.turn }} · {{ u.preview }}</span>
                      <span class="muted-xs">{{ fmtTokens(u.tokens) }} tok</span>
                    </button>
                    <pre v-if="expandedItems[u.id]" class="bitem__code">{{ u.content }}</pre>
                  </div>
                  <p v-if="!filteredUsers.length" class="muted">暂无用户消息</p>
                </div>
              </div>

              <!-- Injected Context -->
              <div class="acc">
                <button type="button" class="acc__head" @click="toggleSection('injectedContext')">
                  <Icon :name="openSections.injectedContext ? 'chevronDown' : 'chevronRight'" :size="13" />
                  <span class="dot" style="background:#c45fa0" />
                  <span class="acc__name">注入内容</span>
                  <span class="acc__cnt">{{ filteredInjected.length }} 项</span>
                  <span class="acc__tok">~{{ fmtTokens(catTokens('injectedContext')) }} <em>{{ catRatio('injectedContext') }}%</em></span>
                </button>
                <div v-if="openSections.injectedContext" class="acc__body">
                  <div v-for="inj in filteredInjected" :key="inj.id" class="bitem">
                    <button type="button" class="bitem__head" @click="toggleItem(inj.id)">
                      <span>{{ inj.source }}</span>
                      <span class="muted-xs">{{ fmtTokens(inj.tokens) }} tok</span>
                    </button>
                    <pre v-if="expandedItems[inj.id]" class="bitem__code">{{ inj.content }}</pre>
                  </div>
                  <p v-if="!filteredInjected.length" class="muted">暂无动态注入内容</p>
                </div>
              </div>

              <!-- Assistant Messages -->
              <div class="acc">
                <button type="button" class="acc__head" @click="toggleSection('assistantMessages')">
                  <Icon :name="openSections.assistantMessages ? 'chevronDown' : 'chevronRight'" :size="13" />
                  <span class="dot" style="background:#f39a2b" />
                  <span class="acc__name">助手消息</span>
                  <span class="acc__cnt">{{ filteredAssistants.length }} 项</span>
                  <span class="acc__tok">~{{ fmtTokens(catTokens('assistant')) }} <em>{{ catRatio('assistant') }}%</em></span>
                </button>
                <div v-if="openSections.assistantMessages" class="acc__body">
                  <div class="filter-pills">
                    <button type="button" :class="{ 'is-active': assistantFilter === 'all' }" @click="assistantFilter = 'all'">全部</button>
                    <button type="button" :class="{ 'is-active': assistantFilter === 'thinking' }" @click="assistantFilter = 'thinking'">Thinking</button>
                    <button type="button" :class="{ 'is-active': assistantFilter === 'tools' }" @click="assistantFilter = 'tools'">Tools</button>
                    <button type="button" :class="{ 'is-active': assistantFilter === 'answer' }" @click="assistantFilter = 'answer'">Answer</button>
                  </div>
                  <div v-for="a in filteredAssistants" :key="a.id" class="bitem">
                    <button type="button" class="bitem__head" @click="toggleItem(a.id)">
                      <span class="ellipsis">
                        S{{ a.step }} · {{ a.answer ? a.answer.slice(0, 68) : a.toolCalls.length ? `调用 ${a.toolCalls.join(', ')}` : '推理步骤' }}
                      </span>
                      <span class="muted-xs">{{ fmtTokens(a.tokens) }} tok</span>
                    </button>
                    <div v-if="expandedItems[a.id]" class="bitem__detail">
                      <div v-if="a.reasoning"><strong class="muted-xs">推理思考</strong><pre class="bitem__code">{{ a.reasoning }}</pre></div>
                      <div v-if="a.answer"><strong class="muted-xs">回复正文</strong><pre class="bitem__code">{{ a.answer }}</pre></div>
                    </div>
                  </div>
                  <p v-if="!filteredAssistants.length" class="muted">暂无匹配助手消息</p>
                </div>
              </div>

              <!-- Tool Results -->
              <div class="acc">
                <button type="button" class="acc__head" @click="toggleSection('toolResults')">
                  <Icon :name="openSections.toolResults ? 'chevronDown' : 'chevronRight'" :size="13" />
                  <span class="dot" style="background:#e5594f" />
                  <span class="acc__name">工具结果</span>
                  <span class="acc__cnt">{{ filteredToolResults.length }} 项</span>
                  <span class="acc__tok">~{{ fmtTokens(catTokens('toolResults')) }} <em>{{ catRatio('toolResults') }}%</em></span>
                </button>
                <div v-if="openSections.toolResults" class="acc__body">
                  <div v-for="tr in filteredToolResults" :key="tr.id" class="bitem">
                    <button type="button" class="bitem__head" @click="toggleItem(tr.id)">
                      <span class="bitem__left">
                        <Icon :name="tr.ok ? 'check' : 'x'" :size="12" :class="tr.ok ? 'is-ok' : 'is-err'" />
                        <span class="mono">{{ tr.toolName }}</span>
                        <span class="muted-xs">{{ tr.lines }} 行</span>
                      </span>
                      <span class="muted-xs">{{ fmtTokens(tr.tokens) }} tok</span>
                    </button>
                    <div v-if="expandedItems[tr.id]" class="bitem__detail">
                      <pre class="bitem__code">{{ JSON.stringify(tr.args, null, 2) }}</pre>
                      <pre class="bitem__code">{{ tr.output || '(无输出)' }}</pre>
                    </div>
                  </div>
                  <p v-if="!filteredToolResults.length" class="muted">暂无工具返回结果</p>
                </div>
              </div>
            </div>
          </section>
        </div>

        <!-- ROW 4: 上下文事件 | 文件活动 -->
        <div class="bento__row-2col">
          <section class="bcard">
            <div class="bcard__head">
              <h3 class="bcard__title">
                <Icon name="layers" :size="14" />
                <span>上下文事件</span>
              </h3>
              <div class="filter-pills">
                <button type="button" :class="{ 'is-active': eventFilter === 'all' }" @click="eventFilter = 'all'">全部 {{ detail.events.length }}</button>
                <button type="button" :class="{ 'is-active': eventFilter === 'inject' }" @click="eventFilter = 'inject'">注入 {{ injectCount }}</button>
                <button type="button" :class="{ 'is-active': eventFilter === 'compact' }" @click="eventFilter = 'compact'">压缩 {{ compactionCount }}</button>
                <button type="button" :class="{ 'is-active': eventFilter === 'switch' }" @click="eventFilter = 'switch'">切换 {{ switchCount }}</button>
              </div>
            </div>

            <div v-if="filteredEvents.length" class="log-list">
              <div v-for="ev in filteredEvents" :key="ev.seq" class="log-row">
                <span
                  class="pill"
                  :class="ev.kind === 'inject' ? 'pill--green' : ev.kind === 'compact' || ev.kind === 'prune' ? 'pill--amber' : 'pill--blue'"
                >
                  {{ ev.label }}
                </span>
                <span class="ellipsis log-row__main">{{ ev.detail }}</span>
                <span class="muted-xs mono">T{{ ev.turn }}·S{{ ev.step }}</span>
                <span v-if="ev.deltaTokens" class="log-row__delta" :class="ev.deltaTokens < 0 ? 'is-ok' : 'is-amber'">
                  {{ ev.deltaTokens > 0 ? '+' : '' }}{{ fmtTokens(ev.deltaTokens) }}
                </span>
                <span v-if="ev.time" class="muted-xs mono">{{ fmtClock(ev.time) }}</span>
              </div>
            </div>
            <p v-else class="muted">当前会话未触发注入、压缩或切换事件。</p>
          </section>

          <section class="bcard">
            <div class="bcard__head">
              <h3 class="bcard__title">
                <Icon name="file" :size="14" />
                <span>文件活动</span>
                <span class="muted-xs">{{ fileStats.totalFiles }} 个文件</span>
                <span v-if="fileStats.added" class="is-ok mono">+{{ fileStats.added }}</span>
                <span v-if="fileStats.removed" class="is-err mono">-{{ fileStats.removed }}</span>
              </h3>
              <div class="filter-pills">
                <button type="button" :class="{ 'is-active': fileFilter === 'all' }" @click="fileFilter = 'all'">全部 {{ fileStats.totalFiles }}</button>
                <button type="button" :class="{ 'is-active': fileFilter === 'read' }" @click="fileFilter = 'read'">读 {{ fileStats.read }}</button>
                <button type="button" :class="{ 'is-active': fileFilter === 'write' }" @click="fileFilter = 'write'">写 {{ fileStats.write }}</button>
                <button type="button" :class="{ 'is-active': fileFilter === 'search' }" @click="fileFilter = 'search'">搜 {{ fileStats.search }}</button>
              </div>
            </div>

            <div class="file-toolbar">
              <label class="inline-search inline-search--grow">
                <Icon name="search" :size="12" />
                <input v-model="fileSearch" type="text" placeholder="搜索文件路径…" />
              </label>
              <div class="mini-seg">
                <button type="button" :class="{ 'is-active': fileSort === 'ops' }" @click="fileSort = 'ops'">操作数</button>
                <button type="button" :class="{ 'is-active': fileSort === 'diff' }" @click="fileSort = 'diff'">增删行</button>
              </div>
            </div>

            <div v-if="filteredFiles.length" class="log-list">
              <div v-for="f in filteredFiles" :key="f.path" class="log-row">
                <Icon name="file" :size="13" class="muted-icon" />
                <span class="mono ellipsis log-row__main" :title="f.path">{{ f.path }}</span>
                <span class="file-badges">
                  <span v-if="f.readCount" class="pill pill--blue">读 {{ f.readCount }}</span>
                  <span v-if="f.writeCount" class="pill pill--amber">写 {{ f.writeCount }}</span>
                  <span v-if="f.searchCount" class="pill">搜 {{ f.searchCount }}</span>
                  <span v-if="f.addedLines" class="is-ok mono">+{{ f.addedLines }}</span>
                  <span v-if="f.removedLines" class="is-err mono">-{{ f.removedLines }}</span>
                </span>
              </div>
            </div>
            <p v-else class="muted">当前会话暂无文件读写记录。</p>
          </section>
        </div>

        <!-- ROW 5: 命令执行 (Full-width 2-column split) -->
        <section class="bcard">
          <div class="bcard__head">
            <h3 class="bcard__title">
              <Icon name="terminal" :size="14" />
              <span>命令执行</span>
            </h3>
            <div class="filter-pills">
              <button type="button" :class="{ 'is-active': cmdStatusFilter === 'all' }" @click="cmdStatusFilter = 'all'">全部 {{ detail.commands.total }}</button>
              <button type="button" :class="{ 'is-active': cmdStatusFilter === 'ok' }" @click="cmdStatusFilter = 'ok'">成功 {{ detail.commands.okCount }}</button>
              <button type="button" :class="{ 'is-active': cmdStatusFilter === 'failed' }" @click="cmdStatusFilter = 'failed'">失败 {{ detail.commands.failedCount }}</button>
            </div>
          </div>

          <div class="cmd-split">
            <div class="cmd-sidebar">
              <div class="cmd-kpis">
                <div class="stat-tile">
                  <div class="stat-tile__val">{{ detail.commands.total }}</div>
                  <div class="stat-tile__lbl">总计命令</div>
                </div>
                <div class="stat-tile">
                  <div class="stat-tile__val">{{ fmtMs(totalCmdDurationMs) }}</div>
                  <div class="stat-tile__lbl">总耗时</div>
                </div>
                <div class="stat-tile">
                  <div class="stat-tile__val is-ok">{{ detail.commands.okCount }}</div>
                  <div class="stat-tile__lbl">成功</div>
                </div>
                <div class="stat-tile">
                  <div class="stat-tile__val" :class="{ 'is-err': detail.commands.failedCount > 0 }">{{ detail.commands.failedCount }}</div>
                  <div class="stat-tile__lbl">失败</div>
                </div>
              </div>

              <div class="prog-list">
                <div class="prog-list__title">高频程序（点击筛选）</div>
                <button
                  v-for="p in detail.commands.topPrograms.slice(0, 8)"
                  :key="p.program"
                  type="button"
                  class="prog-row"
                  :class="{ 'is-active': cmdProgramFilter === p.program }"
                  @click="cmdProgramFilter = cmdProgramFilter === p.program ? null : p.program"
                >
                  <div class="prog-row__top">
                    <span class="mono">{{ p.program }}</span>
                    <strong>×{{ p.count }}</strong>
                  </div>
                  <div class="prog-row__bar">
                    <div class="prog-row__fill" :style="{ width: `${Math.round((p.count / maxProgramCount) * 100)}%` }" />
                  </div>
                </button>
                <p v-if="!detail.commands.topPrograms.length" class="muted">暂无命令统计</p>
              </div>
            </div>

            <div class="cmd-table">
              <div v-if="filteredCommands.length" class="log-list log-list--tall">
                <div v-for="run in filteredCommands" :key="run.seq" class="log-row">
                  <span class="cmd-exit" :class="run.ok ? 'is-ok' : 'is-err'">
                    {{ run.ok ? '✓' : run.exitCode }}
                  </span>
                  <code class="cmd-code ellipsis" :title="run.command">{{ run.command }}</code>
                  <span class="muted-xs mono">{{ fmtMs(run.durationMs) }}</span>
                  <span class="muted-xs mono">T{{ run.turn }}·S{{ run.step }}</span>
                  <span v-if="run.time" class="muted-xs mono">{{ fmtClock(run.time) }}</span>
                </div>
              </div>
              <p v-else class="muted">暂无匹配的终端命令执行记录。</p>
            </div>
          </div>
        </section>
      </div>
    </div>

    <!-- ==================== FLEET VIEW ==================== -->
    <div v-else-if="detail && activeSubTab === 'fleet'" class="bento__scroll">
      <div class="bento__container">
        <div class="bento__row-2col">
          <section class="bcard">
            <div class="bcard__head">
              <h3 class="bcard__title"><Icon name="layers" :size="14" /><span>Agent 协作网络</span></h3>
              <span class="muted-xs">{{ 1 + detail.fleet.subagents.length }} 个节点</span>
            </div>
            <div class="fleet-card is-primary">
              <div class="fleet-card__top">
                <strong>{{ detail.fleet.current.title }}</strong>
                <span class="pill pill--blue">{{ detail.fleet.current.role }}</span>
              </div>
              <div class="fleet-card__meta">
                <span class="mono">{{ detail.fleet.current.model }}</span>
                <span>{{ detail.fleet.current.steps }} 步</span>
                <span>窗口 {{ fmtTokens(detail.fleet.current.contextTokens) }} ({{ detail.fleet.current.occupancyPct }}%)</span>
                <span>{{ fmtUsd(detail.fleet.current.estimatedCostUsd) }}</span>
              </div>
            </div>
          </section>

          <section class="bcard">
            <div class="bcard__head">
              <h3 class="bcard__title">子智能体（{{ detail.fleet.subagents.length }}）</h3>
            </div>
            <div v-if="detail.fleet.subagents.length" class="log-list">
              <div v-for="(sub, idx) in detail.fleet.subagents" :key="String(sub.sessionId || sub.id || idx)" class="fleet-card">
                <div class="fleet-card__top">
                  <strong>{{ String(sub.role || sub.name || sub.id || '子智能体') }}</strong>
                  <div class="fleet-card__actions">
                    <span
                      class="pill"
                      :class="{
                        'pill--blue': sub.status === 'running',
                        'pill--green': sub.status === 'completed',
                        'pill--red': sub.status === 'failed',
                      }"
                    >
                      {{ subagentStatusLabel(sub.status) }}
                    </span>
                    <button
                      v-if="sub.sessionId"
                      type="button"
                      class="fleet-open-btn"
                      @click="openSubagentSession(sub)"
                    >
                      查看子会话
                    </button>
                  </div>
                </div>
                <div class="fleet-card__meta">
                  <span v-if="sub.model" class="mono">{{ String(sub.model) }}</span>
                  <span>深度 {{ Number(sub.delegationDepth || 1) }}</span>
                  <span>{{ Number(sub.turnCount || 0) }} 轮 / {{ Number(sub.stepCount || 0) }} 步</span>
                  <span>{{ fmtTokens(Number(sub.totalTokens || 0)) }} tok</span>
                  <span v-if="Number(sub.estimatedCostUsd || 0) > 0">{{ fmtUsd(Number(sub.estimatedCostUsd || 0)) }}</span>
                </div>
                <p v-if="sub.result" class="fleet-card__preview">
                  {{ String(sub.result).slice(0, 180) }}{{ String(sub.result).length > 180 ? '…' : '' }}
                </p>
                <p v-else-if="sub.error" class="fleet-card__error">{{ String(sub.error) }}</p>
              </div>
            </div>
            <p v-else class="muted">当前会话未派生子智能体。</p>
          </section>
        </div>

        <section class="bcard">
          <div class="bcard__head">
            <h3 class="bcard__title">团队任务板（{{ detail.fleet.tasks.length }}）</h3>
          </div>
          <div v-if="detail.fleet.tasks.length" class="log-list">
            <div v-for="(task, idx) in detail.fleet.tasks" :key="idx" class="log-row">
              <span class="pill pill--blue">{{ String(task.status || 'pending') }}</span>
              <span class="log-row__main">{{ String(task.title || task.subject || task.id) }}</span>
            </div>
          </div>
          <p v-else class="muted">当前会话暂无共享团队任务。</p>
        </section>
      </div>
    </div>
  </div>
</template>

<style scoped>
.bento {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  background: var(--bg-panel, #f5f7fa);
  color: var(--text-primary);
  font-size: 12.5px;
}

.bento__subbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 14px;
  background: var(--bg-elevated, #ffffff);
  border-bottom: 1px solid var(--border-subtle);
  flex-shrink: 0;
}

.bento__tabs {
  display: inline-flex;
  background: var(--bg-sunken, #f1f3f5);
  border-radius: 8px;
  padding: 2px;
  gap: 2px;
}

.bento__tab {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  border: 0;
  background: transparent;
  color: var(--text-secondary);
  font-size: 12px;
  font-weight: 500;
  padding: 4px 10px;
  border-radius: 6px;
  cursor: pointer;
}

.bento__tab.is-active {
  background: var(--bg-elevated, #ffffff);
  color: var(--text-primary);
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.06);
}

.bento__subbar-right {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.bento__model-chip {
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 6px;
  background: var(--bg-sunken, #f1f3f5);
  color: var(--text-secondary);
}

.bento__icon-btn,
.bento__mini-refresh {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 26px;
  padding: 0 8px;
  border-radius: 7px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-elevated, #ffffff);
  color: var(--text-secondary);
  font-size: 11.5px;
  cursor: pointer;
}

.bento__icon-btn:hover,
.bento__mini-refresh:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.is-spin {
  animation: bento-spin 0.9s linear infinite;
}

@keyframes bento-spin {
  to { transform: rotate(360deg); }
}

.bento__empty {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 36px 20px;
  text-align: center;
  color: var(--text-secondary);
}

.bento__error {
  margin: 14px;
  padding: 10px 14px;
  border-radius: 10px;
  background: rgba(239, 68, 68, 0.1);
  color: #dc2626;
}

.bento__scroll {
  flex: 1;
  overflow-y: auto;
  padding: 14px 16px 32px;
}

.bento__container {
  max-width: 1320px;
  margin: 0 auto;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.bento__row-top {
  display: grid;
  grid-template-columns: minmax(0, 3fr) minmax(240px, 1fr);
  gap: 12px;
}

.bento__row-2col {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}

.bento__row-stretch {
  align-items: start;
}

.bento__col-stack {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
}

.bento.is-compact .bento__row-top,
.bento.is-compact .bento__row-2col {
  grid-template-columns: 1fr;
}

@media (max-width: 960px) {
  .bento__row-top,
  .bento__row-2col {
    grid-template-columns: 1fr;
  }
}

.bcard {
  background: var(--bg-elevated, #ffffff);
  border: 1px solid var(--border-subtle, #e5e7eb);
  border-radius: 12px;
  padding: 14px 16px;
  min-width: 0;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03);
}

.bcard__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}

.bcard__title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin: 0;
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-primary);
}

.bcard__meta-strong {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
}

/* Row 1: stat tiles & 2x2 subgrid */
.stat-tiles {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr)) minmax(170px, 1.6fr);
  gap: 8px;
  margin-bottom: 12px;
}

.bento.is-compact .stat-tiles {
  grid-template-columns: repeat(2, minmax(0, 1fr));
}

.stat-tile {
  background: var(--bg-sunken, #f4f6f9);
  border-radius: 9px;
  padding: 9px 11px;
}

.stat-tile__val {
  font-size: 18px;
  font-weight: 700;
  line-height: 1.2;
  color: var(--text-primary);
}

.stat-tile__lbl {
  margin-top: 2px;
  font-size: 11px;
  color: var(--text-secondary);
}

.stat-tile__badges {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 6px;
}

.stat-subgrid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px 18px;
  padding-top: 10px;
  border-top: 1px solid var(--border-subtle);
}

.bento.is-compact .stat-subgrid {
  grid-template-columns: 1fr;
}

.stat-subblock__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 12px;
  color: var(--text-secondary);
  margin-bottom: 5px;
}

.stat-subblock__head strong {
  color: var(--text-primary);
  font-weight: 600;
}

.stat-subblock__items {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 10px;
  font-size: 11.5px;
  color: var(--text-secondary);
}

.stat-subblock__items span {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.stat-subblock__items b {
  color: var(--text-primary);
  font-weight: 600;
}

/* Plugin info card */
.plugin-meta {
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: 9px;
}

.plugin-meta__row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12px;
}

.plugin-meta__row dt {
  color: var(--text-secondary);
}

.plugin-meta__row dd {
  margin: 0;
  text-align: right;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.link-btn {
  border: 0;
  background: transparent;
  padding: 0;
  color: var(--accent, #4176e6);
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}

.link-btn:hover {
  text-decoration: underline;
}

/* Row 2: Donut rings */
.donut-layout {
  display: flex;
  align-items: center;
  gap: 18px;
}

.donut-wrap {
  position: relative;
  width: 112px;
  height: 112px;
  flex-shrink: 0;
}

.donut-svg {
  width: 100%;
  height: 100%;
  display: block;
}

.donut-center {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
  pointer-events: none;
}

.donut-center strong {
  font-size: 15px;
  font-weight: 700;
  line-height: 1.15;
}

.donut-center span {
  font-size: 10px;
  color: var(--text-secondary);
  margin-top: 2px;
}

.donut-legend {
  flex: 1;
  min-width: 0;
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px 14px;
}

.donut-legend--single {
  grid-template-columns: 1fr;
}

.dleg-item__top {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: 11.5px;
}

.dleg-item__name {
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.dleg-item__pct {
  margin-left: auto;
  font-size: 11.5px;
  font-weight: 600;
}

.dleg-item__sub {
  padding-left: 13px;
  font-size: 11px;
  color: var(--text-secondary);
  font-family: var(--font-mono, ui-monospace, monospace);
}

.timing-bar {
  display: flex;
  height: 7px;
  border-radius: 4px;
  overflow: hidden;
  background: var(--bg-sunken, #edf0f5);
  margin-top: 12px;
}

.timing-bar__seg {
  height: 100%;
}

/* Row 3: Occupancy + Stacked Area Trend */
.occ-headline {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 10px;
}

.occ-headline__sub {
  font-size: 11px;
  color: var(--text-secondary);
}

.occ-headline__main strong {
  font-size: 20px;
  font-weight: 700;
}

.occ-headline__main span {
  font-size: 13px;
  color: var(--text-secondary);
}

.occ-headline__right {
  text-align: right;
}

.occ-headline__right strong {
  display: block;
  font-size: 18px;
  font-weight: 700;
  color: var(--text-primary);
}

.occ-headline__right span {
  font-size: 11px;
  color: var(--text-secondary);
}

.seg-bar {
  display: flex;
  height: 8px;
  border-radius: 5px;
  overflow: hidden;
  background: var(--bg-sunken, #edf0f5);
  margin-bottom: 10px;
}

.seg-bar--lg {
  height: 12px;
  border-radius: 6px;
}

.seg-bar__piece {
  height: 100%;
}

.cat-grid3 {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 6px 12px;
}

.cat-cell {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11.5px;
}

.cat-cell__name {
  color: var(--text-primary);
}

.cat-cell__val {
  margin-left: auto;
  color: var(--text-secondary);
  font-family: var(--font-mono, ui-monospace, monospace);
}

.cat-cell__val em {
  font-style: normal;
  color: var(--text-muted);
}

/* Area & Bar Trend */
.seg-switches {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.mini-seg {
  display: inline-flex;
  padding: 2px;
  border-radius: 7px;
  background: var(--bg-sunken, #f1f3f5);
  gap: 2px;
}

.mini-seg button {
  border: 0;
  background: transparent;
  color: var(--text-secondary);
  font-size: 11px;
  padding: 2px 7px;
  border-radius: 5px;
  cursor: pointer;
}

.mini-seg button.is-active {
  background: var(--bg-elevated, #ffffff);
  color: var(--text-primary);
  font-weight: 600;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.06);
}

.area-wrap {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.area-svg {
  width: 100%;
  height: 150px;
  display: block;
}

.area-tick {
  font-size: 9.5px;
  fill: var(--text-muted, #6b7280);
  font-family: var(--font-mono, ui-monospace, monospace);
}

.area-dot {
  cursor: pointer;
}

.area-steps {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.area-step-btn {
  border: 1px solid var(--border-subtle);
  background: var(--bg-sunken, #f4f6f9);
  color: var(--text-secondary);
  font-size: 10.5px;
  padding: 1px 6px;
  border-radius: 5px;
  cursor: pointer;
}

.area-step-btn.is-active {
  background: #111827;
  border-color: #111827;
  color: #ffffff;
}

.area-step-btn.is-compacted:not(.is-active) {
  border-color: #f59e0b;
  color: #b45309;
}

.bar-trend {
  display: flex;
  gap: 5px;
  height: 112px;
  align-items: flex-end;
  overflow-x: auto;
  padding-bottom: 2px;
}

.bar-trend__col {
  display: flex;
  flex-direction: column;
  align-items: center;
  min-width: 24px;
  flex: 1;
  max-width: 40px;
  height: 100%;
  border: 0;
  background: transparent;
  padding: 0;
  cursor: pointer;
  font-size: 10px;
  color: var(--text-secondary);
}

.bar-trend__track {
  flex: 1;
  width: 100%;
  background: var(--bg-sunken, #edf0f5);
  border-radius: 4px;
  display: flex;
  align-items: flex-end;
  overflow: hidden;
  margin-bottom: 3px;
}

.bar-trend__fill {
  width: 100%;
  background: #4f67c8;
  border-radius: 4px;
}

.bar-trend__fill.is-neg { background: #10b981; }
.bar-trend__fill.is-compacted { background: #f59e0b; }
.bar-trend__col.is-active .bar-trend__fill { background: #e5594f; }

.step-brief {
  margin-top: 10px;
  padding: 10px 12px;
  border-radius: 9px;
  background: var(--bg-sunken, #f4f6f9);
  font-size: 11.5px;
}

.step-brief__head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 6px;
}

.step-brief__row {
  display: grid;
  grid-template-columns: 36px 1fr;
  gap: 6px;
  margin-top: 3px;
  align-items: baseline;
}

.step-brief__tag {
  font-size: 10.5px;
  color: var(--text-secondary);
}

.step-brief__row p {
  margin: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* Browser */
.browser-bar-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 11.5px;
  color: var(--text-secondary);
  margin-bottom: 6px;
}

.inline-search {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 26px;
  padding: 0 8px;
  border-radius: 7px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-sunken, #f4f6f9);
  color: var(--text-secondary);
}

.inline-search input {
  border: 0;
  outline: 0;
  background: transparent;
  color: var(--text-primary);
  font-size: 11.5px;
  width: 145px;
}

.inline-search--grow {
  flex: 1;
}

.inline-search--grow input {
  width: 100%;
}

.acc-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 510px;
  overflow-y: auto;
}

.acc {
  border: 1px solid var(--border-subtle);
  border-radius: 8px;
  overflow: hidden;
}

.acc__head {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  border: 0;
  background: var(--bg-sunken, #f7f8fa);
  padding: 7px 10px;
  color: var(--text-primary);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  text-align: left;
}

.acc__cnt {
  font-size: 11px;
  color: var(--text-muted);
}

.acc__tok {
  margin-left: auto;
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 11.5px;
  color: var(--text-primary);
}

.acc__tok em {
  font-style: normal;
  color: var(--text-muted);
  margin-left: 4px;
}

.acc__body {
  padding: 8px;
  display: flex;
  flex-direction: column;
  gap: 6px;
  background: var(--bg-elevated, #ffffff);
}

.bitem {
  border: 1px solid var(--border-subtle);
  border-radius: 7px;
  overflow: hidden;
}

.bitem__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  border: 0;
  background: transparent;
  padding: 6px 8px;
  font-size: 11.5px;
  color: var(--text-primary);
  cursor: pointer;
  text-align: left;
}

.bitem__head:hover {
  background: var(--bg-hover);
}

.bitem__left,
.bitem__right {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.bitem__detail {
  padding: 6px 8px 8px;
  border-top: 1px solid var(--border-subtle);
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.bitem__code {
  margin: 0;
  padding: 8px;
  border-radius: 6px;
  background: var(--bg-code, #f6f7f9);
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 11px;
  line-height: 1.45;
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 210px;
  overflow-y: auto;
}

/* Events, Files, Commands */
.filter-pills {
  display: inline-flex;
  flex-wrap: wrap;
  gap: 4px;
}

.filter-pills button {
  border: 1px solid var(--border-subtle);
  background: var(--bg-sunken, #f4f6f9);
  color: var(--text-secondary);
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  cursor: pointer;
}

.filter-pills button.is-active {
  background: var(--accent, #4176e6);
  border-color: var(--accent, #4176e6);
  color: #ffffff;
}

.file-toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}

.log-list {
  display: flex;
  flex-direction: column;
  gap: 5px;
  max-height: 270px;
  overflow-y: auto;
}

.log-list--tall {
  max-height: 330px;
}

.log-row {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 9px;
  border-radius: 7px;
  background: var(--bg-sunken, #f6f8fb);
  font-size: 11.5px;
}

.log-row__main {
  flex: 1;
  min-width: 0;
}

.log-row__delta {
  font-family: var(--font-mono, ui-monospace, monospace);
  font-weight: 600;
  font-size: 11px;
}

.file-badges {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  flex-shrink: 0;
}

/* Row 5: Command split */
.cmd-split {
  display: grid;
  grid-template-columns: 270px minmax(0, 1fr);
  gap: 14px;
}

.bento.is-compact .cmd-split {
  grid-template-columns: 1fr;
}

@media (max-width: 860px) {
  .cmd-split {
    grid-template-columns: 1fr;
  }
}

.cmd-kpis {
  display: grid;
  grid-template-columns: repeat(2, 1fr);
  gap: 8px;
  margin-bottom: 12px;
}

.prog-list__title {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--text-secondary);
  margin-bottom: 6px;
}

.prog-row {
  display: flex;
  flex-direction: column;
  gap: 3px;
  width: 100%;
  border: 1px solid transparent;
  background: transparent;
  padding: 4px 6px;
  border-radius: 7px;
  cursor: pointer;
  text-align: left;
  color: var(--text-primary);
}

.prog-row:hover {
  background: var(--bg-hover);
}

.prog-row.is-active {
  background: rgba(65, 118, 230, 0.09);
  border-color: rgba(65, 118, 230, 0.35);
}

.prog-row__top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 11.5px;
}

.prog-row__bar {
  height: 5px;
  border-radius: 3px;
  background: var(--bg-sunken, #edf0f5);
  overflow: hidden;
}

.prog-row__fill {
  height: 100%;
  background: #4f67c8;
  border-radius: 3px;
}

.cmd-exit {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 20px;
  height: 18px;
  border-radius: 4px;
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 11px;
  font-weight: 700;
  flex-shrink: 0;
}

.cmd-exit.is-ok { background: rgba(16, 185, 129, 0.14); color: #047857; }
.cmd-exit.is-err { background: rgba(239, 68, 68, 0.14); color: #dc2626; }

.cmd-code {
  flex: 1;
  min-width: 0;
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 11.5px;
}

/* Fleet */
.fleet-card {
  padding: 12px 14px;
  border-radius: 9px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-sunken, #f6f8fb);
}

.fleet-card.is-primary {
  border-color: rgba(65, 118, 230, 0.45);
  background: rgba(65, 118, 230, 0.06);
}

.fleet-card__top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 6px;
}

.fleet-card__meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 14px;
  font-size: 11.5px;
  color: var(--text-secondary);
}

.fleet-card__actions {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.fleet-open-btn {
  padding: 2px 8px;
  border-radius: 6px;
  border: 1px solid var(--border-base);
  background: var(--bg-elevated, #fff);
  color: var(--text-primary);
  font-size: 11px;
  font-weight: 500;
  cursor: pointer;
}

.fleet-open-btn:hover {
  border-color: var(--accent);
  color: var(--accent);
}

.fleet-card__preview {
  margin: 8px 0 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--text-secondary);
  white-space: pre-wrap;
  word-break: break-word;
}

.fleet-card__error {
  margin: 8px 0 0;
  font-size: 12px;
  color: var(--danger, #dc2626);
}

/* Shared pills & helpers */
.pill {
  display: inline-flex;
  align-items: center;
  padding: 1px 6px;
  border-radius: 5px;
  background: var(--bg-elevated, #ffffff);
  color: var(--text-secondary);
  font-size: 10.5px;
  font-weight: 600;
  white-space: nowrap;
}

.pill--green { background: rgba(16, 185, 129, 0.13); color: #047857; }
.pill--amber { background: rgba(245, 158, 11, 0.15); color: #b45309; }
.pill--blue { background: rgba(65, 118, 230, 0.13); color: #2563eb; }
.pill--dark { background: #1f2937; color: #ffffff; }

.dot {
  display: inline-block;
  width: 8px;
  height: 8px;
  border-radius: 2px;
  flex-shrink: 0;
}

.mono { font-family: var(--font-mono, ui-monospace, monospace); }
.ellipsis { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.muted { margin: 0; font-size: 12px; color: var(--text-secondary); }
.muted-xs { font-size: 11px; color: var(--text-secondary); }
.muted-icon { color: var(--text-muted); flex-shrink: 0; }
.is-ok { color: #059669; }
.is-err { color: #dc2626; }
.is-amber { color: #d97706; }
</style>
