/**
 * User UI preferences store — persisted under `localStorage['dsh.preferences.v1']`.
 *
 * Mirrors DeepSeek Harness client preferences for work-details density,
 * raw system-message visibility, interface language, auto-scroll, and
 * Enter-to-send composer behavior.
 */
import { defineStore } from 'pinia'
import { ref, watch } from 'vue'

export const PREFERENCES_STORAGE_KEY = 'dsh.preferences.v1'

export type WorkDetailsMode = 'compact' | 'standard' | 'detailed' | 'verbose'
export type UiLanguage = 'zh' | 'en'

export interface UserPreferences {
  workDetailsMode: WorkDetailsMode
  showSystemMessages: boolean
  language: UiLanguage
  autoScroll: boolean
  sendOnEnter: boolean
}

const VALID_WORK_DETAILS_MODES = new Set<WorkDetailsMode>([
  'compact',
  'standard',
  'detailed',
  'verbose',
])

const VALID_LANGUAGES = new Set<UiLanguage>(['zh', 'en'])

const DEFAULTS: Readonly<UserPreferences> = {
  workDetailsMode: 'standard',
  showSystemMessages: false,
  language: 'zh',
  autoScroll: true,
  sendOnEnter: true,
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function readPersistedPreferences(): UserPreferences {
  if (typeof window === 'undefined') return { ...DEFAULTS }
  let raw: string | null = null
  try {
    raw = window.localStorage.getItem(PREFERENCES_STORAGE_KEY)
  } catch {
    return { ...DEFAULTS }
  }
  if (!raw) return { ...DEFAULTS }

  try {
    const parsed: unknown = JSON.parse(raw)
    if (!isRecord(parsed)) return { ...DEFAULTS }

    const workDetailsMode =
      typeof parsed.workDetailsMode === 'string' &&
      VALID_WORK_DETAILS_MODES.has(parsed.workDetailsMode as WorkDetailsMode)
        ? (parsed.workDetailsMode as WorkDetailsMode)
        : DEFAULTS.workDetailsMode

    const showSystemMessages =
      typeof parsed.showSystemMessages === 'boolean'
        ? parsed.showSystemMessages
        : DEFAULTS.showSystemMessages

    const language =
      typeof parsed.language === 'string' && VALID_LANGUAGES.has(parsed.language as UiLanguage)
        ? (parsed.language as UiLanguage)
        : DEFAULTS.language

    const autoScroll =
      typeof parsed.autoScroll === 'boolean' ? parsed.autoScroll : DEFAULTS.autoScroll

    const sendOnEnter =
      typeof parsed.sendOnEnter === 'boolean' ? parsed.sendOnEnter : DEFAULTS.sendOnEnter

    return {
      workDetailsMode,
      showSystemMessages,
      language,
      autoScroll,
      sendOnEnter,
    }
  } catch {
    return { ...DEFAULTS }
  }
}

function writePersistedPreferences(prefs: UserPreferences): void {
  if (typeof window === 'undefined') return
  try {
    window.localStorage.setItem(PREFERENCES_STORAGE_KEY, JSON.stringify(prefs))
  } catch {
    // Best-effort persistence when storage quota or privacy mode blocks writes.
  }
}

export const usePreferencesStore = defineStore('preferences', () => {
  const initial = readPersistedPreferences()

  const workDetailsMode = ref<WorkDetailsMode>(initial.workDetailsMode)
  const showSystemMessages = ref<boolean>(initial.showSystemMessages)
  const language = ref<UiLanguage>(initial.language)
  const autoScroll = ref<boolean>(initial.autoScroll)
  const sendOnEnter = ref<boolean>(initial.sendOnEnter)

  function persist(): void {
    writePersistedPreferences({
      workDetailsMode: workDetailsMode.value,
      showSystemMessages: showSystemMessages.value,
      language: language.value,
      autoScroll: autoScroll.value,
      sendOnEnter: sendOnEnter.value,
    })
  }

  watch(
    [workDetailsMode, showSystemMessages, language, autoScroll, sendOnEnter],
    () => {
      persist()
    },
    { flush: 'sync' },
  )

  function setWorkDetailsMode(mode: WorkDetailsMode): void {
    if (!VALID_WORK_DETAILS_MODES.has(mode)) return
    workDetailsMode.value = mode
    persist()
  }

  function setShowSystemMessages(value: boolean): void {
    showSystemMessages.value = value
    persist()
  }

  function toggleShowSystemMessages(): void {
    setShowSystemMessages(!showSystemMessages.value)
  }

  function setLanguage(next: UiLanguage): void {
    if (!VALID_LANGUAGES.has(next)) return
    language.value = next
    persist()
  }

  function setAutoScroll(value: boolean): void {
    autoScroll.value = value
    persist()
  }

  function toggleAutoScroll(): void {
    setAutoScroll(!autoScroll.value)
  }

  function setSendOnEnter(value: boolean): void {
    sendOnEnter.value = value
    persist()
  }

  function toggleSendOnEnter(): void {
    setSendOnEnter(!sendOnEnter.value)
  }

  function reset(): void {
    workDetailsMode.value = DEFAULTS.workDetailsMode
    showSystemMessages.value = DEFAULTS.showSystemMessages
    language.value = DEFAULTS.language
    autoScroll.value = DEFAULTS.autoScroll
    sendOnEnter.value = DEFAULTS.sendOnEnter
    persist()
  }

  return {
    workDetailsMode,
    showSystemMessages,
    language,
    autoScroll,
    sendOnEnter,
    setWorkDetailsMode,
    setShowSystemMessages,
    toggleShowSystemMessages,
    setLanguage,
    setAutoScroll,
    toggleAutoScroll,
    setSendOnEnter,
    toggleSendOnEnter,
    reset,
  }
})
