<script setup lang="ts">
/**
 * Collapsed sidebar rail: the icon-only posture of the React `AppFrame`.
 *
 * Exposes the three shell actions that must stay reachable while the sidebar is
 * collapsed: create a session, open settings, and expand the sidebar again.
 */
import { useRouter } from 'vue-router'
import Icon from '@/components/common/Icon.vue'

defineProps<{ theme: 'dark' | 'light' }>()
const emit = defineEmits<{ expand: []; create: []; toggleTheme: []; openSettings: [] }>()

const router = useRouter()

function openSettings(): void {
  emit('openSettings')
  if (router.currentRoute.value.path === '/settings') return
}
</script>

<template>
  <nav class="rail" aria-label="侧栏工具栏">
    <button type="button" class="rail__btn" title="展开侧栏" @click="emit('expand')">
      <Icon name="panel" :size="17" />
    </button>
    <button type="button" class="rail__btn rail__btn--accent" title="新建会话" @click="emit('create')">
      <Icon name="plus" :size="17" />
    </button>
    <div class="rail__spacer" />
    <button type="button" class="rail__btn" title="设置" @click="openSettings">
      <Icon name="settings" :size="17" />
    </button>
    <button type="button" class="rail__btn" :title="theme === 'dark' ? '切换到浅色' : '切换到深色'" @click="emit('toggleTheme')">
      <Icon :name="theme === 'dark' ? 'sun' : 'moon'" :size="17" />
    </button>
  </nav>
</template>

<style scoped>
.rail {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
  width: var(--sidebar-rail-width);
  padding: 10px 0;
  border-right: 1px solid var(--border-subtle);
  background: var(--chrome-bg);
}

.rail__spacer {
  flex: 1;
}

.rail__btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  border-radius: var(--radius-sm);
  color: var(--text-secondary);
  transition: background var(--transition-fast), color var(--transition-fast);
}

.rail__btn:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.rail__btn--accent {
  color: var(--accent-text);
  border: 1px solid color-mix(in srgb, var(--accent) 35%, transparent);
  background: var(--accent-soft);
}

.rail__btn--accent:hover {
  background: color-mix(in srgb, var(--accent) 24%, transparent);
  color: var(--accent-text);
}
</style>
