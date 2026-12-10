<script setup lang="ts">
/**
 * Session list: every session the backend knows, newest first.
 *
 * Port of `ui-sidebar`'s session list section. Selection opens the snapshot and
 * attaches the stream through the store; deletion confirms inline first.
 */
import { computed, ref } from 'vue'
import { storeToRefs } from 'pinia'
import { useSessionStore } from '@/stores/session'
import SessionListItem from './SessionListItem.vue'
import Icon from '@/components/common/Icon.vue'

const store = useSessionStore()
const { sessions, sessionsLoading, sessionsError, sessionId, compact, running } = storeToRefs(store)

const filter = ref('')

const visible = computed(() => {
  const query = filter.value.trim().toLowerCase()
  if (query === '') return sessions.value
  return sessions.value.filter((entry) => {
    const title = (entry.title ?? '').toLowerCase()
    return title.includes(query) || entry.id.toLowerCase().includes(query) || (entry.model ?? '').toLowerCase().includes(query)
  })
})

function select(id: string): void {
  void store.openSession(id)
}

function remove(id: string): void {
  void store.removeSession(id)
}

function rename(id: string, title: string): void {
  void store.renameSessionById(id, title)
}

function exportJsonl(id: string): void {
  void store.exportSessionById(id)
}

function compactContext(id: string): void {
  if (id !== sessionId.value) return
  void store.compactNow()
}
</script>

<template>
  <section class="list" aria-label="会话列表">
    <header class="list__head">
      <input
        v-model="filter"
        class="list__filter"
        type="search"
        placeholder="筛选会话"
        aria-label="筛选会话"
      />
      <button
        type="button"
        class="list__refresh"
        title="刷新会话列表"
        :disabled="sessionsLoading"
        @click="store.refreshSessions()"
      >
        <Icon name="refresh" :size="13" />
      </button>
    </header>

    <div v-if="compact.error !== null" class="list__error" role="status">
      <Icon name="warning" :size="13" />
      <span class="ellipsis" :title="compact.error">{{ compact.error }}</span>
    </div>

    <div v-if="sessionsError !== null" class="list__error">
      <Icon name="warning" :size="14" />
      <span class="ellipsis" :title="sessionsError">{{ sessionsError }}</span>
    </div>

    <div v-if="sessionsLoading && sessions.length === 0" class="list__skeleton">
      <div v-for="index in 4" :key="index" class="list__skeleton-row" />
    </div>

    <ul v-else-if="visible.length > 0" class="list__items">
      <li v-for="entry in visible" :key="entry.id">
        <SessionListItem
          :session="entry"
          :active="entry.id === sessionId"
          :busy="compact.busy || running"
          @select="select"
          @remove="remove"
          @rename="rename"
          @export="exportJsonl"
          @compact="compactContext"
        />
      </li>
    </ul>

    <p v-else class="list__empty">
      {{ sessions.length === 0 ? '还没有会话，点「新建会话」开始。' : '没有匹配的会话。' }}
    </p>
  </section>
</template>

<style scoped>
.list {
  display: flex;
  flex-direction: column;
  min-height: 0;
  flex: 1;
  gap: var(--space-2);
  padding: 0 var(--space-2) var(--space-2);
}

.list__head {
  display: flex;
  align-items: center;
  gap: var(--space-1);
  padding: 0 2px;
}

.list__filter {
  flex: 1;
  min-width: 0;
  height: 24px;
  padding: 0 8px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-base);
  background: var(--bg-sunken);
  color: var(--text-primary);
  font-size: var(--text-sm);
}

.list__filter::placeholder {
  color: var(--text-muted);
}

.list__filter:focus {
  border-color: var(--accent);
  outline: none;
}

.list__refresh {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  border-radius: var(--radius-sm);
  color: var(--text-muted);
}

.list__refresh:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.list__items {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
  overflow-y: auto;
  min-height: 0;
}

.list__error {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 6px 8px;
  border-radius: var(--radius-sm);
  background: var(--danger-soft);
  color: var(--danger);
  font-size: var(--text-xs);
}

.list__skeleton {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.list__skeleton-row {
  height: 42px;
  border-radius: var(--radius-sm);
  background: linear-gradient(90deg, var(--bg-sunken), var(--bg-hover), var(--bg-sunken));
  background-size: 200% 100%;
  animation: dsh-shimmer 1.8s linear infinite;
}

.list__empty {
  margin: 0;
  padding: 12px 8px;
  color: var(--text-muted);
  font-size: var(--text-sm);
  line-height: 1.6;
}
</style>
