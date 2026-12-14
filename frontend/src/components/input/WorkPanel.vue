<script setup lang="ts">
import { ref, onBeforeUnmount, computed } from 'vue'
import { request } from '@/api/http'
import { useDockStore } from '@/stores/dock'
import { useSessionStore } from '@/stores/session'

type Job = { id: string; kind: string; detail?: string; command: string; status: string; historical: boolean }
type Member = { seq: number; phase?: string; label: string; status: string; childId: string }
type Activity = {
  runs: { id: string; name: string; status: string; members: Member[] }[]
  files: { name: string; path: string | null; turn: number; description?: string }[]
}
const { sid } = defineProps<{sid: string}>()
const base = '/sessions/' + encodeURIComponent(sid)
const dock = useDockStore()
const session = useSessionStore()
const jobs = ref<Job[]>([])
const activity = ref<Activity>({runs: [], files: []})
const open = ref(false)
const form = ref(false)
const name = ref('')
const prompts = ref('')
const lines = computed(() => prompts.value.split('\n').map(line => line.trim()).filter(Boolean))
const busy = ref(false)
const warning = ref('')
const output = ref('')
const selected = ref('')
let timer: number | undefined
let version = 0
const labels: Record<string, string> = {
  completed: '已完成', stopped: '已停止', running: '运行中', interrupted: '已中断',
  failed: '失败', error: '失败', cancelled: '已取消',
}
async function load() {
  const token = ++version
  try {
    const [snapshot, board] = await Promise.all([
      request<{jobs: Job[]}>(base + '/jobs'), request<Activity>(base + '/activity'),
    ])
    if (token !== version) return
    jobs.value = snapshot.jobs.reverse()
    activity.value = board
    if (selected.value && !jobs.value.some(j => j.id === selected.value && !j.historical)) {
      selected.value = output.value = ''
    }
    if (selected.value) {
      const data = await request<{text: string; droppedLines: number}>(base + '/jobs/' +
        encodeURIComponent(selected.value) + '/output?limit=2000')
      if (token === version) output.value = (data.droppedLines ? '较早输出已截断\n' : '') + data.text
    }
  } catch (err) { if (token === version) warning.value = String(err) }
}
function toggle() {
  open.value = !open.value
  window.clearInterval(timer)
  if (open.value) {
    void load()
    timer = window.setInterval(() => { if (!busy.value) void load() }, 2000)
  }
}
onBeforeUnmount(() => window.clearInterval(timer))
async function submit(job?: Job) {
  if (busy.value) return
  busy.value = true
  warning.value = ''
  try {
    if (job) {
      await request(base + '/jobs/' + encodeURIComponent(job.id) + '/stop', {method:'POST'})
    } else {
      await request(base + '/workflows', {method:'POST', body:{name: name.value.trim(), prompts:lines.value}})
      form.value = false
      name.value = prompts.value = ''
    }
  } catch (err) { warning.value = String(err) }
  finally { busy.value = false; await load() }
}
function inspect(id: string) {
  output.value = ''
  selected.value = selected.value === id ? '' : id
  void load()
}
</script>

<template>
  <button class="work-toggle" :aria-expanded="open" @click="toggle">后台任务与交付物</button>
  <div v-if="open" class="work">
    <div class="line">
      <strong>后台任务 · {{ jobs.length }}</strong>
      <button @click="form = !form">{{ form ? '收起表单' : '新建并行工作流' }}</button>
    </div>
    <form v-if="form" @submit.prevent="submit()">
      <input v-model="name" maxlength="80" placeholder="工作流名称" :disabled="busy" />
      <textarea v-model="prompts" rows="2" placeholder="每行一条成员指令，最多 8 条" :disabled="busy" />
      <div class="line">
        <span>使用当前模型，可能产生费用。中断后不会自动重跑。</span>
        <button :disabled="busy || !name.trim() || !lines.length || lines.length > 8">启动工作流</button>
      </div>
    </form>
    <p v-if="warning" role="alert">{{ warning }}</p>
    <template v-for="job in jobs" :key="job.id">
      <div class="line">
        <span>{{ job.command }} · {{ labels[job.status] || job.status }}</span>
        <small v-if="job.historical">历史记录，输出已释放</small>
        <button v-else @click="inspect(job.id)">{{ selected === job.id ? '收起输出' : '查看输出' }}</button>
        <button v-if="job.status === 'running'" :disabled="busy" @click="submit(job)">停止作业</button>
      </div>
      <small v-if="job.detail">{{ job.detail }}</small>
      <pre v-if="selected === job.id">{{ output || '暂无输出' }}</pre>
    </template>
    <strong>工作流 · {{ activity.runs.length }}</strong>
    <details v-for="run in activity.runs" :key="run.id" :open="run.status !== 'completed'">
      <summary>{{ run.name }} · {{ labels[run.status] || run.status }} · {{ run.members.length }} 名成员</summary>
      <div v-for="m in run.members" :key="m.seq" class="line">
        <span>{{ m.phase }} · {{ m.label }} · {{ labels[m.status] || m.status }}</span>
        <button v-if="m.status === 'running'" @click="session.openSession(m.childId)">查看成员</button>
      </div>
    </details>
    <strong>交付物 · {{ activity.files.length }}</strong>
    <div v-for="f in activity.files" :key="f.turn + ':' + (f.path || f.name)" class="line">
      <span>第 {{ f.turn }} 轮 · {{ f.description }}</span>
      <button :disabled="!f.path" :title="f.path || '源文件已不可用'" @click="f.path && dock.openResource(sid, f.path)">
        {{ f.name }}{{ f.path ? '' : '（不可用）' }}
      </button>
    </div>
  </div>
</template>

<style scoped>
.work-toggle, button, input, textarea { font: inherit; color: inherit; border-radius: 6px; padding: 4px 8px; }
button { cursor: pointer; background: #8881; border: 0; }
button:hover { background: #8883; }
button:disabled { cursor: default; opacity: .55; }
.work-toggle { margin-left: 6px; }
.work { max-height: 35vh; overflow: auto; padding: 6px 0; overflow-wrap: anywhere; }
.line { display: flex; gap: 6px; align-items: center; margin: 4px 0; }
span, strong { display: block; flex: 1; }
strong { margin: 6px 0; }
summary { cursor: pointer; }
input, textarea { display: block; box-sizing: border-box; width: 100%; background: transparent; border: 1px solid #8886; margin: 4px 0; }
pre { padding: 8px; white-space: pre-wrap; background: #8881; }
p { color: #bf5644; }
</style>
