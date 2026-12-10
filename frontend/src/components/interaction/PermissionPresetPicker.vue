<script setup lang="ts">
/**
 * Session permission preset selector — Vue 3 port of `ui-permission-presets`.
 *
 * Renders a compact pill trigger showing a shield/lock glyph, semantic color
 * dot, and active preset label (`只读` / `工作区写入` / `完全权限`), opening an
 * upward popover listing all three presets with clear allowed vs gated copy.
 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import type { PermissionPreset } from '@/api/phase4'
import { useInteractionStore } from '@/stores/interaction'
import Icon from '@/components/common/Icon.vue'

interface PresetMeta {
  id: PermissionPreset
  label: string
  tone: 'blue' | 'green' | 'danger'
  summary: string
  allowed: string
  gated: string
}

const PRESETS: readonly PresetMeta[] = [
  {
    id: 'read-only',
    label: '仅可查看',
    tone: 'blue',
    summary: '安全浏览与分析，不直接改动工作区。',
    allowed: '读取文件、检索代码、查看目录',
    gated: '写入文件与执行终端命令均需人工审批',
  },
  {
    id: 'workspace-write',
    label: '工作区内修改',
    tone: 'green',
    summary: '日常开发默认预设，兼顾效率与安全边界。',
    allowed: '读写当前工作区内文件、常规只读命令',
    gated: '越界路径访问与高危终端命令需人工审批',
  },
  {
    id: 'danger-full-access',
    label: '完全权限',
    tone: 'danger',
    summary: '跳过审批拦截直接执行全部工具调用，请谨慎启用。',
    allowed: '所有文件修改与终端命令自动放行',
    gated: '无自动审批拦截（建议仅在受控沙箱内使用）',
  },
]

const props = defineProps<{
  sessionId: string
}>()

const interaction = useInteractionStore()
const rootEl = ref<HTMLElement | null>(null)
const open = ref(false)
const errorText = ref<string | null>(null)
const confirmFullAccessOpen = ref(false)
const fullAccessAck = ref(false)

const currentPreset = computed<PermissionPreset>(() => interaction.permissionOf(props.sessionId))
const currentMeta = computed<PresetMeta>(
  () => PRESETS.find((item) => item.id === currentPreset.value) ?? PRESETS[1]!,
)
const busy = computed(() => interaction.isSubmitting(`perm:${props.sessionId}`))

function toggleMenu(): void {
  if (busy.value) return
  open.value = !open.value
  errorText.value = null
}

function closeMenu(): void {
  open.value = false
}

function openMenu(): void {
  open.value = true
  errorText.value = null
}

defineExpose({ openMenu })

async function applyPreset(preset: PermissionPreset): Promise<void> {
  if (props.sessionId === '__draft__') {
    interaction.permissionBySession = {
      ...interaction.permissionBySession,
      __draft__: preset,
    }
    return
  }
  try {
    await interaction.setPermission(props.sessionId, preset)
  } catch (error) {
    errorText.value = error instanceof Error ? error.message : '更新权限预设失败'
  }
}

async function selectPreset(preset: PermissionPreset): Promise<void> {
  if (preset === currentPreset.value) {
    closeMenu()
    return
  }
  errorText.value = null
  closeMenu()
  if (preset === 'danger-full-access') {
    fullAccessAck.value = false
    confirmFullAccessOpen.value = true
    return
  }
  await applyPreset(preset)
}

function cancelFullAccess(): void {
  confirmFullAccessOpen.value = false
  fullAccessAck.value = false
}

async function confirmEnableFullAccess(): Promise<void> {
  if (!fullAccessAck.value) return
  confirmFullAccessOpen.value = false
  fullAccessAck.value = false
  await applyPreset('danger-full-access')
}

function onDocumentClick(event: MouseEvent): void {
  if (!open.value) return
  const target = event.target as Node | null
  if (rootEl.value && target && !rootEl.value.contains(target)) {
    closeMenu()
  }
}

function onDocumentKeydown(event: KeyboardEvent): void {
  if (open.value && event.key === 'Escape') {
    event.stopPropagation()
    closeMenu()
  }
}

onMounted(() => {
  document.addEventListener('mousedown', onDocumentClick)
  document.addEventListener('keydown', onDocumentKeydown)
})

onBeforeUnmount(() => {
  document.removeEventListener('mousedown', onDocumentClick)
  document.removeEventListener('keydown', onDocumentKeydown)
})
</script>

<template>
  <div ref="rootEl" class="perm-picker" :data-open="open || undefined">
    <button
      type="button"
      class="perm-picker__trigger"
      :class="`perm-picker__trigger--${currentMeta.tone}`"
      :disabled="busy"
      :aria-expanded="open"
      aria-haspopup="listbox"
      :title="`权限模式：${currentMeta.label}`"
      @click="toggleMenu"
    >
      <svg
        v-if="currentMeta.id === 'read-only'"
        class="perm-picker__shield"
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
        <rect x="5" y="11" width="14" height="10" rx="2" />
        <path d="M8 11V7a4 4 0 0 1 8 0v4" />
      </svg>
      <svg
        v-else
        class="perm-picker__shield"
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
        <path d="M12 3l7 3v5c0 4.5-3 8.2-7 10-4-1.8-7-5.5-7-10V6l7-3z" />
        <path v-if="currentMeta.id === 'danger-full-access'" d="M12 8.5v4M12 15.5h.01" />
        <path v-else d="M9.5 12.2l1.8 1.8 3.4-3.6" />
      </svg>

      <span class="perm-picker__label">{{ currentMeta.label }}</span>
      <Icon
        name="chevronDown"
        :size="12"
        class="perm-picker__chevron"
        :class="{ 'perm-picker__chevron--open': open }"
      />
    </button>

    <div
      v-if="open"
      class="perm-picker__popover"
      role="listbox"
      aria-label="选择访问模式"
    >
      <div class="perm-picker__list">
        <button
          v-for="item in PRESETS"
          :key="item.id"
          type="button"
          role="option"
          class="perm-picker__option"
          :class="{ 'perm-picker__option--active': item.id === currentPreset }"
          :aria-selected="item.id === currentPreset"
          :title="item.summary"
          @click="selectPreset(item.id)"
        >
          <span class="perm-picker__option-title">
            <svg
              v-if="item.id === 'read-only'"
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
              <path d="M12 3l7 3v5c0 4.5-3 8.2-7 10-4-1.8-7-5.5-7-10V6l7-3z" />
              <path d="m9.5 12.2 1.8 1.8 3.4-3.6" />
            </svg>
            <svg
              v-else-if="item.id === 'workspace-write'"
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
              <path d="M12 3l7 3v5c0 4.5-3 8.2-7 10-4-1.8-7-5.5-7-10V6l7-3z" />
              <path d="M9.5 12h5" />
            </svg>
            <svg
              v-else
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
              <path d="M12 3l7 3v5c0 4.5-3 8.2-7 10-4-1.8-7-5.5-7-10V6l7-3z" />
              <path d="M12 8.5v4M12 15.5h.01" />
            </svg>
            <span>{{ item.label }}</span>
          </span>
          <span v-if="item.id === currentPreset" class="perm-picker__check" aria-hidden="true">
            <Icon name="check" :size="14" />
          </span>
        </button>
      </div>

      <div v-if="errorText" class="perm-picker__error" role="alert">
        {{ errorText }}
      </div>
    </div>

    <Teleport to="body">
      <div v-if="confirmFullAccessOpen" class="perm-confirm-overlay" role="presentation">
        <div class="perm-confirm-mask" @click="cancelFullAccess" />
        <div
          class="perm-confirm-dialog"
          role="dialog"
          aria-modal="true"
          aria-labelledby="perm-full-confirm-title"
        >
          <h3 id="perm-full-confirm-title" class="perm-confirm-title">确认启用完全权限？</h3>
          <p class="perm-confirm-desc">
            启用完全权限后，智能体将减少确认步骤，并且可以直接执行更多操作，包括敏感操作、文件修改或外部命令。仅建议在你信任当前任务时使用。
          </p>
          <label class="perm-confirm-check">
            <input v-model="fullAccessAck" type="checkbox" />
            <span>我已了解风险，并愿意继续</span>
          </label>
          <div class="perm-confirm-actions">
            <button type="button" class="perm-confirm-btn" @click="cancelFullAccess">取消</button>
            <button
              type="button"
              class="perm-confirm-btn perm-confirm-btn--danger"
              :disabled="!fullAccessAck"
              @click="confirmEnableFullAccess"
            >
              启用完全权限
            </button>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>

<style scoped>
.perm-picker {
  position: relative;
  display: inline-flex;
  align-items: center;
}

.perm-picker__trigger {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 28px;
  padding: 0 8px;
  border: none;
  border-radius: var(--dsw-radius-sm, 8px);
  background: transparent;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-family: var(--dsw-font-family, var(--font-ui));
  font-size: 13px;
  font-weight: 400;
  line-height: 20px;
  white-space: nowrap;
  cursor: pointer;
  transition:
    background-color var(--transition-fast, 120ms ease),
    color var(--transition-fast, 120ms ease);
}

.perm-picker__label {
  display: var(--dsh-composer-perm-text-display, inline);
  white-space: nowrap;
}

.perm-picker__trigger:hover:not(:disabled) {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.perm-picker__trigger:focus-visible {
  outline: 2px solid var(--accent, var(--dsw-static-deepseek-450));
  outline-offset: 1px;
}

.perm-picker__trigger:disabled {
  opacity: 0.6;
  cursor: default;
}

.perm-picker__trigger--danger {
  color: var(--dsw-alias-state-error-primary, var(--danger));
}

.perm-picker__shield {
  flex: none;
  opacity: 0.88;
}

.perm-picker__dot {
  flex: none;
  width: 7px;
  height: 7px;
  border-radius: 50%;
}

.perm-confirm-overlay {
  position: fixed;
  inset: 0;
  z-index: 1200;
  display: flex;
  align-items: center;
  justify-content: center;
}

.perm-confirm-mask {
  position: absolute;
  inset: 0;
  background: var(--dsw-alias-bg-mask-1, rgb(0 0 0 / 28%));
  backdrop-filter: blur(2px);
}

.perm-confirm-dialog {
  position: relative;
  z-index: 1;
  width: min(440px, calc(100vw - 32px));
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

.perm-confirm-title {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  line-height: 24px;
}

.perm-confirm-desc {
  margin: 0;
  font-size: 13.5px;
  line-height: 1.6;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.perm-confirm-check {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  cursor: pointer;
  user-select: none;
}

.perm-confirm-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 6px;
}

.perm-confirm-btn {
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

.perm-confirm-btn:hover:not(:disabled) {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.perm-confirm-btn--danger {
  border-color: transparent;
  background: var(--dsw-alias-state-error-primary, var(--danger, #dc2626));
  color: #ffffff;
}

.perm-confirm-btn--danger:hover:not(:disabled) {
  filter: brightness(0.95);
}

.perm-confirm-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.perm-picker__dot--blue {
  background: var(--dsw-static-blue-500, #3b82f6);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--dsw-static-blue-500, #3b82f6) 20%, transparent);
}

.perm-picker__dot--green {
  background: var(--success, var(--dsw-static-green-500, #22c55e));
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--success, #22c55e) 22%, transparent);
}

.perm-picker__dot--danger {
  background: var(--danger, var(--dsw-static-red-400, #f25a5a));
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--danger, #f25a5a) 24%, transparent);
}

.perm-picker__label {
  white-space: nowrap;
}

.perm-picker__chevron {
  color: var(--text-muted, var(--dsw-alias-label-caption));
  transition: transform 140ms ease;
}

.perm-picker__chevron--open {
  transform: rotate(180deg);
}

.perm-picker__popover {
  position: absolute;
  left: 0;
  bottom: calc(100% + 8px);
  z-index: 120;
  min-width: 176px;
  max-width: calc(100vw - 24px);
  padding: 6px;
  border: 0.5px solid var(--border-base, var(--dsw-alias-border-l2));
  border-radius: var(--dsw-radius-lg, 14px);
  background: var(--bg-elevated, var(--dsw-specific-input-major));
  box-shadow: var(--shadow-pop, 0 12px 36px rgb(0 0 0 / 16%));
}

.perm-picker__list {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.perm-picker__option {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  width: 100%;
  height: 36px;
  padding: 0 10px;
  border: 0;
  border-radius: 9px;
  background: transparent;
  color: var(--text-primary, var(--dsw-alias-label-primary));
  text-align: left;
  cursor: pointer;
  transition: background-color 120ms ease;
}

.perm-picker__option:hover,
.perm-picker__option--active {
  background: var(--bg-hover, var(--dsw-alias-interactive-bg-hover));
}

.perm-picker__option-title {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  font-weight: 400;
  white-space: nowrap;
}

.perm-picker__check {
  display: inline-flex;
  color: var(--text-primary, var(--dsw-alias-label-primary));
  color: var(--accent-text, var(--dsw-static-deepseek-450));
}

.perm-picker__option-desc {
  margin: 0;
  color: var(--text-secondary, var(--dsw-alias-label-secondary));
  font-size: 12px;
  line-height: 1.45;
}

.perm-picker__option-rules {
  display: flex;
  flex-direction: column;
  gap: 2px;
  margin-top: 2px;
}

.perm-picker__rule {
  color: var(--text-muted, var(--dsw-alias-label-tertiary));
  font-size: 11px;
  line-height: 1.4;
}

.perm-picker__rule strong {
  color: var(--text-secondary, var(--dsw-alias-label-secondary));
  font-weight: 500;
}

.perm-picker__error {
  margin-top: 4px;
  padding: 6px 8px;
  border-radius: var(--radius-sm, 6px);
  background: var(--danger-soft, var(--dsw-static-red-400-a12));
  color: var(--danger, var(--dsw-static-red-400));
  font-size: 11.5px;
}
</style>
