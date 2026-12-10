/** Provider/model/tool catalogue served by `GET /api/catalog`. */
import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { getCatalog } from '@/api/http'
import type { Catalog, LlmResolvedModelInfo, ProviderInfo, ToolInfo } from '@/api/types'

export const useCatalogStore = defineStore('catalog', () => {
  const providers = ref<ProviderInfo[]>([])
  const models = ref<LlmResolvedModelInfo[]>([])
  const tools = ref<ToolInfo[]>([])
  const loaded = ref(false)
  const loading = ref(false)
  const error = ref<string | null>(null)

  /** Models of one provider, or every model when the provider is unknown. */
  function modelsOf(provider: string | null | undefined): LlmResolvedModelInfo[] {
    if (!provider) return models.value
    const scoped = models.value.filter((entry) => entry.provider === provider)
    return scoped.length > 0 ? scoped : models.value
  }

  const defaultProvider = computed(() => providers.value[0]?.id ?? 'deepseek')
  const defaultModel = computed(() => models.value[0]?.id ?? 'deepseek-chat')

  /** Display name for one exact route, falling back to the raw model id. */
  function modelName(provider: string | null | undefined, model: string | null | undefined): string {
    if (!model) return ''
    const hit = models.value.find(
      (entry) => entry.id === model && (provider === undefined || provider === null || entry.provider === provider),
    )
    return hit?.name ?? model
  }

  async function load(force = false): Promise<void> {
    if (loading.value) return
    if (loaded.value && !force) return
    loading.value = true
    error.value = null
    try {
      const catalog: Catalog = await getCatalog()
      providers.value = catalog.providers ?? []
      models.value = catalog.models ?? []
      tools.value = catalog.tools ?? []
      loaded.value = true
    } catch (cause) {
      error.value = cause instanceof Error ? cause.message : String(cause)
    } finally {
      loading.value = false
    }
  }

  return {
    providers,
    models,
    tools,
    loaded,
    loading,
    error,
    modelsOf,
    defaultProvider,
    defaultModel,
    modelName,
    load,
  }
})
