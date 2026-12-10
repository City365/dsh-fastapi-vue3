/** Application entry: DSH design-system sheets, runtime services, Pinia, router, mount. */
import { createApp } from 'vue'
import { createPinia } from 'pinia'
import App from './App.vue'
import { router } from './router'
import './styles/dsh/index.css'
import './styles/base.css'
import { initResponsive, initShortcuts, initThemeRuntime } from './core'

initThemeRuntime()
initResponsive()
initShortcuts()

const app = createApp(App)
app.use(createPinia())
app.use(router)
app.mount('#app')
