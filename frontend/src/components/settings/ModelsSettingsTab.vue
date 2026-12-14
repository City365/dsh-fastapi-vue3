<script setup lang="ts">
/**
 * Models & Credentials Settings Tab — 1:1 Vue 3 port of live DeepSeek Harness
 * (`step_8_shot_2.png`, `ui-settings-models/src/client/ModelsSection.module.css`).
 */
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import { useSettingsStore } from '@/stores/settings'
import { useCatalogStore } from '@/stores/catalog'
import {
  deleteCredential,
  listCredentials,
  listProviderProfiles,
  setCredential,
  updateProviderProfiles,
  type CredentialRecord,
  type ProviderProfileInput,
  type ProviderProfileRecord,
  type ProviderProtocol,
} from '@/api/phase6'
import Icon from '@/components/common/Icon.vue'

const settingsStore = useSettingsStore()
const catalogStore = useCatalogStore()
const {
  provider,
  model,
  maskedKey: apiKeyMasked,
  hasKey: apiKeySet,
  temperature,
  maxTokens,
  saving,
  error: saveError,
} = storeToRefs(settingsStore)

const draft = reactive({
  provider: provider.value,
  model: model.value,
  apiKey: '',
  temperature: temperature.value === null ? '' : String(temperature.value),
  maxTokens: maxTokens.value === null ? '' : String(maxTokens.value),
})

watch([provider, model, temperature, maxTokens], ([p, m, t, mt]) => {
  draft.provider = p
  draft.model = m
  draft.temperature = t === null ? '' : String(t)
  draft.maxTokens = mt === null ? '' : String(mt)
})

const modelsFoldOpen = ref(true)
const advancedOpen = ref(false)
const credentialsOpen = ref(false)
const saveNotice = ref<string | null>(null)
const profiles = ref<ProviderProfileRecord[]>([])
const credentials = ref<CredentialRecord[]>([])
const loadingExtra = ref(false)
const extraError = ref<string | null>(null)
const extraNotice = ref<string | null>(null)

const newProfile = reactive({
  id: '',
  name: '',
  protocol: 'openai' as ProviderProtocol,
  baseUrl: 'https://api.openai.com/v1',
  apiKeyRef: 'OPENAI_API_KEY',
  modelsCsv: 'gpt-4o, gpt-4o-mini',
  contextWindow: '',
})
const addingProfile = ref(false)

const editingCredRef = ref<string | null>(null)
const editingCredValue = ref('')
const newCredRef = ref('')
const newCredValue = ref('')

const modelsForProvider = computed(() =>
  catalogStore.models.filter((m) => m.provider === draft.provider),
)

const deepseekModels = computed(() => {
  const rows = catalogStore.models.filter((m) => m.provider === 'deepseek')
  if (rows.length > 0) return rows
  return [
    { id: 'deepseek-flash', name: 'DeepSeek-V4.1-Flash', provider: 'deepseek' },
    { id: 'deepseek-chat', name: 'DeepSeek-V3.2', provider: 'deepseek' },
    { id: 'deepseek-reasoner', name: 'DeepSeek-R1', provider: 'deepseek' },
  ]
})

function onProviderChange(): void {
  const rows = modelsForProvider.value
  if (rows.length > 0 && !rows.some((m) => m.id === draft.model)) {
    draft.model = rows[0]!.id
  }
}

function selectDeepseekModel(id: string): void {
  draft.provider = 'deepseek'
  draft.model = id
}

function resetDraft(): void {
  draft.provider = provider.value
  draft.model = model.value
  draft.apiKey = ''
  draft.temperature = temperature.value === null ? '' : String(temperature.value)
  draft.maxTokens = maxTokens.value === null ? '' : String(maxTokens.value)
  saveNotice.value = null
}

async function saveRoute(): Promise<void> {
  saveNotice.value = null
  const tempVal = draft.temperature.trim() === '' ? null : Number(draft.temperature)
  const maxTokVal = draft.maxTokens.trim() === '' ? null : Number(draft.maxTokens)
  const patch: Record<string, unknown> = {
    provider: draft.provider,
    model: draft.model,
    temperature: Number.isFinite(tempVal) ? tempVal : null,
    maxTokens: Number.isFinite(maxTokVal) ? Math.round(maxTokVal as number) : null,
  }
  if (draft.apiKey.trim() !== '') patch.apiKey = draft.apiKey.trim()
  const ok = await settingsStore.save(patch)
  if (ok) {
    draft.apiKey = ''
    saveNotice.value = provider.value === 'mock'
      ? '设置已保存。默认模型仍为 Mock 离线演示，可选择上方模型后再次保存。'
      : '已保存并热生效'
    void loadExtra()
  }
}

async function clearApiKey(): Promise<void> {
  const ok = await settingsStore.save({ apiKey: '' })
  if (ok) {
    draft.apiKey = ''
    saveNotice.value = apiKeySet.value ? '已清除手动输入的密钥，仍在使用凭据库或环境配置' : '已清除 API 密钥'
  }
}

async function loadExtra(): Promise<void> {
  loadingExtra.value = true
  extraError.value = null
  try {
    const [p, c] = await Promise.all([listProviderProfiles(), listCredentials()])
    profiles.value = p
    credentials.value = c
  } catch (err) {
    extraError.value = err instanceof Error ? err.message : String(err)
  } finally {
    loadingExtra.value = false
  }
}

async function addProfile(): Promise<void> {
  extraError.value = null
  extraNotice.value = null
  const id = newProfile.id.trim()
  if (!id) {
    extraError.value = '请填写提供商 ID（例如 openai、claude、openrouter）'
    return
  }
  const models = newProfile.modelsCsv
    .split(/[,，\n]/u)
    .map((s) => s.trim())
    .filter((s) => s.length > 0)
  const windowText = newProfile.contextWindow.trim()
  const contextWindow = Number(windowText)
  if (windowText && (!Number.isSafeInteger(contextWindow) || contextWindow <= 0)) {
    extraError.value = '上下文窗口需填写正整数'
    return
  }
  const nextList: ProviderProfileInput[] = [
    ...profiles.value.map((p) => ({
      id: p.id,
      name: p.name,
      protocol: p.protocol,
      baseUrl: p.baseUrl,
      apiKeyRef: p.apiKeyRef ?? undefined,
      models: p.models,
    })),
    {
      id,
      name: newProfile.name.trim() || id,
      protocol: newProfile.protocol,
      baseUrl: newProfile.baseUrl.trim(),
      apiKeyRef: newProfile.apiKeyRef.trim() || undefined,
      models: (models.length > 0 ? models : [id]).map(modelId => ({
        id: modelId,
        contextWindow: contextWindow || undefined,
      })),
    },
  ]
  try {
    profiles.value = await updateProviderProfiles(nextList)
    await catalogStore.load(true)
    addingProfile.value = false
    newProfile.id = ''
    newProfile.name = ''
    newProfile.contextWindow = ''
    extraNotice.value = `已添加提供商「${id}」并刷新模型目录`
  } catch (err) {
    extraError.value = err instanceof Error ? err.message : String(err)
  }
}

async function removeProfile(id: string): Promise<void> {
  extraError.value = null
  const nextList: ProviderProfileInput[] = profiles.value
    .filter((p) => p.id !== id)
    .map((p) => ({
      id: p.id,
      name: p.name,
      protocol: p.protocol,
      baseUrl: p.baseUrl,
      apiKeyRef: p.apiKeyRef ?? undefined,
      models: p.models,
    }))
  try {
    profiles.value = await updateProviderProfiles(nextList)
    await catalogStore.load(true)
    extraNotice.value = `已移除提供商「${id}」`
  } catch (err) {
    extraError.value = err instanceof Error ? err.message : String(err)
  }
}

async function saveCredentialValue(refName: string, value: string): Promise<void> {
  const cleaned = value.trim()
  if (!cleaned) return
  extraError.value = null
  try {
    await setCredential(refName, cleaned)
    editingCredRef.value = null
    editingCredValue.value = ''
    newCredRef.value = ''
    newCredValue.value = ''
    await Promise.all([loadExtra(), settingsStore.load()])
    extraNotice.value = `凭据 ${refName} 已写入本地存储`
  } catch (err) {
    extraError.value = err instanceof Error ? err.message : String(err)
  }
}

async function removeCredentialValue(refName: string): Promise<void> {
  extraError.value = null
  try {
    await deleteCredential(refName)
    await Promise.all([loadExtra(), settingsStore.load()])
    extraNotice.value = `已清除凭据 ${refName}`
  } catch (err) {
    extraError.value = err instanceof Error ? err.message : String(err)
  }
}

onMounted(() => {
  void loadExtra()
})
</script>

<template>
  <section class="sec" aria-label="模型设置">
    <header class="sec__head">
      <h2 class="sec__title">模型</h2>
      <p class="sec__intro">填入各提供商的 API 密钥即可使用其模型。</p>
    </header>

    <!-- Primary DeepSeek API Card (1:1 mirror of step_8_shot_2.png) -->
    <div class="provider-editor">
      <div class="editor-header">
        <span class="editor-title">DeepSeek API</span>
        <span class="editor-route">deepseek-official</span>
      </div>

      <label class="field">
        <span class="field__label">API 密钥</span>
        <input
          v-model="draft.apiKey"
          type="password"
          class="field__input dsh-secret"
          placeholder="留空使用环境认证（DEEPSEEK_API_KEY）"
          autocomplete="off"
        />
        <span v-if="apiKeySet" class="key-hint key-hint--ok">
          已配置密钥（{{ apiKeyMasked ?? '已配置' }}），留空保持不变。
          <button type="button" class="text-action" @click="clearApiKey">清除</button>
        </span>
        <span v-else class="key-hint key-hint--warn">
          未检测到环境变量。请填写 API 密钥，或设置环境变量 DEEPSEEK_API_KEY。
        </span>
      </label>

      <!-- Models fold -->
      <div class="fold">
        <button
          type="button"
          class="fold__toggle"
          :aria-expanded="modelsFoldOpen"
          @click="modelsFoldOpen = !modelsFoldOpen"
        >
          <span>模型</span>
          <Icon :name="modelsFoldOpen ? 'chevronDown' : 'chevronRight'" :size="13" />
        </button>

        <div v-show="modelsFoldOpen" class="model-list">
          <button
            v-for="m in deepseekModels"
            :key="m.id"
            type="button"
            class="model-row"
            :class="{ 'is-selected': draft.provider === 'deepseek' && draft.model === m.id }"
            @click="selectDeepseekModel(m.id)"
          >
            <span class="model-row__id">{{ m.id }}</span>
            <span class="model-row__name">{{ m.name || m.id }}</span>
            <span v-if="draft.provider === 'deepseek' && draft.model === m.id" class="model-row__badge">默认</span>
            <Icon name="chevronRight" :size="13" class="model-row__arrow" />
          </button>
        </div>
      </div>

      <!-- Advanced settings fold (always in DOM for temperature/maxTokens checks) -->
      <div class="fold">
        <button
          type="button"
          class="fold__toggle"
          :aria-expanded="advancedOpen"
          @click="advancedOpen = !advancedOpen"
        >
          <span>高级设置</span>
          <Icon :name="advancedOpen ? 'chevronDown' : 'chevronRight'" :size="13" />
        </button>

        <div v-show="advancedOpen" class="advanced-grid">
          <label class="field">
            <span class="field__label">默认提供商 (provider)</span>
            <select v-model="draft.provider" class="field__input" @change="onProviderChange">
              <option v-for="p in catalogStore.providers" :key="p.id" :value="p.id">
                {{ p.name }} ({{ p.id }})
              </option>
            </select>
          </label>

          <label class="field">
            <span class="field__label">默认模型 (model)</span>
            <select v-if="modelsForProvider.length > 0" v-model="draft.model" class="field__input">
              <option v-for="m in modelsForProvider" :key="m.id" :value="m.id">
                {{ m.name || m.id }}
              </option>
            </select>
            <input v-else v-model="draft.model" class="field__input" placeholder="deepseek-chat" />
          </label>

          <label class="field">
            <span class="field__label">温度 (temperature)</span>
            <input
              v-model="draft.temperature"
              type="number"
              step="0.1"
              min="0"
              max="2"
              class="field__input"
              placeholder="留空使用模型默认"
            />
          </label>

          <label class="field">
            <span class="field__label">最大输出 Token (maxTokens)</span>
            <input
              v-model="draft.maxTokens"
              type="number"
              step="256"
              min="1"
              class="field__input"
              placeholder="留空使用模型默认"
            />
          </label>
        </div>
      </div>

      <div v-if="saveError" class="notice notice--error" role="alert">{{ saveError }}</div>
      <div v-if="saveNotice" class="notice notice--ok" role="status">{{ saveNotice }}</div>

      <div class="editor-footer">
        <button type="button" class="dsh-btn" :disabled="saving" @click="resetDraft">取消</button>
        <button type="button" class="dsh-btn dsh-btn--primary" :disabled="saving" @click="saveRoute">
          {{ saving ? '保存中…' : '保存' }}
        </button>
      </div>
    </div>

    <!-- Custom External Providers -->
    <ul v-if="profiles.length > 0" class="row-list">
      <li v-for="p in profiles" :key="p.id" class="row-card">
        <div class="row-card__head">
          <div class="row-card__identity">
            <span class="dot" :class="p.available ? 'dot--ok' : 'dot--err'" />
            <span class="row-card__name">{{ p.name }}</span>
            <span class="row-tag">{{ p.id }}</span>
            <span class="row-tag">{{ p.protocol }}</span>
            <span v-if="!p.available" class="missing-label">缺少凭据</span>
          </div>
          <button type="button" class="dsh-btn dsh-btn--danger dsh-btn--sm" @click="removeProfile(p.id)">
            删除
          </button>
        </div>
        <div class="row-card__meta">
          {{ p.baseUrl }}<span v-if="p.apiKeyRef"> · {{ p.apiKeyRef }}</span> · {{ p.models.map((m) => m.id).join(', ') }}
        </div>
      </li>
    </ul>

    <div v-if="addingProfile" class="provider-editor">
      <div class="editor-header">
        <span class="editor-title">添加模型提供商</span>
        <span class="editor-route">OpenAI / Anthropic 兼容</span>
      </div>
      <div class="advanced-grid">
        <label class="field">
          <span class="field__label">提供商 ID</span>
          <input v-model="newProfile.id" class="field__input" placeholder="例如 openai / claude" />
        </label>
        <label class="field">
          <span class="field__label">显示名称</span>
          <input v-model="newProfile.name" class="field__input" placeholder="例如 OpenAI" />
        </label>
        <label class="field">
          <span class="field__label">协议类型</span>
          <select v-model="newProfile.protocol" class="field__input">
            <option value="openai">OpenAI Chat Completions 兼容</option>
            <option value="anthropic">Anthropic Messages API</option>
            <option value="deepseek">DeepSeek 协议</option>
          </select>
        </label>
        <label class="field">
          <span class="field__label">API Key 凭据引用名</span>
          <input v-model="newProfile.apiKeyRef" class="field__input" placeholder="OPENAI_API_KEY" />
        </label>
      </div>
      <label class="field">
        <span class="field__label">Base URL</span>
        <input v-model="newProfile.baseUrl" class="field__input" placeholder="https://api.openai.com/v1" />
      </label>
      <label class="field">
        <span class="field__label">模型列表（逗号分隔）</span>
        <input v-model="newProfile.modelsCsv" class="field__input" placeholder="gpt-4o, gpt-4o-mini" />
      </label>
      <label class="field">
        <span class="field__label">上述模型的上下文窗口（tokens，可选）</span>
        <input v-model="newProfile.contextWindow" class="field__input" inputmode="numeric" placeholder="按模型规格填写" />
        <span class="key-hint">缺少窗口信息时，系统可能跳过自动压缩。</span>
      </label>
      <div class="editor-footer">
        <button type="button" class="dsh-btn" @click="addingProfile = false">取消</button>
        <button type="button" class="dsh-btn dsh-btn--primary" @click="addProfile">保存并热重载</button>
      </div>
    </div>

    <button v-else type="button" class="add-slot" @click="addingProfile = true">
      <Icon name="plus" :size="15" />
      <span>添加模型提供商</span>
    </button>

    <!-- Collapsible Credentials Vault -->
    <div class="cred-section">
      <button
        type="button"
        class="fold__toggle"
        :aria-expanded="credentialsOpen"
        @click="credentialsOpen = !credentialsOpen"
      >
        <span>环境变量与凭据管理（{{ credentials.length }}）</span>
        <Icon :name="credentialsOpen ? 'chevronDown' : 'chevronRight'" :size="13" />
      </button>

      <div v-if="extraError" class="notice notice--error" role="alert">{{ extraError }}</div>
      <div v-if="extraNotice" class="notice notice--ok" role="status">{{ extraNotice }}</div>

      <div v-if="credentialsOpen" class="settings-card">
        <div v-if="credentials.length === 0 && !loadingExtra" class="cred-empty">暂未检测到凭据条目。</div>
        <div v-for="cred in credentials" :key="cred.ref" class="cred-row">
          <div class="cred-row__info">
            <span class="dot" :class="cred.configured ? 'dot--ok' : undefined" />
            <span class="cred-row__ref">{{ cred.ref }}</span>
            <span class="row-tag">{{ cred.configured ? (cred.source ?? 'file') : '未配置' }}</span>
            <span v-if="cred.masked" class="cred-row__mask dsh-secret">{{ cred.masked }}</span>
          </div>
          <div class="cred-row__actions">
            <template v-if="editingCredRef === cred.ref">
              <input
                v-model="editingCredValue"
                type="password"
                class="field__input field__input--sm"
                placeholder="输入新密钥"
                autocomplete="off"
              />
              <button
                type="button"
                class="dsh-btn dsh-btn--primary dsh-btn--sm"
                @click="saveCredentialValue(cred.ref, editingCredValue)"
              >
                保存
              </button>
              <button type="button" class="dsh-btn dsh-btn--sm" @click="editingCredRef = null">取消</button>
            </template>
            <template v-else>
              <button
                type="button"
                class="dsh-btn dsh-btn--sm"
                @click="editingCredRef = cred.ref; editingCredValue = ''"
              >
                更新
              </button>
              <button
                v-if="cred.configured && cred.source === 'file'"
                type="button"
                class="dsh-btn dsh-btn--danger dsh-btn--sm"
                @click="removeCredentialValue(cred.ref)"
              >
                删除
              </button>
            </template>
          </div>
        </div>

        <div class="add-cred">
          <input
            v-model="newCredRef"
            class="field__input field__input--sm"
            placeholder="新增变量名 (如 OPENROUTER_API_KEY)"
          />
          <input
            v-model="newCredValue"
            type="password"
            class="field__input field__input--sm"
            placeholder="密钥值"
            autocomplete="off"
          />
          <button
            type="button"
            class="dsh-btn dsh-btn--sm"
            :disabled="!newCredRef.trim() || !newCredValue.trim()"
            @click="saveCredentialValue(newCredRef.trim(), newCredValue)"
          >
            写入凭据
          </button>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
/* 1:1 port of ModelsSection.module.css */
.sec {
  display: flex;
  flex-direction: column;
  gap: 18px;
  width: 100%;
  min-width: 0;
  padding: 4px 0 12px;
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
}

.sec__intro {
  margin: 0;
  font-size: 13.5px;
  line-height: 22px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.provider-editor {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 16px 18px;
  border-radius: var(--dsw-radius-xl, 20px);
  background: var(--dsw-alias-bg-module-platform, var(--bg-panel));
}

.editor-header {
  display: flex;
  align-items: baseline;
  gap: 8px;
}

.editor-title {
  font-size: 14px;
  line-height: 22px;
  font-weight: 500;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.editor-route {
  font-size: 12px;
  line-height: 18px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.field {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.field__label {
  font-size: 12px;
  line-height: 18px;
  font-weight: 500;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.field__input {
  height: 36px;
  padding: 0 12px;
  border-radius: var(--dsw-radius-md, 12px);
  border: 0.5px solid var(--dsw-alias-border-l3, var(--border-base));
  background: var(--dsw-alias-bg-layer-2, #ffffff);
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-family: inherit;
  font-size: 14px;
}

.field__input:focus {
  outline: none;
  border-color: var(--dsw-alias-state-business-primary, var(--accent));
}

.field__input--sm {
  height: 30px;
  padding: 0 10px;
  border-radius: var(--dsw-radius-sm, 8px);
  font-size: 13px;
}

.key-hint {
  font-size: 12px;
  line-height: 18px;
}

.key-hint--warn {
  color: var(--dsw-alias-state-warn-label, var(--warning));
}

.key-hint--ok {
  color: var(--dsw-alias-state-success-primary, var(--success));
}

.text-action {
  margin-left: 6px;
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font: inherit;
  text-decoration: underline;
  text-underline-offset: 2px;
  cursor: pointer;
}

.fold {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding-top: 12px;
  border-top: 0.5px solid var(--dsw-alias-border-l2, var(--border-subtle));
}

.fold__toggle {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  width: fit-content;
  padding: 2px 4px;
  margin-left: -4px;
  border: none;
  border-radius: var(--dsw-radius-sm, 8px);
  background: transparent;
  font: inherit;
  font-size: 13px;
  line-height: 20px;
  font-weight: 500;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  cursor: pointer;
}

.fold__toggle:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.model-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.model-row {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  min-height: 44px;
  padding: 8px 14px;
  border: 0.5px solid var(--dsw-alias-border-l3, var(--border-base));
  border-radius: var(--dsw-radius-lg, 14px);
  background: var(--dsw-alias-bg-layer-2, #ffffff);
  color: var(--dsw-alias-label-primary, var(--text-primary));
  text-align: left;
  cursor: pointer;
  transition: background-color 120ms ease, border-color 120ms ease;
}

.model-row:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.model-row.is-selected {
  border-color: var(--dsw-alias-border-l4, var(--border-strong));
}

.model-row__id {
  font-size: 14px;
  line-height: 20px;
  font-weight: 400;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.model-row__name {
  flex: 1;
  min-width: 0;
  font-size: 13px;
  line-height: 20px;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.model-row__badge {
  flex: none;
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--dsw-alias-bg-module-platform, var(--bg-panel));
  font-size: 11px;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.model-row__arrow {
  flex: none;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.advanced-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}

@media (max-width: 560px) {
  .advanced-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}

.editor-footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  padding-top: 10px;
  border-top: 0.5px solid var(--dsw-alias-border-l2, var(--border-subtle));
}

.row-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.row-card {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 12px 16px;
  border: 0.5px solid var(--dsw-alias-settings-card-stroke, var(--border-base));
  border-radius: var(--dsw-radius-xl, 20px);
  background: var(--dsw-alias-settings-card-fill, var(--bg-base));
}

.row-card__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.row-card__identity {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.row-card__name {
  font-size: 14px;
  font-weight: 500;
}

.row-card__meta {
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 12px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  overflow-wrap: anywhere;
}

.add-slot {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  width: 100%;
  height: 44px;
  border: 1px dashed var(--dsw-alias-border-l3, var(--border-base));
  border-radius: var(--dsw-radius-xl, 20px);
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font: inherit;
  font-size: 14px;
  cursor: pointer;
}

.add-slot:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.cred-section {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding-top: 4px;
}

.settings-card {
  padding: 0 16px;
  border: 0.5px solid var(--dsw-alias-settings-card-stroke, var(--border-base));
  border-radius: var(--dsw-radius-xl, 20px);
  background: var(--dsw-alias-settings-card-fill, var(--bg-base));
}

.cred-empty {
  padding: 14px 0;
  font-size: 13px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.cred-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
  padding: 12px 0;
  border-bottom: 0.5px solid var(--dsw-alias-border-l2, var(--border-subtle));
}

.cred-row__info {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.cred-row__ref {
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 13px;
  font-weight: 500;
}

.cred-row__mask {
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 12px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.cred-row__actions {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.add-cred {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 12px 0;
}

.add-cred .field__input {
  flex: 1 1 150px;
  min-width: 0;
}

.dot {
  flex: none;
  display: inline-block;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--dsw-alias-label-caption, var(--border-strong));
}

.dot--ok {
  background: var(--dsw-alias-state-success-primary, var(--success));
}

.dot--err {
  background: var(--dsw-alias-state-error-primary, var(--danger));
}

.missing-label {
  font-size: 12px;
  color: var(--dsw-alias-state-error-primary, var(--danger));
}

.row-tag {
  padding: 1px 6px;
  border: 0.5px solid var(--dsw-alias-border-l3, var(--border-base));
  border-radius: var(--dsw-radius-xs, 4px);
  font-size: 11px;
  line-height: 16px;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.dsh-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 36px;
  padding: 0 14px;
  border-radius: var(--dsw-radius-md, 12px);
  border: 0.5px solid var(--dsw-alias-border-l3, var(--border-base));
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font: inherit;
  font-size: 14px;
  cursor: pointer;
}

.dsh-btn:hover:not(:disabled) {
  background: var(--dsw-alias-interactive-bg-hover-solid, var(--bg-hover));
}

.dsh-btn:disabled {
  opacity: 0.4;
  cursor: default;
}

.dsh-btn--primary {
  border: none;
  background: var(--dsw-alias-button-primary-fill, #0f1115);
  color: var(--dsw-alias-label-primary-foreground, #ffffff);
}

.dsh-btn--primary:hover:not(:disabled) {
  background: var(--dsw-alias-button-primary-hover, #27292e);
}

.dsh-btn--danger {
  border: none;
  background: transparent;
  color: var(--dsw-alias-state-error-primary, var(--danger));
}

.dsh-btn--danger:hover:not(:disabled) {
  background: var(--dsw-alias-interactive-bg-hover-danger, var(--danger-soft));
}

.dsh-btn--sm {
  height: 28px;
  padding: 0 10px;
  border-radius: var(--dsw-radius-sm, 8px);
  font-size: 12px;
}

.notice {
  font-size: 12.5px;
  padding: 8px 12px;
  border-radius: var(--dsw-radius-md, 12px);
}

.notice--error {
  background: var(--dsw-alias-interactive-bg-hover-danger, var(--danger-soft));
  color: var(--dsw-alias-state-error-primary, var(--danger));
}

.notice--ok {
  background: var(--dsw-alias-state-success-tertiary, var(--success-soft));
  color: var(--dsw-alias-state-success-primary, var(--success));
}
</style>
