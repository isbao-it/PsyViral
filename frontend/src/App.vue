<script setup>
import { provide, ref, watch } from 'vue'
import { useRoute } from 'vue-router'

import AuthModal from './components/AuthModal.vue'
import { useAuthStore } from './stores/auth.js'

/**
 * 应用外壳：路由视图 + 首次/需要登录时的认证弹窗。
 * 13d 起全局顶栏已移除（裁决 D6）：品牌与状态移入创作页左栏，ADMIN 退出只在后台页；
 * 弹窗开关是一次性 UI 状态，留组件内（裁决 D3：不建 UI store）；
 * 需要打开弹窗的子树（左栏账户入口、会话区）通过 provide/inject 拿到同一个开关。
 */
const auth = useAuthStore()
const route = useRoute()
const authModalOpen = ref(false)

/**
 * 首次无身份（恢复完成且 anonymous）或身份失效后自动开窗（裁决 D5）。
 * 用户做出选择（游客/登录/注册）后 phase 会变化，弹窗随之关闭，不会被反复弹开。
 */
watch(
  () => [auth.restored, auth.phase, route.path],
  () => {
    if (route.path === '/login') {
      authModalOpen.value = false
    } else if (auth.restored && auth.isAnonymous) {
      authModalOpen.value = true
    }
  },
  { immediate: true },
)

function openAuthModal() {
  authModalOpen.value = true
}

function closeAuthModal() {
  authModalOpen.value = false
}

provide('authModal', { open: openAuthModal, close: closeAuthModal })
</script>

<template>
  <div class="app-shell">
    <router-view />
    <AuthModal v-if="authModalOpen" @done="closeAuthModal" />
  </div>
</template>

<style scoped>
.app-shell {
  display: flex;
  flex-direction: column;
  min-height: 100vh;
  min-width: 0;
}
</style>
