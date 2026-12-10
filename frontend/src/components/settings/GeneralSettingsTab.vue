<script setup lang="ts">
/**
 * General Settings tab — 1:1 Vue 3 port of live DeepSeek Harness
 * (`step_8_shot_1.png`, `GeneralSection.module.css`, `AppearanceRow.module.css`,
 * `FontSizeRow.module.css`).
 */
import { computed, onMounted, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import { THEME_LIMITS, useThemeRuntime, type ThemePreference } from '@/core/theme'
import { usePreferencesStore, type WorkDetailsMode } from '@/stores/preferences'
import { useSettingsStore } from '@/stores/settings'
import { useWorkspaceStore } from '@/stores/workspace'
import type { Settings } from '@/api/types'
import Icon from '@/components/common/Icon.vue'
import DirectoryPickerModal from '@/components/sidebar/DirectoryPickerModal.vue'

const SECRET_MASK_KEY = 'dsh.secretMask.v1'

const emit = defineEmits<{
  'save-settings': [patch: Settings]
}>()

const theme = useThemeRuntime()
const preferences = usePreferencesStore()
const settingsStore = useSettingsStore()
const workspaceStore = useWorkspaceStore()

const { settings, saving, error: storeError, savedAt } = storeToRefs(settingsStore)
const { workDetailsMode, showSystemMessages, sendOnEnter, autoScroll } = storeToRefs(preferences)

// Appearance cubes matching AppearanceRow.module.css (浅色 / 深色 / 跟随系统)
const APPEARANCE_OPTIONS: readonly { id: ThemePreference; label: string }[] = [
  { id: 'light', label: '浅色' },
  { id: 'dark', label: '深色' },
  { id: 'system', label: '跟随系统' },
]

function selectAppearance(pref: ThemePreference): void {
  theme.setPreference(pref)
}

// Language (UI locale)
const language = ref<'zh' | 'en'>('zh')

// Font settings disclosure
const fontExpanded = ref(false)

type FontFamilyPresetId = 'system' | 'sans' | 'serif' | 'mono'
const FONT_FAMILY_PRESETS: readonly { id: FontFamilyPresetId; label: string; value: string }[] = [
  { id: 'system', label: '系统默认', value: '' },
  { id: 'sans', label: '无衬线', value: "'Segoe UI', 'PingFang SC', 'Microsoft YaHei', sans-serif" },
  { id: 'serif', label: '衬线', value: "Georgia, 'Songti SC', serif" },
  { id: 'mono', label: '等宽', value: "'SF Mono', 'JetBrains Mono', Consolas, 'PingFang SC', 'Microsoft YaHei'" },
]

const currentFontPreset = computed<FontFamilyPresetId>(() => {
  const current = theme.settings.textFontFamily.trim().toLowerCase()
  if (current === '' || current === 'system-ui') return 'system'
  if (current.includes('sans-serif')) return 'sans'
  if (current.includes('serif') && !current.includes('sans-serif')) return 'serif'
  if (current.includes('mono') || current.includes('consolas')) return 'mono'
  return 'system'
})

function onFontPresetChange(event: Event): void {
  const id = (event.target as HTMLSelectElement).value as FontFamilyPresetId
  const hit = FONT_FAMILY_PRESETS.find((p) => p.id === id)
  if (hit) theme.setFontFamily('text', hit.value)
}

function stepContentFontSize(delta: number): void {
  theme.setContentFontSize(theme.settings.contentFontSize + delta)
}

function stepCodeFontSize(delta: number): void {
  theme.setCodeFontSize(theme.settings.codeFontSize + delta)
}

function onWorkDetailsSelect(event: Event): void {
  preferences.setWorkDetailsMode((event.target as HTMLSelectElement).value as WorkDetailsMode)
}

function readSecretMask(): boolean {
  if (typeof window === 'undefined') return true
  try {
    const raw = window.localStorage.getItem(SECRET_MASK_KEY)
    if (raw === null) return true
    return raw !== '0' && raw !== 'false'
  } catch {
    return true
  }
}

const secretMask = ref<boolean>(readSecretMask())

function applySecretMaskAttr(enabled: boolean): void {
  if (typeof document !== 'undefined') {
    document.documentElement.dataset.secretMask = enabled ? 'on' : 'off'
  }
}

function toggleSecretMask(): void {
  secretMask.value = !secretMask.value
  try {
    window.localStorage.setItem(SECRET_MASK_KEY, secretMask.value ? '1' : '0')
  } catch {
    // ignore
  }
  applySecretMaskAttr(secretMask.value)
}

// Backend persisted fields
const titleProvider = ref<'fallback' | 'llm'>('fallback')
const contextLimitTokens = ref('524288')
const cwd = ref('')
const localError = ref<string | null>(null)
const feedbackMessage = ref<string | null>(null)
const dirPickerOpen = ref(false)

function hydrateBackendFields(): void {
  titleProvider.value = settings.value.titleProvider === 'llm' ? 'llm' : 'fallback'
  contextLimitTokens.value =
    settings.value.contextLimitTokens !== undefined && settings.value.contextLimitTokens !== null
      ? String(settings.value.contextLimitTokens)
      : '524288'
  cwd.value = settings.value.cwd ?? ''
}

watch(settings, hydrateBackendFields, { deep: true })

const backendDirty = computed(
  () =>
    titleProvider.value !== (settings.value.titleProvider === 'llm' ? 'llm' : 'fallback') ||
    contextLimitTokens.value !== String(settings.value.contextLimitTokens ?? 524288) ||
    cwd.value.trim() !== (settings.value.cwd ?? '').trim(),
)

const savedTimeLabel = computed(() =>
  savedAt.value === null
    ? ''
    : new Date(savedAt.value).toLocaleTimeString('zh-CN', { hour12: false }),
)

async function saveBackendSettings(): Promise<void> {
  localError.value = null
  feedbackMessage.value = null

  const trimmedLimit = contextLimitTokens.value.trim()
  const parsedLimit = trimmedLimit === '' ? 524288 : Number(trimmedLimit)
  if (!Number.isInteger(parsedLimit) || parsedLimit < 1024) {
    localError.value = '上下文预算上限必须为不小于 1024 的正整数（默认 524288）。'
    return
  }

  const patch: Settings = {
    titleProvider: titleProvider.value,
    contextLimitTokens: parsedLimit,
  }
  if (cwd.value.trim() !== '') {
    patch.cwd = cwd.value.trim()
  }

  const ok = await settingsStore.save(patch)
  if (ok) {
    emit('save-settings', patch)
    feedbackMessage.value = '配置已保存并立即生效。'
  }
}

async function openDefaultDirPicker(): Promise<void> {
  const picked = await workspaceStore.pickDirectoryPath({
    title: '选择默认工作区目录',
    initialDir: cwd.value || undefined,
  })
  if (picked === undefined) {
    dirPickerOpen.value = true
    return
  }
  if (picked) {
    cwd.value = picked
  }
}

function onDirectoryPicked(path: string): void {
  cwd.value = path
  dirPickerOpen.value = false
}

onMounted(async () => {
  applySecretMaskAttr(secretMask.value)
  if (!settings.value.provider) {
    await settingsStore.load()
  }
  hydrateBackendFields()
})
</script>

<template>
  <section class="gen" aria-label="通用设置">
    <div class="gen__title-row">
      <h2 class="gen__title">通用设置</h2>
      <span v-if="savedTimeLabel" class="gen__saved">已保存 {{ savedTimeLabel }}</span>
    </div>

    <!-- Group 1: 常规 -->
    <div class="gen__group">
      <h3 class="gen__group-title">常规</h3>
      <div class="gen__card">
        <div class="row">
          <div class="row__text">
            <span class="row__title">语言</span>
          </div>
          <select v-model="language" class="pill-select" aria-label="界面语言">
            <option value="zh">中文</option>
            <option value="en">English</option>
          </select>
        </div>

        <div class="appearance">
          <span class="row__title">外观</span>
          <div class="appearance__cubes" role="radiogroup" aria-label="界面外观">
            <button
              v-for="opt in APPEARANCE_OPTIONS"
              :key="opt.id"
              type="button"
              class="cube"
              :class="{ 'is-selected': theme.settings.preference === opt.id }"
              role="radio"
              :aria-checked="theme.settings.preference === opt.id"
              @click="selectAppearance(opt.id)"
            >
              <Icon v-if="opt.id === 'light'" name="sun" :size="18" />
              <Icon v-else-if="opt.id === 'dark'" name="moon" :size="18" />
              <svg
                v-else
                width="18"
                height="18"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                stroke-width="1.6"
                stroke-linecap="round"
                stroke-linejoin="round"
                aria-hidden="true"
              >
                <rect x="3" y="4" width="18" height="12" rx="2" />
                <path d="M8 20h8M12 16v4" />
              </svg>
              <span>{{ opt.label }}</span>
            </button>
          </div>
        </div>

        <div class="row">
          <div class="row__text">
            <span class="row__title">字号大小</span>
            <span class="row__desc">仅影响会话内容的字号</span>
          </div>
          <div class="font-control">
            <div class="stepper" role="group" aria-label="正文字号">
              <button
                type="button"
                class="stepper__btn"
                :disabled="theme.settings.contentFontSize <= THEME_LIMITS.contentFontSize.min"
                aria-label="减小字号"
                @click="stepContentFontSize(-1)"
              >
                −
              </button>
              <span class="stepper__value">{{ theme.settings.contentFontSize }}</span>
              <button
                type="button"
                class="stepper__btn"
                :disabled="theme.settings.contentFontSize >= THEME_LIMITS.contentFontSize.max"
                aria-label="增大字号"
                @click="stepContentFontSize(1)"
              >
                +
              </button>
            </div>
            <span class="font-control__unit">px</span>
            <button
              type="button"
              class="expander"
              :aria-expanded="fontExpanded"
              title="展开代码字号与字体族设置"
              @click="fontExpanded = !fontExpanded"
            >
              <Icon name="chevronDown" :size="14" />
            </button>
          </div>
        </div>

        <template v-if="fontExpanded">
          <div class="row">
            <div class="row__text">
              <span class="row__title">代码字号</span>
              <span class="row__desc">代码块与 Diff 卡片的字体大小</span>
            </div>
            <div class="font-control">
              <div class="stepper" role="group" aria-label="代码字号">
                <button
                  type="button"
                  class="stepper__btn"
                  :disabled="theme.settings.codeFontSize <= THEME_LIMITS.codeFontSize.min"
                  aria-label="减小代码字号"
                  @click="stepCodeFontSize(-1)"
                >
                  −
                </button>
                <span class="stepper__value">{{ theme.settings.codeFontSize }}</span>
                <button
                  type="button"
                  class="stepper__btn"
                  :disabled="theme.settings.codeFontSize >= THEME_LIMITS.codeFontSize.max"
                  aria-label="增大代码字号"
                  @click="stepCodeFontSize(1)"
                >
                  +
                </button>
              </div>
              <span class="font-control__unit">px</span>
            </div>
          </div>

          <div class="row">
            <div class="row__text">
              <span class="row__title">正文字体</span>
              <span class="row__desc">作用于会话消息正文与界面排版</span>
            </div>
            <select
              class="pill-select"
              :value="currentFontPreset"
              aria-label="正文字体"
              @change="onFontPresetChange"
            >
              <option v-for="preset in FONT_FAMILY_PRESETS" :key="preset.id" :value="preset.id">
                {{ preset.label }}
              </option>
            </select>
          </div>
        </template>
      </div>
    </div>

    <!-- Group 2: 会话偏好 -->
    <div class="gen__group">
      <h3 class="gen__group-title">会话偏好</h3>
      <form class="gen__card" @submit.prevent="saveBackendSettings">
        <div class="row">
          <div class="row__text">
            <span class="row__title">工作步骤展示</span>
            <span class="row__desc">选择希望看到多少工具调用细节</span>
          </div>
          <select
            class="pill-select"
            :value="workDetailsMode"
            aria-label="工作步骤展示"
            @change="onWorkDetailsSelect"
          >
            <option value="compact">简洁</option>
            <option value="standard">标准</option>
            <option value="detailed">详细</option>
            <option value="verbose">完整</option>
          </select>
        </div>

        <div class="row">
          <div class="row__text">
            <span class="row__title">按 Enter 发送消息</span>
            <span class="row__desc">开启后按 Enter 发送、Shift+Enter 换行</span>
          </div>
          <button
            type="button"
            class="switch"
            role="switch"
            :aria-checked="sendOnEnter"
            :class="{ 'is-on': sendOnEnter }"
            @click="preferences.toggleSendOnEnter()"
          >
            <span class="switch__thumb" />
          </button>
        </div>

        <div class="row">
          <div class="row__text">
            <span class="row__title">流式回复自动滚动</span>
            <span class="row__desc">模型输出时自动跟随至消息底部</span>
          </div>
          <button
            type="button"
            class="switch"
            role="switch"
            :aria-checked="autoScroll"
            :class="{ 'is-on': autoScroll }"
            @click="preferences.toggleAutoScroll()"
          >
            <span class="switch__thumb" />
          </button>
        </div>

        <div class="row">
          <div class="row__text">
            <span class="row__title">显示系统提示词</span>
            <span class="row__desc">在对话时间线中展示后端注入的系统消息</span>
          </div>
          <button
            type="button"
            class="switch"
            role="switch"
            :aria-checked="showSystemMessages"
            :class="{ 'is-on': showSystemMessages }"
            @click="preferences.toggleShowSystemMessages()"
          >
            <span class="switch__thumb" />
          </button>
        </div>

        <div class="row">
          <div class="row__text">
            <span class="row__title">隐藏敏感信息</span>
            <span class="row__desc">自动遮蔽界面中的 API 密钥与令牌</span>
          </div>
          <button
            type="button"
            class="switch"
            role="switch"
            :aria-checked="secretMask"
            :class="{ 'is-on': secretMask }"
            @click="toggleSecretMask"
          >
            <span class="switch__thumb" />
          </button>
        </div>

        <div class="row">
          <div class="row__text">
            <label class="row__title" for="gen-title-provider">会话自动命名</label>
            <span class="row__desc">首轮对话完成后的标题生成方式</span>
          </div>
          <select id="gen-title-provider" v-model="titleProvider" class="pill-select">
            <option value="fallback">首句自动提取</option>
            <option value="llm">模型智能命名</option>
          </select>
        </div>

        <div class="row">
          <div class="row__text">
            <label class="row__title" for="gen-context-limit">上下文预算上限</label>
            <span class="row__desc">自动压缩阈值为该值的 80%（默认 524288）</span>
          </div>
          <input
            id="gen-context-limit"
            v-model="contextLimitTokens"
            class="pill-input pill-input--num"
            type="number"
            min="1024"
            step="1024"
            placeholder="524288"
          />
        </div>

        <div class="row row--col">
          <div class="row__text">
            <label class="row__title" for="gen-default-cwd">默认工作区目录</label>
            <span class="row__desc">新建未指定目录的会话时默认使用的路径</span>
          </div>
          <div class="cwd-row">
            <input
              id="gen-default-cwd"
              v-model="cwd"
              class="pill-input cwd-row__input"
              type="text"
              spellcheck="false"
              placeholder="留空使用后端默认工作目录"
            />
            <button
              type="button"
              class="dsh-btn"
              :disabled="workspaceStore.pickingDirectory"
              @click="openDefaultDirPicker"
            >
              {{ workspaceStore.pickingDirectory ? '打开中…' : '浏览…' }}
            </button>
          </div>
        </div>

        <div v-if="localError || storeError" class="notice notice--error" role="alert">
          {{ localError ?? storeError }}
        </div>
        <div v-else-if="feedbackMessage" class="notice notice--ok" role="status">
          {{ feedbackMessage }}
        </div>

        <div v-if="backendDirty" class="save-bar">
          <button type="button" class="dsh-btn" :disabled="saving" @click="hydrateBackendFields">撤销</button>
          <button type="submit" class="dsh-btn dsh-btn--primary" :disabled="saving">
            {{ saving ? '保存中…' : '保存' }}
          </button>
        </div>
      </form>
    </div>

    <DirectoryPickerModal
      :open="dirPickerOpen"
      :initial-path="cwd || undefined"
      title="选择默认工作区目录"
      @select="onDirectoryPicked"
      @close="dirPickerOpen = false"
    />
  </section>
</template>

<style scoped>
/* 1:1 port of GeneralSection.module.css + AppearanceRow.module.css + FontSizeRow.module.css */
.gen {
  display: flex;
  flex-direction: column;
  gap: 24px;
  width: 100%;
  min-width: 0;
  padding: 4px 0 12px;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-family: var(--dsw-font-family, var(--font-ui));
}

.gen__title-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.gen__title {
  margin: 0;
  font-size: 18px;
  line-height: 28px;
  font-weight: 500;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.gen__saved {
  font-size: 12px;
  color: var(--dsw-alias-state-success-primary, var(--success));
}

.gen__group {
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-width: 0;
}

.gen__group-title {
  margin: 0;
  font-size: 13px;
  line-height: 22px;
  font-weight: 500;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.gen__card {
  min-width: 0;
  padding: 0 16px;
  border: 0.5px solid var(--dsw-alias-settings-card-stroke, var(--border-base));
  border-radius: var(--dsw-radius-xl, 20px);
  background: var(--dsw-alias-settings-card-fill, var(--bg-base));
}

.row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 16px 0;
  border-bottom: 0.5px solid var(--dsw-alias-border-l2, var(--border-subtle));
}

.row:last-child {
  border-bottom: none;
}

.row--col {
  flex-direction: column;
  align-items: stretch;
  gap: 10px;
}

.row__text {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.row__title {
  font-size: 14px;
  line-height: 22px;
  font-weight: 400;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.row__desc {
  font-size: 12px;
  line-height: 18px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

/* 1:1 AppearanceRow.module.css */
.appearance {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 16px 0;
  border-bottom: 0.5px solid var(--dsw-alias-border-l2, var(--border-subtle));
}

.appearance__cubes {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
}

.cube {
  box-sizing: border-box;
  min-width: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 20px 12px;
  border: 0.5px solid transparent;
  border-radius: var(--dsw-radius-xl, 20px);
  background: var(--dsw-alias-bg-module-platform, var(--bg-panel));
  font: inherit;
  font-size: 14px;
  line-height: 22px;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  cursor: pointer;
  transition: background-color 120ms ease, border-color 120ms ease;
}

.cube:hover:not(.is-selected) {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.cube.is-selected {
  background: var(--dsw-alias-appearance-selected-fill, var(--dsw-alias-bg-module-platform));
  border-color: var(--dsw-alias-appearance-selected-border, var(--dsw-alias-border-l4));
}

/* 1:1 FontSizeRow.module.css */
.font-control {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex: none;
}

.stepper {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 36px;
  border-radius: var(--dsw-radius-md, 12px);
  background: var(--dsw-alias-bg-module-platform, var(--bg-panel));
  overflow: hidden;
}

.stepper__btn {
  width: 28px;
  height: 36px;
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-size: 15px;
  cursor: pointer;
}

.stepper__btn:hover:not(:disabled) {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.stepper__btn:disabled {
  opacity: 0.35;
  cursor: default;
}

.stepper__value {
  min-width: 26px;
  text-align: center;
  font-size: 14px;
  line-height: 22px;
  font-variant-numeric: tabular-nums;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.font-control__unit {
  font-size: 14px;
  line-height: 22px;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.expander {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  border: none;
  border-radius: var(--dsw-radius-xs, 4px);
  background: transparent;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  cursor: pointer;
}

.expander:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.expander svg {
  transition: transform 140ms ease;
}

.expander[aria-expanded='true'] svg {
  transform: rotate(180deg);
}

/* Soft gray pill dropdowns & inputs matching live 3080 General settings */
.pill-select,
.pill-input {
  height: 36px;
  padding: 0 12px;
  border: none;
  border-radius: var(--dsw-radius-md, 12px);
  background: var(--dsw-alias-bg-module-platform, var(--bg-panel));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-family: inherit;
  font-size: 14px;
  line-height: 22px;
}

.pill-select {
  appearance: none;
  -webkit-appearance: none;
  padding-right: 30px;
  cursor: pointer;
  background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 24 24' fill='none' stroke='%2361666b' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='m6 9 6 6 6-6'/%3E%3C/svg%3E");
  background-repeat: no-repeat;
  background-position: right 10px center;
}

.pill-input:focus,
.pill-select:focus {
  outline: 1.5px solid var(--dsw-alias-state-business-primary, var(--accent));
}

.pill-input--num {
  width: 120px;
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.cwd-row {
  display: flex;
  align-items: center;
  gap: 8px;
}

.cwd-row__input {
  flex: 1;
  min-width: 0;
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 13px;
}

.switch {
  position: relative;
  flex: none;
  width: 38px;
  height: 22px;
  padding: 2px;
  border-radius: 999px;
  border: 0.5px solid var(--dsw-alias-border-l3, var(--border-base));
  background: var(--dsw-alias-bg-module-platform, var(--bg-sunken));
  cursor: pointer;
  transition: background-color 150ms ease, border-color 150ms ease;
}

.switch.is-on {
  background: var(--dsw-alias-button-primary-fill, #0f1115);
  border-color: transparent;
}

.switch__thumb {
  display: block;
  width: 17px;
  height: 17px;
  border-radius: 50%;
  background: var(--dsw-alias-bg-layer-2, #ffffff);
  box-shadow: 0 1px 2px rgb(0 0 0 / 24%);
  transition: transform 150ms ease;
}

.switch.is-on .switch__thumb {
  transform: translateX(16px);
}

.notice {
  margin: 0 0 12px;
  padding: 8px 12px;
  border-radius: var(--dsw-radius-md, 12px);
  font-size: 12.5px;
}

.notice--error {
  background: var(--dsw-alias-interactive-bg-hover-danger, var(--danger-soft));
  color: var(--dsw-alias-state-error-primary, var(--danger));
}

.notice--ok {
  background: var(--dsw-alias-state-success-tertiary, var(--success-soft));
  color: var(--dsw-alias-state-success-primary, var(--success));
}

.save-bar {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  padding: 12px 0 16px;
}

.dsh-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 36px;
  padding: 0 14px;
  border-radius: var(--dsw-radius-md, 12px);
  border: 0.5px solid var(--dsw-alias-border-l3, var(--border-base));
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-family: inherit;
  font-size: 14px;
  cursor: pointer;
}

.dsh-btn:hover:not(:disabled) {
  background: var(--dsw-alias-interactive-bg-hover-solid, var(--bg-hover));
}

.dsh-btn--primary {
  border: none;
  background: var(--dsw-alias-button-primary-fill, #0f1115);
  color: var(--dsw-alias-label-primary-foreground, #ffffff);
}

.dsh-btn--primary:hover:not(:disabled) {
  background: var(--dsw-alias-button-primary-hover, #27292e);
}
</style>
