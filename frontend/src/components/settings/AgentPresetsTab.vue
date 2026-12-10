<script setup lang="ts">
/**
 * Agent Presets Settings Tab — 1:1 Vue 3 port of DeepSeek Harness
 * `ui-agent-preset/src/client/AgentPresetSection` (`step_17_shot_1.png`).
 */
import { onMounted, ref } from 'vue'
import { listPresets, type AgentPresetRecord } from '@/api/phase6'
import Icon from '@/components/common/Icon.vue'

const PRESET_KEY = 'dsh.activePreset.v1'

const BUILTIN_FALLBACK: AgentPresetRecord[] = [
  {
    id: 'standard',
    name: '标准模式',
    description: '处理代码、文件和资料，适合大多数任务。Agent 会按需使用检索、编辑和终端等工具。',
  },
  {
    id: 'ptc',
    name: 'PTC 模式',
    description: '包含标准模式的所有能力，更适合批量调用工具，并对结果进行筛选、整理、去重、统计或汇总的任务。',
  },
  {
    id: 'minimal',
    name: '极简模式',
    description: 'Agent 使用终端和图片读取工具，并支持上下文压缩，适合测试和对比其基础表现。',
  },
  {
    id: 'cordis',
    name: '创造模式',
    description: '用对话定制 DSH：让 Agent 编写插件，添加新功能或界面；也能组合工具和提示词，创建自己的模式。',
  },
]

function readDefaultPreset(): string {
  try {
    const saved = window.localStorage.getItem(PRESET_KEY)
    if (saved && saved !== 'general') return saved
    return 'standard'
  } catch {
    return 'standard'
  }
}

const presets = ref<AgentPresetRecord[]>(BUILTIN_FALLBACK)
const defaultPresetId = ref<string>(readDefaultPreset())
const inspectPreset = ref<AgentPresetRecord | null>(null)

function selectPreset(id: string): void {
  defaultPresetId.value = id
  try {
    window.localStorage.setItem(PRESET_KEY, id)
  } catch {
    // ignore
  }
}

onMounted(() => {
  void listPresets()
    .then((rows) => {
      if (rows.length > 0) {
        presets.value = rows
        if (!rows.some((r) => r.id === defaultPresetId.value)) {
          defaultPresetId.value = rows[0]!.id
        }
      }
    })
    .catch(() => {})
})
</script>

<template>
  <section class="sec" aria-label="Agent 预设">
    <header class="sec__head">
      <h2 class="sec__title">Agent 预设</h2>
      <p class="sec__intro">
        选择 Agent 的工具和工作方式。日常任务用「标准模式」，扩展 DSH 的能力用「创造模式」。
      </p>
    </header>

    <div class="group">
      <h3 class="group__head">内置</h3>
      <ul class="cards">
        <li
          v-for="preset in presets"
          :key="preset.id"
          class="card"
          :class="{ 'is-active': preset.id === defaultPresetId }"
        >
          <button
            type="button"
            class="card__main"
            :aria-pressed="preset.id === defaultPresetId"
            @click="selectPreset(preset.id)"
          >
            <div class="card__head">
              <div class="card__identity">
                <span class="card__name">{{ preset.name }}</span>
                <span
                  class="card__badge"
                  :class="{ 'card__badge--default': preset.id === defaultPresetId }"
                >
                  {{ preset.id === defaultPresetId ? '新任务默认' : '内置' }}
                </span>
              </div>
              <span class="card__id">{{ preset.id }}</span>
            </div>
            <p class="card__desc">{{ preset.description || '—' }}</p>
          </button>

          <footer class="card__foot">
            <div class="card__help">
              <button type="button" class="help-btn" @click="inspectPreset = preset">模式说明</button>
              <button type="button" class="help-btn" @click="inspectPreset = preset">如何使用</button>
            </div>
            <button
              type="button"
              class="icon-btn"
              title="查看预设详情"
              aria-label="查看预设详情"
              @click="inspectPreset = preset"
            >
              <Icon name="file" :size="14" />
            </button>
          </footer>
        </li>
      </ul>
    </div>

    <div v-if="inspectPreset" class="detail-box">
      <div class="detail-box__head">
        <span>{{ inspectPreset.name }}（{{ inspectPreset.id }}）</span>
        <button type="button" class="help-btn" @click="inspectPreset = null">关闭</button>
      </div>
      <p class="detail-box__desc">{{ inspectPreset.description || '无详细说明。' }}</p>
      <p class="detail-box__tip">
        在新建会话首页的预设下拉框中选择该预设，或点击上方卡片将其设为新任务默认模式。
      </p>
    </div>

    <div class="group">
      <h3 class="group__head">自定义</h3>
      <button type="button" class="creator-btn" @click="inspectPreset = presets[0] ?? null">
        <Icon name="plus" :size="15" />
        <span>让 Agent 帮我创建预设模式</span>
      </button>
    </div>
  </section>
</template>

<style scoped>
/* 1:1 port of ui-agent-preset/src/client/AgentPresetSection.module.css */
.sec {
  display: flex;
  flex-direction: column;
  gap: 24px;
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
  font-weight: 500;
  line-height: 24px;
}

.sec__intro {
  margin: 0;
  font-size: 13.5px;
  line-height: 22px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.group {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.group__head {
  margin: 0;
  font-size: 12px;
  font-weight: 500;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.cards {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(248px, 1fr));
  gap: 12px;
}

.card {
  display: flex;
  flex-direction: column;
  border: 0.5px solid var(--dsw-alias-settings-card-stroke, var(--border-base));
  border-radius: var(--dsw-radius-xl, 20px);
  background: var(--dsw-alias-settings-card-fill, var(--bg-base));
  transition: border-color 140ms ease, background-color 140ms ease;
}

.card:hover:not(.is-active) {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.card.is-active {
  background: var(--dsw-alias-bg-module-platform, var(--bg-panel));
  border-color: var(--dsw-alias-border-l3, var(--border-base));
}

.card__main {
  flex: 1;
  appearance: none;
  border: none;
  background: none;
  font: inherit;
  color: inherit;
  text-align: left;
  cursor: pointer;
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 14px 16px 12px;
}

.card__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.card__identity {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 6px;
}

.card__name {
  min-width: 0;
  font-size: 15px;
  font-weight: 500;
  line-height: 22px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.card__badge {
  flex: none;
  padding: 1px 8px;
  border-radius: 999px;
  border: 0.5px solid var(--dsw-alias-border-l3, var(--border-base));
  font-size: 11px;
  line-height: 17px;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.card__badge--default {
  border-color: transparent;
  background: var(--dsw-alias-button-primary-fill, #0f1115);
  color: var(--dsw-alias-label-primary-foreground, #ffffff);
  font-weight: 500;
}

.card__id {
  flex: none;
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 11px;
  line-height: 20px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.card__desc {
  margin: 0;
  font-size: 13px;
  line-height: 1.55;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 4;
  overflow: hidden;
}

.card__foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 4px;
  padding: 6px 10px;
  border-top: 0.5px solid var(--dsw-alias-border-l2, var(--border-subtle));
}

.card__help {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.help-btn {
  padding: 4px 6px;
  border: none;
  background: transparent;
  font: inherit;
  font-size: 12px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  cursor: pointer;
}

.help-btn:hover {
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.icon-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  border: none;
  border-radius: var(--dsw-radius-sm, 8px);
  background: transparent;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  cursor: pointer;
}

.icon-btn:hover {
  background: var(--dsw-alias-bg-layer-1, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.detail-box {
  padding: 14px 16px;
  border-radius: var(--dsw-radius-lg, 16px);
  background: var(--dsw-alias-bg-module-platform, var(--bg-panel));
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.detail-box__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 13.5px;
  font-weight: 500;
}

.detail-box__desc,
.detail-box__tip {
  margin: 0;
  font-size: 12.5px;
  line-height: 19px;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
}

.detail-box__tip {
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.creator-btn {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  width: 100%;
  height: 44px;
  border: 1px dashed var(--dsw-alias-border-l3, var(--border-base));
  border-radius: var(--dsw-radius-lg, 16px);
  background: transparent;
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font: inherit;
  font-size: 14px;
  line-height: 22px;
  cursor: pointer;
}

.creator-btn:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}
</style>
