import { onBeforeUnmount, onMounted, type Ref } from 'vue'
import { listMcpServers, type McpServerConfig } from '@/api/phase6'

export function useMcpStatus(servers: Ref<McpServerConfig[]>, visible = () => true, plugins = false) {
  let timer: number | undefined
  let pending: AbortController | undefined

  async function refresh() {
    if (pending || document.hidden || !visible() || !servers.value.length) return
    const current = servers.value
    pending = new AbortController()
    try {
      const next = await listMcpServers(pending.signal, plugins)
      if (current === servers.value) servers.value = next
    } catch {
      // Keep the last known list while the host restarts.
    } finally {
      pending = undefined
    }
  }

  onMounted(() => { timer = window.setInterval(refresh, 3000) })
  onBeforeUnmount(() => {
    window.clearInterval(timer)
    pending?.abort()
  })
}
