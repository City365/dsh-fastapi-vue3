<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { request } from '@/api/http'
import { listMcpServers, mcpConnectionLabel, testMcpServer, type McpServerConfig } from '@/api/phase6'
import { usePluginHostStore } from '@/stores/pluginHost'
import { useSessionStore } from '@/stores/session'
import { useMcpStatus } from '@/utils/useMcpStatus'
import McpAccount from './McpAccount.vue'

interface Entry { id: string; name: string; url: string; description: string }
const plugins = usePluginHostStore()
const sessions = useSessionStore()
const entries = ref<Entry[]>([])
const servers = ref<McpServerConfig[]>([])
const opened = ref('')
const session = ref('')
const loading = ref('on-demand')
const busy = ref(false)
const error = ref('')
const removing = ref(false)
const rows = computed(() => entries.value.map(item => ({
  ...item,
  plugin: plugins.plugins.find(p => p.connectorId === item.id),
  server: servers.value.find(s => s.pluginId === item.id),
})))
type Row = (typeof rows.value)[number]

async function refresh() {
  servers.value = await listMcpServers(undefined, true)
}
useMcpStatus(servers, () => rows.value.some(r => r.plugin?.enabled), true)
watch(() => plugins.plugins.filter(p => p.connectorId && p.enabled).map(p => p.id).join(','),
  () => { void refresh().catch(() => { error.value = '无法更新连接状态。' }) })
onMounted(async () => {
  try {
    entries.value = (await request<{ connectors: Entry[] }>('/plugins/connectors')).connectors
    await refresh()
  } catch { error.value = '连接器目录暂时不可用。' }
})

function view(row: Row) {
  removing.value = false
  error.value = ''
  opened.value = opened.value === row.id ? '' : row.id
  session.value = sessions.sessionId || ''
  loading.value = 'on-demand'
}

async function act(row: Row, kind: 'install' | 'toggle' | 'remove' | 'retry') {
  busy.value = true
  error.value = ''
  try {
    if (kind === 'install') {
      const config = { sessionIds: session.value ? [session.value] : null, toolLoading: loading.value }
      await request('/plugins/connectors/' + row.id, { method: 'POST', body: { config } })
      await plugins.load(true)
    } else if (kind === 'remove') {
      if (!await plugins.uninstall(row.id)) throw Error('卸载失败')
      removing.value = false
    } else if (kind === 'toggle') {
      const result = await plugins.toggleEnabled(row.id)
      if (!result || result.loadError) throw Error(result?.loadError || '切换失败')
    } else if (row.server) {
      const result = await testMcpServer(row.server.id)
      if (!result.ok) error.value = '连接未恢复，请检查授权与网络。'
    }
    await refresh()
  } catch (e) {
    error.value = e instanceof Error ? e.message : '操作失败，请重试。'
  } finally { busy.value = false }
}
</script>

<template>
  <section v-if="entries.length || error" class="pm-group">
    <h2 class="pm-group-title">内置连接器</h2>
    <ul class="pm-list">
      <li v-for="row in rows" :key="row.id">
        <button class="pm-row pm-row--btn" :aria-expanded="opened === row.id"
                :aria-label="'查看 ' + row.name" :disabled="busy" @click="view(row)">
          <span class="pm-row-body">
            <span class="pm-row-head">
              <span class="pm-row-title">{{ row.name }}</span>
              <span class="pm-beta-tag">{{ row.plugin?.loadError ? '加载失败' : !row.plugin ? '可安装' :
                !row.plugin.enabled ? '已停用' : row.server ? mcpConnectionLabel(row.server) : '检查中' }}</span>
            </span>
            <span class="pm-row-desc">{{ row.description }}</span>
          </span>
          <span aria-hidden="true">{{ opened === row.id ? '−' : '+' }}</span>
        </button>
        <div v-if="opened === row.id" class="connector-body">
          <template v-if="!row.plugin">
            <span>{{ row.url }}</span>
            <select v-model="session" aria-label="可用会话">
              <option value="">所有允许 MCP 的会话</option>
              <option v-for="s in sessions.sessions" :key="s.id" :value="s.id">{{ s.title || s.id }}</option>
            </select>
            <select v-model="loading" aria-label="工具加载方式">
              <option value="on-demand">按需加载工具</option>
              <option value="eager">加载全部工具</option>
            </select>
            <button :disabled="busy" @click="act(row, 'install')">安装 {{ row.name }}</button>
          </template>
          <template v-else-if="removing">
            <span>卸载会移除工具和账号入口，保留本地授权。如需清除授权，请先退出登录。</span>
            <button :disabled="busy" @click="act(row, 'remove')">确认卸载</button>
            <button @click="removing = false">取消</button>
          </template>
          <template v-else>
            <span v-if="row.plugin.loadError" role="alert">{{ row.plugin.loadError }}</span>
            <template v-if="row.server && row.plugin.enabled">
              <strong>{{ row.name }} 账号</strong>
              <span>{{ row.server.url }} · {{ row.server.toolLoading === 'eager' ? '全部工具' : '按需加载' }}</span>
              <span>{{ row.server.sessionIds?.map(id => sessions.sessions.find(s => s.id === id)?.title || id).join('、') || (row.server.sessionIds ? '未分配会话' :
                '所有允许 MCP 的会话') }}</span>
              <McpAccount :server="row.server" :label="row.name" />
              <button v-if="['error', 'disconnected'].includes(row.server.status || '')"
                      :disabled="busy" @click="act(row, 'retry')">重试</button>
            </template>
            <button :disabled="busy" @click="act(row, 'toggle')">{{ row.plugin.enabled ? '停用' : '启用' }} {{ row.name }}</button>
            <button :disabled="busy" @click="removing = true">卸载 {{ row.name }}</button>
          </template>
        </div>
      </li>
    </ul>
    <p v-if="error" role="alert">{{ error }}</p>
  </section>
</template>

<style scoped>
.pm-group-title { font-size: 14px; font-weight: 600; margin: 0 0 12px; }
.pm-list { list-style: none; margin: 0; padding: 0; border: 1px solid #8883; border-radius: 12px; overflow: hidden; }
li + li { border-top: 1px solid #8883; }
.pm-row { width: 100%; display: flex; align-items: center; justify-content: space-between; color: inherit; background: none; border: none; cursor: pointer; text-align: left; padding: 14px 16px; }
.pm-row:hover { background: #8881; }
.pm-row-head { display: flex; align-items: center; gap: 10px; font-size: 14px; font-weight: 600; }
.pm-beta-tag { font-size: 11px; font-weight: normal; background: #8882; border-radius: 5px; padding: 2px 6px; }
.pm-row-desc { display: block; margin-top: 5px; font-size: 13px; opacity: .7; }

.connector-body { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; padding: 10px 16px 16px; font-size: 13px; }
.connector-body > button, select { border: 1px solid #8886; border-radius: 6px; padding: 5px 9px; background: transparent; color: inherit; cursor: pointer; }
.connector-body > button:hover { background: #8882; }
[role=alert] { color: #ba4527; }
</style>
