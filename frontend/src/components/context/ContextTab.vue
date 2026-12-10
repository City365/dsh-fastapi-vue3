<script setup lang="ts">
/**
 * Right DockKit `Context` tab for the adapted `dsh-context` (v0.81.0) plugin.
 */
import { computed } from 'vue'
import { useSessionStore } from '@/stores/session'
import ContextSessionDashboard from './ContextSessionDashboard.vue'

const sessionStore = useSessionStore()
const activeSessionId = computed(() => sessionStore.sessionId)
</script>

<template>
  <ContextSessionDashboard :session-id="activeSessionId" compact />
</template>
