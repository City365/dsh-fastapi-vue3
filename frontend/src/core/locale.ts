/**
 * 1:1 Locale service mirroring `@deepseek-ai/dsh-client-locale`.
 *
 * Supports `zh` and `en` runtime switching, nested dictionary namespaces,
 * `{{param}}` interpolation, and reversible plugin dictionary registration.
 */
import { computed, reactive } from 'vue'

export type LocaleCode = 'zh' | 'en'

const STORAGE_KEY = 'dsh.locale.v1'

const BUILTIN_MESSAGES: Record<LocaleCode, Record<string, string>> = {
  zh: {
    'common.brand.localBuild': 'DeepSeek Harness',
    'common.newSession': '新建会话',
    'common.settings': '设置',
    'common.save': '保存设置',
    'common.cancel': '取消',
    'common.reset': '撤销修改',
    'common.retry': '重试',
    'common.reconnect': '重连',
    'common.connected': '已连接',
    'common.delete': '删除',
    'common.rename': '重命名',
    'common.export': '导出 JSONL',
    'common.copy': '复制',
    'common.copied': '已复制',
    'sidebar.collapse': '收起侧栏',
    'sidebar.expand': '展开侧栏',
    'sidebar.searchPlaceholder': '筛选会话',
    'sidebar.plugins': '插件',
    'sidebar.schedule': '定时任务',
    'sidebar.more': '更多',
    'sidebarRight.toggle': '切换右侧工作台',
    'sidebarRight.files': '文件',
    'sidebarRight.terminal': '终端',
    'sidebarRight.preview': '文档预览',
    'sidebarRight.info': '会话信息',
    'sidebarRight.usage': '用量',
    'composer.placeholder': '给 DeepSeek 发消息…',
    'composer.runningPlaceholder': '模型正在运行，可继续发送排队或点停止中断…',
    'composer.send': '发送',
    'composer.stop': '停止当前轮次',
    'composer.continue': '继续生成',
    'settings.general': '通用',
    'settings.models': '模型',
    'settings.appearance': '外观',
    'settings.appearance.light': '浅色',
    'settings.appearance.dark': '深色',
    'settings.appearance.system': '跟随系统',
    'settings.language': '语言',
    'settings.shortcuts': '快捷键',
  },
  en: {
    'common.brand.localBuild': 'DeepSeek Harness',
    'common.newSession': 'New session',
    'common.settings': 'Settings',
    'common.save': 'Save settings',
    'common.cancel': 'Cancel',
    'common.reset': 'Reset changes',
    'common.retry': 'Retry',
    'common.reconnect': 'Reconnect',
    'common.connected': 'Connected',
    'common.delete': 'Delete',
    'common.rename': 'Rename',
    'common.export': 'Export JSONL',
    'common.copy': 'Copy',
    'common.copied': 'Copied',
    'sidebar.collapse': 'Collapse sidebar',
    'sidebar.expand': 'Expand sidebar',
    'sidebar.searchPlaceholder': 'Filter sessions',
    'sidebar.plugins': 'Plugins',
    'sidebar.schedule': 'Automation tasks',
    'sidebar.more': 'More',
    'sidebarRight.toggle': 'Toggle right sidebar',
    'sidebarRight.files': 'Files',
    'sidebarRight.terminal': 'Terminal',
    'sidebarRight.preview': 'Document preview',
    'sidebarRight.info': 'Session info',
    'sidebarRight.usage': 'Usage',
    'composer.placeholder': 'Message DeepSeek…',
    'composer.runningPlaceholder': 'Model is running — send to queue or click Stop…',
    'composer.send': 'Send',
    'composer.stop': 'Stop current turn',
    'composer.continue': 'Continue generating',
    'settings.general': 'General',
    'settings.models': 'Models',
    'settings.appearance': 'Appearance',
    'settings.appearance.light': 'Light',
    'settings.appearance.dark': 'Dark',
    'settings.appearance.system': 'System',
    'settings.language': 'Language',
    'settings.shortcuts': 'Keyboard shortcuts',
  },
}

function initialLocale(): LocaleCode {
  if (typeof window !== 'undefined') {
    try {
      const stored = window.localStorage.getItem(STORAGE_KEY)
      if (stored === 'zh' || stored === 'en') return stored
    } catch {
      // Ignore storage failures.
    }
    const nav = navigator.language?.toLowerCase() ?? ''
    if (nav.startsWith('en')) return 'en'
  }
  return 'zh'
}

const state = reactive({
  locale: initialLocale() as LocaleCode,
  extra: {
    zh: {} as Record<string, string>,
    en: {} as Record<string, string>,
  },
})

export function registerLocaleMessages(
  messages: Partial<Record<LocaleCode, Record<string, string>>>,
): () => void {
  const addedKeys: Array<[LocaleCode, string]> = []
  for (const lang of ['zh', 'en'] as const) {
    const dict = messages[lang]
    if (!dict) continue
    for (const [key, value] of Object.entries(dict)) {
      state.extra[lang][key] = value
      addedKeys.push([lang, key])
    }
  }
  return () => {
    for (const [lang, key] of addedKeys) {
      delete state.extra[lang][key]
    }
  }
}

export function t(key: string, params?: Record<string, string | number>): string {
  const lang = state.locale
  const template =
    state.extra[lang][key] ??
    BUILTIN_MESSAGES[lang][key] ??
    state.extra.en[key] ??
    BUILTIN_MESSAGES.en[key] ??
    key
  if (!params) return template
  return template.replace(/\{\{(\w+)\}\}/g, (_match, name: string) =>
    params[name] !== undefined ? String(params[name]) : '',
  )
}

export function useLocale() {
  return {
    locale: computed(() => state.locale),
    setLocale(next: LocaleCode): void {
      state.locale = next
      if (typeof document !== 'undefined') document.documentElement.lang = next === 'zh' ? 'zh-CN' : 'en'
      if (typeof window !== 'undefined') {
        try {
          window.localStorage.setItem(STORAGE_KEY, next)
        } catch {
          // Best-effort persistence.
        }
      }
    },
    t,
  }
}
