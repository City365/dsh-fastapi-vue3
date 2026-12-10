<script setup lang="ts">
/**
 * Cross-session Overview dashboard registered by the hosted `dsh-context` plugin.
 *
 * Mounted dynamically via `PluginPanelHostView` (`dsh-context:overview`), never
 * hardcoded into the core host shell. Faithfully reproduces the `dsh-context`
 * Overview layout:
 * - Compact header (title, plugin settings pill, version pill, date range + Today/7d/30d/All)
 * - Row 1: 3×2 centered KPI cards + 7-day dual-axis Token/Cost bar chart
 * - Row 2: Token 统计 donut (8 categories) + 耗时统计 donut (6 timing buckets + tok/s)
 * - Row 3: 活跃度 heatmap (会话 / Token 消耗 toggle) + 技能加载 + 工具调用 + 命令执行
 * - Row 4: 会话 list with search, archive filter, sort pills, workspace tabs, and
 *          3-column cards featuring mini SVG context donut rings.
 */
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import Icon from '@/components/common/Icon.vue'
import { useContextPluginStore } from '@/stores/contextPlugin'
import { useSessionStore } from '@/stores/session'
import { useConversationViewStore } from '@/stores/conversationView'
import type {
  ContextCategorySlice,
  ContextOverviewRange,
  ContextOverviewSessionCard,
} from '@/api/contextInsights'

const router = useRouter()
const contextPlugin = useContextPluginStore()
const sessionStore = useSessionStore()
const conversationView = useConversationViewStore()

const searchQuery = ref('')
const sortBy = ref<'updated' | 'tokens' | 'context'>('updated')
const archiveFilter = ref<'all' | 'active' | 'archived'>('all')
const workspaceFilter = ref<string>('__all__')
const heatmapMode = ref<'sessions' | 'tokens'>('tokens')
const filterDate = ref<string | null>(null)
const filterTool = ref<string | null>(null)
const filterCommand = ref<string | null>(null)
const filterSkill = ref<string | null>(null)
const hoveredDay = ref<string | null>(null)

const RANGES: Array<{ key: ContextOverviewRange; label: string }> = [
  { key: 'today', label: '今天' },
  { key: '7d', label: '近 7 天' },
  { key: '30d', label: '近 30 天' },
  { key: 'all', label: '全部' },
]

const RANK_COLORS = [
  '#f59e0b',
  '#f97316',
  '#10b981',
  '#22c55e',
  '#06b6d4',
  '#3b82f6',
  '#6366f1',
  '#a855f7',
]

const CMD_COLORS = [
  '#f59e0b',
  '#10b981',
  '#ec4899',
  '#a855f7',
  '#ef4444',
  '#3b82f6',
  '#6366f1',
  '#06b6d4',
]

const overview = computed(() => contextPlugin.overview)

// ---------------------------------------------------------------------------
// Formatters
// ---------------------------------------------------------------------------

function fmtTokens(n: number): string {
  if (!n || n <= 0) return '0'
  if (n >= 1_000_000_000) return `${(n / 1_000_000_000).toFixed(1)}B`
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`
  return String(Math.round(n))
}

function fmtCny(cny: number): string {
  if (!cny || cny <= 0) return '¥0.00'
  if (cny < 0.01) return `¥${cny.toFixed(3)}`
  return `¥${cny.toFixed(2)}`
}

function fmtDuration(ms: number): string {
  if (!ms || ms < 1000) return ms > 0 ? '<1s' : '0s'
  const sec = Math.round(ms / 1000)
  if (sec < 60) return `${sec}s`
  const min = Math.floor(sec / 60)
  const rem = sec % 60
  if (min < 60) return rem ? `${min}m${rem}s` : `${min}m`
  const hr = Math.floor(min / 60)
  const remMin = min % 60
  return remMin ? `${hr}h${remMin}m` : `${hr}h`
}

function fmtRelativeTime(ts: number): string {
  if (!ts) return '—'
  const diff = Math.max(0, Date.now() - ts)
  const mins = Math.floor(diff / 60_000)
  if (mins < 1) return '刚刚'
  if (mins < 60) return `${mins} 分钟前`
  const hrs = Math.floor(mins / 60)
  if (hrs < 24) return `${hrs} 小时前`
  const days = Math.floor(hrs / 24)
  return `${days} 天前`
}

function fmtDateYmd(ts: number): string {
  if (!ts) return ''
  const d = new Date(ts)
  const y = d.getFullYear()
  const m = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${y}-${m}-${day}`
}

function workspaceOf(card: ContextOverviewSessionCard): string {
  if (card.workspaceName && card.workspaceName.trim()) return card.workspaceName.trim()
  if (!card.cwd) return '默认工作区'
  const parts = card.cwd.replace(/\\/g, '/').split('/').filter(Boolean)
  return parts[parts.length - 1] || '默认工作区'
}

// ---------------------------------------------------------------------------
// SVG Donut helper (exact stroke-dasharray ring segments)
// ---------------------------------------------------------------------------

interface DonutArc {
  id: string
  color: string
  dashArray: string
  dashOffset: number
}

function buildDonutArcs(
  items: Array<{ id: string; value: number; color: string }>,
  radius: number,
): DonutArc[] {
  const circumference = 2 * Math.PI * radius
  const total = items.reduce((sum, item) => sum + Math.max(0, item.value), 0)
  if (total <= 0) return []
  let offset = 0
  const arcs: DonutArc[] = []
  for (const item of items) {
    const v = Math.max(0, item.value)
    if (v <= 0) continue
    const len = (v / total) * circumference
    arcs.push({
      id: item.id,
      color: item.color,
      dashArray: `${len} ${Math.max(0, circumference - len)}`,
      dashOffset: -offset,
    })
    offset += len
  }
  return arcs
}

const tokenDonutArcs = computed(() =>
  buildDonutArcs(
    (overview.value?.composition ?? []).map((s) => ({ id: s.id, value: s.tokens, color: s.color })),
    46,
  ),
)

const timingSlices = computed(() => overview.value?.timing?.slices ?? [])

const timingDonutArcs = computed(() =>
  buildDonutArcs(
    timingSlices.value.map((s) => ({ id: s.id, value: s.ms, color: s.color })),
    46,
  ),
)

function sessionDonutArcs(categories: ContextCategorySlice[]): DonutArc[] {
  return buildDonutArcs(
    categories.map((c) => ({ id: c.id, value: c.tokens, color: c.color })),
    25,
  )
}

// ---------------------------------------------------------------------------
// 7-day dual-axis chart metrics
// ---------------------------------------------------------------------------

const dailyPoints = computed(() => overview.value?.dailyUsage ?? [])

const maxDailyTokens = computed(() =>
  Math.max(1, ...dailyPoints.value.map((d) => d.tokens)),
)

const maxDailyCostCny = computed(() =>
  Math.max(0.01, ...dailyPoints.value.map((d) => d.costCny ?? d.costUsd * 7.25)),
)

const tokenTicks = computed(() => {
  const top = maxDailyTokens.value
  return [top, top * 0.75, top * 0.5, top * 0.25, 0]
})

const costTicks = computed(() => {
  const top = maxDailyCostCny.value
  return [top, top * 0.75, top * 0.5, top * 0.25, 0]
})

// ---------------------------------------------------------------------------
// 10-week Monday-aligned heatmap
// ---------------------------------------------------------------------------

const heatmapWeeks = computed(() => {
  const cells = overview.value?.heatmap ?? []
  const weeks: typeof cells[] = []
  for (let i = 0; i < cells.length; i += 7) {
    weeks.push(cells.slice(i, i + 7))
  }
  return weeks
})

const heatmapMonthHeaders = computed(() => {
  const weeks = heatmapWeeks.value
  let lastMonth = -1
  return weeks.map((week) => {
    const first = week[0]
    if (!first) return ''
    const month = Number(first.date.slice(5, 7))
    if (month !== lastMonth) {
      lastMonth = month
      return `${month}月`
    }
    return ''
  })
})

function cellLevel(cell: { level: number; sessionLevel?: number; future?: boolean }): number {
  if (cell.future) return -1
  if (heatmapMode.value === 'sessions') {
    return cell.sessionLevel ?? cell.level
  }
  return cell.level
}

// ---------------------------------------------------------------------------
// Ranks (skills, tools, commands)
// ---------------------------------------------------------------------------

const totalSkillLoads = computed(() =>
  (overview.value?.topSkills ?? []).reduce((s, item) => s + item.count, 0),
)
const maxSkillCount = computed(() =>
  Math.max(1, ...(overview.value?.topSkills ?? []).map((i) => i.count)),
)

const totalToolCount = computed(() =>
  (overview.value?.topTools ?? []).reduce((s, item) => s + item.count, 0),
)
const maxToolCount = computed(() =>
  Math.max(1, ...(overview.value?.topTools ?? []).map((i) => i.count)),
)

const totalCommandCount = computed(() =>
  (overview.value?.topCommands ?? []).reduce((s, item) => s + item.count, 0),
)
const maxCommandCount = computed(() =>
  Math.max(1, ...(overview.value?.topCommands ?? []).map((i) => i.count)),
)

// ---------------------------------------------------------------------------
// Workspace pills & filtered sessions
// ---------------------------------------------------------------------------

const workspacePills = computed(() => {
  const counts = new Map<string, number>()
  for (const s of overview.value?.sessions ?? []) {
    const ws = workspaceOf(s)
    counts.set(ws, (counts.get(ws) ?? 0) + 1)
  }
  return Array.from(counts.entries())
    .map(([name, count]) => ({ name, count }))
    .sort((a, b) => b.count - a.count || a.name.localeCompare(b.name))
})

const activeFiltersCount = computed(
  () =>
    (filterDate.value ? 1 : 0) +
    (filterTool.value ? 1 : 0) +
    (filterCommand.value ? 1 : 0) +
    (filterSkill.value ? 1 : 0),
)

const filteredSessions = computed(() => {
  const list = overview.value?.sessions ?? []
  const q = searchQuery.value.trim().toLowerCase()
  const out = list.filter((s) => {
    if (archiveFilter.value === 'active' && s.archived) return false
    if (archiveFilter.value === 'archived' && !s.archived) return false
    if (workspaceFilter.value !== '__all__' && workspaceOf(s) !== workspaceFilter.value) return false
    if (filterDate.value && !s.activeDates.includes(filterDate.value)) return false
    if (filterTool.value && !s.toolsUsed.includes(filterTool.value)) return false
    if (filterCommand.value && !s.commandsUsed.includes(filterCommand.value)) return false
    if (filterSkill.value && !s.skillsUsed.includes(filterSkill.value)) return false
    if (q) {
      const hay = `${s.title} ${s.cwd} ${workspaceOf(s)} ${s.lastMessage ?? ''} ${s.model} ${s.id}`.toLowerCase()
      if (!hay.includes(q)) return false
    }
    return true
  })
  return [...out].sort((a, b) => {
    if (sortBy.value === 'tokens') return b.billedTokens - a.billedTokens
    if (sortBy.value === 'context') return b.contextTokens - a.contextTokens
    return b.updatedAt - a.updatedAt
  })
})

const totalCostCny = computed(() => {
  const kpi = overview.value?.kpi
  if (!kpi) return 0
  return kpi.estimatedCostCny ?? kpi.estimatedCostUsd * 7.25
})

// ---------------------------------------------------------------------------
// Actions
// ---------------------------------------------------------------------------

function selectRange(range: ContextOverviewRange): void {
  void contextPlugin.loadOverview(range)
}

function clearFilters(): void {
  filterDate.value = null
  filterTool.value = null
  filterCommand.value = null
  filterSkill.value = null
}

function toggleDate(date: string): void {
  filterDate.value = filterDate.value === date ? null : date
}

function toggleTool(name: string): void {
  filterTool.value = filterTool.value === name ? null : name
}

function toggleCommand(program: string): void {
  filterCommand.value = filterCommand.value === program ? null : program
}

function toggleSkill(name: string): void {
  filterSkill.value = filterSkill.value === name ? null : name
}

async function openSessionInInspector(sessionId: string): Promise<void> {
  await sessionStore.openSession(sessionId)
  conversationView.setActiveView(sessionId, 'context')
  void router.push('/')
}

function openPluginSettings(): void {
  void router.push({ path: '/plugins', query: { plugin: 'dsh-context' } })
}

onMounted(async () => {
  await contextPlugin.loadConfig()
  await contextPlugin.loadOverview(contextPlugin.overviewRange)
})
</script>

<template>
  <section class="ins" aria-label="上下文洞察">
    <div class="ins__wrap">
      <!-- Top Header Bar (1:1 dsh-context Overview) -->
      <header class="ins-head">
        <div class="ins-head__left">
          <h1 class="ins-head__title">上下文洞察</h1>
          <button
            type="button"
            class="ins-pill-btn"
            title="配置 dsh-context 插件"
            @click="openPluginSettings"
          >
            <Icon name="settings" :size="13" />
            <span>插件设置</span>
          </button>
          <span class="ins-version-pill">dsh-context v{{ contextPlugin.version }}</span>
          <button
            type="button"
            class="ins-pill-btn"
            :disabled="contextPlugin.overviewLoading"
            title="刷新洞察统计"
            @click="contextPlugin.loadOverview()"
          >
            <Icon name="refresh" :size="12" :class="{ 'is-spin': contextPlugin.overviewLoading }" />
          </button>
        </div>

        <div class="ins-head__right">
          <span v-if="overview?.dateRange" class="ins-date-pill">
            {{ overview.dateRange.start }} → {{ overview.dateRange.end }}
          </span>
          <div class="ins-range-seg" role="tablist" aria-label="统计时间范围">
            <button
              v-for="r in RANGES"
              :key="r.key"
              type="button"
              role="tab"
              class="ins-range-seg__btn"
              :class="{ 'is-active': contextPlugin.overviewRange === r.key }"
              :aria-selected="contextPlugin.overviewRange === r.key"
              @click="selectRange(r.key)"
            >
              {{ r.label }}
            </button>
          </div>
        </div>
      </header>

      <p v-if="contextPlugin.overviewError" class="ins-error" role="alert">
        {{ contextPlugin.overviewError }}
      </p>

      <div v-if="overview" class="ins-grid">
        <!-- Row 1: Left 3x2 KPI Cards | Right 7-day dual-bar Usage Chart -->
        <div class="ins-row ins-row--hero">
          <div class="ins-kpi-grid">
            <article class="ins-kpi">
              <div class="ins-kpi__label">全部会话</div>
              <div class="ins-kpi__val">{{ overview.kpi.sessionCount }}</div>
              <div class="ins-kpi__sub">其中已归档 {{ overview.kpi.archivedCount ?? 0 }} 个</div>
            </article>

            <article class="ins-kpi">
              <div class="ins-kpi__label">Token 消耗</div>
              <div class="ins-kpi__val">{{ fmtTokens(overview.kpi.billedTokens) }}</div>
              <div class="ins-kpi__sub">轮次 {{ overview.kpi.turns }}</div>
            </article>

            <article class="ins-kpi">
              <div class="ins-kpi__label">预估费用</div>
              <div class="ins-kpi__val">{{ fmtCny(totalCostCny) }}</div>
              <div class="ins-kpi__sub">
                已计价 {{ overview.kpi.pricedSessionCount ?? overview.kpi.sessionCount }}/{{ overview.kpi.sessionCount }} 个会话
              </div>
            </article>

            <article class="ins-kpi">
              <div class="ins-kpi__label">缓存命中</div>
              <div class="ins-kpi__val">{{ overview.kpi.cacheHitRate.toFixed(2) }}%</div>
              <div class="ins-kpi__sub">含 {{ overview.kpi.sessionCount }} 个会话</div>
            </article>

            <article class="ins-kpi">
              <div class="ins-kpi__label">工具调用</div>
              <div class="ins-kpi__val">{{ overview.kpi.toolCalls }}</div>
              <div class="ins-kpi__sub">工具执行 {{ fmtDuration(overview.kpi.toolDurationMs ?? 0) }}</div>
            </article>

            <article class="ins-kpi">
              <div class="ins-kpi__label">活跃时长</div>
              <div class="ins-kpi__val">{{ fmtDuration(overview.kpi.activeDurationMs) }}</div>
              <div class="ins-kpi__sub">模型调用 {{ overview.kpi.modelCalls ?? overview.kpi.turns }}</div>
            </article>
          </div>

          <section class="ins-card ins-usage-card">
            <div class="ins-card__head">
              <h2 class="ins-card__title">
                <Icon name="layers" :size="14" />
                <span>近 7 天用量</span>
              </h2>
            </div>

            <div class="ins-dual-chart">
              <div class="ins-dual-chart__axis ins-dual-chart__axis--left">
                <span v-for="(tick, i) in tokenTicks" :key="i">{{ tick > 0 ? fmtTokens(tick) : '0' }}</span>
              </div>

              <div class="ins-dual-chart__plot">
                <div class="ins-dual-chart__gridlines" aria-hidden="true">
                  <span v-for="i in 5" :key="i" />
                </div>

                <div class="ins-dual-chart__bars">
                  <div
                    v-for="pt in dailyPoints"
                    :key="pt.date"
                    class="ins-dual-col"
                    :class="{ 'is-selected': filterDate === pt.date }"
                    @mouseenter="hoveredDay = pt.date"
                    @mouseleave="hoveredDay = null"
                    @click="toggleDate(pt.date)"
                  >
                    <div v-if="hoveredDay === pt.date" class="ins-tooltip">
                      <strong>{{ pt.date }}</strong>
                      <div>Token：{{ fmtTokens(pt.tokens) }}</div>
                      <div>费用：{{ fmtCny(pt.costCny ?? pt.costUsd * 7.25) }}</div>
                      <div>会话：{{ pt.sessions }} 个</div>
                    </div>

                    <span v-if="pt.tokens > 0" class="ins-dual-col__top">{{ fmtTokens(pt.tokens) }}</span>
                    <div class="ins-dual-col__pair">
                      <div
                        class="ins-dual-col__bar ins-dual-col__bar--tok"
                        :style="{
                          height: `${pt.tokens > 0 ? Math.max(6, Math.round((pt.tokens / maxDailyTokens) * 100)) : 0}%`,
                        }"
                      />
                      <div
                        class="ins-dual-col__bar ins-dual-col__bar--cost"
                        :style="{
                          height: `${(pt.costCny ?? pt.costUsd * 7.25) > 0 ? Math.max(6, Math.round(((pt.costCny ?? pt.costUsd * 7.25) / maxDailyCostCny) * 100)) : 0}%`,
                        }"
                      />
                    </div>
                    <span class="ins-dual-col__date">{{ pt.date.slice(5) }}</span>
                  </div>
                </div>
              </div>

              <div class="ins-dual-chart__axis ins-dual-chart__axis--right">
                <span v-for="(tick, i) in costTicks" :key="i">{{ tick > 0 ? fmtCny(tick) : '¥0' }}</span>
              </div>
            </div>

            <div class="ins-dual-chart__legend">
              <span><i class="ins-sq ins-sq--tok" />Token</span>
              <span><i class="ins-sq ins-sq--cost" />费用（仅含支持计价映射的模型）</span>
            </div>
          </section>
        </div>

        <!-- Row 2: Token 统计 Donut | 耗时统计 Donut -->
        <div class="ins-row ins-row--two">
          <section class="ins-card ins-donut-card">
            <div class="ins-card__head">
              <h2 class="ins-card__title">
                <Icon name="layers" :size="14" />
                <span>Token 统计</span>
              </h2>
            </div>

            <div class="ins-donut-body">
              <div class="ins-donut">
                <svg viewBox="0 0 120 120" class="ins-donut__svg" aria-hidden="true">
                  <circle cx="60" cy="60" r="46" class="ins-donut__track" />
                  <circle
                    v-for="arc in tokenDonutArcs"
                    :key="arc.id"
                    cx="60"
                    cy="60"
                    r="46"
                    class="ins-donut__seg"
                    :stroke="arc.color"
                    :stroke-dasharray="arc.dashArray"
                    :stroke-dashoffset="arc.dashOffset"
                  />
                </svg>
                <div class="ins-donut__center">
                  <strong class="ins-donut__big">{{ fmtTokens(overview.kpi.billedTokens) }}</strong>
                  <span class="ins-donut__small">总用量</span>
                </div>
              </div>

              <div class="ins-donut-legend">
                <div v-for="slice in overview.composition" :key="slice.id" class="ins-metric-item">
                  <div class="ins-metric-item__top">
                    <span class="ins-metric-item__name">
                      <i class="ins-dot-sq" :style="{ backgroundColor: slice.color }" />
                      {{ slice.label }}
                    </span>
                    <span class="ins-metric-item__pct">{{ slice.ratio.toFixed(1) }}%</span>
                  </div>
                  <div class="ins-metric-item__sub">≈{{ fmtTokens(slice.tokens) }}</div>
                </div>
              </div>
            </div>
          </section>

          <section class="ins-card ins-donut-card">
            <div class="ins-card__head">
              <h2 class="ins-card__title">
                <Icon name="clock" :size="14" />
                <span>耗时统计</span>
              </h2>
              <span class="ins-card__meta">
                输出速度 {{ overview.timing?.outputSpeedTokPerSec ?? overview.kpi.outputSpeedTokPerSec ?? 0 }} tok/s
              </span>
            </div>

            <div class="ins-donut-body">
              <div class="ins-donut">
                <svg viewBox="0 0 120 120" class="ins-donut__svg" aria-hidden="true">
                  <circle cx="60" cy="60" r="46" class="ins-donut__track" />
                  <circle
                    v-for="arc in timingDonutArcs"
                    :key="arc.id"
                    cx="60"
                    cy="60"
                    r="46"
                    class="ins-donut__seg"
                    :stroke="arc.color"
                    :stroke-dasharray="arc.dashArray"
                    :stroke-dashoffset="arc.dashOffset"
                  />
                </svg>
                <div class="ins-donut__center">
                  <strong class="ins-donut__big">{{ fmtDuration(overview.kpi.activeDurationMs) }}</strong>
                  <span class="ins-donut__small">活跃时长</span>
                </div>
              </div>

              <div class="ins-donut-legend">
                <div v-for="slice in timingSlices" :key="slice.id" class="ins-metric-item">
                  <div class="ins-metric-item__top">
                    <span class="ins-metric-item__name">
                      <i class="ins-dot-sq" :style="{ backgroundColor: slice.color }" />
                      {{ slice.label }}
                    </span>
                    <span class="ins-metric-item__pct">{{ slice.ratio.toFixed(1) }}%</span>
                  </div>
                  <div class="ins-metric-item__sub">
                    {{ fmtDuration(slice.ms) }}<template v-if="slice.calls > 0"> · {{ slice.calls }}次</template>
                  </div>
                </div>
              </div>
            </div>
          </section>
        </div>

        <!-- Row 3: 4-card breakdown: 活跃度 | 技能加载 | 工具调用 | 命令执行 -->
        <div class="ins-row ins-row--four">
          <section class="ins-card ins-heat-card">
            <div class="ins-card__head">
              <h2 class="ins-card__title">
                <Icon name="clock" :size="14" />
                <span>活跃度</span>
              </h2>
            </div>

            <div class="ins-heat-toolbar">
              <span class="ins-heat-toolbar__hint">按日期筛选</span>
              <div class="ins-mini-seg" role="group" aria-label="热力图指标">
                <button
                  type="button"
                  class="ins-mini-seg__btn"
                  :class="{ 'is-active': heatmapMode === 'sessions' }"
                  @click="heatmapMode = 'sessions'"
                >
                  会话
                </button>
                <button
                  type="button"
                  class="ins-mini-seg__btn"
                  :class="{ 'is-active': heatmapMode === 'tokens' }"
                  @click="heatmapMode = 'tokens'"
                >
                  Token 消耗
                </button>
              </div>
            </div>

            <div class="ins-heat-grid">
              <div class="ins-heat-months">
                <span class="ins-heat-weekday-spacer" />
                <span v-for="(label, idx) in heatmapMonthHeaders" :key="idx" class="ins-heat-month">
                  {{ label }}
                </span>
              </div>

              <div class="ins-heat-body">
                <div class="ins-heat-weekdays" aria-hidden="true">
                  <span>星期一</span>
                  <span />
                  <span>星期三</span>
                  <span />
                  <span>星期五</span>
                  <span />
                  <span />
                </div>

                <div class="ins-heat-cols">
                  <div v-for="(week, wi) in heatmapWeeks" :key="wi" class="ins-heat-col">
                    <button
                      v-for="cell in week"
                      :key="cell.date"
                      type="button"
                      class="ins-heat-cell"
                      :class="[
                        cell.future ? 'is-future' : `lvl-${cellLevel(cell)}`,
                        { 'is-selected': filterDate === cell.date },
                      ]"
                      :disabled="cell.future"
                      :title="`${cell.date}：${fmtTokens(cell.tokens)} tokens · ${cell.sessions} 会话`"
                      @click="toggleDate(cell.date)"
                    />
                  </div>
                </div>
              </div>
            </div>

            <div class="ins-heat-legend">
              <span>少</span>
              <i class="ins-heat-swatch lvl-0" />
              <i class="ins-heat-swatch lvl-1" />
              <i class="ins-heat-swatch lvl-2" />
              <i class="ins-heat-swatch lvl-3" />
              <i class="ins-heat-swatch lvl-4" />
              <span>多</span>
            </div>
          </section>

          <section class="ins-card ins-rank-card">
            <div class="ins-card__head">
              <h2 class="ins-card__title">
                <Icon name="brain" :size="14" />
                <span>技能加载</span>
              </h2>
              <span class="ins-card__meta">
                {{ overview.topSkills.length }} 个技能 · {{ totalSkillLoads }} 次加载
              </span>
            </div>

            <div v-if="overview.topSkills.length" class="ins-bar-list">
              <button
                v-for="(item, idx) in overview.topSkills.slice(0, 8)"
                :key="item.name"
                type="button"
                class="ins-bar-item"
                :class="{ 'is-active': filterSkill === item.name }"
                @click="toggleSkill(item.name)"
              >
                <div class="ins-bar-item__row">
                  <span class="ins-bar-item__label">
                    <i class="ins-dot" :style="{ backgroundColor: RANK_COLORS[idx % RANK_COLORS.length] }" />
                    <span class="ellipsis">{{ item.name }}</span>
                  </span>
                  <span class="ins-bar-item__count">×{{ item.count }}</span>
                </div>
                <div class="ins-bar-item__track">
                  <div
                    class="ins-bar-item__fill"
                    :style="{
                      width: `${Math.max(8, Math.round((item.count / maxSkillCount) * 100))}%`,
                      backgroundColor: RANK_COLORS[idx % RANK_COLORS.length],
                    }"
                  />
                </div>
              </button>
            </div>
            <div v-else class="ins-rank-empty">
              统计范围内暂无技能加载 — 加载技能后，这里会按名称列出次数
            </div>
          </section>

          <section class="ins-card ins-rank-card">
            <div class="ins-card__head">
              <h2 class="ins-card__title">
                <span class="ins-code-glyph" aria-hidden="true">&lt;/&gt;</span>
                <span>工具调用</span>
              </h2>
              <span class="ins-card__meta">
                {{ overview.topTools.length }} 个工具 · {{ totalToolCount }} 次调用
              </span>
            </div>

            <div v-if="overview.topTools.length" class="ins-bar-list">
              <button
                v-for="(item, idx) in overview.topTools.slice(0, 8)"
                :key="item.name"
                type="button"
                class="ins-bar-item"
                :class="{ 'is-active': filterTool === item.name }"
                @click="toggleTool(item.name)"
              >
                <div class="ins-bar-item__row">
                  <span class="ins-bar-item__label">
                    <i class="ins-dot" :style="{ backgroundColor: RANK_COLORS[idx % RANK_COLORS.length] }" />
                    <span class="ellipsis">{{ item.name }}</span>
                  </span>
                  <span class="ins-bar-item__count">×{{ item.count }}</span>
                </div>
                <div class="ins-bar-item__track">
                  <div
                    class="ins-bar-item__fill"
                    :style="{
                      width: `${Math.max(8, Math.round((item.count / maxToolCount) * 100))}%`,
                      backgroundColor: RANK_COLORS[idx % RANK_COLORS.length],
                    }"
                  />
                </div>
              </button>
            </div>
            <div v-else class="ins-rank-empty">当前时间范围内暂无工具调用记录</div>
          </section>

          <section class="ins-card ins-rank-card">
            <div class="ins-card__head">
              <h2 class="ins-card__title">
                <Icon name="terminal" :size="14" />
                <span>命令执行</span>
              </h2>
              <span class="ins-card__meta">
                {{ overview.topCommands.length }} 个程序 · {{ totalCommandCount }} 次执行
              </span>
            </div>

            <div v-if="overview.topCommands.length" class="ins-bar-list">
              <button
                v-for="(item, idx) in overview.topCommands.slice(0, 8)"
                :key="item.program"
                type="button"
                class="ins-bar-item"
                :class="{ 'is-active': filterCommand === item.program }"
                @click="toggleCommand(item.program)"
              >
                <div class="ins-bar-item__row">
                  <span class="ins-bar-item__label">
                    <i class="ins-dot" :style="{ backgroundColor: CMD_COLORS[idx % CMD_COLORS.length] }" />
                    <span class="ellipsis">{{ item.program }}</span>
                  </span>
                  <span class="ins-bar-item__count">×{{ item.count }}</span>
                </div>
                <div class="ins-bar-item__track">
                  <div
                    class="ins-bar-item__fill"
                    :style="{
                      width: `${Math.max(8, Math.round((item.count / maxCommandCount) * 100))}%`,
                      backgroundColor: CMD_COLORS[idx % CMD_COLORS.length],
                    }"
                  />
                </div>
              </button>
            </div>
            <div v-else class="ins-rank-empty">当前时间范围内暂无终端命令执行</div>
          </section>
        </div>

        <!-- Row 4: 会话 Section (toolbar + workspace filter chips + 3-column mini-donut cards) -->
        <section class="ins-sessions">
          <div class="ins-sessions__bar">
            <div class="ins-sessions__title-wrap">
              <h2 class="ins-sessions__title">会话</h2>
              <span class="ins-count-badge">{{ filteredSessions.length }}</span>
            </div>

            <label class="ins-search">
              <Icon name="search" :size="13" />
              <input
                v-model="searchQuery"
                type="text"
                placeholder="搜索标题 / 目录 / 最后消息..."
              />
            </label>

            <select v-model="archiveFilter" class="ins-select" aria-label="归档状态筛选">
              <option value="all">全部会话（显示已归档）</option>
              <option value="active">仅活跃会话</option>
              <option value="archived">仅已归档会话</option>
            </select>

            <div class="ins-sort-seg" role="group" aria-label="排序方式">
              <button
                type="button"
                class="ins-sort-seg__btn"
                :class="{ 'is-active': sortBy === 'updated' }"
                @click="sortBy = 'updated'"
              >
                最近更新
              </button>
              <button
                type="button"
                class="ins-sort-seg__btn"
                :class="{ 'is-active': sortBy === 'tokens' }"
                @click="sortBy = 'tokens'"
              >
                Token 总用量
              </button>
              <button
                type="button"
                class="ins-sort-seg__btn"
                :class="{ 'is-active': sortBy === 'context' }"
                @click="sortBy = 'context'"
              >
                当前 Context
              </button>
            </div>
          </div>

          <div class="ins-ws-strip">
            <button
              type="button"
              class="ins-ws-chip"
              :class="{ 'is-active': workspaceFilter === '__all__' }"
              @click="workspaceFilter = '__all__'"
            >
              <span>全部</span>
              <span class="ins-ws-chip__n">{{ overview.sessions.length }}</span>
            </button>
            <button
              v-for="ws in workspacePills"
              :key="ws.name"
              type="button"
              class="ins-ws-chip"
              :class="{ 'is-active': workspaceFilter === ws.name }"
              @click="workspaceFilter = workspaceFilter === ws.name ? '__all__' : ws.name"
            >
              <span>{{ ws.name }}</span>
              <span class="ins-ws-chip__n">{{ ws.count }}</span>
            </button>

            <template v-if="activeFiltersCount > 0">
              <span class="ins-ws-sep" />
              <button v-if="filterDate" type="button" class="ins-active-tag" @click="filterDate = null">
                日期 {{ filterDate }} ×
              </button>
              <button v-if="filterTool" type="button" class="ins-active-tag" @click="filterTool = null">
                工具 {{ filterTool }} ×
              </button>
              <button v-if="filterCommand" type="button" class="ins-active-tag" @click="filterCommand = null">
                命令 {{ filterCommand }} ×
              </button>
              <button v-if="filterSkill" type="button" class="ins-active-tag" @click="filterSkill = null">
                技能 {{ filterSkill }} ×
              </button>
              <button type="button" class="ins-clear-link" @click="clearFilters">清除筛选</button>
            </template>
          </div>

          <div v-if="filteredSessions.length" class="ins-session-grid">
            <article
              v-for="card in filteredSessions"
              :key="card.id"
              class="ins-scard"
              role="button"
              tabindex="0"
              @click="openSessionInInspector(card.id)"
              @keydown.enter="openSessionInInspector(card.id)"
            >
              <div class="ins-scard__top">
                <h3 class="ins-scard__title ellipsis" :title="card.title">{{ card.title }}</h3>
                <div class="ins-scard__times">
                  <span>{{ fmtRelativeTime(card.updatedAt) }}</span>
                  <span class="ins-scard__date">{{ fmtDateYmd(card.updatedAt) }}</span>
                </div>
              </div>

              <div class="ins-scard__ws-row">
                <span class="ins-scard__ws" :title="card.cwd || '默认工作区'">{{ workspaceOf(card) }}</span>
              </div>

              <div class="ins-scard__body">
                <div class="ins-mini-donut" :title="`当前上下文 ${fmtTokens(card.contextTokens)} (${card.occupancyPct}%)`">
                  <svg viewBox="0 0 64 64" class="ins-mini-donut__svg" aria-hidden="true">
                    <circle cx="32" cy="32" r="25" class="ins-mini-donut__track" />
                    <circle
                      v-for="arc in sessionDonutArcs(card.categories)"
                      :key="arc.id"
                      cx="32"
                      cy="32"
                      r="25"
                      class="ins-mini-donut__seg"
                      :stroke="arc.color"
                      :stroke-dasharray="arc.dashArray"
                      :stroke-dashoffset="arc.dashOffset"
                    />
                  </svg>
                  <div class="ins-mini-donut__center">
                    <strong>{{ fmtTokens(card.contextTokens) }}</strong>
                    <span>{{ card.occupancyPct }}%</span>
                  </div>
                </div>

                <dl class="ins-scard__stats">
                  <div>
                    <dt>轮次</dt>
                    <dd>{{ card.turns }} 轮 {{ card.steps }} 步</dd>
                  </div>
                  <div>
                    <dt>Token 总用量</dt>
                    <dd>{{ fmtTokens(card.billedTokens) }}</dd>
                  </div>
                  <div>
                    <dt>总预估费用</dt>
                    <dd>{{ fmtCny(card.estimatedCostCny ?? card.estimatedCostUsd * 7.25) }}</dd>
                  </div>
                </dl>
              </div>

              <div class="ins-scard__foot">
                <span class="ins-scard__foot-label">最后消息</span>
                <span class="ins-scard__foot-text ellipsis">{{ card.lastMessage || '（暂无消息摘要）' }}</span>
              </div>
            </article>
          </div>

          <div v-else class="ins-empty-box">
            没有匹配的会话记录。尝试切换时间范围或清除筛选条件。
          </div>
        </section>
      </div>

      <div v-else-if="contextPlugin.overviewLoading" class="ins-loading">
        正在汇总所有会话的上下文日志…
      </div>
    </div>
  </section>
</template>

<style scoped>
.ins {
  height: 100%;
  overflow-y: auto;
  background: var(--dsw-alias-bg-subtle, #f6f7f9);
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

:global(html[data-theme='dark']) .ins {
  background: var(--dsw-alias-bg-base, #111318);
}

.ins__wrap {
  max-width: 1180px;
  margin: 0 auto;
  padding: 20px 24px 48px;
}

/* Header */
.ins-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 16px;
}

.ins-head__left,
.ins-head__right {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.ins-head__title {
  margin: 0;
  font-size: 20px;
  font-weight: 600;
  letter-spacing: -0.01em;
}

.ins-pill-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 28px;
  padding: 0 10px;
  border-radius: 999px;
  border: 1px solid var(--dsw-alias-border-l2, #e5e7eb);
  background: var(--dsw-alias-bg-layer-2, #ffffff);
  color: var(--dsw-alias-label-secondary, #4b5563);
  font-size: 12px;
  cursor: pointer;
}

.ins-pill-btn:hover {
  background: var(--dsw-alias-interactive-bg-hover, #f3f4f6);
  color: var(--dsw-alias-label-primary, #111827);
}

.ins-version-pill {
  display: inline-flex;
  align-items: center;
  height: 26px;
  padding: 0 10px;
  border-radius: 999px;
  background: var(--dsw-alias-bg-layer-2, #ffffff);
  border: 1px solid var(--dsw-alias-border-l2, #e5e7eb);
  color: var(--dsw-alias-label-tertiary, #6b7280);
  font-size: 11.5px;
  font-family: var(--font-mono);
}

.ins-date-pill {
  display: inline-flex;
  align-items: center;
  height: 28px;
  padding: 0 10px;
  border-radius: 8px;
  border: 1px solid var(--dsw-alias-border-l2, #e5e7eb);
  background: var(--dsw-alias-bg-layer-2, #ffffff);
  color: var(--dsw-alias-label-secondary, #4b5563);
  font-size: 12px;
  font-family: var(--font-mono);
}

.ins-range-seg {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 2px;
  border-radius: 9px;
  background: var(--dsw-alias-bg-layer-2, #ffffff);
  border: 1px solid var(--dsw-alias-border-l2, #e5e7eb);
}

.ins-range-seg__btn {
  height: 24px;
  padding: 0 10px;
  border: 0;
  border-radius: 7px;
  background: transparent;
  color: var(--dsw-alias-label-secondary, #4b5563);
  font-size: 12px;
  cursor: pointer;
}

.ins-range-seg__btn.is-active {
  background: var(--dsw-alias-label-primary, #111827);
  color: var(--dsw-alias-bg-base, #ffffff);
  font-weight: 500;
}

.ins-error {
  padding: 10px 14px;
  border-radius: 10px;
  background: rgba(239, 68, 68, 0.1);
  color: #dc2626;
  font-size: 13px;
  margin: 0 0 14px;
}

.ins-grid {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.ins-row {
  display: grid;
  gap: 14px;
}

.ins-row--hero,
.ins-row--two {
  grid-template-columns: repeat(2, minmax(0, 1fr));
}

.ins-row--four {
  grid-template-columns: 1fr 0.95fr 1.1fr 1.1fr;
}

@media (max-width: 1040px) {
  .ins-row--hero,
  .ins-row--two {
    grid-template-columns: 1fr;
  }
  .ins-row--four {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 640px) {
  .ins-row--four {
    grid-template-columns: 1fr;
  }
}

/* Cards */
.ins-card {
  background: var(--dsw-alias-bg-layer-2, #ffffff);
  border: 1px solid var(--dsw-alias-border-l3, rgba(0, 0, 0, 0.06));
  border-radius: 14px;
  padding: 14px 16px;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.03);
  min-width: 0;
}

.ins-card__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 12px;
}

.ins-card__title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin: 0;
  font-size: 13.5px;
  font-weight: 600;
  color: var(--dsw-alias-label-primary, #111827);
}

.ins-card__meta {
  font-size: 11.5px;
  color: var(--dsw-alias-label-tertiary, #6b7280);
  white-space: nowrap;
}

.ins-code-glyph {
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--dsw-alias-label-tertiary, #6b7280);
}

/* 3x2 KPI Grid */
.ins-kpi-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
}

.ins-kpi {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
  padding: 14px 10px;
  border-radius: 14px;
  background: var(--dsw-alias-bg-layer-2, #ffffff);
  border: 1px solid var(--dsw-alias-border-l3, rgba(0, 0, 0, 0.06));
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.03);
}

.ins-kpi__label {
  font-size: 12px;
  color: var(--dsw-alias-label-tertiary, #6b7280);
  margin-bottom: 6px;
}

.ins-kpi__val {
  font-size: 22px;
  font-weight: 700;
  line-height: 1.15;
  letter-spacing: -0.02em;
  color: var(--dsw-alias-label-primary, #111827);
}

.ins-kpi__sub {
  margin-top: 6px;
  font-size: 11px;
  color: var(--dsw-alias-label-tertiary, #9ca3af);
}

/* 7-day Dual Axis Chart */
.ins-usage-card {
  display: flex;
  flex-direction: column;
}

.ins-dual-chart {
  display: grid;
  grid-template-columns: auto 1fr auto;
  gap: 8px;
  flex: 1;
  min-height: 146px;
  align-items: stretch;
}

.ins-dual-chart__axis {
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  padding: 20px 0 20px;
  font-size: 10px;
  font-family: var(--font-mono);
  color: var(--dsw-alias-label-tertiary, #9ca3af);
}

.ins-dual-chart__axis--left {
  text-align: right;
}

.ins-dual-chart__axis--right {
  text-align: left;
}

.ins-dual-chart__plot {
  position: relative;
  display: flex;
  flex-direction: column;
}

.ins-dual-chart__gridlines {
  position: absolute;
  inset: 20px 0 20px;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  pointer-events: none;
}

.ins-dual-chart__gridlines span {
  display: block;
  border-top: 1px dashed var(--dsw-alias-border-l3, rgba(0, 0, 0, 0.07));
}

.ins-dual-chart__bars {
  position: relative;
  z-index: 1;
  display: grid;
  grid-template-columns: repeat(7, minmax(0, 1fr));
  gap: 6px;
  flex: 1;
  padding-top: 20px;
}

.ins-dual-col {
  position: relative;
  display: flex;
  flex-direction: column;
  align-items: center;
  cursor: pointer;
}

.ins-dual-col__top {
  position: absolute;
  top: -17px;
  font-size: 9.5px;
  font-family: var(--font-mono);
  color: var(--dsw-alias-label-tertiary, #6b7280);
  white-space: nowrap;
}

.ins-dual-col__pair {
  flex: 1;
  display: flex;
  align-items: flex-end;
  justify-content: center;
  gap: 3px;
  width: 100%;
  min-height: 100px;
}

.ins-dual-col__bar {
  width: 11px;
  border-radius: 3px 3px 0 0;
  transition: height 220ms ease, opacity 120ms ease;
}

.ins-dual-col__bar--tok {
  background: #3b82f6;
}

.ins-dual-col__bar--cost {
  background: #34d399;
}

.ins-dual-col.is-selected .ins-dual-col__date {
  color: #3b82f6;
  font-weight: 600;
}

.ins-dual-col__date {
  margin-top: 5px;
  font-size: 10.5px;
  font-family: var(--font-mono);
  color: var(--dsw-alias-label-tertiary, #6b7280);
}

.ins-dual-chart__legend {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 14px;
  margin-top: 6px;
  font-size: 11px;
  color: var(--dsw-alias-label-tertiary, #6b7280);
}

.ins-dual-chart__legend span {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}

.ins-sq {
  width: 8px;
  height: 8px;
  border-radius: 2px;
  display: inline-block;
}

.ins-sq--tok {
  background: #3b82f6;
}

.ins-sq--cost {
  background: #34d399;
}

.ins-tooltip {
  position: absolute;
  bottom: calc(100% + 4px);
  left: 50%;
  transform: translateX(-50%);
  z-index: 20;
  background: #181b20;
  color: #ffffff;
  font-size: 11px;
  line-height: 1.45;
  padding: 6px 9px;
  border-radius: 8px;
  white-space: nowrap;
  pointer-events: none;
  box-shadow: 0 6px 20px rgba(0, 0, 0, 0.22);
}

/* Donut Cards */
.ins-donut-body {
  display: flex;
  align-items: center;
  gap: 20px;
}

@media (max-width: 560px) {
  .ins-donut-body {
    flex-direction: column;
  }
}

.ins-donut {
  position: relative;
  flex: none;
  width: 116px;
  height: 116px;
}

.ins-donut__svg {
  width: 100%;
  height: 100%;
  transform: rotate(-90deg);
}

.ins-donut__track {
  fill: none;
  stroke: var(--dsw-alias-border-l3, #eef0f4);
  stroke-width: 11;
}

.ins-donut__seg {
  fill: none;
  stroke-width: 11;
  transition: stroke-dasharray 240ms ease;
}

.ins-donut__center {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
  pointer-events: none;
}

.ins-donut__big {
  font-size: 16px;
  font-weight: 700;
  line-height: 1.2;
  color: var(--dsw-alias-label-primary, #111827);
}

.ins-donut__small {
  font-size: 11px;
  color: var(--dsw-alias-label-tertiary, #6b7280);
  margin-top: 2px;
}

.ins-donut-legend {
  flex: 1;
  min-width: 0;
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px 18px;
}

.ins-metric-item {
  min-width: 0;
}

.ins-metric-item__top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  font-size: 12px;
}

.ins-metric-item__name {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-weight: 500;
  color: var(--dsw-alias-label-primary, #111827);
  white-space: nowrap;
}

.ins-dot-sq {
  width: 8px;
  height: 8px;
  border-radius: 2px;
  flex: none;
}

.ins-metric-item__pct {
  font-weight: 600;
  font-family: var(--font-mono);
  font-size: 11.5px;
  color: var(--dsw-alias-label-primary, #111827);
}

.ins-metric-item__sub {
  margin-top: 1px;
  padding-left: 14px;
  font-size: 11px;
  font-family: var(--font-mono);
  color: var(--dsw-alias-label-tertiary, #6b7280);
}

/* Heatmap Card */
.ins-heat-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 10px;
}

.ins-heat-toolbar__hint {
  font-size: 11.5px;
  color: var(--dsw-alias-label-tertiary, #6b7280);
}

.ins-mini-seg {
  display: inline-flex;
  padding: 2px;
  border-radius: 7px;
  background: var(--dsw-alias-bg-subtle, #f3f4f6);
  gap: 2px;
}

.ins-mini-seg__btn {
  border: 0;
  background: transparent;
  color: var(--dsw-alias-label-secondary, #4b5563);
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 5px;
  cursor: pointer;
}

.ins-mini-seg__btn.is-active {
  background: var(--dsw-alias-label-primary, #111827);
  color: var(--dsw-alias-bg-base, #ffffff);
  font-weight: 500;
}

.ins-heat-grid {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.ins-heat-months {
  display: grid;
  grid-template-columns: 36px repeat(10, minmax(0, 1fr));
  gap: 3px;
  font-size: 10px;
  color: var(--dsw-alias-label-tertiary, #6b7280);
}

.ins-heat-month {
  white-space: nowrap;
}

.ins-heat-body {
  display: flex;
  gap: 4px;
}

.ins-heat-weekdays {
  width: 36px;
  flex: none;
  display: grid;
  grid-template-rows: repeat(7, 1fr);
  gap: 3px;
  font-size: 10px;
  color: var(--dsw-alias-label-tertiary, #9ca3af);
  align-items: center;
}

.ins-heat-cols {
  flex: 1;
  min-width: 0;
  display: grid;
  grid-template-columns: repeat(10, minmax(0, 1fr));
  gap: 4px;
}

.ins-heat-col {
  min-width: 0;
  display: grid;
  grid-template-rows: repeat(7, 1fr);
  gap: 4px;
}

.ins-heat-cell {
  aspect-ratio: 1;
  width: 100%;
  min-width: 0;
  min-height: 0;
  box-sizing: border-box;
  display: block;
  border: 0;
  border-radius: 3px;
  padding: 0;
  cursor: pointer;
  background: #e5e7eb;
}

.ins-heat-cell.is-future {
  background: transparent;
  cursor: default;
}

.ins-heat-cell.lvl-0,
.ins-heat-swatch.lvl-0 {
  background: #edf0f5;
}

.ins-heat-cell.lvl-1,
.ins-heat-swatch.lvl-1 {
  background: #bfdbfe;
}

.ins-heat-cell.lvl-2,
.ins-heat-swatch.lvl-2 {
  background: #93c5fd;
}

.ins-heat-cell.lvl-3,
.ins-heat-swatch.lvl-3 {
  background: #60a5fa;
}

.ins-heat-cell.lvl-4,
.ins-heat-swatch.lvl-4 {
  background: #2563eb;
}

:global(html[data-theme='dark']) .ins-heat-cell.lvl-0,
:global(html[data-theme='dark']) .ins-heat-swatch.lvl-0 {
  background: rgba(255, 255, 255, 0.08);
}

.ins-heat-cell.is-selected {
  outline: 2px solid var(--dsw-alias-label-primary, #111827);
  outline-offset: 1px;
}

.ins-heat-legend {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 4px;
  margin-top: 10px;
  font-size: 10.5px;
  color: var(--dsw-alias-label-tertiary, #6b7280);
}

.ins-heat-swatch {
  width: 10px;
  height: 10px;
  border-radius: 2px;
  display: inline-block;
}

/* Rank Cards (Skills / Tools / Commands) */
.ins-rank-card {
  display: flex;
  flex-direction: column;
}

.ins-bar-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.ins-bar-item {
  display: flex;
  flex-direction: column;
  gap: 4px;
  width: 100%;
  padding: 4px 6px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  text-align: left;
  cursor: pointer;
  transition: background-color 110ms ease;
}

.ins-bar-item:hover {
  background: var(--dsw-alias-interactive-bg-hover, rgba(0, 0, 0, 0.035));
}

.ins-bar-item.is-active {
  background: rgba(59, 130, 246, 0.1);
}

.ins-bar-item__row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12px;
}

.ins-bar-item__label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  font-family: var(--font-mono);
  color: var(--dsw-alias-label-primary, #111827);
}

.ins-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex: none;
}

.ins-bar-item__count {
  flex: none;
  font-family: var(--font-mono);
  font-size: 11.5px;
  color: var(--dsw-alias-label-secondary, #4b5563);
}

.ins-bar-item__track {
  height: 4px;
  width: 100%;
  border-radius: 999px;
  background: var(--dsw-alias-bg-subtle, #f1f3f6);
  overflow: hidden;
}

.ins-bar-item__fill {
  height: 100%;
  border-radius: 999px;
  opacity: 0.55;
}

.ins-rank-empty {
  flex: 1;
  display: grid;
  place-items: center;
  text-align: center;
  padding: 20px 12px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--dsw-alias-label-tertiary, #6b7280);
}

/* Sessions Section */
.ins-sessions {
  display: flex;
  flex-direction: column;
  gap: 10px;
  margin-top: 4px;
}

.ins-sessions__bar {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.ins-sessions__title-wrap {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.ins-sessions__title {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
}

.ins-count-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 20px;
  height: 20px;
  padding: 0 6px;
  border-radius: 999px;
  background: var(--dsw-alias-bg-layer-2, #ffffff);
  border: 1px solid var(--dsw-alias-border-l2, #e5e7eb);
  font-size: 11px;
  color: var(--dsw-alias-label-secondary, #4b5563);
}

.ins-search {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex: 1;
  min-width: 200px;
  height: 30px;
  padding: 0 10px;
  border-radius: 8px;
  border: 1px solid var(--dsw-alias-border-l2, #e5e7eb);
  background: var(--dsw-alias-bg-layer-2, #ffffff);
  color: var(--dsw-alias-label-tertiary, #9ca3af);
}

.ins-search input {
  border: 0;
  outline: 0;
  width: 100%;
  background: transparent;
  color: var(--dsw-alias-label-primary, #111827);
  font-size: 12.5px;
}

.ins-select {
  height: 30px;
  padding: 0 10px;
  border-radius: 8px;
  border: 1px solid var(--dsw-alias-border-l2, #e5e7eb);
  background: var(--dsw-alias-bg-layer-2, #ffffff);
  color: var(--dsw-alias-label-secondary, #4b5563);
  font-size: 12px;
  cursor: pointer;
}

.ins-sort-seg {
  display: inline-flex;
  padding: 2px;
  gap: 2px;
  border-radius: 8px;
  border: 1px solid var(--dsw-alias-border-l2, #e5e7eb);
  background: var(--dsw-alias-bg-layer-2, #ffffff);
}

.ins-sort-seg__btn {
  height: 24px;
  padding: 0 10px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--dsw-alias-label-secondary, #4b5563);
  font-size: 12px;
  cursor: pointer;
}

.ins-sort-seg__btn.is-active {
  background: var(--dsw-alias-label-primary, #111827);
  color: var(--dsw-alias-bg-base, #ffffff);
  font-weight: 500;
}

/* Workspace filter chips */
.ins-ws-strip {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.ins-ws-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 26px;
  padding: 0 10px;
  border-radius: 999px;
  border: 1px solid var(--dsw-alias-border-l2, #e5e7eb);
  background: var(--dsw-alias-bg-layer-2, #ffffff);
  color: var(--dsw-alias-label-secondary, #4b5563);
  font-size: 12px;
  cursor: pointer;
}

.ins-ws-chip.is-active {
  background: var(--dsw-alias-label-primary, #111827);
  border-color: var(--dsw-alias-label-primary, #111827);
  color: var(--dsw-alias-bg-base, #ffffff);
}

.ins-ws-chip__n {
  font-size: 11px;
  opacity: 0.72;
}

.ins-ws-sep {
  width: 1px;
  height: 14px;
  background: var(--dsw-alias-border-l2, #d1d5db);
  margin: 0 4px;
}

.ins-active-tag {
  height: 24px;
  padding: 0 8px;
  border-radius: 999px;
  border: 1px solid rgba(59, 130, 246, 0.35);
  background: rgba(59, 130, 246, 0.1);
  color: #2563eb;
  font-size: 11.5px;
  cursor: pointer;
}

.ins-clear-link {
  border: 0;
  background: transparent;
  color: var(--dsw-alias-label-tertiary, #6b7280);
  font-size: 11.5px;
  text-decoration: underline;
  cursor: pointer;
}

/* 3-Column Session Cards */
.ins-session-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}

@media (max-width: 980px) {
  .ins-session-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 640px) {
  .ins-session-grid {
    grid-template-columns: 1fr;
  }
}

.ins-scard {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 14px 16px;
  border-radius: 14px;
  border: 1px solid var(--dsw-alias-border-l3, rgba(0, 0, 0, 0.06));
  background: var(--dsw-alias-bg-layer-2, #ffffff);
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.03);
  cursor: pointer;
  transition: border-color 140ms ease, box-shadow 140ms ease, transform 140ms ease;
}

.ins-scard:hover {
  border-color: #3b82f6;
  box-shadow: 0 6px 18px rgba(59, 130, 246, 0.1);
  transform: translateY(-1px);
}

.ins-scard__top {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px;
}

.ins-scard__title {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--dsw-alias-label-primary, #111827);
  min-width: 0;
}

.ins-scard__times {
  flex: none;
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  font-size: 11px;
  color: var(--dsw-alias-label-tertiary, #6b7280);
  line-height: 1.3;
}

.ins-scard__date {
  font-family: var(--font-mono);
  font-size: 10.5px;
  opacity: 0.8;
}

.ins-scard__ws-row {
  display: flex;
}

.ins-scard__ws {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 8px;
  border-radius: 6px;
  background: var(--dsw-alias-bg-subtle, #f1f3f6);
  color: var(--dsw-alias-label-secondary, #4b5563);
  font-size: 11px;
  font-family: var(--font-mono);
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ins-scard__body {
  display: flex;
  align-items: center;
  gap: 14px;
}

.ins-mini-donut {
  position: relative;
  flex: none;
  width: 64px;
  height: 64px;
}

.ins-mini-donut__svg {
  width: 100%;
  height: 100%;
  transform: rotate(-90deg);
}

.ins-mini-donut__track {
  fill: none;
  stroke: var(--dsw-alias-border-l3, #eef0f4);
  stroke-width: 6.5;
}

.ins-mini-donut__seg {
  fill: none;
  stroke-width: 6.5;
}

.ins-mini-donut__center {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
}

.ins-mini-donut__center strong {
  font-size: 11px;
  font-weight: 700;
  line-height: 1.15;
  color: var(--dsw-alias-label-primary, #111827);
}

.ins-mini-donut__center span {
  font-size: 9.5px;
  color: var(--dsw-alias-label-tertiary, #6b7280);
}

.ins-scard__stats {
  flex: 1;
  min-width: 0;
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.ins-scard__stats > div {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12px;
}

.ins-scard__stats dt {
  color: var(--dsw-alias-label-tertiary, #6b7280);
}

.ins-scard__stats dd {
  margin: 0;
  font-weight: 600;
  font-family: var(--font-mono);
  color: var(--dsw-alias-label-primary, #111827);
}

.ins-scard__foot {
  display: flex;
  align-items: center;
  gap: 6px;
  padding-top: 8px;
  border-top: 1px solid var(--dsw-alias-border-l4, rgba(0, 0, 0, 0.05));
  font-size: 11.5px;
  color: var(--dsw-alias-label-tertiary, #6b7280);
}

.ins-scard__foot-label {
  flex: none;
  opacity: 0.8;
}

.ins-scard__foot-text {
  min-width: 0;
  color: var(--dsw-alias-label-secondary, #4b5563);
}

.ins-empty-box,
.ins-loading {
  padding: 40px 20px;
  text-align: center;
  border-radius: 14px;
  border: 1px dashed var(--dsw-alias-border-l2, #d1d5db);
  background: var(--dsw-alias-bg-layer-2, #ffffff);
  color: var(--dsw-alias-label-tertiary, #6b7280);
  font-size: 13px;
}

.ellipsis {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.is-spin {
  animation: ins-spin 0.9s linear infinite;
}

@keyframes ins-spin {
  to {
    transform: rotate(360deg);
  }
}
</style>
