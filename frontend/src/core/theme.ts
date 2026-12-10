/**
 * 1:1 Vue3 port of `@deepseek-ai/dsh-client-ui-theme` (`ThemeRuntime` + presenter).
 *
 * Drives `body[data-ds-dark-theme]`, `html { color-scheme }`, `html[data-theme]`,
 * `--dsh-content-font-size`, `--dsh-code-font-size`, `--dsh-terminal-font-size`,
 * `--dsh-font-family-{text,code,terminal}`, `--dsh-hairline-width`, and
 * `<meta name="theme-color">`.
 */
import { computed, reactive, watchEffect } from 'vue'

export type ThemePreference = 'light' | 'dark' | 'system'
export type ColorScheme = 'light' | 'dark'

export interface ThemeSettings {
  preference: ThemePreference
  contentFontSize: number
  codeFontSize: number
  terminalFontSize: number
  textFontFamily: string
  codeFontFamily: string
  terminalFontFamily: string
}

const STORAGE_KEY = 'dsh.ui-theme.v1'
const LEGACY_THEME_KEY = 'dsh.theme'
const GENERIC_FAMILIES = new Set(['serif', 'sans-serif', 'monospace', 'cursive', 'fantasy', 'system-ui', 'ui-serif', 'ui-sans-serif', 'ui-monospace'])

export const THEME_LIMITS = {
  contentFontSize: { min: 10, max: 22, default: 14 },
  codeFontSize: { min: 10, max: 16, default: 11 },
  terminalFontSize: { min: 10, max: 20, default: 13 },
} as const

export function normalizeFontFamilyList(raw: string): string {
  const parts = raw
    .split(',')
    .map((entry) => entry.replace(/["'\\<>]/g, '').replace(/[\u0000-\u001f\u007f]/g, '').trim())
    .filter((entry) => entry.length > 0)
  if (parts.length === 0) return ''
  return parts
    .map((name) => (GENERIC_FAMILIES.has(name.toLowerCase()) ? name.toLowerCase() : `"${name}"`))
    .join(', ')
}

function clamp(val: number, min: number, max: number, fallback: number): number {
  if (!Number.isFinite(val)) return fallback
  return Math.max(min, Math.min(max, Math.round(val)))
}

function systemColorScheme(): ColorScheme {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return 'dark'
  return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
}

function loadStored(): ThemeSettings {
  const defaults: ThemeSettings = {
    preference: 'system',
    contentFontSize: THEME_LIMITS.contentFontSize.default,
    codeFontSize: THEME_LIMITS.codeFontSize.default,
    terminalFontSize: THEME_LIMITS.terminalFontSize.default,
    textFontFamily: '',
    codeFontFamily: '',
    terminalFontFamily: '',
  }
  if (typeof window === 'undefined') return defaults
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY)
    if (raw) {
      const parsed = JSON.parse(raw) as Partial<ThemeSettings>
      const pref = parsed.preference
      if (pref === 'light' || pref === 'dark' || pref === 'system') defaults.preference = pref
      if (typeof parsed.contentFontSize === 'number') {
        defaults.contentFontSize = clamp(parsed.contentFontSize, THEME_LIMITS.contentFontSize.min, THEME_LIMITS.contentFontSize.max, defaults.contentFontSize)
      }
      if (typeof parsed.codeFontSize === 'number') {
        defaults.codeFontSize = clamp(parsed.codeFontSize, THEME_LIMITS.codeFontSize.min, THEME_LIMITS.codeFontSize.max, defaults.codeFontSize)
      }
      if (typeof parsed.terminalFontSize === 'number') {
        defaults.terminalFontSize = clamp(parsed.terminalFontSize, THEME_LIMITS.terminalFontSize.min, THEME_LIMITS.terminalFontSize.max, defaults.terminalFontSize)
      }
      if (typeof parsed.textFontFamily === 'string') defaults.textFontFamily = normalizeFontFamilyList(parsed.textFontFamily)
      if (typeof parsed.codeFontFamily === 'string') defaults.codeFontFamily = normalizeFontFamilyList(parsed.codeFontFamily)
      if (typeof parsed.terminalFontFamily === 'string') defaults.terminalFontFamily = normalizeFontFamilyList(parsed.terminalFontFamily)
      return defaults
    }
    const legacy = window.localStorage.getItem(LEGACY_THEME_KEY)
    if (legacy === 'light' || legacy === 'dark') defaults.preference = legacy
  } catch {
    // Ignore storage read errors in restricted contexts.
  }
  return defaults
}

const state = reactive({
  settings: loadStored(),
  systemScheme: systemColorScheme(),
  overrides: new Map<string, Record<string, string>>(),
})

export const activeColorScheme = computed<ColorScheme>(() =>
  state.settings.preference === 'system' ? state.systemScheme : state.settings.preference,
)

function persist(): void {
  if (typeof window === 'undefined') return
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(state.settings))
    window.localStorage.setItem(LEGACY_THEME_KEY, activeColorScheme.value)
  } catch {
    // Best-effort local persistence.
  }
}

function updateHairlineWidth(): void {
  if (typeof document === 'undefined' || typeof window === 'undefined') return
  const dpr = window.devicePixelRatio || 1
  const px = Math.max(1, Math.floor(0.5 * dpr)) / dpr
  document.documentElement.style.setProperty('--dsh-hairline-width', `${px}px`)
}

export function applyThemeToDocument(): void {
  if (typeof document === 'undefined') return
  const scheme = activeColorScheme.value
  const html = document.documentElement
  const body = document.body

  html.style.colorScheme = scheme
  html.dataset.theme = scheme
  if (body) {
    if (scheme === 'dark') body.setAttribute('data-ds-dark-theme', '')
    else body.removeAttribute('data-ds-dark-theme')

    body.style.setProperty('--dsh-content-font-size', `${state.settings.contentFontSize}px`)
    body.style.setProperty('--dsh-code-font-size', `${state.settings.codeFontSize}px`)
    body.style.setProperty('--dsh-terminal-font-size', `${state.settings.terminalFontSize}px`)

    const fontMap: Array<[string, string]> = [
      ['--dsh-font-family-text', state.settings.textFontFamily],
      ['--dsh-font-family-code', state.settings.codeFontFamily],
      ['--dsh-font-family-terminal', state.settings.terminalFontFamily],
    ]
    for (const [prop, val] of fontMap) {
      if (val) body.style.setProperty(prop, val)
      else body.style.removeProperty(prop)
    }

    for (const layer of state.overrides.values()) {
      for (const [token, value] of Object.entries(layer)) {
        body.style.setProperty(token, value)
      }
    }
  }
  updateHairlineWidth()
}

let initialized = false

export function initThemeRuntime(): () => void {
  if (initialized) return () => {}
  initialized = true
  applyThemeToDocument()
  const stopEffect = watchEffect(() => {
    applyThemeToDocument()
  })
  let mql: MediaQueryList | null = null
  const onSchemeChange = (e: MediaQueryListEvent): void => {
    state.systemScheme = e.matches ? 'dark' : 'light'
  }
  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    mql = window.matchMedia('(prefers-color-scheme: dark)')
    mql.addEventListener?.('change', onSchemeChange)
    window.addEventListener('resize', updateHairlineWidth, { passive: true })
  }
  return () => {
    stopEffect()
    mql?.removeEventListener?.('change', onSchemeChange)
    if (typeof window !== 'undefined') window.removeEventListener('resize', updateHairlineWidth)
    initialized = false
  }
}

export function useThemeRuntime() {
  return {
    settings: state.settings,
    colorScheme: activeColorScheme,
    setPreference(pref: ThemePreference): void {
      state.settings.preference = pref
      persist()
    },
    toggleScheme(): void {
      state.settings.preference = activeColorScheme.value === 'dark' ? 'light' : 'dark'
      persist()
    },
    setContentFontSize(px: number): void {
      state.settings.contentFontSize = clamp(px, THEME_LIMITS.contentFontSize.min, THEME_LIMITS.contentFontSize.max, THEME_LIMITS.contentFontSize.default)
      persist()
    },
    setCodeFontSize(px: number): void {
      state.settings.codeFontSize = clamp(px, THEME_LIMITS.codeFontSize.min, THEME_LIMITS.codeFontSize.max, THEME_LIMITS.codeFontSize.default)
      persist()
    },
    setTerminalFontSize(px: number): void {
      state.settings.terminalFontSize = clamp(px, THEME_LIMITS.terminalFontSize.min, THEME_LIMITS.terminalFontSize.max, THEME_LIMITS.terminalFontSize.default)
      persist()
    },
    setFontFamily(role: 'text' | 'code' | 'terminal', raw: string): void {
      const normalized = normalizeFontFamilyList(raw)
      if (role === 'text') state.settings.textFontFamily = normalized
      else if (role === 'code') state.settings.codeFontFamily = normalized
      else state.settings.terminalFontFamily = normalized
      persist()
    },
    registerTokenOverrides(id: string, tokens: Record<string, string>): () => void {
      state.overrides.set(id, { ...tokens })
      applyThemeToDocument()
      return () => {
        state.overrides.delete(id)
        applyThemeToDocument()
      }
    },
  }
}
