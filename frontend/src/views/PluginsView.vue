<script setup lang="ts">
/** Built-in settings use the server. Only connector tab visibility is a browser preference. */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { storeToRefs } from 'pinia'
import {
  builtinConfig,
  type BuiltinConfig,
  deleteMcpServer,
  listMcpServers,
  mcpConnectionLabel,
  listSkills,
  testMcpServer,
  upsertMcpServer,
  type McpServerConfig,
  type McpTestResult,
  type McpTransport,
  type SkillRecord,
} from '@/api/phase6'
import { request } from '@/api/http'
import ConnectorPlugins from '@/components/ConnectorPlugins.vue'
import McpAccount from '@/components/McpAccount.vue'
import { useMcpStatus } from '@/utils/useMcpStatus'
import type { ContextOverviewRange, ContextPluginConfig } from '@/api/contextInsights'
import ContextIcon from '@/components/context/ContextIcon.vue'
import { useCatalogStore } from '@/stores/catalog'
import { useContextPluginStore } from '@/stores/contextPlugin'
import { usePluginHostStore } from '@/stores/pluginHost'
import { useSessionStore } from '@/stores/session'
import { useWorkspaceStore } from '@/stores/workspace'

type BuiltinPluginId = keyof BuiltinConfig
type PluginDetailId = BuiltinPluginId | 'dsh-context'
type PluginViewTab = 'installed' | 'connectors'

interface BuiltinPluginItem {
  readonly id: BuiltinPluginId
  readonly title: string
  readonly description: string
}

interface ExperimentalPluginItem {
  readonly id: string
  readonly title: string
  readonly description: string
}

const BUILTIN_PLUGINS: readonly BuiltinPluginItem[] = [
  {
    id: 'subagent',
    title: '子智能体',
    description: '设置子智能体的递归层级、数量和模型。',
  },
  {
    id: 'webSearch',
    title: '网页搜索与获取',
    description: '选择网页搜索与网页获取使用的提供方。',
  },
  {
    id: 'agentLoop',
    title: 'Agent 循环',
    description: '控制 Agent 派发工具调用的方式。',
  },
  {
    id: 'terminal',
    title: '终端',
    description: '限制每条命令最多能跑多久、最多输出多少内容。',
  },
]

const EXPERIMENTAL_PLUGINS: readonly ExperimentalPluginItem[] = [
  {
    id: 'voice-input',
    title: '语音输入',
    description: '登录 DeepSeek 账号或配置 API Key 后使用云端识别转写录音，也可以下载本地 SenseVoice 模型。',
  },
  {
    id: 'voice-tts',
    title: '语音朗读',
    description: '登录 DeepSeek 账号或配置 API Key 后，朗读助手回复。使用 DeepSeek 云端语音合成，按字符计费。',
  },
  {
    id: 'custom-market',
    title: '自定义插件索引',
    description: '在插件页添加“发现”标签页，从你添加的插件索引中浏览和安装插件。',
  },
  {
    id: 'auto-approval',
    title: '自动授权审查',
    description:
      '提供“自动审查”访问模式：每次工具调用前，由模型对照你的要求检查，获准的调用立即运行，被拒绝的调用等你审批。',
  },
  {
    id: 'pr-worktree',
    title: '变更请求与工作树',
    description:
      '在会话侧栏集中跟踪关联的代码变更请求，支持 GitHub PR 以及 GitLab MR：查看检查状态、评审意见与代码差异，并把修改建议交给智能体继续处理。也可查看本地改动，用独立工作树隔离任务。GitHub 功能需要本机安装 gh 并登录。GitLab 合并请求需要本机安装 glab 并登录。',
  },
  {
    id: 'connectors',
    title: '连接器',
    description: '显示 MCP 服务器管理和已发现技能。',
  },
]

const EXP_STORAGE_KEY = 'dsh.plugins.experimental.v1'
function loadJson<T>(key: string, fallback: T): T {
  if (typeof window === 'undefined') return fallback
  try {
    const raw = window.localStorage.getItem(key)
    if (!raw) return fallback
    return { ...fallback, ...(JSON.parse(raw) as Partial<T>) }
  } catch {
    return fallback
  }
}

function saveJson(key: string, value: unknown): void {
  if (typeof window === 'undefined') return
  try {
    window.localStorage.setItem(key, JSON.stringify(value))
  } catch {
    // ignore storage quota errors
  }
}

const router = useRouter()
const route = useRoute()
const catalogStore = useCatalogStore()
const contextPlugin = useContextPluginStore()
const pluginHost = usePluginHostStore()
const sessionStore = useSessionStore()

const externalInstalledPlugins = computed(() =>
  pluginHost.plugins.filter((p) => p.id !== 'dsh-context' && !p.connectorId),
)
const workspaceStore = useWorkspaceStore()
const { activeWorkspace } = storeToRefs(workspaceStore)

const activeDetail = ref<PluginDetailId | null>(null)
const activeTab = ref<PluginViewTab>('installed')
const infoOpen = ref(false)
const addMenuOpen = ref(false)
const openDropdown = ref<'subagentModel' | 'contextRange' | null>(null)
const loading = ref(false)
const toastText = ref<string | null>(null)

const CONTEXT_RANGE_OPTIONS: ReadonlyArray<{ id: ContextOverviewRange; label: string }> = [
  { id: 'today', label: '今天' },
  { id: '7d', label: '最近 7 天' },
  { id: '30d', label: '最近 30 天' },
  { id: 'all', label: '全部时间' },
]

const draftContextCfg = ref<ContextPluginConfig>({
  enabled: true,
  defaultOverviewRange: '7d',
  promptPrefix: '',
  promptSuffix: '',
})

const experimentalEnabled = ref<Record<string, boolean>>(
  loadJson<Record<string, boolean>>(EXP_STORAGE_KEY, {
    'voice-input': false,
    'voice-tts': false,
    'custom-market': false,
    'auto-approval': false,
    'pr-worktree': false,
    connectors: false,
  }),
)

const savedCfg = ref<BuiltinConfig | null>(null)
const draftCfg = ref<BuiltinConfig | null>(null)
const webProviders = ref<Awaited<ReturnType<typeof builtinConfig>>['webProviders']>({ search: [], fetch: [] })
const savingConfig = ref(false)
let detailRequest = 0

// Live MCP connectors & Skills (shown in 连接器 / 发现 tabs & add modal)
const mcpServers = ref<McpServerConfig[]>([])
const skills = ref<SkillRecord[]>([])
const testResults = ref<Record<string, McpTestResult>>({})
const testingId = ref<string | null>(null)

// Install third-party plugin / MCP modal
const installModalOpen = ref(false)
const installMode = ref<'package' | 'mcp'>('package')
const installSpec = ref('')
const installScope = ref('')
const installConfig = ref('')
const editing = ref('')
const draftPlugin = ref('')
const editError = ref('')
const savingPlugin = ref(false)

function parseConfig(text: string): Record<string, unknown> {
  const config = JSON.parse(text.trim() || '{}')
  if (!config || typeof config !== 'object' || Array.isArray(config)) throw Error('配置必须是 JSON 对象。')
  return config
}

async function savePlugin(id: string) {
  savingPlugin.value = true
  editError.value = ''
  try {
    const result = await request<{applied: boolean}>('/plugins/' + encodeURIComponent(id) + '/config',
      { method: 'PUT', body: { config: parseConfig(draftPlugin.value) } })
    await pluginHost.load(true)
    editing.value = ''
    showToast(result.applied ? '配置已保存' : '配置已保存，重新加载插件后生效')
  } catch (e) {
    editError.value = e instanceof Error ? e.message : '配置更新失败'
  } finally { savingPlugin.value = false }
}

const draftId = ref('')
const draftName = ref('')
const draftTransport = ref<McpTransport>('stdio')
const draftCommand = ref('')
const draftArgs = ref('')
const draftUrl = ref('')
const oauthEnabled = ref(false)
const oauthClient = ref('')
const oauthScope = ref('')
const accountSession = ref('')
const savingInstall = ref(false)
const installError = ref<string | null>(null)

const showTabs = computed(
  () => Boolean(experimentalEnabled.value.connectors),
)

const detailDirty = computed(() => {
  if (activeDetail.value === 'dsh-context') {
    return JSON.stringify(draftContextCfg.value) !== JSON.stringify(contextPlugin.config)
  }
  return JSON.stringify(draftCfg.value) !== JSON.stringify(savedCfg.value)
})

const currentDetailMeta = computed(() => {
  if (activeDetail.value === 'dsh-context') {
    return {
      id: 'dsh-context' as const,
      title: '上下文 (dsh-context)',
      description:
        '上下文洞察与管理插件：提供跨会话的上下文仪表盘、上下文浏览器、上下文动态、/context 命令，看清上下文的构成与演变。',
    }
  }
  return BUILTIN_PLUGINS.find((item) => item.id === activeDetail.value) ?? null
})

const currentContextRangeLabel = computed(
  () =>
    CONTEXT_RANGE_OPTIONS.find((o) => o.id === draftContextCfg.value.defaultOverviewRange)?.label ??
    '最近 7 天',
)

const modelOptions = computed(() => [
  { id: 'inherit', label: '与父 Agent 相同' },
  ...catalogStore.models.map(m => ({ id: m.provider + '/' + m.id, label: m.provider + ' / ' + m.id })),
])

function showToast(msg: string): void {
  toastText.value = msg
  window.setTimeout(() => {
    if (toastText.value === msg) toastText.value = null
  }, 2600)
}

function adoptConfig(response: Awaited<ReturnType<typeof builtinConfig>>): void {
  savedCfg.value = response.config
  draftCfg.value = structuredClone(response.config)
  webProviders.value = response.webProviders
}

async function openDetail(id: PluginDetailId): Promise<void> {
  if (savingConfig.value) return
  const request = ++detailRequest
  if (id === 'dsh-context') {
    draftContextCfg.value = { ...contextPlugin.config }
    activeDetail.value = id
    return
  }
  try {
    const response = await builtinConfig()
    if (request !== detailRequest) return
    adoptConfig(response)
    activeDetail.value = id
  } catch (error) {
    if (request === detailRequest) showToast(error instanceof Error ? error.message : '读取配置失败')
  }
}

function backToList(): void {
  activeDetail.value = null
  openDropdown.value = null
}

async function saveDetailConfig(): Promise<void> {
  const id = activeDetail.value
  if (!id || savingConfig.value) return
  savingConfig.value = true
  try {
    if (id === 'dsh-context') {
      await contextPlugin.saveConfig(draftContextCfg.value)
      draftContextCfg.value = { ...contextPlugin.config }
    } else if (draftCfg.value && savedCfg.value) {
      const before: Record<string, unknown> = savedCfg.value[id]
      const changes = Object.fromEntries(
        Object.entries(draftCfg.value[id]).filter(([key, value]) => before[key] !== value),
      )
      if (id === 'agentLoop' && changes.maxSteps === '') changes.maxSteps = null
      adoptConfig(await builtinConfig({ [id]: changes }))
    }
    showToast('配置已保存并生效')
  } catch (error) {
    showToast(error instanceof Error ? error.message : '配置保存失败')
  } finally {
    savingConfig.value = false
  }
}

async function toggleContextPlugin(): Promise<void> {
  const next = await contextPlugin.toggleEnabled()
  draftContextCfg.value = { ...contextPlugin.config }
  showToast(next ? '已启用 上下文 (dsh-context)' : '已停用 上下文 (dsh-context)')
}

function toggleExperimental(id: string): void {
  const next = !experimentalEnabled.value[id]
  experimentalEnabled.value = { ...experimentalEnabled.value, [id]: next }
  saveJson(EXP_STORAGE_KEY, experimentalEnabled.value)
  if (!next && ((id === 'connectors' && activeTab.value === 'connectors'))) {
    activeTab.value = 'installed'
  }
}

async function toggleExternalPlugin(pluginId: string): Promise<void> {
  const updated = await pluginHost.toggleEnabled(pluginId)
  await pluginHost.load(true)
  if (updated?.loadError) showToast(updated.loadError)
  else if (updated) {
    showToast(updated.enabled ? `已启用 ${updated.name}` : `已停用 ${updated.name}`)
  }
}

async function removeExternalPlugin(pluginId: string, name: string): Promise<void> {
  const ok = await pluginHost.uninstall(pluginId)
  if (ok) {
    if (editing.value === pluginId) editing.value = ''
    showToast(`已卸载 ${name}`)
  } else {
    await pluginHost.load(true)
    showToast('卸载失败，请检查插件状态后重试')
  }
}

async function refreshAll(): Promise<void> {
  loading.value = true
  try {
    const [mcpList, skillList] = await Promise.all([
      listMcpServers(),
      listSkills(activeWorkspace.value?.rootPath),
      catalogStore.load(true),
      pluginHost.load(true),
    ])
    mcpServers.value = mcpList
    skills.value = skillList
  } finally {
    loading.value = false
  }
}

function openInstallModal(mode: 'package' | 'mcp' = 'package'): void {
  addMenuOpen.value = false
  installMode.value = mode
  installSpec.value = ''
  installScope.value = ''
  installConfig.value = ''
  draftId.value = ''
  draftName.value = ''
  draftTransport.value = 'stdio'
  draftCommand.value = ''
  draftArgs.value = ''
  draftUrl.value = ''
  oauthEnabled.value = false
  oauthClient.value = oauthScope.value = ''
  accountSession.value = sessionStore.sessionId ?? ''
  installError.value = null
  installModalOpen.value = true
}

const currentSubagentModelLabel = computed(() => {
  const selected = draftCfg.value?.subagent.defaultModel
  return modelOptions.value.find(option => option.id === selected)?.label ?? selected
})

async function startCreatorMode(): Promise<void> {
  addMenuOpen.value = false
  sessionStore.startDraftSession({
    cwd: activeWorkspace.value?.rootPath ?? null,
    preset: 'cordis',
    prompt: '帮我创建一个新的 DSH 插件。',
  })
  await router.push('/')
}

async function submitInstall(): Promise<void> {
  installError.value = null
  if (installMode.value === 'package') {
    const spec = installSpec.value.trim()
    if (!spec) {
      installError.value = '请输入本地原生插件目录（含 dsh-plugin.json）或官方 DSH 插件目录路径（含 package.json，将自动转换）。'
      return
    }
    savingInstall.value = true
    try {
      const installed = await pluginHost.installLocal(spec, parseConfig(installConfig.value), installScope.value)
      installModalOpen.value = false
      showToast(
        installed.metadataOnly
          ? `仅导入插件信息，未执行入口：${installed.name}`
          : `已安装并加载插件：${installed.name}`,
      )
    } catch (err) {
      installError.value = err instanceof Error ? err.message : '插件安装/转换失败'
    } finally {
      savingInstall.value = false
    }
    return
  }

  const id = draftId.value.trim()
  if (!id) {
    installError.value = '请填写连接器 ID（例如 github 或 filesystem）。'
    return
  }
  const config: McpServerConfig = {
    id,
    name: draftName.value.trim() || id,
    transport: draftTransport.value,
    enabled: true,
  }
  if (draftTransport.value === 'stdio') {
    const cmd = draftCommand.value.trim()
    if (!cmd) {
      installError.value = 'stdio 连接器需要填写启动命令（例如 npx）。'
      return
    }
    config.command = cmd
    config.args = draftArgs.value
      .split(/\s+/u)
      .map((s) => s.trim())
      .filter(Boolean)
  } else {
    const url = draftUrl.value.trim()
    if (!url) {
      installError.value = 'HTTP 连接器需要填写服务 URL。'
      return
    }
    config.url = url
    if (oauthEnabled.value) {
      if (!accountSession.value) {
        installError.value = '请选择账号可用的会话。'
        return
      }
      config.sessionIds = [accountSession.value]
      config.oauth = { credentialKey: 'mcp-client/' + crypto.randomUUID(),
        clientId: oauthClient.value.trim() || undefined, scope: oauthScope.value.trim() || undefined }
    }
  }

  savingInstall.value = true
  try {
    await upsertMcpServer(config)
    installModalOpen.value = false
    experimentalEnabled.value = { ...experimentalEnabled.value, connectors: true }
    saveJson(EXP_STORAGE_KEY, experimentalEnabled.value)
    activeTab.value = 'connectors'
    await refreshAll()
    showToast(`已添加连接器 ${config.name}`)
  } catch (err) {
    installError.value = err instanceof Error ? err.message : '保存连接器失败'
  } finally {
    savingInstall.value = false
  }
}

async function handleTestMcp(id: string): Promise<void> {
  testingId.value = id
  try {
    const result = await testMcpServer(id)
    testResults.value = { ...testResults.value, [id]: result }
  } catch (err) {
    testResults.value = {
      ...testResults.value,
      [id]: { ok: false, error: err instanceof Error ? err.message : '连接失败' },
    }
  } finally {
    testingId.value = null
  }
}

async function handleDeleteMcp(id: string): Promise<void> {
  await deleteMcpServer(id)
  mcpServers.value = mcpServers.value.filter((s) => s.id !== id)
}

function onDocPointerDown(event: PointerEvent): void {
  const target = event.target as Element | null
  if (!target) return
  if (addMenuOpen.value && !target.closest('.pm-add-group')) addMenuOpen.value = false
  if (infoOpen.value && !target.closest('.pm-info-wrap')) infoOpen.value = false
  if (openDropdown.value && !target.closest('.pm-dd-wrap')) openDropdown.value = null
}

useMcpStatus(mcpServers, () => activeTab.value === 'connectors')

onMounted(async () => {
  await contextPlugin.loadConfig()
  draftContextCfg.value = { ...contextPlugin.config }
  if (route.query.plugin === 'dsh-context') {
    activeDetail.value = 'dsh-context'
  }
  void refreshAll()
  window.addEventListener('pointerdown', onDocPointerDown, true)
})

onBeforeUnmount(() => {
  window.removeEventListener('pointerdown', onDocPointerDown, true)
})
</script>

<template>
  <section class="pm-page" aria-label="插件">
    <div class="pm-scroll">
      <!-- Inline Builtin Plugin Detail View (1:1 port of original 3080 plugin config page) -->
      <div v-if="activeDetail !== null && currentDetailMeta !== null" class="pm-content">
        <button type="button" class="pm-back-btn" @click="backToList">
          <svg
            width="14"
            height="14"
            viewBox="0 0 16 16"
            fill="none"
            stroke="currentColor"
            stroke-width="1.5"
            stroke-linecap="round"
            stroke-linejoin="round"
            aria-hidden="true"
          >
            <path d="M10 3.5 5.5 8 10 12.5" />
          </svg>
          <span>插件</span>
        </button>

        <div class="pm-detail-head">
          <span class="pm-art-box pm-art-box--lg" :data-kind="activeDetail" aria-hidden="true">
            <ContextIcon v-if="activeDetail === 'dsh-context'" :size="26" />
            <svg
              v-else-if="activeDetail === 'subagent'"
              width="24"
              height="24"
              viewBox="0 0 24 24"
              fill="none"
            >
              <rect x="4" y="4" width="10" height="10" rx="2.5" fill="#4f86f7" />
              <rect x="10" y="10" width="10" height="10" rx="2.5" fill="#34b399" fill-opacity="0.9" />
            </svg>
            <svg
              v-else-if="activeDetail === 'webSearch'"
              width="24"
              height="24"
              viewBox="0 0 24 24"
              fill="none"
              stroke="#3b82f6"
              stroke-width="2"
              stroke-linecap="round"
            >
              <circle cx="10.5" cy="10.5" r="5.5" fill="#dbeafe" />
              <path d="m14.8 14.8 4.2 4.2" />
            </svg>
            <svg
              v-else-if="activeDetail === 'agentLoop'"
              width="24"
              height="24"
              viewBox="0 0 24 24"
              fill="none"
            >
              <circle cx="12" cy="12" r="8" fill="#6366f1" />
              <path d="M12 7.5 13.4 10.6 16.5 12 13.4 13.4 12 16.5 10.6 13.4 7.5 12 10.6 10.6Z" fill="#ffffff" />
            </svg>
            <svg
              v-else
              width="24"
              height="24"
              viewBox="0 0 24 24"
              fill="none"
              stroke="#3b82f6"
              stroke-width="2"
              stroke-linecap="round"
              stroke-linejoin="round"
            >
              <path d="m6 8 4 4-4 4M12 16h6" />
            </svg>
          </span>
          <h1 class="pm-detail-title">{{ currentDetailMeta.title }}</h1>
          <p class="pm-detail-desc">{{ currentDetailMeta.description }}</p>
        </div>

        <!-- dsh-context Plugin Config -->
        <template v-if="activeDetail === 'dsh-context'">
          <section class="pm-cfg-section">
            <h2>常规</h2>
            <div class="pm-cfg-row">
              <div class="pm-cfg-row-info">
                <div class="pm-cfg-row-title">启用上下文插件</div>
                <div class="pm-cfg-row-sub">
                  开启后在左侧栏提供「上下文洞察」面板、在右侧工作台提供「上下文」标签页，并启用 /context 斜杠指令。
                </div>
              </div>
              <button
                type="button"
                role="switch"
                class="pm-switch"
                :class="{ 'is-on': draftContextCfg.enabled }"
                :aria-checked="draftContextCfg.enabled"
                @click="draftContextCfg.enabled = !draftContextCfg.enabled"
              >
                <span class="pm-switch-thumb" />
              </button>
            </div>

            <div class="pm-cfg-row">
              <div class="pm-cfg-row-info">
                <div class="pm-cfg-row-title">默认洞察时间范围</div>
                <div class="pm-cfg-row-sub">打开左侧「上下文洞察」面板时默认展示的统计区间。</div>
              </div>
              <div class="pm-dd-wrap">
                <button
                  type="button"
                  class="pm-dd-trigger"
                  :aria-expanded="openDropdown === 'contextRange'"
                  @click="openDropdown = openDropdown === 'contextRange' ? null : 'contextRange'"
                >
                  <span>{{ currentContextRangeLabel }}</span>
                  <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true">
                    <path d="M4.25 6.25 8 10l3.75-3.75" stroke-linecap="round" stroke-linejoin="round" />
                  </svg>
                </button>
                <div v-if="openDropdown === 'contextRange'" class="pm-dd-menu" role="menu">
                  <button
                    v-for="opt in CONTEXT_RANGE_OPTIONS"
                    :key="opt.id"
                    type="button"
                    class="pm-dd-item"
                    :class="{ 'is-active': draftContextCfg.defaultOverviewRange === opt.id }"
                    role="menuitem"
                    @click="draftContextCfg.defaultOverviewRange = opt.id; openDropdown = null"
                  >
                    <span>{{ opt.label }}</span>
                    <span v-if="draftContextCfg.defaultOverviewRange === opt.id">✓</span>
                  </button>
                </div>
              </div>
            </div>
          </section>

          <section class="pm-cfg-section">
            <h2>系统提示词增强（可选）</h2>
            <label class="pm-cfg-field" style="margin-bottom: 14px">
              <span class="pm-cfg-label">系统提示词前缀 (promptPrefix)</span>
              <textarea
                v-model="draftContextCfg.promptPrefix"
                rows="3"
                class="pm-cfg-textarea"
                placeholder="注入在系统提示词最前方的自定义指令（留空则不注入）"
              />
            </label>
            <label class="pm-cfg-field">
              <span class="pm-cfg-label">系统提示词后缀 (promptSuffix)</span>
              <textarea
                v-model="draftContextCfg.promptSuffix"
                rows="3"
                class="pm-cfg-textarea"
                placeholder="附加在系统提示词末尾的自定义指令（留空则不注入）"
              />
            </label>
          </section>

          <section class="pm-cfg-section">
            <h2>快捷入口</h2>
            <div class="pm-cfg-row">
              <div class="pm-cfg-row-info">
                <div class="pm-cfg-row-title">跨会话上下文洞察</div>
                <div class="pm-cfg-row-sub">查看所有会话的 Token 消耗、成本、热力图与高频工具分布。</div>
              </div>
              <button type="button" class="pm-btn-outline" @click="router.push('/context-insights')">
                打开上下文洞察
              </button>
            </div>
          </section>
        </template>

        <!-- Subagent Config -->
        <template v-else-if="activeDetail === 'subagent' && draftCfg">
          <section class="pm-cfg-section">
            <h2>运行限制</h2>
            <div class="pm-cfg-grid2">
              <label class="pm-cfg-field">
                <span class="pm-cfg-label">
                  最大递归深度
                  <span class="pm-info-dot" title="允许子智能体继续派发子智能体的最大层级">i</span>
                </span>
                <input
                  v-model.number="draftCfg.subagent.maxDepth"
                  type="number"
                  min="0"
                  max="8"
                  class="pm-cfg-input"
                />
              </label>
              <label class="pm-cfg-field">
                <span class="pm-cfg-label">
                  子智能体并行数量上限
                  <span class="pm-info-dot" title="同一会话同时运行的子智能体最大数量">i</span>
                </span>
                <input
                  v-model.number="draftCfg.subagent.maxParallel"
                  type="number"
                  min="1"
                  max="32"
                  class="pm-cfg-input"
                />
              </label>
            </div>
          </section>

          <section class="pm-cfg-section">
            <h2>模型选择</h2>
            <div class="pm-cfg-row">
              <div class="pm-cfg-row-info">
                <div class="pm-cfg-row-title">子智能体默认模型</div>
                <div class="pm-cfg-row-sub">父智能体未指定模型时使用此项。</div>
              </div>
              <div class="pm-dd-wrap">
                <button
                  type="button"
                  class="pm-dd-trigger"
                  :aria-expanded="openDropdown === 'subagentModel'"
                  @click="openDropdown = openDropdown === 'subagentModel' ? null : 'subagentModel'"
                >
                  <span>{{ currentSubagentModelLabel }}</span>
                  <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true">
                    <path d="M4.25 6.25 8 10l3.75-3.75" stroke-linecap="round" stroke-linejoin="round" />
                  </svg>
                </button>
                <div v-if="openDropdown === 'subagentModel'" class="pm-dd-menu" role="menu">
                  <button
                    v-for="opt in modelOptions"
                    :key="opt.id"
                    type="button"
                    class="pm-dd-item"
                    :class="{ 'is-active': draftCfg.subagent.defaultModel === opt.id }"
                    role="menuitem"
                    @click="draftCfg.subagent.defaultModel = opt.id; openDropdown = null"
                  >
                    <span>{{ opt.label }}</span>
                    <span v-if="draftCfg.subagent.defaultModel === opt.id">✓</span>
                  </button>
                </div>
              </div>
            </div>

            <div class="pm-cfg-row">
              <div class="pm-cfg-row-info">
                <div class="pm-cfg-row-title">允许 Agent 为子智能体选择模型</div>
                <div class="pm-cfg-row-sub">关闭后，子智能体使用配置的默认模型或继承父 Agent 的模型。</div>
              </div>
              <button
                type="button"
                role="switch"
                class="pm-switch"
                :class="{ 'is-on': draftCfg.subagent.allowModelChoice }"
                :aria-checked="draftCfg.subagent.allowModelChoice"
                @click="draftCfg.subagent.allowModelChoice = !draftCfg.subagent.allowModelChoice"
              >
                <span class="pm-switch-thumb" />
              </button>
            </div>
          </section>
        </template>

        <!-- Web Search Config -->
        <template v-else-if="activeDetail === 'webSearch' && draftCfg">
          <section class="pm-cfg-section">
            <h2>提供方设置</h2>
            <div class="pm-cfg-grid2">
              <label class="pm-cfg-field">
                <span class="pm-cfg-label">网页搜索提供方</span>
                <select v-model="draftCfg.webSearch.searchProvider" class="pm-cfg-input">
                  <option v-for="opt in webProviders.search" :key="opt.id" :value="opt.id">{{ opt.label }}</option>
                </select>
              </label>
              <label class="pm-cfg-field">
                <span class="pm-cfg-label">搜索结果上限</span>
                <input v-model.number="draftCfg.webSearch.searchMaxResults" type="number" min="1" max="50" class="pm-cfg-input" />
              </label>
              <label class="pm-cfg-field">
                <span class="pm-cfg-label">网页获取提供方</span>
                <select v-model="draftCfg.webSearch.fetchProvider" class="pm-cfg-input">
                  <option v-for="opt in webProviders.fetch" :key="opt.id" :value="opt.id">{{ opt.label }}</option>
                </select>
              </label>
              <label class="pm-cfg-field">
                <span class="pm-cfg-label">网页获取超时（毫秒）</span>
                <input v-model.number="draftCfg.webSearch.fetchTimeoutMs" type="number" min="5000" max="120000" class="pm-cfg-input" />
              </label>
            </div>
          </section>
        </template>

        <!-- Agent Loop Config -->
        <template v-else-if="activeDetail === 'agentLoop' && draftCfg">
          <section class="pm-cfg-section">
            <h2>调度与步数限制</h2>
            <div class="pm-cfg-grid2">
              <label class="pm-cfg-field">
                <span class="pm-cfg-label">单轮最大推理步数</span>
                <input v-model.number="draftCfg.agentLoop.maxSteps" type="number" min="1" max="500" placeholder="留空不限步数" class="pm-cfg-input" />
              </label>
              <label class="pm-cfg-field">
                <span class="pm-cfg-label">并行工具调用上限</span>
                <input v-model.number="draftCfg.agentLoop.maxParallelTools" type="number" min="1" max="32" class="pm-cfg-input" />
              </label>
            </div>
            <div class="pm-cfg-row">
              <div class="pm-cfg-row-info">
                <div class="pm-cfg-row-title">自动上下文压缩</div>
                <div class="pm-cfg-row-sub">接近上下文窗口上限时自动摘要早期对话轮次。</div>
              </div>
              <button
                type="button"
                role="switch"
                class="pm-switch"
                :class="{ 'is-on': draftCfg.agentLoop.autoCompact }"
                :aria-checked="draftCfg.agentLoop.autoCompact"
                @click="draftCfg.agentLoop.autoCompact = !draftCfg.agentLoop.autoCompact"
              >
                <span class="pm-switch-thumb" />
              </button>
            </div>
          </section>
        </template>

        <!-- Terminal Config -->
        <template v-else-if="activeDetail === 'terminal' && draftCfg">
          <section class="pm-cfg-section">
            <h2>命令执行限制</h2>
            <div class="pm-cfg-grid2">
              <label class="pm-cfg-field">
                <span class="pm-cfg-label">默认命令超时（毫秒）</span>
                <input v-model.number="draftCfg.terminal.timeoutMs" type="number" min="1000" max="3600000" class="pm-cfg-input" />
              </label>
              <label class="pm-cfg-field">
                <span class="pm-cfg-label">单次输出最大字节数</span>
                <input v-model.number="draftCfg.terminal.maxOutputBytes" type="number" min="1024" max="1048576" class="pm-cfg-input" />
              </label>
            </div>
          </section>
        </template>

        <div class="pm-detail-foot">
          <button type="button" class="pm-save-btn" :disabled="!detailDirty || savingConfig" @click="saveDetailConfig">
            保存
          </button>
        </div>
      </div>

      <!-- Main Plugins List (1:1 port of step_111_shot_2_orig_add_plugin_menu.png) -->
      <div v-else class="pm-content">
        <header class="pm-heading">
          <div class="pm-title-col">
            <h1>插件</h1>
            <div class="pm-subtitle-row">
              <span>安装、启用和配置插件</span>
              <span class="pm-info-wrap">
                <button
                  type="button"
                  class="pm-info-btn"
                  aria-label="插件说明"
                  @click="infoOpen = !infoOpen"
                >
                  i
                </button>
                <div v-if="infoOpen" class="pm-info-pop" role="tooltip">
                  在这里配置官方插件，安装、管理和配置其他插件。
                </div>
              </span>
            </div>
          </div>

          <div class="pm-toolbar">
            <button type="button" class="pm-btn-outline" :disabled="loading" @click="refreshAll">
              <svg
                width="14"
                height="14"
                viewBox="0 0 16 16"
                fill="none"
                stroke="currentColor"
                stroke-width="1.4"
                stroke-linecap="round"
                stroke-linejoin="round"
                aria-hidden="true"
              >
                <path d="M13.5 8a5.5 5.5 0 1 1-1.35-3.6" />
                <path d="M13.5 2.75v2.75h-2.75" />
              </svg>
              <span>{{ loading ? '刷新中…' : '刷新' }}</span>
            </button>

            <span class="pm-add-group" role="group" aria-label="添加插件">
              <button type="button" class="pm-add-primary" @click="openInstallModal('package')">
                <svg
                  width="13"
                  height="13"
                  viewBox="0 0 16 16"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="1.6"
                  stroke-linecap="round"
                  aria-hidden="true"
                >
                  <path d="M8 3.25v9.5M3.25 8h9.5" />
                </svg>
                <span>添加插件</span>
              </button>
              <button
                type="button"
                class="pm-add-more"
                aria-label="选择添加插件方式"
                aria-haspopup="menu"
                :aria-expanded="addMenuOpen"
                @click="addMenuOpen = !addMenuOpen"
              >
                <svg
                  width="12"
                  height="12"
                  viewBox="0 0 16 16"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="1.5"
                  stroke-linecap="round"
                  stroke-linejoin="round"
                  aria-hidden="true"
                >
                  <path d="M4.25 6.25 8 10l3.75-3.75" />
                </svg>
              </button>

              <div v-if="addMenuOpen" class="pm-add-menu" role="menu">
                <button type="button" class="pm-add-menu-item" role="menuitem" @click="openInstallModal('package')">
                  <svg
                    width="15"
                    height="15"
                    viewBox="0 0 16 16"
                    fill="none"
                    stroke="currentColor"
                    stroke-width="1.35"
                    stroke-linecap="round"
                    stroke-linejoin="round"
                    aria-hidden="true"
                  >
                    <path d="M8 2.5v7.5M5 7.5 8 10.5l3-3M3 13h10" />
                  </svg>
                  <span class="pm-add-menu-copy">
                    <span class="pm-add-menu-title">安装第三方插件</span>
                    <span class="pm-add-menu-desc">从本地插件目录安装</span>
                  </span>
                </button>
                <button type="button" class="pm-add-menu-item" role="menuitem" @click="startCreatorMode">
                  <svg
                    width="15"
                    height="15"
                    viewBox="0 0 16 16"
                    fill="none"
                    stroke="currentColor"
                    stroke-width="1.35"
                    stroke-linecap="round"
                    stroke-linejoin="round"
                    aria-hidden="true"
                  >
                    <circle cx="8" cy="5" r="2.2" />
                    <circle cx="4.5" cy="11.5" r="2.2" />
                    <circle cx="11.5" cy="11.5" r="2.2" />
                  </svg>
                  <span class="pm-add-menu-copy">
                    <span class="pm-add-menu-title">让 Agent 创建插件</span>
                    <span class="pm-add-menu-desc">进入创造模式，制作属于你的 DSH 插件</span>
                  </span>
                </button>
              </div>
            </span>
          </div>
        </header>

        <!-- Conditional segmented tabs (only shown when Connectors or Custom Market is enabled) -->
        <div v-if="showTabs" class="pm-seg-tabs" role="tablist" aria-label="插件视图">
          <button
            type="button"
            role="tab"
            class="pm-seg-tab"
            :class="{ 'is-active': activeTab === 'installed' }"
            :aria-selected="activeTab === 'installed'"
            @click="activeTab = 'installed'"
          >
            已安装
          </button>
          <button
            v-if="experimentalEnabled.connectors"
            type="button"
            role="tab"
            class="pm-seg-tab"
            :class="{ 'is-active': activeTab === 'connectors' }"
            :aria-selected="activeTab === 'connectors'"
            @click="activeTab = 'connectors'"
          >
            连接器
          </button>
        </div>

        <!-- Default Installed View -->
        <template v-if="activeTab === 'installed'">
          <section class="pm-group">
            <h2 class="pm-group-title">已安装插件</h2>
            <ul class="pm-list">
              <li class="pm-row pm-row--installed">
                <button type="button" class="pm-row-click" @click="openDetail('dsh-context')">
                  <span class="pm-art-box" aria-hidden="true">
                    <ContextIcon :size="22" />
                  </span>
                  <span class="pm-row-body">
                    <span class="pm-row-head">
                      <span class="pm-row-title">上下文 (dsh-context)</span>
                      <span class="pm-ver-tag">v{{ contextPlugin.version }}</span>
                      <span class="pm-adapted-tag">原生适配</span>
                    </span>
                    <span class="pm-row-desc">
                      上下文洞察与管理插件：提供跨会话的上下文仪表盘、上下文浏览器、上下文动态、/context 命令，看清上下文的构成与演变。
                    </span>
                  </span>
                </button>
                <button
                  type="button"
                  role="switch"
                  class="pm-switch"
                  :class="{ 'is-on': contextPlugin.enabled }"
                  :aria-checked="contextPlugin.enabled"
                  aria-label="启用 上下文 (dsh-context)"
                  @click.stop="toggleContextPlugin"
                >
                  <span class="pm-switch-thumb" />
                </button>
              </li>

              <li v-for="ext in externalInstalledPlugins" :key="ext.id" class="pm-row pm-row--installed">
                <div class="pm-row-click" style="cursor: default">
                  <span class="pm-art-box" aria-hidden="true">
                    <svg width="20" height="20" viewBox="0 0 16 16" fill="none" stroke="#4a5699" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round">
                      <path d="M6.2 3.2a1.45 1.45 0 1 1 2.9 0h2.15a1 1 0 0 1 1 1v2.15a1.45 1.45 0 1 1 0 2.9v2.15a1 1 0 0 1-1 1H9.1a1.45 1.45 0 1 0-2.9 0H4.05a1 1 0 0 1-1-1V9.25a1.45 1.45 0 1 0 0-2.9V4.2a1 1 0 0 1 1-1H6.2Z" />
                    </svg>
                  </span>
                  <span class="pm-row-body">
                    <span class="pm-row-head">
                      <span class="pm-row-title">{{ ext.name }}</span>
                      <span class="pm-ver-tag">v{{ ext.version }}</span>
                      <span class="pm-adapted-tag">{{ ext.metadataOnly ? '仅元数据' : ext.loadError ? '异常' : !ext.enabled ? '已停用' : ext.runtime === 'cordis' ? 'Cordis 运行中' : '本地插件' }}</span>
                    </span>
                    <span v-if="ext.runtime === 'cordis'" class="pm-row-desc">
                      {{ ext.agentPreset ? '智能体预设 · ' + ext.agentPreset : '全局' }}
                      <template v-if="ext.provides?.length"> · 提供 {{ ext.provides.join('、') }}</template>
                      <template v-if="ext.requires?.length"> · 依赖 {{ ext.requires.join('、') }}</template>
                    </span>
                    <details v-if="ext.composition?.length">
                      <summary>预设组合（{{ ext.composition.length }} 项）</summary>
                      <div v-for="path in ext.composition" :key="path" class="pm-mono">{{ path }}</div>
                      <small>配置时以完整路径为键，填写这一项的完整配置。</small>
                    </details>
                    <span class="pm-row-desc">{{ ext.description || ext.directory }}</span>
                    <span v-if="ext.loadError" role="alert" class="pm-err">{{ ext.loadError }}</span>
                    <template v-if="editing === ext.id">
                      <textarea v-model="draftPlugin" rows="5" class="pm-cfg-input pm-mono" aria-label="插件配置 JSON" />
                      <span v-if="editError" class="pm-err" role="alert">{{ editError }}</span>
                      <span>
                        <button class="pm-btn-outline" :disabled="savingPlugin" @click="savePlugin(ext.id)">保存配置</button>
                        <button class="pm-btn-outline" @click="editing = ''">取消</button>
                      </span>
                    </template>
                    <span v-else-if="!ext.metadataOnly">
                      <button class="pm-btn-outline" @click="editing = ext.id; draftPlugin = JSON.stringify(ext.config, null, 2); editError = ''">配置插件</button>
                    </span>
                  </span>
                </div>
                <button
                  type="button"
                  class="pm-btn-outline"
                  style="height: 28px; padding: 0 10px; font-size: 12px"
                  @click.stop="removeExternalPlugin(ext.id, ext.name)"
                >
                  卸载
                </button>
                <button
                  type="button"
                  role="switch"
                  class="pm-switch"
                  :class="{ 'is-on': ext.enabled }"
                  :aria-checked="ext.enabled"
                  :aria-label="`启用 ${ext.name}`"
                  @click.stop="toggleExternalPlugin(ext.id)"
                >
                  <span class="pm-switch-thumb" />
                </button>
              </li>
            </ul>
          </section>

          <ConnectorPlugins />
          <section class="pm-group">
            <h2 class="pm-group-title">内置插件配置</h2>
            <ul class="pm-list">
              <li v-for="item in BUILTIN_PLUGINS" :key="item.id">
                <button type="button" class="pm-row pm-row--btn" @click="openDetail(item.id)">
                  <span class="pm-art-box" aria-hidden="true">
                    <svg v-if="item.id === 'subagent'" width="22" height="22" viewBox="0 0 24 24" fill="none">
                      <rect x="4" y="4" width="10" height="10" rx="2.5" fill="#4f86f7" />
                      <rect x="10" y="10" width="10" height="10" rx="2.5" fill="#34b399" fill-opacity="0.9" />
                    </svg>
                    <svg
                      v-else-if="item.id === 'webSearch'"
                      width="22"
                      height="22"
                      viewBox="0 0 24 24"
                      fill="none"
                      stroke="#3b82f6"
                      stroke-width="2"
                      stroke-linecap="round"
                    >
                      <circle cx="10.5" cy="10.5" r="5.5" fill="#dbeafe" />
                      <path d="m14.8 14.8 4.2 4.2" />
                    </svg>
                    <svg v-else-if="item.id === 'agentLoop'" width="22" height="22" viewBox="0 0 24 24" fill="none">
                      <circle cx="12" cy="12" r="8" fill="#6366f1" />
                      <path d="M12 7.5 13.4 10.6 16.5 12 13.4 13.4 12 16.5 10.6 13.4 7.5 12 10.6 10.6Z" fill="#ffffff" />
                    </svg>
                    <svg
                      v-else
                      width="22"
                      height="22"
                      viewBox="0 0 24 24"
                      fill="none"
                      stroke="#3b82f6"
                      stroke-width="2"
                      stroke-linecap="round"
                      stroke-linejoin="round"
                    >
                      <path d="m6 8 4 4-4 4M12 16h6" />
                    </svg>
                  </span>
                  <span class="pm-row-body">
                    <span class="pm-row-title">{{ item.title }}</span>
                    <span class="pm-row-desc">{{ item.description }}</span>
                  </span>
                </button>
              </li>
            </ul>
          </section>

          <section class="pm-group">
            <div class="pm-group-head">
              <h2 class="pm-group-title">实验性插件</h2>
              <button type="button" class="pm-more-link" @click="openInstallModal('mcp')">
                <span>更多</span>
                <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5">
                  <path d="M6 3.5 10.5 8 6 12.5" stroke-linecap="round" stroke-linejoin="round" />
                </svg>
              </button>
            </div>
            <ul class="pm-list">
              <li v-for="exp in EXPERIMENTAL_PLUGINS" :key="exp.id" class="pm-row">
                <span class="pm-art-box" aria-hidden="true">
                  <svg
                    v-if="exp.id === 'voice-input'"
                    width="20"
                    height="20"
                    viewBox="0 0 20 20"
                    fill="none"
                    stroke="#3b82f6"
                    stroke-width="1.6"
                    stroke-linecap="round"
                  >
                    <path d="M4 9v2M7 6.5v7M10 4.5v11M13 6.5v7M16 9v2" />
                  </svg>
                  <svg
                    v-else-if="exp.id === 'voice-tts'"
                    width="20"
                    height="20"
                    viewBox="0 0 20 20"
                    fill="none"
                    stroke="#3b82f6"
                    stroke-width="1.6"
                    stroke-linecap="round"
                    stroke-linejoin="round"
                  >
                    <path d="M4 8.5h3l4-3.5v10l-4-3.5H4z" fill="#3b82f6" />
                    <path d="M14 7.5a3.5 3.5 0 0 1 0 5M16 5.5a6.2 6.2 0 0 1 0 9" />
                  </svg>
                  <svg
                    v-else-if="exp.id === 'custom-market'"
                    width="20"
                    height="20"
                    viewBox="0 0 20 20"
                    fill="#3b82f6"
                  >
                    <rect x="3" y="3" width="6" height="6" rx="1.5" />
                    <rect x="11" y="3" width="6" height="6" rx="1.5" fill-opacity="0.45" />
                    <rect x="3" y="11" width="6" height="6" rx="1.5" />
                    <rect x="11" y="11" width="6" height="6" rx="1.5" />
                  </svg>
                  <svg
                    v-else-if="exp.id === 'auto-approval'"
                    width="20"
                    height="20"
                    viewBox="0 0 20 20"
                    fill="none"
                    stroke="#3b82f6"
                    stroke-width="1.6"
                    stroke-linejoin="round"
                  >
                    <path d="M10 3 16 5.5v4.8c0 3.7-2.6 6.4-6 7.7-3.4-1.3-6-4-6-7.7V5.5L10 3Z" fill="#dbeafe" />
                    <path d="m7.5 10.2 1.8 1.8 3.4-3.6" stroke-linecap="round" />
                  </svg>
                  <svg
                    v-else-if="exp.id === 'pr-worktree'"
                    width="20"
                    height="20"
                    viewBox="0 0 20 20"
                    fill="none"
                    stroke="#3b82f6"
                    stroke-width="1.6"
                    stroke-linecap="round"
                  >
                    <circle cx="6.5" cy="5.5" r="2" />
                    <circle cx="6.5" cy="14.5" r="2" />
                    <circle cx="13.5" cy="7.5" r="2" />
                    <path d="M6.5 7.5v5M13.5 9.5v.5a3.5 3.5 0 0 1-3.5 3.5h-1.5" />
                  </svg>
                  <svg
                    v-else
                    width="20"
                    height="20"
                    viewBox="0 0 20 20"
                    fill="none"
                    stroke="#3b82f6"
                    stroke-width="1.6"
                    stroke-linecap="round"
                  >
                    <path d="M8.5 11.5 11.5 8.5M7 9.5l-1.8 1.8a2.5 2.5 0 0 0 3.5 3.5L10.5 13M13 10.5l1.8-1.8a2.5 2.5 0 0 0-3.5-3.5L9.5 7" />
                  </svg>
                </span>
                <span class="pm-row-body">
                  <span class="pm-row-head">
                    <span class="pm-row-title">{{ exp.title }}</span>
                    <span class="pm-beta-tag">{{ exp.id === 'connectors' ? '实验性' : '尚未接入' }}</span>
                  </span>
                  <span class="pm-row-desc">{{ exp.description }}</span>
                </span>
                <button
                  v-if="exp.id === 'connectors'"
                  type="button"
                  role="switch"
                  class="pm-switch"
                  :class="{ 'is-on': Boolean(experimentalEnabled[exp.id]) }"
                  :aria-checked="Boolean(experimentalEnabled[exp.id])"
                  :aria-label="`启用 ${exp.title}`"
                  @click="toggleExperimental(exp.id)"
                >
                  <span class="pm-switch-thumb" />
                </button>
              </li>
            </ul>
          </section>
        </template>

        <!-- Connectors (MCP + Skills) Tab when 连接器 is toggled ON -->
        <template v-else-if="activeTab === 'connectors'">
          <section class="pm-group">
            <div class="pm-group-head">
              <h2 class="pm-group-title">外部连接器 (MCP)</h2>
              <button type="button" class="pm-more-link" @click="openInstallModal('mcp')">+ 添加 MCP 连接器</button>
            </div>
            <div v-if="mcpServers.length === 0" class="pm-empty-card">
              <span>尚未配置外部 MCP 连接器。</span>
              <button type="button" class="pm-btn-outline" @click="openInstallModal('mcp')">添加连接器</button>
            </div>
            <ul v-else class="pm-list">
              <li v-for="srv in mcpServers" :key="srv.id" class="pm-row">
                <span class="pm-row-body">
                  <span class="pm-row-head">
                    <span class="pm-row-title">{{ srv.name || srv.id }}</span>
                    <span class="pm-beta-tag">{{ srv.transport }} · {{ mcpConnectionLabel(srv) }}</span>
                  </span>
                  <span class="pm-row-desc pm-mono">
                    {{ srv.transport === 'stdio' ? `${srv.command ?? ''} ${(srv.args ?? []).join(' ')}` : srv.url }}
                  </span>
                  <McpAccount v-if="srv.oauth" :server="srv" />
                  <span v-if="testResults[srv.id] && testResults[srv.id]?.ok === (srv.status === 'connected')" class="pm-test-msg" :class="{ 'is-err': !testResults[srv.id]?.ok }">
                    {{
                      testResults[srv.id]?.ok
                        ? `连接正常 · 发现 ${testResults[srv.id]?.tools?.length ?? 0} 个工具`
                        : `连接失败：${testResults[srv.id]?.error || testResults[srv.id]?.message}`
                    }}
                  </span>
                </span>
                <div class="pm-row-actions">
                  <button
                    type="button"
                    class="pm-btn-outline"
                    :disabled="testingId === srv.id"
                    @click="handleTestMcp(srv.id)"
                  >
                    {{ testingId === srv.id ? '测试中…' : '测试' }}
                  </button>
                  <button type="button" class="pm-btn-outline is-danger" @click="handleDeleteMcp(srv.id)">
                    卸载
                  </button>
                </div>
              </li>
            </ul>
          </section>

          <section class="pm-group">
            <h2 class="pm-group-title">已发现技能 (SKILL.md)</h2>
            <div v-if="skills.length === 0" class="pm-empty-card">
              <span>当前工作区未发现 SKILL.md 技能文件。</span>
            </div>
            <ul v-else class="pm-list">
              <li v-for="sk in skills" :key="sk.name" class="pm-row">
                <span class="pm-row-body">
                  <span class="pm-row-head">
                    <span class="pm-row-title">{{ sk.name }}</span>
                    <span v-if="sk.source" class="pm-beta-tag">{{ sk.source }}</span>
                  </span>
                  <span class="pm-row-desc">{{ sk.description || sk.path }}</span>
                </span>
              </li>
            </ul>
          </section>
        </template>

      </div>
    </div>

    <div v-if="toastText" class="pm-toast" role="status">{{ toastText }}</div>

    <!-- Install Third-Party Plugin / MCP Modal -->
    <div v-if="installModalOpen" class="pm-modal-backdrop" @click.self="installModalOpen = false">
      <div class="pm-modal" role="dialog" aria-modal="true" aria-label="添加插件">
        <header class="pm-modal-head">
          <h2>添加插件</h2>
          <button type="button" class="pm-close-btn" aria-label="关闭" @click="installModalOpen = false">×</button>
        </header>
        <div class="pm-modal-body">
          <div class="pm-seg-tabs" style="margin-bottom: 4px">
            <button
              type="button"
              class="pm-seg-tab"
              :class="{ 'is-active': installMode === 'package' }"
              @click="installMode = 'package'"
            >
              第三方插件包
            </button>
            <button
              type="button"
              class="pm-seg-tab"
              :class="{ 'is-active': installMode === 'mcp' }"
              @click="installMode = 'mcp'"
            >
              MCP 连接器
            </button>
          </div>

          <template v-if="installMode === 'package'">
            <p class="pm-modal-hint">只安装可信插件。自定义预设包请选择全局，预设范围由包内清单指定。Python 入口在宿主内运行，兼容的 Cordis 入口由独立 Node 进程运行。</p>
            <label class="pm-cfg-field">
              <span class="pm-cfg-label">本地目录路径</span>
              <input
                v-model="installSpec"
                type="text"
                class="pm-cfg-input pm-mono"
                placeholder="例如 D:/plugins/my-plugin"
              />
            </label>
            <label class="pm-cfg-field">
              <span class="pm-cfg-label">安装范围（仅 Cordis 支持预设隔离）</span>
              <select v-model="installScope" class="pm-cfg-input" aria-label="插件安装范围">
                <option value="">全局</option>
                <option v-for="preset in pluginHost.agentPresets" :key="preset" :value="preset">{{ preset }}</option>
              </select>
            </label>
            <label class="pm-cfg-field">
              <span class="pm-cfg-label">初始配置 JSON（可选）</span>
              <textarea v-model="installConfig" rows="3" class="pm-cfg-input pm-mono" placeholder="{}" />
            </label>
          </template>

          <template v-else>
            <label class="pm-cfg-field">
              <span class="pm-cfg-label">连接器 ID</span>
              <input v-model="draftId" type="text" class="pm-cfg-input" placeholder="例如 github" />
            </label>
            <label class="pm-cfg-field">
              <span class="pm-cfg-label">显示名称</span>
              <input v-model="draftName" type="text" class="pm-cfg-input" placeholder="可选，默认使用 ID" />
            </label>
            <div class="pm-seg-tabs">
              <button
                type="button"
                class="pm-seg-tab"
                :class="{ 'is-active': draftTransport === 'stdio' }"
                @click="draftTransport = 'stdio'"
              >
                stdio
              </button>
              <button
                type="button"
                class="pm-seg-tab"
                :class="{ 'is-active': draftTransport === 'http' }"
                @click="draftTransport = 'http'"
              >
                HTTP
              </button>
            </div>
            <template v-if="draftTransport === 'stdio'">
              <label class="pm-cfg-field">
                <span class="pm-cfg-label">启动命令</span>
                <input v-model="draftCommand" type="text" class="pm-cfg-input pm-mono" placeholder="npx" />
              </label>
              <label class="pm-cfg-field">
                <span class="pm-cfg-label">命令参数（空格分隔）</span>
                <input
                  v-model="draftArgs"
                  type="text"
                  class="pm-cfg-input pm-mono"
                  placeholder="-y @modelcontextprotocol/server-filesystem ."
                />
              </label>
            </template>
            <label v-else class="pm-cfg-field">
              <span class="pm-cfg-label">服务 URL</span>
              <input v-model="draftUrl" type="url" class="pm-cfg-input pm-mono" placeholder="http://127.0.0.1:8080/mcp" />
            </label>
            <template v-if="draftTransport === 'http'">
              <label><input v-model="oauthEnabled" type="checkbox" /> 使用 OAuth 授权</label>
              <template v-if="oauthEnabled">
                <input v-model="oauthClient" class="pm-cfg-input" placeholder="公开客户端 ID（留空动态注册）" />
                <input v-model="oauthScope" class="pm-cfg-input" placeholder="授权范围（可选）" />
                <select v-model="accountSession" class="pm-cfg-input" aria-label="账号可用的会话">
                  <option value="" disabled>选择账号可用的会话</option>
                  <option v-for="item in sessionStore.sessions" :key="item.id" :value="item.id">{{ item.title || item.id }}</option>
                </select>
              </template>
            </template>
          </template>

          <p v-if="installError" class="pm-err" role="alert">{{ installError }}</p>
        </div>
        <footer class="pm-modal-foot">
          <button type="button" class="pm-btn-outline" @click="installModalOpen = false">取消</button>
          <button type="button" class="pm-add-primary pm-btn-round" :disabled="savingInstall" @click="submitInstall">
            {{ savingInstall ? '保存中…' : installMode === 'package' ? '安装' : '保存并启用' }}
          </button>
        </footer>
      </div>
    </div>
  </section>
</template>

<style scoped>
.pm-page {
  position: relative;
  display: flex;
  flex-direction: column;
  height: 100%;
  min-width: 0;
  min-height: 0;
  background: var(--dsw-alias-bg-base, var(--bg-base));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 14px;
  line-height: 22px;
}

.pm-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
}

.pm-content {
  width: 100%;
  max-width: 960px;
  margin: 0 auto;
  box-sizing: border-box;
  padding: 24px clamp(24px, 4vw, 48px) 48px;
}

.pm-heading {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 24px;
}

.pm-title-col h1 {
  margin: 0;
  font-size: 20px;
  line-height: 28px;
  font-weight: 500;
}

.pm-subtitle-row {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin-top: 2px;
  font-size: 13px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.pm-info-wrap {
  position: relative;
  display: inline-flex;
}

.pm-info-btn,
.pm-info-dot {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 15px;
  height: 15px;
  border-radius: 50%;
  border: 1px solid var(--dsw-alias-label-tertiary, var(--text-muted));
  background: transparent;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 10px;
  font-weight: 600;
  line-height: 1;
  cursor: pointer;
}

.pm-info-pop {
  position: absolute;
  top: calc(100% + 6px);
  left: 0;
  z-index: 30;
  width: 240px;
  padding: 8px 10px;
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  border-radius: 8px;
  background: var(--dsw-alias-bg-elevated, var(--bg-elevated));
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-size: 12px;
  line-height: 18px;
  box-shadow: var(--shadow-pop);
}

.pm-toolbar {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.pm-btn-outline {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  height: 32px;
  padding: 0 12px;
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  border-radius: 8px;
  background: var(--dsw-alias-bg-base, var(--bg-base));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
}

.pm-btn-outline:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.pm-btn-outline.is-danger {
  color: var(--danger);
}

.pm-add-group {
  position: relative;
  display: inline-flex;
  align-items: stretch;
}

.pm-add-primary,
.pm-add-more {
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

.pm-add-primary {
  gap: 6px;
  padding: 0 12px;
  border-radius: 8px 0 0 8px;
}

.pm-btn-round {
  border-radius: 8px;
}

.pm-add-more {
  width: 28px;
  padding: 0;
  border-left: 1px solid rgb(255 255 255 / 16%);
  border-radius: 0 8px 8px 0;
}

.pm-add-menu {
  position: absolute;
  top: calc(100% + 6px);
  right: 0;
  z-index: 40;
  width: 268px;
  padding: 6px;
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  border-radius: 12px;
  background: var(--dsw-alias-bg-elevated, var(--bg-elevated));
  box-shadow: var(--shadow-pop);
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.pm-add-menu-item {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  width: 100%;
  padding: 9px 10px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  text-align: left;
  cursor: pointer;
}

.pm-add-menu-item svg {
  flex: none;
  margin-top: 2px;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.pm-add-menu-item:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.pm-add-menu-copy {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.pm-add-menu-title {
  font-size: 13px;
  font-weight: 500;
  line-height: 18px;
}

.pm-add-menu-desc {
  font-size: 12px;
  line-height: 17px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.pm-seg-tabs {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  margin-bottom: 18px;
}

.pm-seg-tab {
  height: 28px;
  padding: 0 12px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 13px;
  cursor: pointer;
}

.pm-seg-tab.is-active {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-weight: 500;
}

.pm-group {
  margin-bottom: 32px;
}

.pm-group-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 10px;
}

.pm-group-title {
  margin: 0 0 10px;
  font-size: 13px;
  font-weight: 500;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.pm-group-head .pm-group-title {
  margin-bottom: 0;
}

.pm-more-link {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  border: 0;
  background: transparent;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 13px;
  cursor: pointer;
}

.pm-more-link:hover {
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.pm-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.pm-row {
  display: flex;
  align-items: center;
  gap: 14px;
  width: 100%;
  box-sizing: border-box;
  padding: 10px 8px;
  border: 0;
  border-radius: 10px;
  background: transparent;
  color: inherit;
  text-align: left;
  transition: background-color 120ms ease;
}

.pm-row--btn {
  cursor: pointer;
}

.pm-row:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.pm-art-box {
  display: inline-flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 42px;
  height: 42px;
  border-radius: 10px;
  border: 0.5px solid var(--dsw-alias-border-l3, var(--border-subtle));
  background: var(--dsw-alias-bg-base, #ffffff);
  box-shadow: 0 1px 2px rgb(0 0 0 / 3%);
}

.pm-art-box--lg {
  width: 46px;
  height: 46px;
  border-radius: 12px;
}

.pm-row-body {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-width: 0;
}

.pm-row-head {
  display: flex;
  align-items: center;
  gap: 8px;
}

.pm-row-title {
  font-size: 14px;
  font-weight: 500;
  line-height: 22px;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.pm-beta-tag {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 6px;
  border-radius: 6px;
  background: var(--accent-soft, rgb(65 118 230 / 10%));
  color: var(--dsw-alias-state-business-primary, #4176e6);
  font-size: 11px;
  font-weight: 500;
}

.pm-row-desc {
  margin-top: 2px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 13px;
  line-height: 20px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.pm-switch {
  position: relative;
  flex: none;
  width: 36px;
  height: 20px;
  padding: 2px;
  border: 0;
  border-radius: 999px;
  background: var(--dsw-alias-border-l2, #d5d9e0);
  cursor: pointer;
  transition: background-color 140ms ease;
}

.pm-switch.is-on {
  background: var(--dsw-alias-state-business-primary, #4176e6);
}

.pm-switch-thumb {
  display: block;
  width: 16px;
  height: 16px;
  border-radius: 50%;
  background: #ffffff;
  box-shadow: 0 1px 2px rgb(0 0 0 / 18%);
  transition: transform 140ms ease;
}

.pm-switch.is-on .pm-switch-thumb {
  transform: translateX(16px);
}

/* Detail Config Page (1:1 port of step_113_shot_1_orig_plugin_detail.png) */
.pm-back-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  margin-bottom: 24px;
  padding: 4px 6px 4px 0;
  border: 0;
  background: transparent;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 13px;
  cursor: pointer;
}

.pm-back-btn:hover {
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.pm-detail-head {
  margin-bottom: 28px;
}

.pm-detail-title {
  margin: 14px 0 6px;
  font-size: 20px;
  line-height: 28px;
  font-weight: 500;
}

.pm-detail-desc {
  margin: 0;
  font-size: 13px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.pm-cfg-section {
  margin-bottom: 28px;
}

.pm-cfg-section h2 {
  margin: 0 0 14px;
  font-size: 14px;
  font-weight: 500;
}

.pm-cfg-grid2 {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px 20px;
}

@media (max-width: 680px) {
  .pm-cfg-grid2 {
    grid-template-columns: minmax(0, 1fr);
  }
}

.pm-cfg-field {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.pm-cfg-label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.pm-cfg-input {
  height: 36px;
  padding: 0 12px;
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  border-radius: 10px;
  background: var(--dsw-alias-bg-base, var(--bg-base));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 13px;
  outline: none;
}

.pm-cfg-input:focus {
  border-color: var(--dsw-alias-state-business-primary, var(--accent));
}

.pm-cfg-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 20px;
  padding: 12px 0;
}

.pm-cfg-row-title {
  font-size: 14px;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.pm-cfg-row-sub {
  margin-top: 2px;
  font-size: 12px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.pm-dd-wrap {
  position: relative;
  display: inline-flex;
}

.pm-dd-trigger {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  height: 34px;
  padding: 0 12px;
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  border-radius: 8px;
  background: var(--dsw-alias-bg-base, var(--bg-base));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 13px;
  cursor: pointer;
}

.pm-dd-trigger:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.pm-dd-menu {
  position: absolute;
  top: calc(100% + 4px);
  right: 0;
  z-index: 40;
  min-width: 176px;
  padding: 4px;
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  border-radius: 10px;
  background: var(--dsw-alias-bg-elevated, var(--bg-elevated));
  box-shadow: var(--shadow-pop);
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.pm-dd-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  height: 32px;
  padding: 0 10px;
  border: 0;
  border-radius: 7px;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 13px;
  text-align: left;
  cursor: pointer;
}

.pm-dd-item:hover,
.pm-dd-item.is-active {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.pm-detail-foot {
  margin-top: 20px;
}

.pm-save-btn {
  height: 34px;
  padding: 0 18px;
  border: 0;
  border-radius: 8px;
  background: var(--dsw-alias-button-primary-bg, #181a1f);
  color: var(--dsw-alias-button-primary-text, #ffffff);
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
}

.pm-save-btn:disabled {
  background: var(--dsw-alias-border-l2, #a5a9b1);
  cursor: default;
}

.pm-empty-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 16px 18px;
  border: 0.5px dashed var(--dsw-alias-border-l2, var(--border-base));
  border-radius: 12px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 13px;
}

.pm-row-actions {
  display: inline-flex;
  gap: 6px;
  flex: none;
}

.pm-test-msg {
  margin-top: 4px;
  font-size: 12px;
  color: var(--success);
}

.pm-test-msg.is-err {
  color: var(--danger);
}

.pm-mono {
  font-family: var(--font-mono);
}

.pm-toast {
  position: fixed;
  bottom: 24px;
  left: 50%;
  transform: translateX(-50%);
  z-index: 120;
  padding: 8px 16px;
  border-radius: 10px;
  background: #181a1f;
  color: #ffffff;
  font-size: 13px;
  box-shadow: var(--shadow-pop);
}

/* Modal */
.pm-modal-backdrop {
  position: fixed;
  inset: 0;
  z-index: 90;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--bg-mask);
}

.pm-modal {
  width: min(480px, calc(100vw - 32px));
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  border-radius: 14px;
  background: var(--dsw-alias-bg-base, var(--bg-base));
  box-shadow: var(--shadow-pop);
  overflow: hidden;
}

.pm-modal-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 16px 20px;
  border-bottom: 0.5px solid var(--dsw-alias-border-l4, var(--border-subtle));
}

.pm-modal-head h2 {
  margin: 0;
  font-size: 15px;
  font-weight: 500;
}

.pm-close-btn {
  width: 28px;
  height: 28px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-size: 18px;
  cursor: pointer;
}

.pm-modal-body {
  padding: 18px 20px;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.pm-modal-hint {
  margin: 0;
  font-size: 13px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.pm-err {
  margin: 0;
  color: var(--danger);
  font-size: 12px;
}

.pm-modal-foot {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  padding: 14px 20px;
  border-top: 0.5px solid var(--dsw-alias-border-l4, var(--border-subtle));
}

.pm-row--installed {
  padding: 0 16px 0 0;
  gap: 12px;
}

.pm-row-click {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 14px 4px 14px 16px;
  border: 0;
  background: transparent;
  color: inherit;
  text-align: left;
  cursor: pointer;
}

.pm-ver-tag {
  font-size: 11px;
  font-weight: 500;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--bg-sunken, #f1f3f5);
  color: var(--text-secondary);
}

.pm-adapted-tag {
  font-size: 11px;
  font-weight: 500;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(98, 119, 186, 0.14);
  color: #4a5699;
}

.pm-cfg-textarea {
  width: 100%;
  border-radius: 9px;
  border: 1px solid var(--dsw-alias-border-l3, var(--border-subtle));
  background: var(--bg-surface);
  color: var(--text-primary);
  font-size: 13px;
  line-height: 1.5;
  padding: 9px 11px;
  resize: vertical;
  font-family: inherit;
}

.pm-cfg-textarea:focus {
  outline: none;
  border-color: #4a5699;
}
</style>
