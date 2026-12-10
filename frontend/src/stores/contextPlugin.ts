/**
 * Pinia store for the adapted `dsh-context` (v0.81.0) plugin.
 *
 * Manages plugin enabled/preferences state, cross-session overview cache,
 * per-session deep telemetry cache, and the `/context` centered modal state.
 */
import { computed, ref } from 'vue'
import { defineStore } from 'pinia'
import { usePluginHostStore } from './pluginHost'
import {
  getContextOverview,
  getContextPluginConfig,
  getSessionContextDetail,
  updateContextPluginConfig,
  type ContextOverviewPayload,
  type ContextOverviewRange,
  type ContextPluginConfig,
  type SessionContextDetailPayload,
} from '@/api/contextInsights'

export const useContextPluginStore = defineStore('contextPlugin', () => {
  const version = ref('0.81.0')
  const configLoaded = ref(false)
  const config = ref<ContextPluginConfig>({
    enabled: true,
    defaultOverviewRange: '7d',
    promptPrefix: '',
    promptSuffix: '',
  })

  const overviewRange = ref<ContextOverviewRange>('7d')
  const overview = ref<ContextOverviewPayload | null>(null)
  const overviewLoading = ref(false)
  const overviewError = ref<string | null>(null)

  const detailBySession = ref<Record<string, SessionContextDetailPayload>>({})
  const detailLoading = ref<Record<string, boolean>>({})
  const detailError = ref<Record<string, string | null>>({})

  // `/context` centered modal state
  const modalOpen = ref(false)
  const modalSessionId = ref<string | null>(null)

  const enabled = computed(() => config.value.enabled)

  async function loadConfig(force = false): Promise<ContextPluginConfig> {
    if (configLoaded.value && !force) return config.value
    try {
      const res = await getContextPluginConfig()
      version.value = res.version || '0.81.0'
      config.value = res.config
      overviewRange.value = res.config.defaultOverviewRange || '7d'
      configLoaded.value = true
    } catch {
      // Keep safe defaults if backend hasn't started yet (e.g. headless smoke test).
      configLoaded.value = true
    }
    return config.value
  }

  async function saveConfig(patch: Partial<ContextPluginConfig>): Promise<ContextPluginConfig> {
    const res = await updateContextPluginConfig(patch)
    version.value = res.version || '0.81.0'
    config.value = res.config
    if (patch.defaultOverviewRange) {
      overviewRange.value = res.config.defaultOverviewRange
    }
    if (typeof patch.enabled === 'boolean') {
      void usePluginHostStore().load(true)
    }
    return config.value
  }

  async function toggleEnabled(next?: boolean): Promise<boolean> {
    const target = typeof next === 'boolean' ? next : !config.value.enabled
    const prev = config.value.enabled
    config.value = { ...config.value, enabled: target }
    try {
      await saveConfig({ enabled: target })
      return config.value.enabled
    } catch {
      config.value = { ...config.value, enabled: prev }
      return prev
    }
  }

  async function loadOverview(range?: ContextOverviewRange): Promise<ContextOverviewPayload | null> {
    const r = range ?? overviewRange.value
    overviewRange.value = r
    overviewLoading.value = true
    overviewError.value = null
    try {
      const data = await getContextOverview(r)
      overview.value = data
      return data
    } catch (err) {
      overviewError.value = err instanceof Error ? err.message : '加载上下文洞察失败'
      return null
    } finally {
      overviewLoading.value = false
    }
  }

  async function loadSessionDetail(
    sessionId: string,
    prefetched?: SessionContextDetailPayload,
  ): Promise<SessionContextDetailPayload | null> {
    if (!sessionId) return null
    if (prefetched) {
      detailBySession.value = { ...detailBySession.value, [sessionId]: prefetched }
      detailError.value = { ...detailError.value, [sessionId]: null }
      return prefetched
    }
    detailLoading.value = { ...detailLoading.value, [sessionId]: true }
    detailError.value = { ...detailError.value, [sessionId]: null }
    try {
      const data = await getSessionContextDetail(sessionId)
      detailBySession.value = { ...detailBySession.value, [sessionId]: data }
      return data
    } catch (err) {
      detailError.value = {
        ...detailError.value,
        [sessionId]: err instanceof Error ? err.message : '加载会话上下文失败',
      }
      return null
    } finally {
      detailLoading.value = { ...detailLoading.value, [sessionId]: false }
    }
  }

  function openContextModal(sessionId: string, prefetched?: SessionContextDetailPayload): void {
    modalSessionId.value = sessionId
    modalOpen.value = true
    void loadSessionDetail(sessionId, prefetched)
  }

  function closeContextModal(): void {
    modalOpen.value = false
  }

  return {
    version,
    configLoaded,
    config,
    enabled,
    overviewRange,
    overview,
    overviewLoading,
    overviewError,
    detailBySession,
    detailLoading,
    detailError,
    modalOpen,
    modalSessionId,
    loadConfig,
    saveConfig,
    toggleEnabled,
    loadOverview,
    loadSessionDetail,
    openContextModal,
    closeContextModal,
  }
})
