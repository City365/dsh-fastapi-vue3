<script setup lang="ts">
/**
 * Shared 1:1 DeepSeek Harness Settings Panel (`SettingsRoot.tsx` +
 * `SettingsRoot.module.css`):
 * - 824×min(800px, 100vh - 48px) centered elevated panel (`--dsw-radius-panel`)
 * - 212px borderless nav rail + independently scrolling options column
 * - 40px nav cells with neutral active fill (`--dsw-specific-sidebar-nav-item-active`)
 * - Full-viewport backdrop blur mask; closes on Escape, mask click, or close ×
 */
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useSettingsStore } from '@/stores/settings'
import { useCatalogStore } from '@/stores/catalog'
import GeneralSettingsTab from './GeneralSettingsTab.vue'
import ModelsSettingsTab from './ModelsSettingsTab.vue'
import PluginsSettingsTab from './PluginsSettingsTab.vue'
import AgentPresetsTab from './AgentPresetsTab.vue'
import ShortcutsSettingsTab from './ShortcutsSettingsTab.vue'
import Icon, { type IconName } from '@/components/common/Icon.vue'

export type SettingsTabId = 'general' | 'models' | 'plugins' | 'presets' | 'shortcuts'

const props = withDefaults(
  defineProps<{
    open: boolean
    initialTab?: SettingsTabId
    /** When false, renders centered inline (used by direct `/settings` route). */
    modal?: boolean
  }>(),
  {
    initialTab: 'general',
    modal: true,
  },
)

const emit = defineEmits<{
  close: []
}>()

const TABS: readonly { id: SettingsTabId; label: string; icon: IconName }[] = [
  { id: 'general', label: '通用设置', icon: 'settings' },
  { id: 'models', label: '模型', icon: 'layers' },
  { id: 'plugins', label: '内置插件', icon: 'sliders' },
  { id: 'presets', label: 'Agent 预设', icon: 'brain' },
  { id: 'shortcuts', label: '快捷键', icon: 'search' },
]

const settingsStore = useSettingsStore()
const catalogStore = useCatalogStore()
const activeTab = ref<SettingsTabId>(props.initialTab)
const configDrawerOpen = ref(false)

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      void Promise.all([settingsStore.load(), catalogStore.load()])
    }
  },
)

watch(
  () => props.initialTab,
  (next) => {
    activeTab.value = next
  },
)

function onKeydown(event: KeyboardEvent): void {
  if (!props.open || !props.modal) return
  if (event.key === 'Escape') {
    event.preventDefault()
    emit('close')
  }
}

onMounted(() => {
  if (props.open) {
    void Promise.all([settingsStore.load(), catalogStore.load()])
  }
  window.addEventListener('keydown', onKeydown)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
})
</script>

<template>
  <Teleport v-if="modal" to="body">
    <div v-if="open" class="dsh-settings-overlay" role="presentation">
      <div class="dsh-settings-mask" aria-hidden="true" @click="emit('close')" />
      <div
        class="dsh-settings-panel"
        role="dialog"
        aria-modal="true"
        aria-labelledby="dsh-settings-title"
        tabindex="-1"
      >
        <div id="dsh-settings-title" class="dsh-settings-title">设置</div>

        <nav class="dsh-settings-nav" aria-label="设置分组">
          <div class="dsh-settings-nav__list">
            <button
              v-for="tab in TABS"
              :key="tab.id"
              type="button"
              class="dsh-settings-nav__cell"
              :class="{ 'is-active': activeTab === tab.id }"
              :aria-current="activeTab === tab.id ? 'true' : undefined"
              @click="activeTab = tab.id"
            >
              <span class="dsh-settings-nav__icon" aria-hidden="true">
                <Icon :name="tab.icon" :size="16" />
              </span>
              <span class="dsh-settings-nav__label">{{ tab.label }}</span>
            </button>
          </div>
        </nav>

        <div class="dsh-settings-header">
          <button
            type="button"
            class="dsh-settings-doc-btn"
            @click="configDrawerOpen = !configDrawerOpen"
          >
            {{ configDrawerOpen ? '返回设置' : '打开配置文件' }}
          </button>
          <button
            type="button"
            class="dsh-settings-close"
            title="关闭设置 (Esc)"
            aria-label="关闭设置"
            @click="emit('close')"
          >
            <Icon name="x" :size="15" />
          </button>
        </div>

        <div class="dsh-settings-options">
          <pre v-if="configDrawerOpen" class="dsh-settings-raw">{{ JSON.stringify(settingsStore.settings, null, 2) }}</pre>
          <GeneralSettingsTab v-else-if="activeTab === 'general'" />
          <ModelsSettingsTab v-else-if="activeTab === 'models'" />
          <PluginsSettingsTab v-else-if="activeTab === 'plugins'" />
          <AgentPresetsTab v-else-if="activeTab === 'presets'" />
          <ShortcutsSettingsTab v-else />
        </div>
      </div>
    </div>
  </Teleport>

  <div v-else class="dsh-settings-stage">
    <div class="dsh-settings-panel dsh-settings-panel--inline" role="region" aria-labelledby="dsh-settings-route-title">
      <div id="dsh-settings-route-title" class="dsh-settings-title">设置</div>

      <nav class="dsh-settings-nav" aria-label="设置分组">
        <div class="dsh-settings-nav__list">
          <button
            v-for="tab in TABS"
            :key="tab.id"
            type="button"
            class="dsh-settings-nav__cell"
            :class="{ 'is-active': activeTab === tab.id }"
            :aria-current="activeTab === tab.id ? 'true' : undefined"
            @click="activeTab = tab.id"
          >
            <span class="dsh-settings-nav__icon" aria-hidden="true">
              <Icon :name="tab.icon" :size="16" />
            </span>
            <span class="dsh-settings-nav__label">{{ tab.label }}</span>
          </button>
        </div>
      </nav>

      <div class="dsh-settings-header">
        <button
          type="button"
          class="dsh-settings-doc-btn"
          @click="configDrawerOpen = !configDrawerOpen"
        >
          {{ configDrawerOpen ? '返回设置' : '打开配置文件' }}
        </button>
        <button
          type="button"
          class="dsh-settings-close"
          title="返回会话"
          aria-label="返回会话"
          @click="emit('close')"
        >
          <Icon name="x" :size="15" />
        </button>
      </div>

      <div class="dsh-settings-options">
        <pre v-if="configDrawerOpen" class="dsh-settings-raw">{{ JSON.stringify(settingsStore.settings, null, 2) }}</pre>
        <GeneralSettingsTab v-else-if="activeTab === 'general'" />
        <ModelsSettingsTab v-else-if="activeTab === 'models'" />
        <PluginsSettingsTab v-else-if="activeTab === 'plugins'" />
        <AgentPresetsTab v-else-if="activeTab === 'presets'" />
        <ShortcutsSettingsTab v-else />
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 1:1 port of ui-settings-general/src/client/SettingsRoot.module.css */
.dsh-settings-overlay {
  position: fixed;
  inset: 0;
  z-index: 1000;
  display: flex;
  align-items: center;
  justify-content: center;
}

.dsh-settings-mask {
  position: absolute;
  inset: 0;
  background: var(--dsw-alias-bg-mask-1, rgb(0 0 0 / 24%));
  backdrop-filter: var(--dsw-mask-blur, blur(2px));
}

.dsh-settings-stage {
  display: flex;
  align-items: center;
  justify-content: center;
  flex: 1;
  min-height: 0;
  padding: 24px;
  background: var(--dsw-alias-bg-base, var(--bg-document));
  overflow: hidden;
}

.dsh-settings-panel {
  position: relative;
  z-index: 1;
  display: grid;
  grid-template-columns: 212px minmax(0, 1fr);
  grid-template-rows: auto minmax(0, 1fr);
  grid-template-areas:
    'title header'
    'nav options';
  width: 824px;
  height: min(800px, calc(100vh - 48px));
  max-width: calc(100vw - 48px);
  border-radius: var(--dsw-radius-panel, 28px);
  overflow: hidden;
  background: var(--dsw-alias-bg-layer-2, var(--bg-elevated));
  box-shadow: var(--dsw-elevation-prominent, var(--shadow-pop));
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-subtle));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-family: var(--dsw-font-family, var(--font-ui));
}

.dsh-settings-panel--inline {
  height: min(800px, 100%);
  max-width: 100%;
}

.dsh-settings-panel:focus {
  outline: none;
}

.dsh-settings-title {
  grid-area: title;
  padding: 22px 12px 8px 24px;
  font-size: 16px;
  line-height: 24px;
  font-weight: 500;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.dsh-settings-nav {
  grid-area: nav;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  padding: 10px 12px 16px;
  box-sizing: border-box;
}

.dsh-settings-nav__list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-height: 0;
  overflow-y: auto;
}

.dsh-settings-nav__cell {
  display: flex;
  align-items: center;
  gap: 8px;
  height: 40px;
  padding: 9px 16px 9px 12px;
  box-sizing: border-box;
  border: none;
  border-radius: var(--dsw-radius-md, 12px);
  background: transparent;
  cursor: pointer;
  font-family: inherit;
  font-size: 14px;
  line-height: 22px;
  font-weight: 400;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  text-align: left;
  transition: background-color 120ms ease;
}

@media (hover: hover) {
  .dsh-settings-nav__cell:hover {
    background-color: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  }
}

.dsh-settings-nav__cell.is-active {
  background: var(--dsw-specific-sidebar-nav-item-active, var(--bg-active));
}

.dsh-settings-nav__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: none;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.dsh-settings-nav__cell.is-active .dsh-settings-nav__icon {
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.dsh-settings-nav__label {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}

.dsh-settings-header {
  grid-area: header;
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  height: 54px;
  padding: 16px 14px 8px 10px;
  box-sizing: border-box;
}

.dsh-settings-doc-btn {
  display: inline-flex;
  align-items: center;
  height: 28px;
  padding: 0 10px;
  border-radius: var(--dsw-radius-sm, 8px);
  border: 0.5px solid var(--dsw-alias-border-l3, var(--border-base));
  background: transparent;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-family: inherit;
  font-size: 12px;
  line-height: 18px;
  cursor: pointer;
  transition: background-color 120ms ease, color 120ms ease;
}

.dsh-settings-doc-btn:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.dsh-settings-raw {
  margin: 0;
  padding: 14px 16px;
  border-radius: var(--dsw-radius-lg, 16px);
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-subtle));
  background: var(--dsw-alias-bg-module-platform, var(--bg-code));
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 12.5px;
  line-height: 1.6;
  overflow: auto;
}

.dsh-settings-close {
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  padding: 0;
  border: none;
  border-radius: var(--dsw-radius-sm, 8px);
  background: transparent;
  cursor: pointer;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  transition: background-color 120ms ease;
}

@media (hover: hover) {
  .dsh-settings-close:hover {
    background-color: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  }
}

.dsh-settings-options {
  grid-area: options;
  min-width: 0;
  min-height: 0;
  padding: 0 24px 24px;
  overflow-y: auto;
}

@media (max-width: 767px) {
  .dsh-settings-panel {
    grid-template-columns: minmax(0, 1fr) auto;
    grid-template-rows: auto auto minmax(0, 1fr);
    grid-template-areas:
      'title header'
      'nav nav'
      'options options';
    width: 100%;
    max-width: none;
    height: 100%;
    border-radius: 0;
    border: none;
  }

  .dsh-settings-stage {
    padding: 0;
  }

  .dsh-settings-title {
    padding: 20px 0 0 16px;
  }

  .dsh-settings-header {
    height: auto;
    padding: 18px 16px 0 10px;
  }

  .dsh-settings-nav {
    padding: 0;
  }

  .dsh-settings-nav__list {
    flex-direction: row;
    gap: 4px;
    padding: 12px 16px 14px;
    overflow-x: auto;
    overflow-y: hidden;
    scrollbar-width: none;
  }

  .dsh-settings-nav__list::-webkit-scrollbar {
    display: none;
  }

  .dsh-settings-nav__cell {
    flex: 1 0 auto;
    justify-content: center;
    min-width: 96px;
    padding: 0 14px;
  }

  .dsh-settings-nav__label {
    flex: none;
  }

  .dsh-settings-options {
    padding: 0 16px 24px;
  }
}
</style>
