<script setup lang="ts">
/**
 * Keyboard Shortcuts Reference Tab — 1:1 Vue 3 port aligned to DeepSeek Harness
 * `GeneralSection.module.css` card and row cadence.
 */
import { computed } from 'vue'
import { useShortcuts } from '@/core'

const shortcuts = useShortcuts()

const isMac = computed(() => {
  if (typeof navigator === 'undefined') return false
  return /mac|iphone|ipad/i.test(navigator.platform || navigator.userAgent)
})

function formatKeys(binding: string): string[] {
  return binding.split('+').map((part) => {
    if (part === 'Mod') return isMac.value ? '⌘' : 'Ctrl'
    if (part === 'Shift') return isMac.value ? '⇧' : 'Shift'
    if (part === 'Alt') return isMac.value ? '⌥' : 'Alt'
    return part
  })
}

const groups = computed(() => {
  const map = new Map<string, { id: string; label: string; binding: string }[]>()
  for (const item of shortcuts.commands.value) {
    const cat = item.category || '通用'
    const arr = map.get(cat) ?? []
    arr.push({ id: item.id, label: item.label, binding: item.binding })
    map.set(cat, arr)
  }
  const builtInComposer = [
    { id: 'composer.send', label: '发送消息 / 排队发送', binding: 'Enter' },
    { id: 'composer.newline', label: '输入框换行', binding: 'Shift+Enter' },
    { id: 'composer.slash', label: '唤起斜杠命令面板', binding: '/' },
    { id: 'composer.mention', label: '引用工作区文件', binding: '@' },
    { id: 'composer.history', label: '浏览历史输入', binding: '↑ / ↓' },
  ]
  map.set('输入与编辑', [...(map.get('输入与编辑') ?? []), ...builtInComposer])
  return Array.from(map.entries()).map(([category, items]) => ({ category, items }))
})
</script>

<template>
  <div class="sec">
    <header class="sec__head">
      <h2 class="sec__title">快捷键</h2>
      <p class="sec__intro">全局导航与消息输入快捷键列表。</p>
    </header>

    <section v-for="group in groups" :key="group.category" class="group">
      <h3 class="group__title">{{ group.category }}</h3>
      <ul class="card">
        <li v-for="item in group.items" :key="item.id" class="row">
          <span class="row__label">{{ item.label }}</span>
          <span class="row__keys">
            <kbd v-for="(key, idx) in formatKeys(item.binding)" :key="idx" class="keycap">{{ key }}</kbd>
          </span>
        </li>
      </ul>
    </section>
  </div>
</template>

<style scoped>
.sec {
  display: flex;
  flex-direction: column;
  gap: 24px;
  width: 100%;
  min-width: 0;
  padding: 4px 0 8px;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-family: var(--dsw-font-family, var(--font-ui));
}

.sec__head {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.sec__title {
  margin: 0;
  font-size: 16px;
  line-height: 24px;
  font-weight: 500;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.sec__intro {
  margin: 0;
  font-size: 13px;
  line-height: 20px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.group {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.group__title {
  margin: 0;
  font-size: 13px;
  line-height: 22px;
  font-weight: 500;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.card {
  list-style: none;
  margin: 0;
  padding: 0 16px;
  border-radius: var(--dsw-radius-xl, 20px);
  border: 0.5px solid var(--dsw-alias-settings-card-stroke, var(--border-base));
  background: var(--dsw-alias-settings-card-fill, var(--bg-base));
  display: flex;
  flex-direction: column;
}

.row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 13px 0;
  border-top: 0.5px solid var(--dsw-alias-border-l2, var(--border-subtle));
  font-size: 14px;
  line-height: 20px;
}

.row:first-child {
  border-top: none;
}

.row__label {
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.row__keys {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.keycap {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 24px;
  height: 24px;
  padding: 0 7px;
  border-radius: var(--dsw-radius-xs, 6px);
  border: 0.5px solid var(--dsw-alias-border-l3, var(--border-base));
  background: var(--dsw-alias-bg-module-platform, var(--bg-panel));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 12px;
}
</style>
