<script setup lang="ts">
/**
 * Settings -> 「内置插件」 (Built-in Plugins) — 1:1 Vue 3 port matching official DSH Desktop:
 * - Title "内置插件" + subtitle "查看内置部署的插件列表"
 * - Full-width rounded search box "搜索插件"
 * - Collapsible "会话插件" ("由 Agent 预设按会话组成") with right-aligned preset dropdown
 *   ("标准模式 (默认)" / "PTC 模式" / "极简模式" / "创造模式")
 * - 2-column expandable plugin card grid: Chinese title + chevron, 2-line description,
 *   bottom monospace pill badge (`persona`, `agent-instructions`, `time-context`, `tool-bash`, ...)
 * - Collapsible "全局插件" (host-scoped core plugins) & collapsible "外部扩展与技能" (MCP + Skills)
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import {
  deleteMcpServer,
  listBuiltinPlugins,
  listMcpServers,
  mcpConnectionLabel,
  listSkills,
  testMcpServer,
  upsertMcpServer,
  type BuiltinPluginItem,
  type BuiltinPluginPreset,
  type McpServerConfig,
  type McpTestResult,
  type McpTransport,
  type SkillRecord,
} from '@/api/phase6'
import McpAccount from '@/components/McpAccount.vue'
import { useMcpStatus } from '@/utils/useMcpStatus'
import Icon from '@/components/common/Icon.vue'

const FALLBACK_PRESETS: BuiltinPluginPreset[] = [
  { id: 'standard', name: '标准模式', isDefault: true },
  { id: 'ptc', name: 'PTC 模式', isDefault: false },
  { id: 'minimal', name: '极简模式', isDefault: false },
  { id: 'creative', name: '创造模式', isDefault: false },
]

const searchQuery = ref('')
const presets = ref<BuiltinPluginPreset[]>(FALLBACK_PRESETS)
const selectedPresetId = ref<string>('standard')
const presetMenuOpen = ref(false)
const presetMenuEl = ref<HTMLElement | null>(null)

const sessionPlugins = ref<BuiltinPluginItem[]>([])
const hostPlugins = ref<BuiltinPluginItem[]>([])
const loading = ref(false)

const sessionGroupOpen = ref(true)
const hostGroupOpen = ref(true)
const extGroupOpen = ref(false)
const expandedCards = ref<Record<string, boolean>>({})

// External MCP & Skills state (kept cleanly inside collapsible section below)
const servers = ref<McpServerConfig[]>([])
const skills = ref<SkillRecord[]>([])
const testResults = ref<Record<string, McpTestResult>>({})
const testingId = ref<string | null>(null)
const errorText = ref<string | null>(null)
const addingServer = ref(false)
const form = reactive({
  id: '',
  name: '',
  transport: 'stdio' as McpTransport,
  command: '',
  argsText: '',
  url: '',
})

const activePreset = computed(
  () => presets.value.find((p) => p.id === selectedPresetId.value) ?? presets.value[0] ?? FALLBACK_PRESETS[0]!,
)

function presetDisplayName(preset: BuiltinPluginPreset): string {
  return preset.isDefault ? `${preset.name} (默认)` : preset.name
}

const normalizedQuery = computed(() => searchQuery.value.trim().toLowerCase())

function matchesPlugin(item: BuiltinPluginItem, query: string): boolean {
  if (!query) return true
  if (item.id.toLowerCase().includes(query)) return true
  if (item.name.toLowerCase().includes(query)) return true
  if (item.description.toLowerCase().includes(query)) return true
  if ((item.tools ?? []).some((t) => t.toLowerCase().includes(query))) return true
  return false
}

const visibleSessionPlugins = computed(() => {
  const pid = selectedPresetId.value
  const q = normalizedQuery.value
  return sessionPlugins.value.filter((item) => {
    if (Array.isArray(item.presets) && item.presets.length > 0 && !item.presets.includes(pid)) {
      return false
    }
    return matchesPlugin(item, q)
  })
})

const visibleHostPlugins = computed(() => {
  const q = normalizedQuery.value
  return hostPlugins.value.filter((item) => matchesPlugin(item, q))
})

function toggleCard(id: string): void {
  expandedCards.value = {
    ...expandedCards.value,
    [id]: !expandedCards.value[id],
  }
}

function selectPreset(id: string): void {
  selectedPresetId.value = id
  presetMenuOpen.value = false
}

function formatConfigEntries(config?: Record<string, unknown>): Array<{ key: string; value: string }> {
  if (!config) return []
  return Object.entries(config).map(([key, val]) => ({
    key,
    value: Array.isArray(val) ? val.join(', ') : typeof val === 'object' && val !== null ? JSON.stringify(val) : String(val),
  }))
}

async function loadAll(): Promise<void> {
  loading.value = true
  errorText.value = null
  try {
    const [builtinPayload, mcpList, skillList] = await Promise.all([
      listBuiltinPlugins().catch(() => null),
      listMcpServers().catch(() => []),
      listSkills().catch(() => []),
    ])
    if (builtinPayload) {
      if (builtinPayload.presets?.length) {
        presets.value = builtinPayload.presets
      }
      if (builtinPayload.defaultPresetId && !presets.value.some((p) => p.id === selectedPresetId.value)) {
        selectedPresetId.value = builtinPayload.defaultPresetId
      }
      sessionPlugins.value = builtinPayload.sessionPlugins ?? []
      hostPlugins.value = builtinPayload.hostPlugins ?? []
    }
    servers.value = mcpList
    skills.value = skillList
  } catch (err) {
    errorText.value = err instanceof Error ? err.message : String(err)
  } finally {
    loading.value = false
  }
}

async function addMcpServer(): Promise<void> {
  errorText.value = null
  const id = form.id.trim() || `mcp-${Date.now()}`
  const payload: McpServerConfig = {
    id,
    name: form.name.trim() || id,
    transport: form.transport,
    enabled: true,
    command: form.transport === 'stdio' ? form.command.trim() : undefined,
    args:
      form.transport === 'stdio' && form.argsText.trim()
        ? form.argsText.trim().split(/\s+/u)
        : undefined,
    url: form.transport === 'http' ? form.url.trim() : undefined,
  }
  try {
    await upsertMcpServer(payload)
    addingServer.value = false
    form.id = ''
    form.name = ''
    form.command = ''
    form.argsText = ''
    form.url = ''
    await loadAll()
  } catch (err) {
    errorText.value = err instanceof Error ? err.message : String(err)
  }
}

async function removeServer(id: string): Promise<void> {
  try {
    await deleteMcpServer(id)
    await loadAll()
  } catch (err) {
    errorText.value = err instanceof Error ? err.message : String(err)
  }
}

async function probeServer(id: string): Promise<void> {
  testingId.value = id
  try {
    const result = await testMcpServer(id)
    testResults.value = { ...testResults.value, [id]: result }
    await loadAll()
  } catch (err) {
    testResults.value = {
      ...testResults.value,
      [id]: { ok: false, error: err instanceof Error ? err.message : String(err) },
    }
  } finally {
    testingId.value = null
  }
}

function onDocPointerDown(event: PointerEvent): void {
  if (!presetMenuOpen.value) return
  const target = event.target as Node | null
  if (presetMenuEl.value && target && presetMenuEl.value.contains(target)) return
  presetMenuOpen.value = false
}

useMcpStatus(servers)

onMounted(() => {
  void loadAll()
  window.addEventListener('pointerdown', onDocPointerDown, true)
})

onBeforeUnmount(() => {
  window.removeEventListener('pointerdown', onDocPointerDown, true)
})
</script>

<template>
  <div class="bp">
    <header class="bp__head">
      <h2 class="bp__title">内置插件</h2>
      <p class="bp__intro">查看内置部署的插件列表</p>
    </header>

    <!-- Search input -->
    <div class="bp-search">
      <Icon name="search" :size="15" class="bp-search__icon" />
      <input
        v-model="searchQuery"
        type="search"
        class="bp-search__input"
        placeholder="搜索插件"
        aria-label="搜索插件"
      />
      <button
        v-if="searchQuery"
        type="button"
        class="bp-search__clear"
        aria-label="清空搜索"
        @click="searchQuery = ''"
      >
        <Icon name="x" :size="13" />
      </button>
    </div>

    <!-- Section 1: 会话插件 (Session Plugins by Agent Preset) -->
    <section class="bp-section">
      <div class="bp-section__bar">
        <button
          type="button"
          class="bp-section__toggle"
          :aria-expanded="sessionGroupOpen"
          @click="sessionGroupOpen = !sessionGroupOpen"
        >
          <Icon
            name="chevronDown"
            :size="14"
            class="bp-section__chev"
            :class="{ 'is-collapsed': !sessionGroupOpen }"
          />
          <span class="bp-section__heading">
            <span class="bp-section__title">会话插件</span>
            <span class="bp-section__sub">由 Agent 预设按会话组成</span>
          </span>
        </button>

        <!-- Preset Dropdown (e.g. 标准模式 (默认) ⌄) -->
        <div ref="presetMenuEl" class="bp-preset">
          <button
            type="button"
            class="bp-preset__trigger"
            :class="{ 'is-open': presetMenuOpen }"
            :aria-expanded="presetMenuOpen"
            aria-haspopup="listbox"
            @click="presetMenuOpen = !presetMenuOpen"
          >
            <span>{{ presetDisplayName(activePreset) }}</span>
            <Icon
              name="chevronDown"
              :size="13"
              class="bp-preset__chev"
              :class="{ 'is-open': presetMenuOpen }"
            />
          </button>

          <div v-if="presetMenuOpen" class="bp-preset__menu" role="listbox" aria-label="选择 Agent 预设">
            <button
              v-for="p in presets"
              :key="p.id"
              type="button"
              role="option"
              class="bp-preset__option"
              :class="{ 'is-active': p.id === selectedPresetId }"
              :aria-selected="p.id === selectedPresetId"
              @click="selectPreset(p.id)"
            >
              <span>{{ presetDisplayName(p) }}</span>
              <Icon v-if="p.id === selectedPresetId" name="check" :size="14" class="bp-preset__check" />
            </button>
          </div>
        </div>
      </div>

      <template v-if="sessionGroupOpen">
        <div v-if="loading && sessionPlugins.length === 0" class="bp-empty">正在读取内置插件…</div>
        <div v-else-if="visibleSessionPlugins.length === 0" class="bp-empty">没有匹配的会话插件。</div>
        <div v-else class="bp-grid">
          <article
            v-for="item in visibleSessionPlugins"
            :key="item.id"
            class="bp-card"
            :class="{ 'is-expanded': !!expandedCards[item.id] }"
          >
            <button
              type="button"
              class="bp-card__main"
              :aria-expanded="!!expandedCards[item.id]"
              @click="toggleCard(item.id)"
            >
              <div class="bp-card__head">
                <span class="bp-card__name">{{ item.name }}</span>
                <Icon
                  name="chevronDown"
                  :size="14"
                  class="bp-card__chev"
                  :class="{ 'is-open': !!expandedCards[item.id] }"
                />
              </div>
              <p class="bp-card__desc">{{ item.description }}</p>
              <div class="bp-card__foot">
                <span class="bp-card__badge">{{ item.id }}</span>
              </div>
            </button>

            <div v-if="expandedCards[item.id]" class="bp-card__detail">
              <div v-if="item.tools && item.tools.length > 0" class="bp-detail__block">
                <span class="bp-detail__label">注册工具</span>
                <div class="bp-detail__chips">
                  <span v-for="t in item.tools" :key="t" class="bp-detail__chip">{{ t }}</span>
                </div>
              </div>
              <div v-if="formatConfigEntries(item.config).length > 0" class="bp-detail__block">
                <span class="bp-detail__label">运行配置</span>
                <dl class="bp-detail__kv">
                  <div v-for="kv in formatConfigEntries(item.config)" :key="kv.key" class="bp-detail__kv-row">
                    <dt>{{ kv.key }}</dt>
                    <dd>{{ kv.value }}</dd>
                  </div>
                </dl>
              </div>
            </div>
          </article>
        </div>
      </template>
    </section>

    <!-- Section 2: 全局插件 (Host-scoped Built-in Plugins) -->
    <section class="bp-section">
      <div class="bp-section__bar">
        <button
          type="button"
          class="bp-section__toggle"
          :aria-expanded="hostGroupOpen"
          @click="hostGroupOpen = !hostGroupOpen"
        >
          <Icon
            name="chevronDown"
            :size="14"
            class="bp-section__chev"
            :class="{ 'is-collapsed': !hostGroupOpen }"
          />
          <span class="bp-section__heading">
            <span class="bp-section__title">全局插件</span>
            <span class="bp-section__sub">随宿主进程常驻的核心能力</span>
          </span>
        </button>
      </div>

      <template v-if="hostGroupOpen">
        <div v-if="visibleHostPlugins.length === 0" class="bp-empty">没有匹配的全局插件。</div>
        <div v-else class="bp-grid">
          <article
            v-for="item in visibleHostPlugins"
            :key="item.id"
            class="bp-card"
            :class="{ 'is-expanded': !!expandedCards[item.id] }"
          >
            <button
              type="button"
              class="bp-card__main"
              :aria-expanded="!!expandedCards[item.id]"
              @click="toggleCard(item.id)"
            >
              <div class="bp-card__head">
                <span class="bp-card__name">{{ item.name }}</span>
                <Icon
                  name="chevronDown"
                  :size="14"
                  class="bp-card__chev"
                  :class="{ 'is-open': !!expandedCards[item.id] }"
                />
              </div>
              <p class="bp-card__desc">{{ item.description }}</p>
              <div class="bp-card__foot">
                <span class="bp-card__badge">{{ item.id }}</span>
              </div>
            </button>

            <div v-if="expandedCards[item.id]" class="bp-card__detail">
              <div v-if="formatConfigEntries(item.config).length > 0" class="bp-detail__block">
                <span class="bp-detail__label">运行配置</span>
                <dl class="bp-detail__kv">
                  <div v-for="kv in formatConfigEntries(item.config)" :key="kv.key" class="bp-detail__kv-row">
                    <dt>{{ kv.key }}</dt>
                    <dd>{{ kv.value }}</dd>
                  </div>
                </dl>
              </div>
            </div>
          </article>
        </div>
      </template>
    </section>

    <!-- Section 3: MCP Connectors & Discovered Skills (collapsible, preserves full extension management) -->
    <section class="bp-section">
      <div class="bp-section__bar">
        <button
          type="button"
          class="bp-section__toggle"
          :aria-expanded="extGroupOpen"
          @click="extGroupOpen = !extGroupOpen"
        >
          <Icon
            name="chevronDown"
            :size="14"
            class="bp-section__chev"
            :class="{ 'is-collapsed': !extGroupOpen }"
          />
          <span class="bp-section__heading">
            <span class="bp-section__title">MCP 连接器与技能库</span>
            <span class="bp-section__sub">{{ servers.length }} 个 MCP 服务 · {{ skills.length }} 个工作区技能</span>
          </span>
        </button>
      </div>

      <div v-if="extGroupOpen" class="bp-ext">
        <div v-if="errorText" class="bp-notice-err" role="alert">{{ errorText }}</div>

        <ul v-if="servers.length > 0" class="mcp-list">
          <li v-for="srv in servers" :key="srv.id" class="mcp-row">
            <div class="mcp-row__top">
              <span class="mcp-row__name">{{ srv.name || srv.id }}</span>
              <span class="bp-card__badge">{{ srv.transport }} · {{ mcpConnectionLabel(srv) }}</span>
              <div class="mcp-row__actions">
                <button
                  type="button"
                  class="bp-btn bp-btn--sm"
                  :disabled="testingId === srv.id"
                  @click="probeServer(srv.id)"
                >
                  {{ testingId === srv.id ? '测试中…' : '测试连接' }}
                </button>
                <button type="button" class="bp-btn bp-btn--danger bp-btn--sm" @click="removeServer(srv.id)">
                  删除
                </button>
              </div>
            </div>
            <McpAccount v-if="srv.oauth" :server="srv" />
            <div class="mcp-row__ep">
              {{ srv.transport === 'http' ? srv.url : `${srv.command ?? ''} ${(srv.args ?? []).join(' ')}` }}
            </div>
            <div v-if="testResults[srv.id] && testResults[srv.id]?.ok === (srv.status === 'connected')" class="mcp-row__probe">
              <span v-if="testResults[srv.id]?.ok" class="probe-ok">
                连接成功 · {{ testResults[srv.id]?.latencyMs ?? 0 }}ms · {{ testResults[srv.id]?.tools?.length ?? 0 }} 个工具
              </span>
              <span v-else class="probe-err">连接失败：{{ testResults[srv.id]?.error }}</span>
            </div>
          </li>
        </ul>

        <div v-if="addingServer" class="mcp-editor">
          <div class="mcp-editor__grid">
            <label class="mcp-field">
              <span>服务器 ID</span>
              <input v-model="form.id" placeholder="例如 filesystem / github" />
            </label>
            <label class="mcp-field">
              <span>显示名称</span>
              <input v-model="form.name" placeholder="GitHub MCP" />
            </label>
            <label class="mcp-field">
              <span>传输方式</span>
              <select v-model="form.transport">
                <option value="stdio">stdio 本地子进程</option>
                <option value="http">HTTP JSON-RPC 端点</option>
              </select>
            </label>
            <label v-if="form.transport === 'stdio'" class="mcp-field">
              <span>启动命令</span>
              <input v-model="form.command" placeholder="npx / uvx / python" />
            </label>
            <label v-else class="mcp-field">
              <span>服务 URL</span>
              <input v-model="form.url" placeholder="http://127.0.0.1:8080/mcp" />
            </label>
          </div>
          <label v-if="form.transport === 'stdio'" class="mcp-field">
            <span>命令参数（空格分隔）</span>
            <input v-model="form.argsText" placeholder="-y @modelcontextprotocol/server-filesystem ." />
          </label>
          <div class="mcp-editor__actions">
            <button type="button" class="bp-btn" @click="addingServer = false">取消</button>
            <button type="button" class="bp-btn bp-btn--primary" @click="addMcpServer">保存连接器</button>
          </div>
        </div>
        <button v-else type="button" class="mcp-add-btn" @click="addingServer = true">
          <Icon name="plus" :size="14" />
          <span>添加 MCP 服务器</span>
        </button>

        <div v-if="skills.length > 0" class="skills-list">
          <div v-for="sk in skills" :key="sk.name" class="skill-chip-row">
            <span class="skill-chip-row__name">{{ sk.name }}</span>
            <span class="skill-chip-row__desc ellipsis">{{ sk.description || sk.path }}</span>
          </div>
        </div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.bp {
  display: flex;
  flex-direction: column;
  gap: 18px;
  width: 100%;
  min-width: 0;
  padding: 2px 0 12px;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-family: var(--dsw-font-family, var(--font-ui));
}

.bp__head {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.bp__title {
  margin: 0;
  font-size: 18px;
  line-height: 26px;
  font-weight: 600;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.bp__intro {
  margin: 0;
  font-size: 13px;
  line-height: 20px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

/* Full-width rounded search box matching official screenshot */
.bp-search {
  position: relative;
  display: flex;
  align-items: center;
  height: 38px;
  padding: 0 12px;
  border-radius: var(--dsw-radius-md, 12px);
  border: 0.5px solid var(--dsw-alias-border-l3, var(--border-base));
  background: var(--dsw-specific-input-major, var(--bg-base));
  gap: 8px;
  transition: border-color 120ms ease;
}

.bp-search:focus-within {
  border-color: var(--dsw-alias-border-l4, var(--border-strong));
}

.bp-search__icon {
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  flex: none;
}

.bp-search__input {
  flex: 1;
  min-width: 0;
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-family: inherit;
  font-size: 13.5px;
  outline: none;
}

.bp-search__input::placeholder {
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.bp-search__clear {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  border: none;
  border-radius: 6px;
  background: transparent;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  cursor: pointer;
}

.bp-search__clear:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

/* Collapsible group header + preset dropdown */
.bp-section {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
}

.bp-section__bar {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.bp-section__toggle {
  display: inline-flex;
  align-items: flex-start;
  gap: 8px;
  padding: 2px 4px 2px 0;
  border: none;
  background: transparent;
  color: inherit;
  text-align: left;
  cursor: pointer;
}

.bp-section__chev {
  margin-top: 3px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  transition: transform 140ms ease;
}

.bp-section__chev.is-collapsed {
  transform: rotate(-90deg);
}

.bp-section__heading {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.bp-section__title {
  font-size: 14px;
  line-height: 20px;
  font-weight: 500;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.bp-section__sub {
  font-size: 12px;
  line-height: 18px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

/* Preset dropdown button + floating menu */
.bp-preset {
  position: relative;
  flex: none;
}

.bp-preset__trigger {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  height: 34px;
  padding: 0 12px;
  border-radius: var(--dsw-radius-md, 10px);
  border: 0.5px solid var(--dsw-alias-border-l3, var(--border-base));
  background: var(--dsw-specific-input-major, var(--bg-base));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-family: inherit;
  font-size: 13px;
  font-weight: 400;
  cursor: pointer;
  transition: background-color 120ms ease, border-color 120ms ease;
}

.bp-preset__trigger:hover,
.bp-preset__trigger.is-open {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.bp-preset__chev {
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  transition: transform 140ms ease;
}

.bp-preset__chev.is-open {
  transform: rotate(180deg);
}

.bp-preset__menu {
  position: absolute;
  top: calc(100% + 6px);
  right: 0;
  z-index: 40;
  min-width: 196px;
  padding: 6px;
  border-radius: var(--dsw-radius-lg, 14px);
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  background: var(--dsw-alias-bg-layer-2, var(--bg-elevated));
  box-shadow: var(--dsw-elevation-panel, var(--shadow-pop));
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.bp-preset__option {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  height: 34px;
  padding: 0 10px;
  border: none;
  border-radius: 8px;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-family: inherit;
  font-size: 13px;
  text-align: left;
  cursor: pointer;
}

.bp-preset__option:hover,
.bp-preset__option.is-active {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.bp-preset__check {
  color: var(--dsw-alias-label-primary, var(--text-primary));
  flex: none;
}

/* 2-column Built-in Plugin Card Grid (1:1 screenshot) */
.bp-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
  align-items: start;
}

@media (max-width: 580px) {
  .bp-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}

.bp-card {
  display: flex;
  flex-direction: column;
  border-radius: var(--dsw-radius-lg, 14px);
  border: 0.5px solid var(--dsw-alias-settings-card-stroke, var(--border-base));
  background: var(--dsw-alias-settings-card-fill, var(--bg-base));
  overflow: hidden;
  transition: border-color 140ms ease, background-color 140ms ease;
}

.bp-card:hover {
  border-color: var(--dsw-alias-border-l3, var(--border-strong));
}

.bp-card__main {
  display: flex;
  flex-direction: column;
  gap: 6px;
  width: 100%;
  padding: 14px 16px;
  border: none;
  background: transparent;
  color: inherit;
  text-align: left;
  cursor: pointer;
  font-family: inherit;
}

.bp-card__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.bp-card__name {
  font-size: 14px;
  line-height: 20px;
  font-weight: 500;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.bp-card__chev {
  flex: none;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  transition: transform 140ms ease;
}

.bp-card__chev.is-open {
  transform: rotate(180deg);
}

.bp-card__desc {
  margin: 0;
  font-size: 12.5px;
  line-height: 19px;
  min-height: 38px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  overflow: hidden;
}

.bp-card.is-expanded .bp-card__desc {
  -webkit-line-clamp: unset;
  min-height: 0;
}

.bp-card__foot {
  display: flex;
  align-items: center;
  gap: 6px;
  padding-top: 4px;
}

.bp-card__badge {
  display: inline-flex;
  align-items: center;
  padding: 2px 7px;
  border-radius: 6px;
  background: var(--dsw-alias-bg-module-platform, var(--bg-panel));
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 11.5px;
  line-height: 16px;
}

.bp-card__detail {
  padding: 10px 16px 14px;
  border-top: 0.5px solid var(--dsw-alias-border-l2, var(--border-subtle));
  background: var(--dsw-alias-bg-module-platform, var(--bg-panel));
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.bp-detail__block {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.bp-detail__label {
  font-size: 11.5px;
  font-weight: 500;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.bp-detail__chips {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}

.bp-detail__chip {
  padding: 2px 6px;
  border-radius: 5px;
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  background: var(--dsw-alias-bg-layer-2, var(--bg-base));
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 11px;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.bp-detail__kv {
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.bp-detail__kv-row {
  display: flex;
  justify-content: space-between;
  gap: 10px;
  font-size: 11.5px;
}

.bp-detail__kv-row dt {
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-family: var(--ds-font-family-code, var(--font-mono));
}

.bp-detail__kv-row dd {
  margin: 0;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-family: var(--ds-font-family-code, var(--font-mono));
  text-align: right;
  word-break: break-all;
}

.bp-empty {
  padding: 18px 16px;
  border-radius: var(--dsw-radius-lg, 14px);
  border: 0.5px dashed var(--dsw-alias-border-l3, var(--border-base));
  text-align: center;
  font-size: 13px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

/* External MCP & Skills section */
.bp-ext {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.bp-notice-err {
  padding: 8px 12px;
  border-radius: 10px;
  background: var(--danger-soft, rgb(239 68 68 / 12%));
  color: var(--danger, #dc2626);
  font-size: 12.5px;
}

.mcp-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.mcp-row {
  padding: 12px 14px;
  border-radius: 14px;
  border: 0.5px solid var(--dsw-alias-settings-card-stroke, var(--border-base));
  background: var(--dsw-alias-settings-card-fill, var(--bg-base));
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.mcp-row__top {
  display: flex;
  align-items: center;
  gap: 8px;
}

.mcp-row__name {
  font-size: 13.5px;
  font-weight: 500;
}

.mcp-row__actions {
  margin-left: auto;
  display: inline-flex;
  gap: 6px;
}

.mcp-row__ep {
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 11.5px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  overflow-wrap: anywhere;
}

.mcp-row__probe {
  font-size: 12px;
}

.probe-ok {
  color: var(--dsw-alias-state-success-primary, var(--success));
}

.probe-err {
  color: var(--dsw-alias-state-error-primary, var(--danger));
}

.mcp-editor {
  padding: 14px;
  border-radius: 14px;
  background: var(--dsw-alias-bg-module-platform, var(--bg-panel));
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.mcp-editor__grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}

.mcp-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 12px;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.mcp-field input,
.mcp-field select {
  height: 34px;
  padding: 0 10px;
  border-radius: 10px;
  border: 0.5px solid var(--dsw-alias-border-l3, var(--border-base));
  background: var(--dsw-specific-input-major, var(--bg-base));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-family: inherit;
  font-size: 13px;
}

.mcp-editor__actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}

.mcp-add-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  height: 38px;
  border-radius: 12px;
  border: 1px dashed var(--dsw-alias-border-l3, var(--border-base));
  background: transparent;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-family: inherit;
  font-size: 13px;
  cursor: pointer;
}

.mcp-add-btn:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.bp-btn {
  height: 32px;
  padding: 0 12px;
  border-radius: 8px;
  border: 0.5px solid var(--dsw-alias-border-l3, var(--border-base));
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-family: inherit;
  font-size: 12.5px;
  cursor: pointer;
}

.bp-btn--sm {
  height: 26px;
  padding: 0 8px;
  font-size: 12px;
}

.bp-btn--primary {
  border-color: transparent;
  background: var(--dsw-alias-button-primary-fill, #0f1115);
  color: #ffffff;
}

.bp-btn--danger {
  border-color: transparent;
  color: var(--dsw-alias-state-error-primary, var(--danger));
}

.skills-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding-top: 4px;
}

.skill-chip-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 12px;
  border-radius: 10px;
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-subtle));
  font-size: 12.5px;
}

.skill-chip-row__name {
  font-weight: 500;
  flex: none;
}

.skill-chip-row__desc {
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  min-width: 0;
}
</style>
