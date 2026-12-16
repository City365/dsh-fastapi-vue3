/**
 * Frontend Dynamic Plugin Host ("万物皆可插件") for `dsh-fastapi-vue3`.
 *
 * Fetches all installed / adapted / converted plugins from `GET /api/plugins`
 * and exposes their live UI slot contributions (conversationViews, sidebarPanels,
 * slashCommands, settingsSchema, uiAssetUrl) plus runtime install/toggle/uninstall.
 */
import { computed, ref } from 'vue'
import { defineStore } from 'pinia'
import { API_BASE } from '@/api/http'

export interface PluginSettingField {
  key: string
  label: string
  description?: string
  type: 'text' | 'textarea' | 'select' | 'boolean'
  options?: Array<{ value: string; label: string }>
}

export interface PluginViewContribution {
  id: string
  label: string
  builtinComponent?: string
  uiEntry?: string
}

export interface PluginSidebarContribution {
  id: string
  label: string
  route: string
  builtinComponent?: string
}

export interface InstalledPluginRecord {
  agentPreset?: string
  requires?: string[]
  provides?: string[]
  composition?: string[]
  connectorId?: string
  runtime?: string
  runtimeStatus?: string
  metadataOnly?: boolean
  id: string
  name: string
  version: string
  author: string
  homepage: string
  description: string
  origin: 'adapted' | 'local' | 'converted' | string
  iconSvg: string
  enabled: boolean
  config: Record<string, unknown>
  directory: string | null
  loadError: string | null
  uiAssetUrl: string | null
  sidebarPanels: PluginSidebarContribution[]
  conversationViews: PluginViewContribution[]
  dockTabs: Array<{ id: string; label: string; builtinComponent?: string }>
  slashCommands: Array<{ name: string; label: string; description: string }>
  settingsSchema: PluginSettingField[]
}

export const usePluginHostStore = defineStore('pluginHost', () => {
  const plugins = ref<InstalledPluginRecord[]>([])
  const agentPresets = ref<string[]>([])
  const pluginsDir = ref<string>('')
  const loaded = ref(false)
  const loading = ref(false)

  const enabledPlugins = computed(() => plugins.value.filter((p) => p.enabled))

  /** Sidebar global panel entries contributed dynamically by enabled plugins. */
  const sidebarPanels = computed(() => {
    const out: Array<{
      id: string
      label: string
      route: string
      pluginId: string
      pluginName: string
      iconSvg: string
      builtinComponent?: string
      uiAssetUrl: string | null
    }> = []
    for (const p of enabledPlugins.value) {
      for (const panel of p.sidebarPanels ?? []) {
        const route = panel.route || `/plugin/${encodeURIComponent(p.id)}/${encodeURIComponent(panel.id)}`
        out.push({
          id: panel.id,
          label: panel.label,
          route,
          pluginId: p.id,
          pluginName: p.name,
          iconSvg: p.iconSvg || '',
          builtinComponent: panel.builtinComponent,
          uiAssetUrl: p.uiAssetUrl,
        })
      }
    }
    return out
  })

  function findSidebarPanelByRoute(path: string) {
    return sidebarPanels.value.find((panel) => panel.route === path) ?? null
  }

  function findSidebarPanelByIds(pluginId: string, panelId: string) {
    return (
      sidebarPanels.value.find((panel) => panel.pluginId === pluginId && panel.id === panelId) ??
      null
    )
  }

  /** External/converted plugin conversation views (beyond built-in `chat`/`trajectory`/`context`/`fleet`). */
  const dynamicConversationViews = computed(() => {
    const out: Array<{
      id: string
      label: string
      pluginId: string
      uiAssetUrl: string | null
    }> = []
    for (const p of enabledPlugins.value) {
      for (const v of p.conversationViews ?? []) {
        if (v.builtinComponent) continue
        out.push({
          id: v.id,
          label: v.label,
          pluginId: p.id,
          uiAssetUrl: p.uiAssetUrl,
        })
      }
    }
    return out
  })

  async function load(force = false): Promise<InstalledPluginRecord[]> {
    if (loaded.value && !force) return plugins.value
    loading.value = true
    try {
      const res = await fetch(`${API_BASE}/plugins`)
      if (res.ok) {
        const body = (await res.json()) as {
          plugins?: InstalledPluginRecord[]
          agentPresets?: string[]
          pluginsDir?: string
        }
        plugins.value = body.plugins ?? []
        if (body.agentPresets) agentPresets.value = body.agentPresets
        pluginsDir.value = body.pluginsDir ?? ''
      }
      loaded.value = true
    } catch {
      loaded.value = true
    } finally {
      loading.value = false
    }
    return plugins.value
  }

  async function reload(): Promise<InstalledPluginRecord[]> {
    loading.value = true
    try {
      const res = await fetch(`${API_BASE}/plugins/reload`, { method: 'POST' })
      if (res.ok) {
        const body = (await res.json()) as {
          plugins?: InstalledPluginRecord[]
          agentPresets?: string[]
          pluginsDir?: string
        }
        plugins.value = body.plugins ?? []
        if (body.agentPresets) agentPresets.value = body.agentPresets
        pluginsDir.value = body.pluginsDir ?? ''
      }
    } finally {
      loading.value = false
    }
    return plugins.value
  }

  async function installLocal(path: string, config: Record<string, unknown> = {}, agentPreset = ''): Promise<InstalledPluginRecord> {
    const res = await fetch(`${API_BASE}/plugins/install`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ path, config, agentPreset }),
    })
    const body = (await res.json()) as {
      plugin?: InstalledPluginRecord
      plugins?: InstalledPluginRecord[]
      error?: { message?: string }
    }
    if (!res.ok || !body.plugin) {
      throw new Error(body.error?.message || `安装失败 (HTTP ${res.status})`)
    }
    if (body.plugins) plugins.value = body.plugins
    return body.plugin
  }

  async function toggleEnabled(pluginId: string, next?: boolean): Promise<InstalledPluginRecord | null> {
    const cur = plugins.value.find((p) => p.id === pluginId)
    if (!cur) return null
    const target = typeof next === 'boolean' ? next : !cur.enabled
    const res = await fetch(`${API_BASE}/plugins/${encodeURIComponent(pluginId)}/enabled`, {
      method: 'PUT',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ enabled: target }),
    })
    if (!res.ok) return null
    const body = (await res.json()) as { plugin?: InstalledPluginRecord }
    if (body.plugin) {
      plugins.value = plugins.value.map((p) => (p.id === pluginId ? body.plugin! : p))
      return body.plugin
    }
    return null
  }

  async function uninstall(pluginId: string): Promise<boolean> {
    const res = await fetch(`${API_BASE}/plugins/${encodeURIComponent(pluginId)}`, {
      method: 'DELETE',
    })
    if (!res.ok) return false
    const body = (await res.json()) as { plugins?: InstalledPluginRecord[] }
    if (body.plugins) plugins.value = body.plugins
    return true
  }

  return {
    plugins,
    pluginsDir,
    agentPresets,
    loaded,
    loading,
    enabledPlugins,
    sidebarPanels,
    dynamicConversationViews,
    findSidebarPanelByRoute,
    findSidebarPanelByIds,
    load,
    reload,
    installLocal,
    toggleEnabled,
    uninstall,
  }
})
