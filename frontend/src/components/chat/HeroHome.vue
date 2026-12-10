<script setup lang="ts">
/**
 * Blank-session Hero Home screen — 1:1 Vue 3 port of live DeepSeek Harness
 * (`step_4_shot_1.png`):
 * - Vertically centered monochrome whale + "探索未至之境" + "预览版" pill
 * - Left-aligned workspace picker & agent preset picker right above the composer
 * - Embedded centered Composer slot directly below (never pinned to viewport bottom)
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import type { WorkspaceRecord } from '@/api/workspace'
import { listPresets, type AgentPresetRecord } from '@/api/phase6'
import { basenameOfPath, useWorkspaceStore } from '@/stores/workspace'
import { useSessionStore } from '@/stores/session'
import Icon from '@/components/common/Icon.vue'

const FISH_LOGO_VIEWBOX = '0 0 23.16 17.04'
const FISH_LOGO_PATH =
  'M22.9168 1.43018C22.6713 1.31018 22.5658 1.53918 22.4223 1.65519C22.3733 1.69269 22.3318 1.74169 22.2903 1.78669C21.9317 2.1697 21.5127 2.42121 20.9657 2.39121C20.1657 2.34621 19.4827 2.59771 18.8787 3.20973C18.7502 2.45521 18.3236 2.0047 17.6746 1.71569C17.3351 1.56568 16.9916 1.41518 16.7536 1.08867C16.5876 0.856163 16.5421 0.597155 16.4591 0.341647C16.4061 0.187643 16.3536 0.0301382 16.1761 0.00363739C15.9836 -0.0263635 15.9081 0.135141 15.8326 0.270145C15.5306 0.822162 15.4136 1.43018 15.4251 2.0462C15.4516 3.43174 16.0366 4.53527 17.1991 5.3203C17.3311 5.4103 17.3651 5.5003 17.3236 5.63181C17.2441 5.90231 17.1501 6.16482 17.0671 6.43533C17.0141 6.60784 16.9351 6.64584 16.7501 6.57033C16.1121 6.30383 15.5611 5.90931 15.074 5.4328C14.2475 4.63328 13.5 3.75075 12.568 3.05973C12.349 2.89822 12.13 2.74822 11.9034 2.60522C10.9524 1.68169 12.028 0.923165 12.277 0.833162C12.5375 0.739159 12.3675 0.41615 11.5259 0.42015C10.6844 0.42365 9.91439 0.705658 8.93286 1.08117C8.78935 1.13767 8.63835 1.17867 8.48384 1.21267C7.59332 1.04367 6.66829 1.00617 5.70226 1.11517C3.88321 1.31768 2.43016 2.1777 1.36213 3.64575C0.0790928 5.4103 -0.222916 7.41536 0.146595 9.50642C0.535106 11.7105 1.66014 13.535 3.38869 14.9616C5.18125 16.4406 7.24581 17.1657 9.60138 17.0266C11.0319 16.9441 12.6245 16.7526 14.421 15.2321C14.874 15.4576 15.3496 15.5476 16.1381 15.6151C16.7456 15.6716 17.3306 15.5851 17.7836 15.4911C18.4931 15.3411 18.4441 14.6841 18.1876 14.5636C16.1081 13.595 16.5646 13.9891 16.1496 13.67C17.2061 12.42 18.8202 10.1979 19.3182 7.17235C19.3672 6.83834 19.4297 6.36783 19.4222 6.09732C19.4182 5.93231 19.4562 5.86831 19.6447 5.84931C20.1657 5.78931 20.6712 5.64681 21.1357 5.3913C22.4833 4.65528 23.0268 3.44624 23.1548 1.9972C23.1738 1.77569 23.1508 1.54668 22.9168 1.43018ZM11.1749 14.4736C9.15936 12.889 8.18184 12.3675 7.77832 12.39C7.40081 12.4125 7.46881 12.8445 7.55182 13.126C7.63882 13.404 7.75182 13.5955 7.91033 13.8396C8.01983 14.0011 8.09533 14.2411 7.80083 14.4216C7.15181 14.8231 6.02327 14.2866 5.97027 14.2601C4.65673 13.4865 3.5587 12.4655 2.78467 11.069C2.03715 9.72493 1.60314 8.28289 1.53164 6.74384C1.51264 6.37233 1.62214 6.24082 1.99215 6.17332C2.47916 6.08332 2.98118 6.06432 3.46769 6.13582C5.52476 6.43633 7.27581 7.35586 8.74385 8.8129C9.58188 9.64243 10.2159 10.634 10.8689 11.6025C11.5634 12.631 12.3105 13.611 13.262 14.4146C13.598 14.6961 13.866 14.9101 14.1225 15.0681C13.349 15.1546 12.058 15.1731 11.1749 14.4746L11.1749 14.4736ZM12.141 8.25988C12.141 8.09488 12.273 7.96338 12.439 7.96338C12.4765 7.96338 12.5105 7.97088 12.541 7.98188C12.5825 7.99688 12.6205 8.01938 12.6505 8.05338C12.7035 8.10588 12.7335 8.18088 12.7335 8.25988C12.7335 8.42489 12.6015 8.55639 12.4355 8.55639C12.2695 8.55639 12.141 8.42489 12.141 8.25988ZM15.1415 9.79893C14.949 9.87793 14.7565 9.94544 14.5715 9.95294C14.2845 9.96794 13.9715 9.85143 13.8015 9.70893C13.5375 9.48742 13.3485 9.36342 13.2695 8.97691C13.2355 8.8119 13.2545 8.55639 13.2845 8.40989C13.3525 8.09438 13.277 7.89187 13.0545 7.70787C12.8735 7.55786 12.643 7.51636 12.39 7.51636C12.2955 7.51636 12.209 7.47486 12.1445 7.44136C12.039 7.38886 11.9519 7.25735 12.035 7.09585C12.0615 7.04335 12.19 6.91584 12.22 6.89334C12.5635 6.69784 12.9595 6.76184 13.326 6.90834C13.6655 7.04735 13.9225 7.30236 14.292 7.66287C14.6695 8.09838 14.7375 8.21838 14.9525 8.54539C15.1225 8.8009 15.277 9.06341 15.3831 9.36392C15.4471 9.55142 15.3641 9.70493 15.1415 9.79893Z'

const PRESET_KEY = 'dsh.activePreset.v1'

const props = withDefaults(
  defineProps<{
    activeCwd?: string | null
    workspaces?: WorkspaceRecord[]
  }>(),
  {
    activeCwd: null,
    workspaces: undefined,
  },
)

const emit = defineEmits<{
  prompt: [text: string]
  'select-workspace': [rootPath: string]
  'open-picker': []
}>()

const workspaceStore = useWorkspaceStore()
const sessionStore = useSessionStore()
const { workspaces: storeWorkspaces, activeWorkspace, pickingDirectory } = storeToRefs(workspaceStore)

const availableWorkspaces = computed<WorkspaceRecord[]>(() => props.workspaces ?? storeWorkspaces.value)

/** Disambiguate workspaces sharing the same folder basename (1:1 WorkspacePicker.tsx). */
const duplicateBaseNames = computed<Set<string>>(() => {
  const counts = new Map<string, number>()
  for (const ws of availableWorkspaces.value) {
    const base = (ws.name?.trim() || basenameOfPath(ws.rootPath)).toLowerCase()
    counts.set(base, (counts.get(base) ?? 0) + 1)
  }
  const dupes = new Set<string>()
  for (const [k, v] of counts) {
    if (v > 1) dupes.add(k)
  }
  return dupes
})

function workspaceDisplayName(ws: WorkspaceRecord): string {
  return ws.name?.trim() || basenameOfPath(ws.rootPath)
}

function workspaceDisambiguator(ws: WorkspaceRecord): string | null {
  const base = workspaceDisplayName(ws).toLowerCase()
  if (!duplicateBaseNames.value.has(base)) return null
  const normalized = ws.rootPath.replace(/\\/g, '/').replace(/\/+$/, '')
  const idx = normalized.lastIndexOf('/')
  if (idx <= 0) return null
  const parent = normalized.slice(0, idx)
  const parentName = parent.slice(parent.lastIndexOf('/') + 1)
  return parentName || parent
}

const currentPath = computed<string | null>(() => {
  const explicit = props.activeCwd?.trim()
  if (explicit) return explicit
  return activeWorkspace.value?.rootPath ?? null
})

const currentLabel = computed<string>(() => {
  if (activeWorkspace.value && activeWorkspace.value.rootPath === currentPath.value) {
    return activeWorkspace.value.name?.trim() || basenameOfPath(activeWorkspace.value.rootPath)
  }
  return currentPath.value ? basenameOfPath(currentPath.value) : '默认工作区'
})

const presets = ref<AgentPresetRecord[]>([
  {
    id: 'standard',
    name: '标准模式',
    description: '处理代码、文件和资料，适合大多数任务。Agent 会按需使用检索、编辑和终端等工具。',
  },
  {
    id: 'ptc',
    name: 'PTC 模式',
    description: '包含标准模式的所有能力，更适合批量调用工具，并对结果进行筛选、整理、去重、统计或汇总的任务。',
  },
  {
    id: 'minimal',
    name: '极简模式',
    description: 'Agent 使用终端和图片读取工具，并支持上下文压缩，适合测试和对比其基础表现。',
  },
  {
    id: 'cordis',
    name: '创造模式',
    description: '用对话定制 DSH：让 Agent 编写插件，添加新功能或界面；也能组合工具和提示词，创建自己的模式。',
  },
])

function readSavedPreset(): string {
  try {
    const saved = window.localStorage.getItem(PRESET_KEY)
    if (saved && saved !== 'general') return saved
    return 'standard'
  } catch {
    return 'standard'
  }
}

const activePresetId = ref<string>(sessionStore.draftPreset || readSavedPreset())

watch(
  () => sessionStore.draftPreset,
  (next) => {
    if (next && next !== activePresetId.value) activePresetId.value = next
  },
)

const activePresetLabel = computed(() => {
  const hit = presets.value.find((p) => p.id === activePresetId.value)
  return hit?.name || '标准模式'
})

function choosePreset(id: string): void {
  activePresetId.value = id
  sessionStore.setDraftPreset(id)
  presetDropdownOpen.value = false
  try {
    window.localStorage.setItem(PRESET_KEY, id)
  } catch {
    // ignore
  }
}

const wsDropdownOpen = ref(false)
const presetDropdownOpen = ref(false)
const barWrap = ref<HTMLElement | null>(null)

function onWsClick(): void {
  presetDropdownOpen.value = false
  wsDropdownOpen.value = !wsDropdownOpen.value
}

function onPresetClick(): void {
  wsDropdownOpen.value = false
  presetDropdownOpen.value = !presetDropdownOpen.value
}

function chooseWorkspace(ws: WorkspaceRecord): void {
  if (pickingDirectory.value) return
  wsDropdownOpen.value = false
  workspaceStore.selectWorkspace(ws.id)
  emit('select-workspace', ws.rootPath)
}

async function openDirectoryPicker(): Promise<void> {
  if (pickingDirectory.value) return
  wsDropdownOpen.value = false
  emit('open-picker')
  const created = await workspaceStore.pickAndAddWorkspace(currentPath.value ?? undefined)
  if (created) {
    emit('select-workspace', created.rootPath)
  }
}

function onDocPointer(event: PointerEvent): void {
  if (!wsDropdownOpen.value && !presetDropdownOpen.value) return
  const target = event.target
  if (barWrap.value !== null && target instanceof Node && barWrap.value.contains(target)) return
  wsDropdownOpen.value = false
  presetDropdownOpen.value = false
}

watch([wsDropdownOpen, presetDropdownOpen], ([w, p]) => {
  if (w || p) window.addEventListener('pointerdown', onDocPointer, true)
  else window.removeEventListener('pointerdown', onDocPointer, true)
})

onMounted(() => {
  void listPresets()
    .then((rows) => {
      if (rows.length > 0) {
        presets.value = rows
        if (!rows.some((r) => r.id === activePresetId.value)) {
          activePresetId.value = rows[0]!.id
        }
      }
    })
    .catch(() => {})
})

onBeforeUnmount(() => {
  window.removeEventListener('pointerdown', onDocPointer, true)
})
</script>

<template>
  <section class="hero" aria-label="DeepSeek Harness 首页">
    <div class="hero__stack">
      <div class="hero__headline">
        <svg
          class="hero__whale"
          width="30"
          height="22"
          :viewBox="FISH_LOGO_VIEWBOX"
          fill="currentColor"
          aria-hidden="true"
        >
          <path :d="FISH_LOGO_PATH" />
        </svg>
        <h1 class="hero__heading">探索未至之境</h1>
        <span class="hero__badge">预览版</span>
      </div>

      <div ref="barWrap" class="hero__toolbar">
        <div class="hero__menu-anchor">
          <button
            type="button"
            class="hero__picker"
            aria-label="选择工作区"
            :title="currentPath ?? '选择工作区'"
            aria-haspopup="menu"
            :aria-expanded="wsDropdownOpen"
            @click="onWsClick"
          >
            <svg
              width="14"
              height="14"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-width="1.7"
              stroke-linecap="round"
              stroke-linejoin="round"
              aria-hidden="true"
            >
              <path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" />
            </svg>
            <span class="hero__picker-label ellipsis">{{ currentLabel }}</span>
            <Icon name="chevronDown" :size="12" class="hero__caret" />
          </button>

          <div v-if="wsDropdownOpen" class="hero__menu hero__menu--ws" role="menu">
            <div v-if="availableWorkspaces.length > 0" class="hero__ws-list">
              <button
                v-for="ws in availableWorkspaces"
                :key="ws.id"
                type="button"
                class="hero__ws-row"
                :class="{ 'is-active': ws.rootPath === currentPath }"
                :title="ws.rootPath"
                :disabled="pickingDirectory"
                role="menuitemradio"
                :aria-checked="ws.rootPath === currentPath"
                @click="chooseWorkspace(ws)"
              >
                <svg
                  class="hero__ws-folder"
                  width="15"
                  height="15"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="1.7"
                  stroke-linecap="round"
                  stroke-linejoin="round"
                  aria-hidden="true"
                >
                  <path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" />
                </svg>
                <span class="hero__ws-name ellipsis">
                  {{ workspaceDisplayName(ws) }}
                  <span v-if="workspaceDisambiguator(ws)" class="hero__ws-suffix">
                    {{ workspaceDisambiguator(ws) }}
                  </span>
                </span>
                <Icon v-if="ws.rootPath === currentPath" name="check" :size="14" class="hero__check" />
              </button>
            </div>

            <div v-if="availableWorkspaces.length > 0" class="hero__divider" role="separator" />
            <button
              type="button"
              class="hero__ws-row hero__ws-row--add"
              :disabled="pickingDirectory"
              role="menuitem"
              @click="openDirectoryPicker"
            >
              <Icon name="plus" :size="14" class="hero__ws-folder" />
              <span>{{ pickingDirectory ? '正在打开系统文件选择器…' : '添加工作区...' }}</span>
            </button>
          </div>
        </div>

        <div class="hero__menu-anchor">
          <button
            type="button"
            class="hero__picker"
            :class="{ 'is-open': presetDropdownOpen }"
            aria-label="选择 Agent 预设模式"
            aria-haspopup="menu"
            :aria-expanded="presetDropdownOpen"
            @click="onPresetClick"
          >
            <svg
              width="15"
              height="15"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-width="1.75"
              stroke-linecap="round"
              stroke-linejoin="round"
              aria-hidden="true"
            >
              <circle cx="12" cy="5.5" r="2.2" />
              <circle cx="6.5" cy="17.5" r="2.2" />
              <circle cx="17.5" cy="17.5" r="2.2" />
              <path d="M10.7 7.4 7.7 15.4M13.3 7.4l3 8M8.7 17.5h6.6" />
            </svg>
            <span class="hero__picker-label ellipsis">{{ activePresetLabel }}</span>
            <Icon name="chevronDown" :size="12" class="hero__caret" />
          </button>

          <div v-if="presetDropdownOpen" class="hero__menu hero__menu--preset" role="menu">
            <button
              v-for="preset in presets"
              :key="preset.id"
              type="button"
              class="hero__option hero__option--preset"
              :class="{ 'is-active': preset.id === activePresetId }"
              role="menuitem"
              @click="choosePreset(preset.id)"
            >
              <div class="hero__option-main">
                <span class="hero__preset-name">{{ preset.name }}</span>
                <span v-if="preset.description" class="hero__preset-desc">{{ preset.description }}</span>
              </div>
              <Icon v-if="preset.id === activePresetId" name="check" :size="15" class="hero__preset-check" />
            </button>
          </div>
        </div>
      </div>

      <div class="hero__composer">
        <slot name="composer" />
      </div>
    </div>
  </section>
</template>

<style scoped>
.hero {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding: 24px var(--dsh-composer-side-clearance, 24px) 12vh;
  /* overflow-y:auto 会把 overflow-x 提升为 auto：显式 clip，窄列下不冒出横向滚动条。 */
  overflow-x: clip;
  overflow-y: auto;
}

.hero__stack {
  width: 100%;
  max-width: var(--dsh-composer-card-max-width, 742px);
  display: flex;
  flex-direction: column;
  align-items: center;
}

.hero__headline {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 10px;
  margin-bottom: 28px;
}

.hero__whale {
  flex: none;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.hero__heading {
  margin: 0;
  font-family: var(--dsw-font-family, var(--font-ui));
  font-size: 26px;
  line-height: 34px;
  font-weight: 500;
  letter-spacing: -0.01em;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.hero__badge {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 8px;
  border-radius: 999px;
  background: var(--dsw-static-blue-50, #eff6ff);
  color: var(--dsw-alias-state-business-primary, #4176e6);
  font-size: 11.5px;
  line-height: 20px;
  font-weight: 500;
}

:global(html[data-theme='dark']) .hero__badge {
  background: rgb(86 134 254 / 16%);
  color: var(--dsw-static-deepseek-400, #7aaaff);
}

.hero__toolbar {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  padding: 0 6px;
  margin-bottom: 8px;
  box-sizing: border-box;
}

.hero__menu-anchor {
  position: relative;
}

.hero__picker {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 28px;
  max-width: 240px;
  padding: 0 8px;
  border: none;
  border-radius: var(--dsw-radius-sm, 8px);
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 13px;
  line-height: 20px;
  font-weight: 400;
  cursor: pointer;
  transition: background-color 120ms ease;
}

.hero__picker:hover,
.hero__picker.is-open {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.hero__picker-label {
  min-width: 0;
}

.hero__caret {
  flex: none;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.hero__composer {
  width: 100%;
}

.hero__composer :deep(.composer) {
  padding: 0;
}

.hero__menu {
  position: absolute;
  top: calc(100% + 4px);
  left: 0;
  z-index: 40;
  width: min(300px, calc(100vw - 32px));
  padding: 6px;
  border-radius: var(--dsw-radius-lg, 16px);
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  background: var(--dsw-alias-bg-layer-2, var(--bg-elevated));
  box-shadow: var(--dsw-elevation-panel, var(--shadow-pop));
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.hero__menu--ws {
  width: min(268px, calc(100vw - 32px));
  padding: 6px;
  border-radius: 12px;
  gap: 0;
}

.hero__ws-list {
  display: flex;
  flex-direction: column;
  gap: 1px;
  max-height: min(460px, 60vh);
  overflow-y: auto;
}

.hero__ws-row {
  display: flex;
  align-items: center;
  gap: 9px;
  width: 100%;
  min-height: 34px;
  padding: 6px 10px;
  border: none;
  border-radius: 8px;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 13.5px;
  line-height: 20px;
  text-align: left;
  cursor: pointer;
  transition: background-color 100ms ease;
}

.hero__ws-row:hover:not(:disabled) {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.hero__ws-row:disabled {
  opacity: 0.6;
  cursor: wait;
}

.hero__ws-row--add {
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.hero__ws-folder {
  flex: none;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.hero__ws-name {
  flex: 1 1 auto;
  min-width: 0;
}

.hero__ws-suffix {
  margin-left: 4px;
  font-size: 12px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.hero__menu--preset {
  width: min(328px, calc(100vw - 32px));
}

.hero__option--preset {
  align-items: center;
  gap: 12px;
  padding: 10px 12px;
  border-radius: var(--dsw-radius-md, 12px);
}

.hero__preset-name {
  font-size: 14px;
  line-height: 20px;
  font-weight: 400;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.hero__preset-desc {
  margin-top: 3px;
  font-size: 12.5px;
  line-height: 18px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  white-space: normal;
}

.hero__preset-check {
  flex: none;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.hero__menu-label {
  padding: 4px 8px 2px;
  font-size: 11px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.hero__option {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  padding: 7px 9px;
  border-radius: var(--dsw-radius-sm, 8px);
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  text-align: left;
  cursor: pointer;
}

.hero__option:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.hero__option.is-active {
  background: var(--dsw-specific-sidebar-nav-item-active, var(--bg-selected));
}

.hero__option-main {
  display: flex;
  flex-direction: column;
  min-width: 0;
  flex: 1;
}

.hero__option-name {
  font-size: 13px;
  font-weight: 500;
}

.hero__option-path {
  font-size: 11.5px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.hero__check {
  flex: none;
  color: var(--dsw-alias-state-business-primary, var(--accent));
}

.hero__divider {
  height: 0.5px;
  margin: 4px 4px;
  background: var(--dsw-alias-border-l2, var(--border-subtle));
}

.hero__option--add {
  justify-content: flex-start;
  font-size: 13px;
  color: var(--dsw-alias-link, var(--accent-text));
}

.ellipsis {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
