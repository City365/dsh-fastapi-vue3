<script setup lang="ts">
import { ref, watch } from 'vue'
import { mcpOAuth, type McpServerConfig } from '@/api/phase6'

const props = defineProps<{ server: McpServerConfig; label?: string }>()
const busy = ref(false)
const link = ref('')
const message = ref('')
const confirm = ref<'logout' | 'revoke' | null>(null)
watch(() => props.server.account?.pending, (value) => { if (!value) link.value = '' })

async function perform(action: 'begin' | 'cancel' | 'logout' | 'revoke') {
  busy.value = true
  message.value = ''
  confirm.value = null
  try {
    const result = await mcpOAuth(props.server.id, action, props.server.account?.pending)
    link.value = result.url ?? ''
    message.value = result.error ? '本地授权已清除，远端撤销未确认，请到服务商页面核对。' : ''
  } catch {
    message.value = '操作未完成，请检查服务配置后重试。'
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <span class="account">
    <template v-if="confirm">
      <span>确认{{ confirm === 'logout' ? '仅清除本地授权' : '清除本地授权并请求服务商撤销令牌' }}？</span>
      <button type="button" @click="perform(confirm)">确认</button>
      <button type="button" @click="confirm = null">返回</button>
    </template>
    <template v-else>
      <a v-if="link" :href="link" target="_blank" rel="noopener noreferrer">打开授权页面</a>
      <button v-else type="button" :disabled="busy || !server.enabled" @click="perform('begin')">
        {{ server.account?.pending ? '继续授权' : server.account?.authorized ? '重新授权' : label ? '连接 ' + label : '连接账号' }}
      </button>
      <button v-if="server.account?.pending" type="button" :disabled="busy" @click="perform('cancel')">取消授权</button>
      <template v-else-if="server.account?.authorized">
        <button type="button" :disabled="busy" @click="confirm = 'logout'">退出登录</button>
        <button v-if="server.account.canRevoke" type="button" :disabled="busy" @click="confirm = 'revoke'">撤销授权</button>
      </template>
    </template>
    <span v-if="message || server.account?.error" role="alert">{{ message || (server.account?.error === 'remote_revocation_unconfirmed' ? '远端撤销未确认' : '授权未完成，请重试') }}</span>
  </span>
</template>

<style scoped>
.account { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 6px; font-size: 12px; }
button, a { color: inherit; padding: 4px 8px; background: transparent; border-radius: 6px; border: 1px solid #8886; cursor: pointer; }
button:hover, a:hover { background: #8882; }
[role=alert] { color: #c45532; }
</style>
