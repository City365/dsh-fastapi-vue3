<script setup lang="ts">
/**
 * Generic Host container for plugin-contributed global sidebar panels.
 *
 * Mounts either a registered adapted plugin component (via `builtinComponent`)
 * or an external/converted plugin's sandboxed UI document (`uiAssetUrl`).
 * When the contributing plugin is disabled or uninstalled, renders a clean
 * disabled notice instead of hardcoding plugin UI into the core app.
 */
import { computed, onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { usePluginHostStore } from '@/stores/pluginHost'
import { resolvePluginComponent } from '@/plugins/registry'

const route = useRoute()
const router = useRouter()
const pluginHost = usePluginHostStore()

const activePanel = computed(() => {
  const pluginId = typeof route.params.pluginId === 'string' ? route.params.pluginId : ''
  const panelId = typeof route.params.panelId === 'string' ? route.params.panelId : ''
  if (pluginId && panelId) {
    return pluginHost.findSidebarPanelByIds(pluginId, panelId)
  }
  return pluginHost.findSidebarPanelByRoute(route.path)
})

const resolvedComponent = computed(() =>
  activePanel.value?.builtinComponent
    ? resolvePluginComponent(activePanel.value.builtinComponent)
    : null,
)

onMounted(() => {
  if (!pluginHost.loaded) {
    void pluginHost.load()
  }
})
</script>

<template>
  <component :is="resolvedComponent" v-if="activePanel && resolvedComponent" :key="activePanel.id" />
  <iframe
    v-else-if="activePanel && activePanel.uiAssetUrl"
    class="plugin-panel-frame"
    :title="activePanel.label"
    :src="activePanel.uiAssetUrl"
  />
  <section v-else-if="pluginHost.loaded" class="plugin-panel-empty">
    <div class="plugin-panel-empty__card">
      <h2>插件面板未启用</h2>
      <p>该侧栏入口由外部或适配插件注册提供，当前插件已停用或未安装。</p>
      <button type="button" class="plugin-panel-empty__btn" @click="router.push('/plugins')">
        前往插件管理
      </button>
    </div>
  </section>
</template>

<style scoped>
.plugin-panel-frame {
  width: 100%;
  height: 100%;
  border: 0;
  background: var(--dsw-alias-bg-base, var(--bg-document));
}

.plugin-panel-empty {
  display: grid;
  place-items: center;
  height: 100%;
  padding: 24px;
  background: var(--dsw-alias-bg-base, var(--bg-document));
}

.plugin-panel-empty__card {
  max-width: 420px;
  padding: 24px 28px;
  border-radius: 14px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-elevated, #ffffff);
  text-align: center;
}

.plugin-panel-empty__card h2 {
  margin: 0 0 8px;
  font-size: 16px;
  font-weight: 600;
  color: var(--text-primary);
}

.plugin-panel-empty__card p {
  margin: 0 0 16px;
  font-size: 13px;
  color: var(--text-secondary);
  line-height: 1.6;
}

.plugin-panel-empty__btn {
  height: 32px;
  padding: 0 14px;
  border-radius: 8px;
  border: 1px solid var(--border-subtle);
  background: var(--text-primary);
  color: var(--bg-elevated, #ffffff);
  font-size: 13px;
  cursor: pointer;
}
</style>
