/**
 * Frontend Plugin UI Component Registry.
 *
 * Keeps host shell (`AppShell.vue`, `router/index.ts`) decoupled from individual
 * plugins: each adapted plugin registers its own view components under a
 * namespaced key (e.g. `dsh-context:overview`), while converted/local plugins
 * render via their declared `uiAssetUrl` inside `PluginPanelHostView.vue`.
 */
import { defineAsyncComponent, type Component } from 'vue'

const registry = new Map<string, () => Promise<{ default: Component }>>()

export function registerPluginComponent(
  key: string,
  loader: () => Promise<{ default: Component }>,
): void {
  registry.set(key, loader)
}

export function resolvePluginComponent(key: string | undefined): Component | null {
  if (!key) return null
  const loader = registry.get(key)
  if (!loader) return null
  return defineAsyncComponent(loader)
}

// Adapted plugin registrations (loaded lazily only when the plugin is enabled & visited).
registerPluginComponent('dsh-context:overview', () => import('@/views/ContextInsightsView.vue'))
