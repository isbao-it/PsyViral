<script setup>
import { useRouter } from 'vue-router'

import AuthModal from '../components/AuthModal.vue'

/**
 * `/login` 独立页：直接内嵌同一个认证弹窗组件（overlay=false），
 * 不复制一份登录表单 —— 登录/注册/游客三条路径与错误处理只能有一处实现。
 */
const router = useRouter()

/** 登录成功后回 `/`，由守卫按角色落到 /admin 或 /create（落点规则只在守卫里写一份）。 */
async function handleDone() {
  await router.push('/').catch(() => {})
}
</script>

<template>
  <main class="login-page" data-test="login-page">
    <AuthModal :overlay="false" @done="handleDone" />
  </main>
</template>

<style scoped>
.login-page {
  flex: 1;
  min-width: 0;
  display: flex;
  justify-content: center;
  align-items: flex-start;
  padding: var(--space-6) var(--space-4);
}
</style>
