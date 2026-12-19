<script setup>
import { useRouter } from 'vue-router'

import { useAuthStore } from '../stores/auth.js'

/**
 * 管理后台占位页（用户管理、词库审核与额度配置都归 13c）。
 * 13d 只补一件事：全局顶栏移除后，ADMIN 唯一的退出入口必须留在后台页（裁决 D6），
 * 退出后去 `/login`；本页照旧不提供任何创作导航入口。
 */
const auth = useAuthStore()
const router = useRouter()

/** 退出登录：后端不可达也已回未登录态，随后回登录页（与 USER 在 /me 的登出同语义）。 */
async function handleLogout() {
  try {
    await auth.logout()
  } catch {
    // 静默：store 已清主体，界面不再显示任何账号信息
  }
  await router.push('/login').catch(() => {})
}
</script>

<template>
  <main class="admin" data-test="admin-view">
    <h1 class="admin-title">管理后台</h1>
    <div class="empty">
      用户管理、词库审核与额度配置由 13c 接入：本卡只保留结构与占位，不展示任何数据。
    </div>
    <p class="admin-note">
      后台不提供创作入口；如需进入创作页，请手动访问 `/create`（ADMIN 允许直连）。
    </p>

    <section class="card admin-account" data-test="admin-account">
      <h2 class="admin-subtitle">账户操作</h2>
      <button class="btn" type="button" data-test="admin-logout" @click="handleLogout">
        退出登录
      </button>
    </section>
  </main>
</template>

<style scoped>
.admin {
  flex: 1;
  min-width: 0;
  padding: var(--space-5);
}

.admin-title {
  font-size: var(--font-19);
  margin-bottom: var(--space-3);
}

.admin-note {
  margin-top: var(--space-3);
  font-size: var(--font-12);
  color: var(--color-muted);
}

.admin-account {
  margin-top: var(--space-4);
  max-width: 26rem;
}

.admin-subtitle {
  font-size: var(--font-15);
  color: var(--color-muted);
  font-weight: 500;
  margin-bottom: var(--space-3);
}
</style>
