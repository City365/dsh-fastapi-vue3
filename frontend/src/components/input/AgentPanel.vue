<script setup lang="ts">
import { ref, onBeforeUnmount, computed } from 'vue'
import WorkPanel from './WorkPanel.vue'
import { request } from '@/api/http'
import { useSessionStore } from '@/stores/session'
import { useInteractionStore } from '@/stores/interaction'

type Child = { sessionId: string; role: string; status: string; totalTokens: number; turnCount: number; error?: string }
type Task = { id: string; title: string; owner: string | null; revision: number; status: string; result?: string }
const { sid } = defineProps<{sid: string}>()
const base = '/sessions/' + encodeURIComponent(sid)
const session = useSessionStore()
const interaction = useInteractionStore()
const parent = computed(() => session.header?.origin === 'subagent' && session.header.parentSession)
const enabled = computed(() => interaction.teamModeOf(sid))
const children = ref<Child[]>([])
type BrowserState = {cleanupFailed: boolean; origins: string[]; provider: string; attached: boolean; active: boolean; busy: boolean}
const browser = ref<BrowserState>()
const grants = ref<{id: string; path: string; control?: boolean; system?: boolean; session: string | null}[]>([])
const tasks = ref<Task[]>([])
const open = ref(false)
const busy = ref(false)
const error = ref('')
const prompt = ref('')
const title = ref('')
const labels: Record<string, string> = {
  pending: '待认领', in_progress: '进行中', running: '运行中', completed: '已完成',
  failed: '失败', stopped: '已停止', blocked: '受阻',
}
let timer: number | undefined
let version = 0
async function refresh() {
  const current = ++version
  try {
    const [agents, board, desktop, web] = await Promise.all([
      request<{subagents: Child[]}>(base + '/subagents'),
      enabled.value ? request<{tasks: Task[]}>(base + '/team/tasks') : {tasks: []},
      request<{grants: typeof grants.value}>(base + '/desktop-grants'),
      request<BrowserState>(base + '/browser'),
    ])
    if (version === current) {
      browser.value = web
      grants.value = desktop.grants
      children.value = agents.subagents
      tasks.value = board.tasks
    }
  } catch (e) { if (version === current) error.value = String(e) }
}
function toggle() {
  open.value = !open.value
  window.clearInterval(timer)
  if (open.value) {
    void refresh()
    timer = window.setInterval(() => { if (!busy.value) void refresh() }, 3000)
  }
}
onBeforeUnmount(() => window.clearInterval(timer))
async function run(action: () => Promise<unknown>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try { await action() }
  catch (e) { error.value = String(e) }
  finally { await refresh(); busy.value = false }
}
function create(child: boolean) {
  const field = child ? prompt : title
  if (!field.value.trim()) return
  void run(async () => {
    await request(base + (child ? '/subagents' : '/team/tasks'), {
      method: 'POST', body: child ? {prompt: field.value} : {title: field.value},
    })
    field.value = ''
  })
}
function update(task: Task, status: string) {
  void run(() => request(base + '/team/tasks/' + encodeURIComponent(task.id), {
    method: 'PATCH', body: {revision: task.revision, status, owner: 'self'},
  }))
}
</script>

<template>
  <section class="agents">
    <button v-if="parent" @click="session.openSession(parent)">← 返回上级会话</button>
    <button :aria-expanded="open" @click="toggle">{{ open ? '收起协作' : '子智能体与团队' }}</button>
    <WorkPanel :key="sid" :sid="sid" />
    <div v-if="open" class="panel">
      <div class="row">
        <strong>子智能体 · {{ children.length }}</strong>
        <button :disabled="busy" @click="run(() => interaction.setTeamMode(sid, !enabled))">
          {{ enabled ? '关闭团队协作' : '开启团队协作' }}
        </button>
      </div>
      <div v-if="browser?.origins.length" class="row">
        <span style="overflow-wrap:anywhere">{{ browser.attached ? '外部浏览器' : '独立浏览器' }} · {{ browser.provider }} · {{ browser.cleanupFailed ? '断开异常，请检查浏览器并重启服务' : browser.busy ? '占用中' : browser.active ? '已授权' : '未连接' }} · {{ browser.origins.join('、') }}</span>
        <button v-if="browser.active" :disabled="busy"
          @click="run(() => request(base + '/browser', {method: 'DELETE'}))">{{ browser.attached ? '断开外部浏览器' : '关闭隔离浏览器' }}</button>
      </div>
      <div v-for="grant in grants" :key="grant.id" class="row">
        <span style="overflow-wrap:anywhere">{{ grant.system ? '全局键鼠与粘贴' : grant.control ? '应用启动与控制' : '窗口观察' }} · {{ grant.session ? '本会话' : '所有会话' }} · {{ grant.path }}</span>
        <button :disabled="busy"
          @click="run(() => request(base + '/desktop-grants/' + grant.id, {method: 'DELETE'}))">撤销授权</button>
      </div>
      <p v-if="error" role="alert">{{ error }}</p>
      <div v-for="c in children" :key="c.sessionId" class="row">
        <button @click="session.openSession(c.sessionId)">{{ c.role }} · {{ c.sessionId.slice(-6) }}</button>
        <span :title="c.error">{{ labels[c.status] || c.status }} · {{ c.turnCount }} 轮 · {{ c.totalTokens }} tokens</span>
        <button v-if="c.status === 'running'" :disabled="busy"
          @click="run(() => request(base + '/subagents/' + encodeURIComponent(c.sessionId) + '/stop', {method: 'POST'}))">停止子任务</button>
      </div>
      <form class="row" @submit.prevent="create(true)">
        <input v-model="prompt" :disabled="busy" placeholder="委派内容（将调用当前配置的模型）" />
        <button :disabled="busy || !prompt.trim()">委派</button>
      </form>
      <template v-if="enabled">
        <strong>共享任务 · {{ tasks.length }}</strong>
        <div v-for="t in tasks" :key="t.id" class="row">
          <span :title="t.result">{{ t.title }} · {{ labels[t.status] || t.status }} · {{ t.owner === sid ? '本会话' : t.owner?.slice(-6) || '未分配' }}</span>
          <button v-if="t.status === 'pending' && (!t.owner || t.owner === sid)" :disabled="busy" @click="update(t, 'in_progress')">认领</button>
          <button v-if="t.status === 'in_progress' && t.owner === sid" :disabled="busy" @click="update(t, 'completed')">完成任务</button>
        </div>
        <form class="row" @submit.prevent="create(false)">
          <input v-model="title" :disabled="busy" placeholder="共享任务标题" />
          <button :disabled="busy || !title.trim()">创建任务</button>
        </form>
      </template>
    </div>
  </section>
</template>

<style scoped>
.agents { font-size: 12px; line-height: 1.6; padding: 0 10px; }
.panel { max-height: 30vh; overflow: auto; padding: 6px 0; }
.row { display: flex; gap: 8px; align-items: center; margin: 5px 0; flex-wrap: wrap; }
.row span, strong, input { flex: 1; min-width: 0; overflow-wrap: anywhere; }
input, button { font: inherit; color: inherit; border-radius: 7px; padding: 4px 8px; }
input { border: 1px solid #8886; background: transparent; }
button { cursor: pointer; border: 0; background: #8881; }
button:hover { background: #8883; }
button:disabled { opacity: .5; cursor: default; }
p { color: #c3563f; }
</style>
