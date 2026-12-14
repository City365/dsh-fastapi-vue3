<script setup lang="ts">
/**
 * Unified Composer trigger menu — 1:1 Vue 3 port of DeepSeek Harness
 * `packages/client/ui-input-trigger/src/client/MenuView.tsx` +
 * `packages/client/ui-commands/src/client/presentation.ts`.
 *
 * Shared by BOTH the `+` launcher button and typing `/` in the composer:
 * - Empty query (`+` or bare `/`): renders the `添加` and `指令` sections in
 *   official usage order (`file`, `goal`, `plan` | `compact`,
 *   `permission`, `model`, `export`, plus plugin/extra commands such as
 *   `context`, `fork`, `clear`).
 * - Non-empty query (`/co`, `/pl`, `/计划`…): filters by `name` and `label`
 *   (not description, matching `CommandUiRuntime.candidates`), ranks prefix
 *   matches first, hides section headers, and auto-closes when 0 rows match.
 * - Combobox pattern: `mousedown.prevent` keeps focus in the textarea; pointer
 *   `mousemove` and keyboard `↑`/`↓` share one `selectedIndex` highlight, with
 *   index 0 highlighted by default.
 */
import { computed, nextTick, ref, watch } from 'vue'
import type { SlashCommandInfo } from '@/api/phase4'
import ContextIcon from '@/components/context/ContextIcon.vue'

export interface UnifiedCommandItem {
  readonly name: string
  readonly label: string
  readonly description: string
  readonly section: '添加' | '指令'
  readonly iconKind:
    | 'file'
    | 'goal'
    | 'plan'
    | 'feedback'
    | 'compact'
    | 'permission'
    | 'model'
    | 'export'
    | 'context'
    | 'generic'
  readonly requiresArgs?: boolean
}

const props = withDefaults(
  defineProps<{
    open: boolean
    query: string
    commands: SlashCommandInfo[]
    selectedIndex: number
    isPlanActive?: boolean
    contextPluginEnabled?: boolean
  }>(),
  {
    isPlanActive: false,
    contextPluginEnabled: true,
  },
)

const emit = defineEmits<{
  select: [item: UnifiedCommandItem, via: 'click' | 'keyboard']
  hover: [index: number]
}>()

const rowRefs = ref<HTMLElement[]>([])

const normalizedQuery = computed(() => props.query.trim().replace(/^\/+/u, '').toLowerCase())

const allItems = computed<UnifiedCommandItem[]>(() => {
  const base: UnifiedCommandItem[] = [
    // Section: 添加 (exact `SECTION_ROWS.add` order from `presentation.ts`)
    {
      name: 'file',
      label: '文件',
      description: '',
      section: '添加',
      iconKind: 'file',
    },
    {
      name: 'goal',
      label: '目标',
      description: '设置或查看长期任务目标',
      section: '添加',
      iconKind: 'goal',
      requiresArgs: true,
    },
    {
      name: 'plan',
      label: '计划',
      description: props.isPlanActive ? '退出计划模式' : '进入或退出计划模式',
      section: '添加',
      iconKind: 'plan',
    },
    // Section: 指令 (exact `SECTION_ROWS.commands` order from `presentation.ts`)
    {
      name: 'compact',
      label: '压缩',
      description: '压缩以上对话内容',
      section: '指令',
      iconKind: 'compact',
    },
    {
      name: 'permission',
      label: '权限',
      description: '切换权限预设（沙箱模式与审批策略）',
      section: '指令',
      iconKind: 'permission',
    },
    {
      name: 'model',
      label: '模型',
      description: '选择本会话使用的模型',
      section: '指令',
      iconKind: 'model',
    },
    {
      name: 'export',
      label: '下载日志',
      description: '将当前会话内容导出为 ZIP',
      section: '指令',
      iconKind: 'export',
    },
  ]

  if (props.contextPluginEnabled) {
    base.push({
      name: 'context',
      label: '上下文',
      description: '查看当前会话上下文构成、演变与浏览器',
      section: '指令',
      iconKind: 'context',
    })
  }

  // Append any remaining server-registered commands (e.g. `fork`, `clear`) at the end of `指令`.
  const known = new Set(base.map((item) => item.name))
  const extraLabels: Record<string, string> = {
    fork: '创建分支',
    clear: '新建会话',
  }
  for (const cmd of props.commands) {
    const clean = cmd.name.replace(/^\//u, '').toLowerCase()
    if (!clean || known.has(clean)) continue
    if (clean === 'context' && !props.contextPluginEnabled) continue
    known.add(clean)
    if (clean === 'feedback') {
      base.push({
        name: clean, label: '反馈', description: cmd.description || '提交会话反馈',
        section: '添加', iconKind: 'feedback', requiresArgs: true,
      })
      continue
    }
    base.push({
      name: clean,
      label: extraLabels[clean] ?? clean,
      description: cmd.description || '',
      section: '指令',
      iconKind: 'generic',
      requiresArgs: Boolean(cmd.argsHint),
    })
  }

  return base
})

function matchScore(item: UnifiedCommandItem, q: string): number {
  const name = item.name.toLowerCase()
  const label = item.label.toLowerCase()
  if (name === q || label === q) return 100
  if (name.startsWith(q) || label.startsWith(q)) return 80
  if (name.includes(q) || label.includes(q)) return 60
  // Subsequence fuzzy match over name / label (mirrors `TextSearchIndex` fuzzy matching)
  for (const hay of [name, label]) {
    let qi = 0
    for (let i = 0; i < hay.length && qi < q.length; i++) {
      if (hay[i] === q[qi]) qi++
    }
    if (qi === q.length) return 40
  }
  return 0
}

const filteredItems = computed<UnifiedCommandItem[]>(() => {
  const q = normalizedQuery.value
  if (q === '') return allItems.value
  return allItems.value
    .map((item, idx) => ({ item, score: matchScore(item, q), idx }))
    .filter((entry) => entry.score > 0)
    .sort((a, b) => b.score - a.score || a.idx - b.idx)
    .map((entry) => entry.item)
})

const showSections = computed(() => normalizedQuery.value === '')

const activeIndex = computed<number>(() => {
  const len = filteredItems.value.length
  if (len === 0) return -1
  return ((props.selectedIndex % len) + len) % len
})

watch(
  () => [props.open, activeIndex.value] as const,
  async ([isOpen, idx]) => {
    if (!isOpen || idx < 0) return
    await nextTick()
    rowRefs.value[idx]?.scrollIntoView({ block: 'nearest' })
  },
)

defineExpose({
  filteredItems,
})
</script>

<template>
  <div
    v-if="open && filteredItems.length > 0"
    class="trigger-menu"
    data-trigger-menu=""
  >
    <div
      class="trigger-menu__viewport"
      role="listbox"
      aria-label="触发候选建议"
      :aria-activedescendant="activeIndex >= 0 ? `dsh-trigger-opt-${activeIndex}` : undefined"
    >
      <template v-for="(item, idx) in filteredItems" :key="item.name">
        <div
          v-if="showSections && (idx === 0 || item.section !== filteredItems[idx - 1]?.section)"
          class="trigger-menu__section"
          role="presentation"
        >
          {{ item.section }}
        </div>

        <button
          :id="`dsh-trigger-opt-${idx}`"
          :ref="(el) => { if (el) rowRefs[idx] = el as HTMLElement }"
          type="button"
          role="option"
          class="trigger-menu__item"
          :class="{ 'is-active': idx === activeIndex }"
          :aria-selected="idx === activeIndex"
          @mousedown.prevent="emit('select', item, 'click')"
          @mousemove="idx !== activeIndex && emit('hover', idx)"
        >
          <span class="trigger-menu__icon" aria-hidden="true">
            <ContextIcon v-if="item.iconKind === 'context'" :size="15" />
            <svg v-else-if="item.iconKind === 'file'" width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round">
              <path d="M10.8 4.2 5.9 9.1a1.5 1.5 0 0 0 2.1 2.1l5.1-5.1a2.7 2.7 0 0 0-3.8-3.8L4 7.6a3.9 3.9 0 0 0 5.5 5.5l4.2-4.2" />
            </svg>
            <svg v-else-if="item.iconKind === 'goal'" width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round">
              <circle cx="8" cy="8" r="5.5" /><circle cx="8" cy="8" r="2.2" /><path d="M11.5 4.5 14 2" />
            </svg>
            <svg v-else-if="item.iconKind === 'plan'" width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round">
              <rect x="3" y="2.5" width="10" height="11" rx="1.6" />
              <path d="M5.5 6h5M5.5 8.5h5M5.5 11h3" />
            </svg>
            <svg v-else-if="item.iconKind === 'feedback'" width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round">
              <path d="m14 2-6.5 6.5M14 2l-4.2 12-2.3-5.5L2 6.2 14 2Z" />
            </svg>
            <svg v-else-if="item.iconKind === 'compact'" width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round">
              <circle cx="8" cy="8" r="5.5" />
            </svg>
            <svg v-else-if="item.iconKind === 'permission'" width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round">
              <path d="M8 2.2 13 4.3v3.5c0 3-1.9 5.4-5 6.6-3.1-1.2-5-3.6-5-6.6V4.3L8 2.2Z" />
              <path d="M8 6.2v2.4M8 10.6h.01" />
            </svg>
            <svg v-else-if="item.iconKind === 'model'" width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round">
              <rect x="2.5" y="3" width="11" height="4.2" rx="1.2" />
              <rect x="2.5" y="8.8" width="11" height="4.2" rx="1.2" />
            </svg>
            <svg v-else-if="item.iconKind === 'export'" width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round">
              <path d="M8 2.5v7.5M5 7.5 8 10.5l3-3M3 13h10" />
            </svg>
            <svg v-else width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round">
              <path d="M4 5.5 7 8 4 10.5M8.5 10.5H12" />
            </svg>
          </span>

          <span class="trigger-menu__name">{{ item.label }}</span>
          <span
            v-if="item.label.toLowerCase() !== item.name.toLowerCase()"
            class="trigger-menu__alias"
          >
            {{ item.name }}
          </span>
          <span v-if="item.description" class="trigger-menu__desc">{{ item.description }}</span>
        </button>
      </template>
    </div>
  </div>
</template>

<style scoped>
.trigger-menu {
  position: absolute;
  left: 0;
  right: 0;
  bottom: calc(100% + 6px);
  z-index: 120;
  display: flex;
  flex-direction: column;
  max-height: min(360px, 48vh);
  overflow: hidden;
  padding: 6px;
  border: 1px solid var(--border-base, var(--dsw-alias-border-l2));
  border-radius: 14px;
  background: var(--bg-elevated, #ffffff);
  box-shadow: var(--shadow-pop, 0 8px 28px rgb(0 0 0 / 12%));
}

.trigger-menu__viewport {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-height: 0;
  overflow-y: auto;
}

.trigger-menu__section {
  padding: 6px 10px 4px;
  font-size: 11.5px;
  font-weight: 500;
  color: var(--text-muted, var(--dsw-alias-label-tertiary));
}

.trigger-menu__section:not(:first-child) {
  margin-top: 4px;
  padding-top: 8px;
  border-top: 1px solid var(--border-subtle, var(--dsw-alias-border-l3));
}

.trigger-menu__item {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  min-height: 34px;
  padding: 6px 10px;
  border: 0;
  border-radius: 9px;
  background: transparent;
  color: var(--text-primary);
  font-size: 13px;
  text-align: left;
  cursor: pointer;
}

.trigger-menu__item.is-active {
  background: var(--bg-hover, rgba(0, 0, 0, 0.045));
}

.trigger-menu__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 16px;
  height: 16px;
  color: var(--text-secondary);
  flex-shrink: 0;
}

.trigger-menu__name {
  font-weight: 500;
  color: var(--text-primary);
  flex-shrink: 0;
}

.trigger-menu__alias {
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 12px;
  color: var(--text-muted, var(--dsw-alias-label-tertiary));
  flex-shrink: 0;
}

.trigger-menu__desc {
  margin-left: auto;
  padding-left: 12px;
  font-size: 12px;
  color: var(--text-muted, var(--dsw-alias-label-tertiary));
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
