import { createPinia } from 'pinia'
import { createApp } from 'vue'

import App from './App.vue'
import { resetUnauthorizedState, setUnauthorizedHandler } from './api/http.js'
import { createAppRouter } from './router/index.js'
import { useAuthStore } from './stores/auth.js'
import './styles/tokens.css'
import './styles/base.css'

/**
 * 应用装配入口：只做装配，不放业务规则（任务卡 §4.2）。
 * 顺序要求：先装 pinia，再装 router —— 守卫里要读 auth store。
 */
const app = createApp(App)
const pinia = createPinia()
const router = createAppRouter()

app.use(pinia)
app.use(router)

/**
 * 身份失效类 401 的唯一装配点（裁决 D2）：清主体 -> 跳登录并带 reason。
 * 登录/改密的 invalid_credentials 由 http.js 排除，不会走到这里。
 */
setUnauthorizedHandler(() => {
  const auth = useAuthStore(pinia)
  if (auth.phase === 'unknown' && auth.restored === false) {
    resetUnauthorizedState()
    return
  }
  auth.invalidate()
  router.push({ path: '/login', query: { reason: 'expired' } }).catch(() => {})
})

app.mount('#app')
