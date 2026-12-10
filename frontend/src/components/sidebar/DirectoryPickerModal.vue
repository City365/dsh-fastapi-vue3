<script setup lang="ts">
/**
 * Host directory browser modal — Vue 3 port of DeepSeek Harness
 * `ui-directory-picker-browse`.
 *
 * Navigates host directories through `browseDirectory()`, renders clickable
 * breadcrumbs + manual path entry, parent `..` navigation, Git repository
 * badges, quick filtering, and confirms the active directory.
 */
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { browseDirectory, type BrowseDirectoryResponse, type DirectoryEntry } from '@/api/workspace'
import Icon from '@/components/common/Icon.vue'

const props = withDefaults(
  defineProps<{
    open: boolean
    initialPath?: string
    title?: string
  }>(),
  {
    initialPath: undefined,
    title: '选择工作区目录',
  },
)

const emit = defineEmits<{
  select: [path: string]
  close: []
}>()

const currentPath = ref('')
const pathInput = ref('')
const parentPath = ref<string | null>(null)
const entries = ref<DirectoryEntry[]>([])
const filterText = ref('')
const loading = ref(false)
const error = ref<string | null>(null)
const pathField = ref<HTMLInputElement | null>(null)

let activeController: AbortController | null = null

interface BreadcrumbSegment {
  label: string
  path: string
}

const breadcrumbs = computed<BreadcrumbSegment[]>(() => {
  const raw = currentPath.value.trim()
  if (raw === '') return []
  const isWin = /^[A-Za-z]:[\\/]/.test(raw) || raw.includes('\\')
  const sep = isWin ? '\\' : '/'
  const normalized = raw.replace(/[\\/]+/g, '/')
  const parts = normalized.split('/').filter(Boolean)

  if (isWin) {
    const segs: BreadcrumbSegment[] = []
    let acc = ''
    for (let i = 0; i < parts.length; i += 1) {
      const part = parts[i]!
      if (i === 0 && /^[A-Za-z]:$/.test(part)) {
        acc = `${part}${sep}`
        segs.push({ label: part, path: acc })
      } else {
        acc = acc.endsWith(sep) ? `${acc}${part}` : `${acc}${sep}${part}`
        segs.push({ label: part, path: acc })
      }
    }
    return segs
  }

  const segs: BreadcrumbSegment[] = [{ label: '/', path: '/' }]
  let acc = ''
  for (const part of parts) {
    acc = `${acc}/${part}`
    segs.push({ label: part, path: acc })
  }
  return segs
})

const visibleEntries = computed<DirectoryEntry[]>(() => {
  const dirsOnly = entries.value.filter((entry) => entry.isDir)
  const query = filterText.value.trim().toLowerCase()
  const filtered = query === ''
    ? dirsOnly
    : dirsOnly.filter((entry) => entry.name.toLowerCase().includes(query))
  return [...filtered].sort((a, b) => {
    const aHidden = a.name.startsWith('.')
    const bHidden = b.name.startsWith('.')
    if (aHidden !== bHidden) return aHidden ? 1 : -1
    return a.name.localeCompare(b.name, undefined, { sensitivity: 'base' })
  })
})

async function loadPath(target?: string): Promise<void> {
  if (activeController !== null) {
    activeController.abort()
    activeController = null
  }
  const controller = new AbortController()
  activeController = controller
  loading.value = true
  error.value = null
  try {
    const res: BrowseDirectoryResponse = await browseDirectory(target, controller.signal)
    if (controller.signal.aborted) return
    currentPath.value = res.current
    pathInput.value = res.current
    parentPath.value = res.parent
    entries.value = res.entries ?? []
    filterText.value = ''
  } catch (err) {
    if (controller.signal.aborted) return
    error.value = err instanceof Error ? err.message : '无法读取目录'
  } finally {
    if (activeController === controller) {
      activeController = null
      loading.value = false
    }
  }
}

function submitPathInput(): void {
  const next = pathInput.value.trim()
  if (next === '') return
  void loadPath(next)
}

function goParent(): void {
  if (parentPath.value !== null) {
    void loadPath(parentPath.value)
  }
}

function enterDirectory(entry: DirectoryEntry): void {
  if (!entry.isDir) return
  void loadPath(entry.path)
}

function confirmSelection(): void {
  const chosen = currentPath.value.trim() || pathInput.value.trim()
  if (chosen === '') return
  emit('select', chosen)
}

function onKeydown(event: KeyboardEvent): void {
  if (!props.open) return
  if (event.key === 'Escape') {
    event.preventDefault()
    emit('close')
  }
}

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      window.addEventListener('keydown', onKeydown)
      void loadPath(props.initialPath)
      void nextTick(() => pathField.value?.focus())
    } else {
      window.removeEventListener('keydown', onKeydown)
      if (activeController !== null) {
        activeController.abort()
        activeController = null
      }
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
  if (activeController !== null) activeController.abort()
})
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="picker-backdrop"
      role="dialog"
      aria-modal="true"
      :aria-label="title"
      @click.self="emit('close')"
    >
      <div class="picker-dialog">
        <header class="picker-header">
          <div class="picker-header__title">
            <svg class="picker-header__icon" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" />
            </svg>
            <h2>{{ title }}</h2>
          </div>
          <button type="button" class="picker-icon-btn" title="关闭" aria-label="关闭" @click="emit('close')">
            <Icon name="x" :size="15" />
          </button>
        </header>

        <form class="picker-pathbar" @submit.prevent="submitPathInput">
          <button
            type="button"
            class="picker-nav-btn"
            :disabled="parentPath === null || loading"
            title="返回上级目录"
            @click="goParent"
          >
            ..
          </button>
          <input
            ref="pathField"
            v-model="pathInput"
            type="text"
            class="picker-path-input"
            placeholder="输入绝对路径后回车跳转…"
            spellcheck="false"
            aria-label="目录路径"
          />
          <button type="submit" class="picker-go-btn" :disabled="loading || pathInput.trim() === ''">
            前往
          </button>
          <button
            type="button"
            class="picker-icon-btn"
            title="刷新当前目录"
            :disabled="loading"
            @click="loadPath(currentPath || undefined)"
          >
            <Icon name="refresh" :size="14" />
          </button>
        </form>

        <nav v-if="breadcrumbs.length > 0" class="picker-breadcrumbs" aria-label="目录层级">
          <template v-for="(seg, idx) in breadcrumbs" :key="seg.path">
            <span v-if="idx > 0" class="picker-breadcrumbs__sep" aria-hidden="true">/</span>
            <button
              type="button"
              class="picker-breadcrumbs__item"
              :class="{ 'picker-breadcrumbs__item--current': idx === breadcrumbs.length - 1 }"
              :title="seg.path"
              @click="loadPath(seg.path)"
            >
              {{ seg.label }}
            </button>
          </template>
        </nav>

        <div class="picker-filter">
          <Icon name="search" :size="13" />
          <input
            v-model="filterText"
            type="search"
            class="picker-filter__input"
            placeholder="过滤当前目录中的文件夹…"
            aria-label="过滤子目录"
          />
        </div>

        <div class="picker-body">
          <div v-if="error !== null" class="picker-error" role="alert">
            <Icon name="warning" :size="14" />
            <span>{{ error }}</span>
          </div>

          <div v-else-if="loading && entries.length === 0" class="picker-status">
            正在读取目录…
          </div>

          <ul v-else class="picker-list">
            <li v-if="parentPath !== null">
              <button type="button" class="picker-row picker-row--parent" @click="goParent">
                <span class="picker-row__glyph" aria-hidden="true">↩</span>
                <span class="picker-row__name">..</span>
                <span class="picker-row__hint">上级目录</span>
              </button>
            </li>

            <li v-for="entry in visibleEntries" :key="entry.path">
              <button
                type="button"
                class="picker-row"
                :title="entry.path"
                @click="enterDirectory(entry)"
              >
                <svg class="picker-row__folder" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" />
                </svg>
                <span class="picker-row__name">{{ entry.name }}</span>
                <span v-if="entry.hasGit" class="picker-row__git" title="Git 仓库">git</span>
                <Icon name="chevronRight" :size="13" class="picker-row__arrow" />
              </button>
            </li>

            <li v-if="!loading && visibleEntries.length === 0" class="picker-empty">
              {{ filterText.trim() ? '没有匹配的子目录' : '此目录下没有子文件夹' }}
            </li>
          </ul>
        </div>

        <footer class="picker-footer">
          <span class="picker-footer__path" :title="currentPath || pathInput">
            {{ currentPath || pathInput || '未选择目录' }}
          </span>
          <div class="picker-footer__actions">
            <button type="button" class="picker-btn" @click="emit('close')">取消</button>
            <button
              type="button"
              class="picker-btn picker-btn--primary"
              :disabled="loading || (currentPath === '' && pathInput.trim() === '')"
              @click="confirmSelection"
            >
              选择当前目录
            </button>
          </div>
        </footer>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.picker-backdrop {
  position: fixed;
  inset: 0;
  z-index: 120;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
  background: var(--dsw-alias-bg-mask-1, rgb(0 0 0 / 40%));
  backdrop-filter: blur(4px);
}

.picker-dialog {
  display: flex;
  flex-direction: column;
  width: min(600px, 100%);
  max-height: min(580px, calc(100vh - 48px));
  overflow: hidden;
  border-radius: var(--dsw-radius-lg, 16px);
  border: 0.5px solid var(--dsw-alias-border-l3, var(--border-base));
  background: var(--dsw-alias-bg-layer-1, var(--bg-elevated));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  box-shadow: 0 20px 56px rgb(0 0 0 / 28%);
}

.picker-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 14px 16px 10px;
  border-bottom: 0.5px solid var(--dsw-alias-border-l1, var(--border-subtle));
}

.picker-header__title {
  display: flex;
  align-items: center;
  gap: 8px;
}

.picker-header__title h2 {
  margin: 0;
  font-size: 14.5px;
  font-weight: 600;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.picker-header__icon {
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.picker-icon-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  border-radius: var(--dsw-radius-sm, 8px);
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  background: transparent;
  border: none;
  cursor: pointer;
}

.picker-icon-btn:hover:not(:disabled) {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.picker-icon-btn:disabled {
  opacity: 0.4;
  cursor: default;
}

.picker-pathbar {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 10px 16px 6px;
}

.picker-nav-btn {
  flex: none;
  height: 30px;
  min-width: 34px;
  padding: 0 8px;
  border-radius: var(--dsw-radius-sm, 8px);
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  background: var(--dsw-specific-input-major, var(--bg-sunken));
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 12px;
  cursor: pointer;
}

.picker-nav-btn:hover:not(:disabled) {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.picker-nav-btn:disabled {
  opacity: 0.4;
  cursor: default;
}

.picker-path-input {
  flex: 1;
  min-width: 0;
  height: 30px;
  padding: 0 10px;
  border-radius: var(--dsw-radius-sm, 8px);
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  background: var(--dsw-specific-input-major, var(--bg-sunken));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 12px;
}

.picker-path-input:focus {
  outline: none;
  border-color: var(--dsw-alias-brand-primary-new-colorprimary-new-color, var(--accent));
}

.picker-go-btn {
  flex: none;
  height: 30px;
  padding: 0 12px;
  border-radius: var(--dsw-radius-sm, 8px);
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  background: var(--dsw-alias-button-floating-fill, var(--bg-elevated));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 12.5px;
  cursor: pointer;
}

.picker-go-btn:hover:not(:disabled) {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.picker-go-btn:disabled {
  opacity: 0.45;
  cursor: default;
}

.picker-breadcrumbs {
  display: flex;
  align-items: center;
  flex-wrap: nowrap;
  gap: 2px;
  padding: 2px 16px 6px;
  overflow-x: auto;
  scrollbar-width: none;
}

.picker-breadcrumbs::-webkit-scrollbar {
  display: none;
}

.picker-breadcrumbs__sep {
  color: var(--dsw-alias-label-caption, var(--text-muted));
  font-size: 11px;
  user-select: none;
}

.picker-breadcrumbs__item {
  flex: none;
  padding: 2px 6px;
  border-radius: var(--dsw-radius-xs, 4px);
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 12px;
  cursor: pointer;
}

.picker-breadcrumbs__item:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.picker-breadcrumbs__item--current {
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-weight: 500;
}

.picker-filter {
  display: flex;
  align-items: center;
  gap: 7px;
  margin: 0 16px 8px;
  padding: 0 9px;
  height: 28px;
  border-radius: var(--dsw-radius-sm, 8px);
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-subtle));
  background: var(--dsw-alias-bg-module-platform, var(--bg-sunken));
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.picker-filter__input {
  flex: 1;
  min-width: 0;
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 12.5px;
}

.picker-filter__input:focus {
  outline: none;
}

.picker-body {
  flex: 1;
  min-height: 200px;
  overflow-y: auto;
  padding: 4px 10px 10px;
  border-top: 0.5px solid var(--dsw-alias-border-l1, var(--border-subtle));
  border-bottom: 0.5px solid var(--dsw-alias-border-l1, var(--border-subtle));
}

.picker-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.picker-row {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 7px 10px;
  border-radius: var(--dsw-radius-sm, 8px);
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 13px;
  text-align: left;
  cursor: pointer;
}

.picker-row:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.picker-row--parent {
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.picker-row__glyph {
  width: 15px;
  text-align: center;
  font-size: 12px;
}

.picker-row__folder {
  flex: none;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.picker-row__name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.picker-row__hint {
  font-size: 11px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.picker-row__git {
  flex: none;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--dsw-alias-state-business-tertiary, var(--accent-soft));
  color: var(--dsw-alias-state-business-primary, var(--accent-text));
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 10.5px;
  font-weight: 500;
}

.picker-row__arrow {
  flex: none;
  color: var(--dsw-alias-label-caption, var(--text-muted));
  opacity: 0.7;
}

.picker-error {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 12px 6px;
  padding: 10px 12px;
  border-radius: var(--dsw-radius-sm, 8px);
  background: var(--dsw-alias-interactive-bg-hover-danger, var(--danger-soft));
  color: var(--dsw-alias-state-error-primary, var(--danger));
  font-size: 12.5px;
}

.picker-status,
.picker-empty {
  padding: 28px 12px;
  text-align: center;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 12.5px;
}

.picker-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 16px;
  background: var(--dsw-alias-bg-layer-2, var(--bg-panel));
}

.picker-footer__path {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 11.5px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.picker-footer__actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: none;
}

.picker-btn {
  height: 32px;
  padding: 0 14px;
  border-radius: var(--dsw-radius-sm, 8px);
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  background: var(--dsw-alias-button-floating-fill, var(--bg-elevated));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 13px;
  cursor: pointer;
}

.picker-btn:hover:not(:disabled) {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.picker-btn--primary {
  border-color: transparent;
  background: var(--dsw-alias-button-primary-fill, var(--accent));
  color: var(--dsw-alias-label-primary-foreground, #fff);
  font-weight: 500;
}

.picker-btn--primary:hover:not(:disabled) {
  background: var(--dsw-alias-button-primary-hover, var(--accent-hover));
}

.picker-btn:disabled {
  opacity: 0.45;
  cursor: default;
}
</style>
