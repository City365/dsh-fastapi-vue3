<script setup lang="ts">
/**
 * The session page — 1:1 Vue 3 port of DeepSeek Harness `ui-chat/ChatView.tsx`
 * + `ui-conversation/ConversationRoot`:
 *
 * Clean single-surface canvas (`--dsw-alias-bg-base`), HeroHome when blank,
 * centered ChatFlow when active, and sticky bottom composer stack over a smooth
 * 32px fade mask with the subtle centered StatsPills dock row underneath.
 */
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import { useSessionStore } from '@/stores/session'
import { useCatalogStore } from '@/stores/catalog'
import { useWorkspaceStore } from '@/stores/workspace'
import { useInteractionStore } from '@/stores/interaction'
import { useContextPluginStore } from '@/stores/contextPlugin'
import { useConversationViewStore } from '@/stores/conversationView'
import { usePluginHostStore } from '@/stores/pluginHost'
import ChatFlow from '@/components/chat/ChatFlow.vue'
import HeroHome from '@/components/chat/HeroHome.vue'
import Composer from '@/components/input/Composer.vue'
import StatsPills from '@/components/chat/StatsPills.vue'
import PlanBanner from '@/components/interaction/PlanBanner.vue'
import ApprovalBar from '@/components/interaction/ApprovalBar.vue'
import UserQuestionsPanel from '@/components/interaction/UserQuestionsPanel.vue'
import TrajectoryTab from '@/components/dock/TrajectoryTab.vue'
import ContextSessionDashboard from '@/components/context/ContextSessionDashboard.vue'
import Icon from '@/components/common/Icon.vue'

const store = useSessionStore()
const catalog = useCatalogStore()
const workspaceStore = useWorkspaceStore()
const interactionStore = useInteractionStore()
const contextPlugin = useContextPluginStore()
const conversationView = useConversationViewStore()
const pluginHost = usePluginHostStore()

const {
  usageTotals,
  elapsedMs,
  sessionModel,
  sessionId,
  running,
  loadError,
  connectionState,
  turnCount,
  stepCount,
  events,
  cwd,
} = storeToRefs(store)
const { activeWorkspace } = storeToRefs(workspaceStore)

const quotedText = ref<string | null>(null)
let pollTimer: ReturnType<typeof setInterval> | null = null

const modelLabel = computed(() => catalog.modelName(sessionModel.value.provider, sessionModel.value.model))
const showHero = computed(() => sessionId.value === null || (events.value.length === 0 && !running.value))
const activeCwd = computed(() => cwd.value ?? activeWorkspace.value?.rootPath ?? null)
const activeView = computed(() => conversationView.getActiveView(sessionId.value, contextPlugin.enabled))
const activeDynamicPluginView = computed(() => {
  if (!activeView.value.startsWith('plugin:')) return null
  return pluginHost.dynamicConversationViews.find((v) => v.id === activeView.value) ?? null
})

watch(
  sessionId,
  (id) => {
    quotedText.value = null
    if (id) {
      void interactionStore.loadSessionInteractions(id)
    }
  },
  { immediate: true },
)

watch(
  running,
  (isRunning) => {
    if (pollTimer !== null) {
      clearInterval(pollTimer)
      pollTimer = null
    }
    if (isRunning && sessionId.value) {
      pollTimer = setInterval(() => {
        if (sessionId.value) void interactionStore.loadSessionInteractions(sessionId.value)
      }, 2000)
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  if (pollTimer !== null) clearInterval(pollTimer)
})

function retry(): void {
  if (sessionId.value !== null) void store.openSession(sessionId.value)
  else store.retryConnection()
}

async function handleHeroPrompt(text: string): Promise<void> {
  if (sessionId.value === null) {
    const id = await store.createNewSession(activeCwd.value ?? undefined)
    if (id === null) return
  }
  await store.sendMessage(text)
}

function handleSelectWorkspace(rootPath: string): void {
  if (sessionId.value === null) {
    store.startDraftSession({ cwd: rootPath })
  }
}
</script>

<template>
  <div class="chat">
    <div v-if="loadError !== null && sessionId !== null" class="chat__banner" role="alert">
      <Icon name="warning" :size="14" />
      <span>{{ loadError }}</span>
      <button type="button" class="chat__banner-action" @click="retry">重试</button>
    </div>

    <div
      v-else-if="sessionId !== null && (connectionState === 'closed' || connectionState === 'reconnecting')"
      class="chat__reconnect"
    >
      <span>{{ connectionState === 'reconnecting' ? '正在重连会话流…' : '会话流已断开' }}</span>
      <button type="button" class="chat__banner-action" @click="retry">重新连接</button>
    </div>

    <HeroHome
      v-if="showHero"
      :active-cwd="activeCwd"
      @prompt="handleHeroPrompt"
      @select-workspace="handleSelectWorkspace"
    >
      <template #composer>
        <Composer
          :quoted-text="quotedText"
          @clear-quote="quotedText = null"
        />
      </template>
    </HeroHome>

    <template v-else-if="activeView === 'trajectory' && sessionId !== null">
      <div class="chat__subview">
        <TrajectoryTab :session-id="sessionId" />
      </div>
    </template>

    <template v-else-if="activeView === 'context' && sessionId !== null">
      <div class="chat__subview">
        <ContextSessionDashboard :session-id="sessionId" forced-sub-tab="context" hide-sub-tabs />
      </div>
    </template>

    <template v-else-if="activeView === 'fleet' && sessionId !== null">
      <div class="chat__subview">
        <ContextSessionDashboard :session-id="sessionId" forced-sub-tab="fleet" hide-sub-tabs />
      </div>
    </template>

    <template v-else-if="activeDynamicPluginView && activeDynamicPluginView.uiAssetUrl && sessionId !== null">
      <div class="chat__subview">
        <iframe
          class="chat__plugin-frame"
          :title="activeDynamicPluginView.label"
          :src="`${activeDynamicPluginView.uiAssetUrl}?sessionId=${encodeURIComponent(sessionId)}`"
        />
      </div>
    </template>

    <template v-else>
      <ChatFlow @quote="quotedText = $event" />

      <div class="chat__composer-seat">
        <div v-if="sessionId !== null" class="chat__takeovers">
          <PlanBanner :session-id="sessionId" />
          <ApprovalBar :session-id="sessionId" />
          <UserQuestionsPanel :session-id="sessionId" />
        </div>

        <Composer
          v-if="sessionId !== null"
          :quoted-text="quotedText"
          @clear-quote="quotedText = null"
        />

        <div class="chat__stats-dock">
          <StatsPills
            :input-tokens="usageTotals.input"
            :cache-tokens="usageTotals.cache"
            :output-tokens="usageTotals.output"
            :total-tokens="usageTotals.total"
            :elapsed-ms="elapsedMs"
            :model="modelLabel"
            :turns="turnCount"
            :steps="stepCount"
            :running="running"
          />
        </div>
      </div>
    </template>
  </div>
</template>

<style scoped>
.chat {
  position: relative;
  display: flex;
  flex-direction: column;
  flex: 1;
  min-height: 0;
  background: var(--dsw-alias-bg-base, var(--bg-document));
}

.chat__banner,
.chat__reconnect {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  max-width: var(--dsh-chat-content-width, 780px);
  margin: 8px auto 0;
  padding: 6px 12px;
  border-radius: var(--dsw-radius-md, 10px);
  font-size: var(--text-xs);
  box-sizing: border-box;
}

.chat__banner {
  border: 0.5px solid color-mix(in srgb, var(--danger) 30%, transparent);
  background: var(--danger-soft);
  color: var(--danger);
}

.chat__reconnect {
  border: 0.5px solid var(--border-subtle);
  background: var(--bg-panel);
  color: var(--text-secondary);
}

.chat__banner-action {
  margin-left: auto;
  color: inherit;
  text-decoration: underline;
  font-size: var(--text-xs);
  cursor: pointer;
}

/* 1:1 port of ConversationRoot.module.css .composerSeat */
.chat__composer-seat {
  position: relative;
  z-index: 9;
  display: flex;
  flex: none;
  flex-direction: column;
  align-items: center;
  gap: 6px;
  padding-top: 12px;
  padding-bottom: 10px;
  background: linear-gradient(
    180deg,
    color-mix(in srgb, var(--dsw-alias-bg-base, var(--bg-document)) 0%, transparent) 0px,
    var(--dsw-alias-bg-base, var(--bg-document)) 28px
  );
}

.chat__takeovers {
  display: flex;
  flex-direction: column;
  gap: 6px;
  width: 100%;
  max-width: var(--dsh-composer-card-max-width, 812px);
  padding: 0 var(--dsh-composer-side-clearance, 24px);
  box-sizing: border-box;
}

.chat__takeovers:empty {
  display: none;
}

/* 1:1 port of InputBar.module.css .dock */
.chat__stats-dock {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 100%;
  max-width: var(--dsh-composer-card-max-width, 812px);
  padding: 0 var(--dsh-composer-side-clearance, 24px);
  box-sizing: border-box;
}

.chat__subview {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.chat__plugin-frame {
  width: 100%;
  height: 100%;
  border: 0;
  background: var(--bg-document);
}
</style>
