<script setup lang="ts">
/**
 * Model, Reasoning Effort & Agent Team picker — 1:1 Vue 3 port of DeepSeek Harness
 * `ui-model-selection` cascading menu (`step_144_shot_2_orig_composer_model_menu_visible.png`).
 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { storeToRefs } from 'pinia'
import { useCatalogStore } from '@/stores/catalog'
import { useInteractionStore } from '@/stores/interaction'
import { useSessionStore } from '@/stores/session'
import { useSettingsStore } from '@/stores/settings'
import Icon from '@/components/common/Icon.vue'

type MenuView = 'root' | 'model' | 'effort'

interface EffortOption {
  id: string
  name: string
  description?: string | null
}

const FALLBACK_EFFORTS: readonly EffortOption[] = [
  { id: 'off', name: 'Off' },
  { id: 'low', name: 'Low' },
  { id: 'high', name: 'High' },
  { id: 'max', name: 'Max' },
]

const catalog = useCatalogStore()
const interaction = useInteractionStore()
const sessionStore = useSessionStore()
const settings = useSettingsStore()
const { providers, models, loading: catalogLoading } = storeToRefs(catalog)
const { sessionId, sessionModel, header, events } = storeToRefs(sessionStore)
const {
  provider: defaultProvider,
  model: defaultModel,
  reasoningEffort: defaultReasoningEffort,
  saving: settingsSaving,
} = storeToRefs(settings)

const switching = ref(false)
const open = ref(false)
const view = ref<MenuView>('root')
const confirmDisableTeamOpen = ref(false)
const rootEl = ref<HTMLElement | null>(null)

const effectiveSessionId = computed(() => sessionId.value ?? '__draft__')
const isSubagentSession = computed(() => header.value?.origin === 'subagent')
const teamEnabled = computed(() => interaction.teamModeOf(effectiveSessionId.value))
const teamBusy = computed(() => interaction.isSubmitting(`team:${effectiveSessionId.value}`))

const activeProvider = computed(() =>
  sessionId.value !== null ? sessionModel.value.provider : defaultProvider.value,
)
const activeModel = computed(() =>
  sessionId.value !== null ? sessionModel.value.model : defaultModel.value,
)
const currentModelEntry = computed(() =>
  models.value.find(
    (entry) => entry.provider === activeProvider.value && entry.id === activeModel.value,
  ),
)
const reasoningMeta = computed(() => currentModelEntry.value?.reasoning ?? null)
const effortOptions = computed<readonly EffortOption[]>(() => {
  const declared = reasoningMeta.value?.efforts
  if (Array.isArray(declared) && declared.length > 0) return declared
  return FALLBACK_EFFORTS
})
const activeEffortId = computed(() => {
  const explicit =
    sessionId.value !== null
      ? (sessionModel.value.reasoningEffort ?? null)
      : defaultReasoningEffort.value
  if (typeof explicit === 'string' && explicit !== '') return explicit
  const modelDefault = reasoningMeta.value?.defaultEffort
  if (typeof modelDefault === 'string' && modelDefault !== '') return modelDefault
  if (typeof defaultReasoningEffort.value === 'string' && defaultReasoningEffort.value !== '') {
    return defaultReasoningEffort.value
  }
  return 'high'
})
const activeEffortLabel = computed(() => {
  const found = effortOptions.value.find((opt) => opt.id === activeEffortId.value)
  if (found) return found.name
  const id = activeEffortId.value
  return id.length > 0 ? id.charAt(0).toUpperCase() + id.slice(1) : 'High'
})
const saving = computed(() => switching.value || settingsSaving.value)

const currentModelLabel = computed(() => {
  if (activeProvider.value === 'mock') return 'Mock 离线演示'
  return currentModelEntry.value?.name || activeModel.value || 'DeepSeek-V4.1-Flash'
})

const groupedModels = computed(() => {
  const provs = providers.value.length > 0 ? providers.value : [{ id: 'deepseek', name: 'DeepSeek' }]
  return provs
    .map((p) => ({
      provider: p,
      items: models.value.filter((m) => m.provider === p.id),
    }))
    .filter((g) => g.items.length > 0)
})

function toggleOpen(): void {
  open.value = !open.value
  if (open.value) view.value = 'root'
}

function openPicker(initialView: MenuView = 'root'): void {
  open.value = true
  view.value = initialView
}

defineExpose({ openPicker })

async function pickModel(providerId: string, modelId: string): Promise<void> {
  open.value = false
  view.value = 'root'
  if (providerId === activeProvider.value && modelId === activeModel.value) return
  const targetEntry = models.value.find(
    (entry) => entry.provider === providerId && entry.id === modelId,
  )
  const targetDefaultEffort = targetEntry?.reasoning?.defaultEffort ?? undefined
  if (sessionId.value !== null) {
    switching.value = true
    try {
      const ok = await sessionStore.setSessionModel(providerId, modelId, targetDefaultEffort)
      if (ok) {
        void settings.save({
          provider: providerId,
          model: modelId,
          ...(targetDefaultEffort !== undefined ? { reasoningEffort: targetDefaultEffort } : {}),
        })
      }
    } finally {
      switching.value = false
    }
    return
  }
  await settings.save({
    provider: providerId,
    model: modelId,
    ...(targetDefaultEffort !== undefined ? { reasoningEffort: targetDefaultEffort } : {}),
  })
}

async function pickEffort(effortId: string): Promise<void> {
  open.value = false
  view.value = 'root'
  if (sessionId.value !== null) {
    switching.value = true
    try {
      const ok = await sessionStore.setSessionModel(
        activeProvider.value,
        activeModel.value,
        effortId,
      )
      if (ok) {
        void settings.save({
          provider: activeProvider.value,
          model: activeModel.value,
          reasoningEffort: effortId,
        })
      }
    } finally {
      switching.value = false
    }
    return
  }
  await settings.save({ reasoningEffort: effortId })
}

async function toggleTeam(): Promise<void> {
  if (teamBusy.value) return
  const next = !teamEnabled.value
  // Official `ui-agent-team/TeamModeToggle.tsx`: disabling mid-conversation warns about cache reuse.
  if (!next && sessionId.value !== null && events.value.length > 0) {
    open.value = false
    view.value = 'root'
    confirmDisableTeamOpen.value = true
    return
  }
  await interaction.setTeamMode(effectiveSessionId.value, next)
}

async function confirmDisableTeam(): Promise<void> {
  confirmDisableTeamOpen.value = false
  await interaction.setTeamMode(effectiveSessionId.value, false)
}

function onDocClick(event: MouseEvent): void {
  if (!open.value) return
  const target = event.target
  if (rootEl.value && target instanceof Node && rootEl.value.contains(target)) return
  open.value = false
  view.value = 'root'
}

onMounted(() => {
  if (!catalog.loaded) void catalog.load()
  window.addEventListener('pointerdown', onDocClick, true)
})

onBeforeUnmount(() => {
  window.removeEventListener('pointerdown', onDocClick, true)
})
</script>

<template>
  <div ref="rootEl" class="model-picker">
    <button
      type="button"
      class="model-picker__trigger"
      :class="{ 'is-open': open }"
      :disabled="catalogLoading"
      :aria-expanded="open"
      aria-haspopup="menu"
      :aria-label="`模型：${currentModelLabel}${activeEffortId !== 'off' ? ` (${activeEffortLabel})` : ''}`"
      :title="`${currentModelLabel}${activeEffortId !== 'off' ? ` · ${activeEffortLabel}` : ''}`"
      @click="toggleOpen"
    >
      <svg
        class="model-picker__icon"
        width="16"
        height="16"
        viewBox="0 0 16 16"
        fill="none"
        stroke="currentColor"
        stroke-width="1.25"
        aria-hidden="true"
      >
        <ellipse vector-effect="non-scaling-stroke" cx="7" cy="4" rx="5.5" ry="2" />
        <path vector-effect="non-scaling-stroke" d="M1.5 4V12C1.5 13.1 4 14 7 14H8.5M12.5 4V8M1.5 8C1.5 9.1 4 10 7 10H8.5" />
        <path
          vector-effect="non-scaling-stroke"
          stroke-miterlimit="10"
          d="M12.8936 10.0361L13.2061 10.5566C13.2296 10.5959 13.2651 10.6562 13.3027 10.707C13.3469 10.7666 13.4148 10.8431 13.5195 10.9023C13.6244 10.9617 13.725 10.9801 13.7988 10.9873C13.8619 10.9934 13.9318 10.9932 13.9775 10.9932H14.6162L14.8896 11.4502L14.5947 11.9443C14.5698 11.9859 14.5312 12.0483 14.5029 12.1084C14.4781 12.1611 14.4514 12.2312 14.4395 12.3164L14.4326 12.4072L14.4395 12.4971C14.4514 12.5825 14.4781 12.6532 14.5029 12.7061C14.5312 12.7661 14.5689 12.8287 14.5938 12.8701L14.8896 13.3633L14.6162 13.8213H13.9775C13.9318 13.8213 13.8619 13.821 13.7988 13.8271C13.7433 13.8326 13.6728 13.8442 13.5967 13.875L13.5195 13.9121C13.4148 13.9714 13.3469 14.0478 13.3027 14.1074C13.2651 14.1583 13.2296 14.2186 13.2061 14.2578L12.8936 14.7783H12.3115L11.999 14.2578C11.9755 14.2186 11.9401 14.1583 11.9023 14.1074C11.8693 14.0628 11.823 14.0083 11.7578 13.959L11.6855 13.9121L11.6074 13.875C11.5316 13.8445 11.4615 13.8325 11.4062 13.8271C11.3432 13.821 11.2733 13.8213 11.2275 13.8213H10.5889L10.3135 13.3633L10.6104 12.8701C10.6352 12.8287 10.6739 12.7661 10.7021 12.7061C10.7352 12.6357 10.7724 12.534 10.7725 12.4072C10.7724 12.2804 10.7352 12.1788 10.7021 12.1084C10.6739 12.0483 10.6353 11.9859 10.6104 11.9443L10.3135 11.4502L10.5889 10.9932H11.2275C11.2733 10.9932 11.3432 10.9934 11.4062 10.9873C11.4801 10.9801 11.5808 10.9616 11.6855 10.9023C11.7903 10.843 11.8582 10.7666 11.9023 10.707C11.94 10.6562 11.9755 10.5959 11.999 10.5566L12.3115 10.0361H12.8936Z"
        />
      </svg>
      <span class="model-picker__name ellipsis">{{ currentModelLabel }}</span>
      <span v-if="activeEffortId !== 'off'" class="model-picker__effort">{{ activeEffortLabel }}</span>
      <Icon name="chevronDown" :size="12" class="model-picker__chevron" :class="{ 'is-open': open }" />
      <Icon v-if="saving" name="refresh" :size="11" class="model-picker__spin" />
    </button>

    <div v-if="open" class="model-picker__menu" role="menu" aria-label="模型与推理等级">
      <!-- Root 3-row cascading view (exact 1:1 match to 3080) -->
      <template v-if="view === 'root'">
        <button type="button" class="model-picker__row" role="menuitem" @click="view = 'model'">
          <span class="model-picker__row-label">模型</span>
          <span class="model-picker__row-val">
            <span class="ellipsis">{{ currentModelLabel }}</span>
            <span class="model-picker__arrow">›</span>
          </span>
        </button>

        <button type="button" class="model-picker__row" role="menuitem" @click="view = 'effort'">
          <span class="model-picker__row-label">推理等级</span>
          <span class="model-picker__row-val">
            <span>{{ activeEffortLabel }}</span>
            <span class="model-picker__arrow">›</span>
          </span>
        </button>

        <button
          v-if="!isSubagentSession"
          type="button"
          class="model-picker__row"
          role="menuitem"
          :disabled="teamBusy"
          @click="toggleTeam"
        >
          <span class="model-picker__row-label">智能体团队协作</span>
          <span class="model-picker__row-val">
            <span :class="{ 'model-picker__team-on': teamEnabled }">{{ teamEnabled ? '已开启' : '关闭' }}</span>
            <span class="model-picker__arrow">›</span>
          </span>
        </button>
      </template>

      <!-- Subview: Models -->
      <template v-else-if="view === 'model'">
        <button type="button" class="model-picker__back" @click="view = 'root'">‹ 模型</button>
        <div v-for="group in groupedModels" :key="group.provider.id" class="model-picker__group">
          <div class="model-picker__group-title">{{ group.provider.name }}</div>
          <button
            v-for="item in group.items"
            :key="item.provider + '/' + item.id"
            type="button"
            class="model-picker__item"
            :class="{ 'is-active': item.provider === activeProvider && item.id === activeModel }"
            role="menuitem"
            @click="pickModel(item.provider, item.id)"
          >
            <span class="ellipsis">{{ item.name || item.id }}</span>
            <Icon
              v-if="item.provider === activeProvider && item.id === activeModel"
              name="check"
              :size="13"
              class="model-picker__check"
            />
          </button>
        </div>
      </template>

      <!-- Subview: Reasoning Effort -->
      <template v-else>
        <button type="button" class="model-picker__back" @click="view = 'root'">‹ 推理等级</button>
        <button
          v-for="opt in effortOptions"
          :key="opt.id"
          type="button"
          class="model-picker__item"
          :class="{ 'is-active': activeEffortId === opt.id }"
          :title="opt.description || undefined"
          role="menuitem"
          @click="pickEffort(opt.id)"
        >
          <span>{{ opt.id === 'off' ? '关闭 (Off)' : opt.name }}</span>
          <Icon v-if="activeEffortId === opt.id" name="check" :size="13" class="model-picker__check" />
        </button>
      </template>
    </div>

    <Teleport to="body">
      <div v-if="confirmDisableTeamOpen" class="team-confirm-overlay" role="presentation">
        <div class="team-confirm-mask" @click="confirmDisableTeamOpen = false" />
        <div
          class="team-confirm-dialog"
          role="dialog"
          aria-modal="true"
          aria-labelledby="team-disable-title"
        >
          <h3 id="team-disable-title" class="team-confirm-title">确认关闭智能体团队协作？</h3>
          <p class="team-confirm-desc">
            关闭后，当前会话将停止提供团队共享任务看板工具与协作指引，并且可能影响后续对话的提示词缓存复用。确定要关闭吗？
          </p>
          <div class="team-confirm-actions">
            <button type="button" class="team-confirm-btn" @click="confirmDisableTeamOpen = false">
              取消
            </button>
            <button
              type="button"
              class="team-confirm-btn team-confirm-btn--primary"
              @click="confirmDisableTeam"
            >
              确认关闭
            </button>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>

<style scoped>
.model-picker {
  position: relative;
  display: inline-flex;
  align-items: center;
}

.model-picker__trigger {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  max-width: 360px;
  height: 28px;
  padding: 0 6px 0 8px;
  border: none;
  border-radius: var(--dsw-radius-sm, 8px);
  background: transparent;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-size: 13px;
  font-weight: 500;
  white-space: nowrap;
  cursor: pointer;
  transition: background var(--transition-fast), color var(--transition-fast);
}

.model-picker__trigger:hover:not(:disabled),
.model-picker__trigger.is-open {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

/* Official DSH compact glyph: replaces model name + effort when composer row cannot fit both. */
.model-picker__icon {
  display: var(--dsh-composer-model-icon-display, none);
  flex: none;
}

.model-picker__name,
.model-picker__effort {
  display: var(--dsh-composer-model-text-display, block);
}

.model-picker__effort {
  flex-shrink: 1000;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 400;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.model-picker__chevron {
  flex: none;
  opacity: 0.7;
  transition: transform 140ms ease;
}

.model-picker__chevron.is-open {
  transform: rotate(180deg);
}

.model-picker__spin {
  flex: none;
  animation: dsh-blink 1s linear infinite;
}

.model-picker__menu {
  position: absolute;
  right: 0;
  bottom: calc(100% + 8px);
  z-index: 60;
  min-width: 248px;
  max-width: 300px;
  max-height: 320px;
  overflow-y: auto;
  padding: 6px;
  border-radius: var(--dsw-radius-lg, 14px);
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  background: var(--dsw-specific-input-major, var(--bg-elevated));
  box-shadow: var(--dsw-elevation-panel, var(--shadow-pop));
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.model-picker__row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  height: 36px;
  padding: 0 10px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 13px;
  cursor: pointer;
}

.model-picker__row:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.model-picker__row-label {
  flex: none;
}

.model-picker__row-val {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 12.5px;
}

.model-picker__arrow {
  font-size: 14px;
  line-height: 1;
}

.model-picker__back {
  display: flex;
  align-items: center;
  height: 28px;
  padding: 0 8px;
  margin-bottom: 4px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-size: 12px;
  font-weight: 500;
  text-align: left;
  cursor: pointer;
}

.model-picker__back:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.model-picker__group {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.model-picker__group-title {
  padding: 2px 8px;
  font-size: 11px;
  font-weight: 500;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.model-picker__item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  height: 32px;
  padding: 0 8px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 13px;
  text-align: left;
  cursor: pointer;
}

.model-picker__item:hover,
.model-picker__item.is-active {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.model-picker__check {
  flex: none;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.model-picker__team-on {
  color: var(--dsw-alias-state-business-primary, var(--accent, #2563eb));
  font-weight: 500;
}

.team-confirm-overlay {
  position: fixed;
  inset: 0;
  z-index: 1200;
  display: flex;
  align-items: center;
  justify-content: center;
}

.team-confirm-mask {
  position: absolute;
  inset: 0;
  background: var(--dsw-alias-bg-mask-1, rgb(0 0 0 / 28%));
  backdrop-filter: blur(2px);
}

.team-confirm-dialog {
  position: relative;
  z-index: 1;
  width: min(430px, calc(100vw - 32px));
  padding: 20px 22px 18px;
  border-radius: var(--dsw-radius-xl, 20px);
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  background: var(--dsw-alias-bg-layer-2, var(--bg-elevated));
  box-shadow: var(--dsw-elevation-prominent, var(--shadow-pop));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.team-confirm-title {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  line-height: 24px;
}

.team-confirm-desc {
  margin: 0;
  font-size: 13.5px;
  line-height: 1.6;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.team-confirm-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 6px;
}

.team-confirm-btn {
  height: 34px;
  padding: 0 14px;
  border-radius: var(--dsw-radius-md, 10px);
  border: 0.5px solid var(--dsw-alias-border-l3, var(--border-base));
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
}

.team-confirm-btn:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.team-confirm-btn--primary {
  border-color: transparent;
  background: var(--dsw-alias-button-primary-fill, #0f1115);
  color: var(--dsw-alias-label-primary-foreground, #ffffff);
}

.team-confirm-btn--primary:hover {
  background: var(--dsw-alias-button-primary-hover, #27292e);
}
</style>
