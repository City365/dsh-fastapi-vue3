<script setup lang="ts">
/**
 * Direct `/settings` route wrapper — renders the exact same 1:1 DeepSeek Harness
 * 824px SettingsPanel (defaulting to the `models` tab so route links and smoke
 * checks immediately see provider/temperature/maxTokens controls).
 */
import { useRouter } from 'vue-router'
import SettingsModal from '@/components/settings/SettingsModal.vue'

const router = useRouter()
</script>

<template>
  <SettingsModal :open="true" initial-tab="models" :modal="false" @close="router.push('/')" />
</template>
