<script setup lang="ts">
/**
 * First-run Onboarding Wizard Modal — 1:1 Vue 3 port of DeepSeek Harness
 * `ui-onboarding`.
 */
import { ref } from 'vue'
import { useSettingsStore } from '@/stores/settings'
import { useWorkspaceStore } from '@/stores/workspace'

const props = defineProps<{ open: boolean }>()
const emit = defineEmits<{ close: []; completed: [] }>()

const ONBOARDING_KEY = 'dsh.onboarding.done'
const settingsStore = useSettingsStore()
const workspaceStore = useWorkspaceStore()

const step = ref<1 | 2 | 3>(1)
const apiKeyInput = ref('')
const saving = ref(false)
const saveFeedback = ref<string | null>(null)

function markDone(): void {
  try {
    window.localStorage.setItem(ONBOARDING_KEY, '1')
  } catch {
    // ignore
  }
}

function dismiss(): void {
  markDone()
  emit('close')
}

async function saveKeyAndNext(): Promise<void> {
  if (apiKeyInput.value.trim() !== '') {
    saving.value = true
    saveFeedback.value = null
    const ok = await settingsStore.save({
      provider: 'deepseek',
      apiKey: apiKeyInput.value.trim(),
    })
    saving.value = false
    if (!ok) {
      saveFeedback.value = settingsStore.error ?? '保存失败，请检查后端连接'
      return
    }
  }
  step.value = 3
}

function openDirectoryPicker(): void {
  void workspaceStore.pickAndAddWorkspace()
}

function finish(): void {
  markDone()
  emit('completed')
  emit('close')
}
</script>

<template>
  <Teleport to="body">
    <div v-if="props.open" class="ob-backdrop" role="dialog" aria-modal="true" aria-label="欢迎使用 DeepSeek Harness">
      <div class="ob-modal">
        <header class="ob-head">
          <span class="ob-step">步骤 {{ step }} / 3</span>
          <button type="button" class="ob-skip" @click="dismiss">跳过引导</button>
        </header>

        <div v-if="step === 1" class="ob-body">
          <div class="ob-emblem">DS</div>
          <h2>欢迎使用 DeepSeek Harness</h2>
          <p class="ob-desc">
            面向工程实战的本地智能体工作台：支持多工作区会话管理、右侧双栏文件/终端/轨迹工作台、权限审批与计划模式、多模型热切换与自动上下文压缩。
          </p>
          <ul class="ob-features">
            <li>支持 DeepSeek、OpenAI 兼容接口与 Anthropic Messages 协议</li>
            <li>完整兼容官方 <code>session.v4.jsonl</code> 会话日志与分支复刻</li>
            <li>内置文件预览、持久交互终端、SQLite FTS5 全文搜索与 MCP 连接器</li>
          </ul>
          <footer class="ob-foot">
            <button type="button" class="btn btn--primary" @click="step = 2">开始配置</button>
          </footer>
        </div>

        <div v-else-if="step === 2" class="ob-body">
          <h2>配置模型与 API Key</h2>
          <p class="ob-desc">
            输入你的 DeepSeek API Key 即可立即调用官方模型；也可以留空先使用内置离线 <code>mock</code> 演示模式。
          </p>
          <label class="ob-field">
            <span>DEEPSEEK_API_KEY（可选）</span>
            <input
              v-model="apiKeyInput"
              type="password"
              class="ob-input"
              placeholder="sk-..."
              autocomplete="off"
            />
          </label>
          <p v-if="saveFeedback" class="ob-err">{{ saveFeedback }}</p>
          <footer class="ob-foot">
            <button type="button" class="btn" @click="step = 1">上一步</button>
            <button type="button" class="btn btn--primary" :disabled="saving" @click="saveKeyAndNext">
              {{ saving ? '保存中…' : apiKeyInput.trim() ? '保存并继续' : '稍后配置，继续' }}
            </button>
          </footer>
        </div>

        <div v-else class="ob-body">
          <h2>绑定你的代码工作区</h2>
          <p class="ob-desc">
            选择一个本地项目目录作为默认工作区，智能体将自动读取其中的 <code>AGENTS.md</code> / <code>CLAUDE.md</code> 规范并限定安全沙箱边界。
          </p>
          <div class="ob-ws-box">
            <span>当前已绑定 {{ workspaceStore.workspaces.length }} 个工作区</span>
            <button type="button" class="btn" @click="openDirectoryPicker">浏览本地目录…</button>
          </div>
          <footer class="ob-foot">
            <button type="button" class="btn" @click="step = 2">上一步</button>
            <button type="button" class="btn btn--primary" @click="finish">进入工作台</button>
          </footer>
        </div>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.ob-backdrop {
  position: fixed;
  inset: 0;
  z-index: 120;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
  background: rgba(0, 0, 0, 0.55);
  backdrop-filter: blur(4px);
}

.ob-modal {
  width: min(520px, 100%);
  border-radius: var(--radius-lg);
  border: 1px solid var(--border-base);
  background: var(--bg-elevated);
  box-shadow: 0 20px 60px rgba(0, 0, 0, 0.45);
  padding: 18px 22px 22px;
}

.ob-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 14px;
}

.ob-step {
  font-size: var(--text-xs);
  font-family: var(--font-mono);
  color: var(--text-muted);
}

.ob-skip {
  font-size: var(--text-xs);
  color: var(--text-muted);
}

.ob-skip:hover {
  color: var(--text-primary);
}

.ob-body {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.ob-emblem {
  width: 40px;
  height: 40px;
  border-radius: var(--radius-md);
  background: var(--accent);
  color: #fff;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-weight: 700;
  font-size: 16px;
}

.ob-body h2 {
  margin: 0;
  font-size: var(--text-lg);
  color: var(--text-primary);
}

.ob-desc {
  margin: 0;
  font-size: var(--text-sm);
  color: var(--text-secondary);
  line-height: 1.65;
}

.ob-features {
  margin: 0;
  padding-left: 18px;
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: var(--text-xs);
  color: var(--text-secondary);
}

.ob-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: var(--text-xs);
  color: var(--text-secondary);
}

.ob-input {
  height: 36px;
  padding: 0 12px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-base);
  background: var(--bg-document);
  color: var(--text-primary);
  font-size: var(--text-sm);
}

.ob-ws-box {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 14px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-subtle);
  background: var(--bg-document);
  font-size: var(--text-xs);
  color: var(--text-secondary);
}

.ob-err {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--danger);
}

.ob-foot {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 8px;
}

.btn {
  height: 32px;
  padding: 0 14px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-base);
  background: var(--bg-panel);
  color: var(--text-primary);
  font-size: var(--text-sm);
}

.btn--primary {
  background: var(--accent);
  border-color: var(--accent);
  color: #fff;
}
</style>
