/** Provider/model/API-key/temperature/maxTokens settings (`/api/settings`). */
import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { getSettings, putSettings } from '@/api/http'
import type { Settings } from '@/api/types'

/** Shape the settings form edits; the API key field always starts empty. */
export interface SettingsDraft {
  provider: string
  model: string
  apiKey: string
  temperature: string
  maxTokens: string
}

export const useSettingsStore = defineStore('settings', () => {
  const settings = ref<Settings>({})
  const loading = ref(false)
  const saving = ref(false)
  const error = ref<string | null>(null)
  const savedAt = ref<number | null>(null)

  const provider = computed(() => settings.value.provider ?? 'deepseek')
  const model = computed(() => settings.value.model ?? 'deepseek-chat')
  const reasoningEffort = computed(() => settings.value.reasoningEffort ?? null)
  const temperature = computed(() => settings.value.temperature ?? null)
  const maxTokens = computed(() => settings.value.maxTokens ?? null)

  /**
   * The key is write-only: the backend answers with a masked placeholder or a
   * plain `apiKeySet` flag, and the form never receives plaintext back.
   */
  const maskedKey = computed(() => {
    const apiKey = settings.value.apiKey
    if (typeof apiKey === 'string' && apiKey !== '') return apiKey
    const masked = settings.value.apiKeyMasked
    if (typeof masked === 'string' && masked !== '') return masked
    return settings.value.apiKeySet === true ? '••••••••' : ''
  })

  const hasKey = computed(() => settings.value.apiKeySet === true || maskedKey.value !== '')

  async function load(): Promise<void> {
    loading.value = true
    error.value = null
    try {
      settings.value = await getSettings()
    } catch (cause) {
      error.value = cause instanceof Error ? cause.message : String(cause)
    } finally {
      loading.value = false
    }
  }

  /** Persist one patch and adopt the server's answer as the new truth. */
  async function save(patch: Settings): Promise<boolean> {
    saving.value = true
    error.value = null
    try {
      settings.value = await putSettings(patch)
      savedAt.value = Date.now()
      return true
    } catch (cause) {
      error.value = cause instanceof Error ? cause.message : String(cause)
      return false
    } finally {
      saving.value = false
    }
  }

  return {
    settings,
    loading,
    saving,
    error,
    savedAt,
    provider,
    model,
    reasoningEffort,
    temperature,
    maxTokens,
    maskedKey,
    hasKey,
    load,
    save,
  }
})
