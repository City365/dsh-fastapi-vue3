/** Global panel and session routes matching DeepSeek Harness (`ui-sidebar` + `ui-layout`). */
import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router'

const routes: RouteRecordRaw[] = [
  {
    path: '/',
    name: 'session',
    component: () => import('@/views/ChatView.vue'),
  },
  {
    path: '/plugins',
    name: 'plugins',
    component: () => import('@/views/PluginsView.vue'),
  },
  {
    path: '/automations',
    name: 'automations',
    component: () => import('@/views/AutomationsView.vue'),
  },
  {
    path: '/context-insights',
    name: 'context-insights',
    component: () => import('@/views/PluginPanelHostView.vue'),
  },
  {
    path: '/plugin/:pluginId/:panelId',
    name: 'plugin-panel',
    component: () => import('@/views/PluginPanelHostView.vue'),
  },
  {
    path: '/settings',
    name: 'settings',
    component: () => import('@/views/SettingsView.vue'),
  },
  {
    path: '/:pathMatch(.*)*',
    redirect: '/',
  },
]

export const router = createRouter({
  history: createWebHistory(),
  routes,
})
