<script setup lang="ts">
/**
 * One session row in the sidebar: title, relative time, model, and a `⋯` menu.
 *
 * The row owns three interactions the React sidebar also offers: select, inline
 * rename (double-click the title, Enter commits, Escape cancels), and a menu
 * carrying rename / export / delete. Delete asks once in place instead of firing
 * immediately, so a stray click cannot destroy a session.
 */
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import type { SessionSummary } from '@/api/types'
import { formatDate, formatRelative } from '@/utils/format'
import Icon from '@/components/common/Icon.vue'

const props = defineProps<{ session: SessionSummary; active: boolean; busy?: boolean }>()
const emit = defineEmits<{
  select: [id: string]
  rename: [id: string, title: string]
  remove: [id: string]
  export: [id: string]
  compact: [id: string]
}>()

const title = computed(() => props.session.title?.trim() || '未命名会话')
const relative = computed(() => formatRelative(props.session.updatedAt || props.session.createdAt))
const exact = computed(() => formatDate(props.session.updatedAt || props.session.createdAt))
const model = computed(() => props.session.model ?? '—')

const menuOpen = ref(false)
const renaming = ref(false)
const draft = ref('')
const confirmDelete = ref(false)
const input = ref<HTMLInputElement | null>(null)
const root = ref<HTMLElement | null>(null)

function closeMenu(): void {
  menuOpen.value = false
  confirmDelete.value = false
}

function toggleMenu(event: MouseEvent): void {
  event.stopPropagation()
  menuOpen.value = !menuOpen.value
  confirmDelete.value = false
}

function startRename(): void {
  closeMenu()
  draft.value = title.value
  renaming.value = true
  void nextTick(() => {
    input.value?.focus()
    input.value?.select()
  })
}

function commitRename(): void {
  const next = draft.value.trim()
  renaming.value = false
  if (next === '' || next === title.value) return
  emit('rename', props.session.id, next)
}

function cancelRename(): void {
  renaming.value = false
  draft.value = ''
}

function requestDelete(): void {
  if (!confirmDelete.value) {
    confirmDelete.value = true
    return
  }
  closeMenu()
  emit('remove', props.session.id)
}

function exportJsonl(): void {
  closeMenu()
  emit('export', props.session.id)
}

/** Manual compaction only reaches the session this sidebar has open. */
const canCompact = computed(() => props.active && props.busy !== true)

function compactContext(): void {
  if (!canCompact.value) return
  closeMenu()
  emit('compact', props.session.id)
}

/** Clicking anywhere outside the row dismisses the menu. */
function onDocumentPointer(event: PointerEvent): void {
  if (!menuOpen.value) return
  const target = event.target
  if (root.value !== null && target instanceof Node && root.value.contains(target)) return
  closeMenu()
}

watch(menuOpen, (open) => {
  if (open) window.addEventListener('pointerdown', onDocumentPointer, true)
  else window.removeEventListener('pointerdown', onDocumentPointer, true)
})

onBeforeUnmount(() => window.removeEventListener('pointerdown', onDocumentPointer, true))

function onTitleDoubleClick(event: MouseEvent): void {
  event.stopPropagation()
  startRename()
}
</script>

<template>
  <div
    ref="root"
    class="item"
    :class="{ 'item--active': active }"
    role="button"
    tabindex="0"
    :data-session-id="session.id"
    @click="renaming ? undefined : emit('select', session.id)"
    @keydown.enter.prevent="renaming ? undefined : emit('select', session.id)"
    @keydown.space.prevent="renaming ? undefined : emit('select', session.id)"
    @contextmenu.prevent="startRename"
  >
    <div class="item__head">
      <input
        v-if="renaming"
        ref="input"
        v-model="draft"
        class="item__rename"
        :placeholder="title"
        aria-label="重命名会话"
        @click.stop
        @keydown.enter.prevent.stop="commitRename"
        @keydown.esc.prevent.stop="cancelRename"
        @blur="commitRename"
      />
      <span v-else class="item__title ellipsis" :title="title" @dblclick="onTitleDoubleClick">{{ title }}</span>

      <button
        v-if="!renaming"
        type="button"
        class="item__menu-button"
        :title="`会话操作：${title}`"
        aria-haspopup="menu"
        @click="toggleMenu"
      >
        <Icon name="dot" :size="10" />
        <span class="item__menu-dots" aria-hidden="true">···</span>
      </button>
    </div>

    <div class="item__meta">
      <span class="item__time" :title="exact">{{ relative }}</span>
      <span class="sep-dot" aria-hidden="true" />
      <span class="item__model ellipsis">{{ model }}</span>
      <span class="item__turns">{{ session.turnCount }} 轮</span>
    </div>

    <div v-if="menuOpen" class="item__menu" role="menu" @click.stop>
      <button type="button" class="item__menu-item" role="menuitem" @click="startRename">
        <Icon name="prompt" :size="12" />
        重命名
      </button>
      <button type="button" class="item__menu-item" role="menuitem" @click="exportJsonl">
        <Icon name="file" :size="12" />
        导出 JSONL
      </button>
      <button
        type="button"
        class="item__menu-item"
        role="menuitem"
        :disabled="!canCompact"
        :title="canCompact ? '压缩较早的上下文' : '先打开该会话，或等待当前轮次结束'"
        @click="compactContext"
      >
        <Icon name="layers" :size="12" />
        压缩上下文
      </button>
      <button
        type="button"
        class="item__menu-item item__menu-item--danger"
        role="menuitem"
        :aria-pressed="confirmDelete"
        @click="requestDelete"
      >
        <Icon name="trash" :size="12" />
        {{ confirmDelete ? '再点一次确认删除' : '删除' }}
      </button>
    </div>
  </div>
</template>

<style scoped>
.item {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 0;
  padding: 4px 6px 4px 9px;
  border-radius: var(--radius-sm);
  border: 1px solid transparent;
  cursor: pointer;
  transition: background var(--transition-fast), border-color var(--transition-fast);
}

.item:hover {
  background: var(--bg-hover);
}

.item--active {
  /* Half-strength tint plus a left bar: selection reads as a marker, not a slab. */
  background: color-mix(in srgb, var(--bg-selected) 55%, transparent);
  box-shadow: inset 2px 0 0 var(--accent);
}

.item__head {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.item__title {
  flex: 1;
  font-size: var(--text-base);
  line-height: 1.42;
  color: var(--text-primary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.item--active .item__title {
  font-weight: 550;
}

.item__rename {
  flex: 1;
  min-width: 0;
  height: 22px;
  padding: 0 6px;
  border-radius: var(--radius-xs);
  border: 1px solid var(--accent);
  background: var(--bg-elevated);
  color: var(--text-primary);
  font-size: var(--text-base);
}

.item__rename:focus {
  outline: none;
}

.item__menu-button {
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 20px;
  height: 18px;
  border-radius: var(--radius-xs);
  color: var(--text-muted);
  opacity: 0;
  transition: opacity var(--transition-fast), background var(--transition-fast), color var(--transition-fast);
}

.item__menu-button :deep(.icon) {
  display: none;
}

.item__menu-dots {
  font-size: 12px;
  line-height: 1;
  letter-spacing: 1px;
}

.item:hover .item__menu-button,
.item:focus-within .item__menu-button {
  opacity: 1;
}

.item__menu-button:hover {
  background: var(--bg-active);
  color: var(--text-primary);
}

.item__meta {
  display: flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  padding-left: 1px;
  font-size: 10.5px;
  line-height: 1.5;
  color: var(--text-muted);
}

.item__meta .sep-dot {
  width: 2px;
  height: 2px;
}

.item__time {
  flex: none;
}

.item__model {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.item__turns {
  flex: none;
}

.item__menu {
  position: absolute;
  z-index: 20;
  top: calc(100% + 2px);
  right: 4px;
  min-width: 160px;
  padding: 4px;
  display: flex;
  flex-direction: column;
  gap: 1px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border-base);
  background: var(--bg-elevated);
  box-shadow: var(--shadow-pop);
}

.item__menu-item {
  display: flex;
  align-items: center;
  gap: 7px;
  padding: 5px 8px;
  border-radius: var(--radius-xs);
  color: var(--text-secondary);
  font-size: var(--text-sm);
  text-align: left;
}

.item__menu-item:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.item__menu-item--danger {
  color: var(--danger);
}

.item__menu-item--danger[aria-pressed='true'] {
  background: var(--danger-soft);
}
</style>
