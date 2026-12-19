<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'

import { isValidNewPassword, useAuthStore } from '../stores/auth.js'
import { useQuotaStore } from '../stores/quota.js'

/**
 * “我的”（仅 USER，裁决 §4 逐字）：邮箱/角色 + 用量与成本 + 改密 + 登出。
 * 表单输入、错误提示、成功提示、倒计时都属于本页一次性状态，留组件内；
 * 跨页只有主体（auth）与额度/用量（quota）两个 store。
 */
const auth = useAuthStore()
const quota = useQuotaStore()
const router = useRouter()

const currentPassword = ref('')
const newPassword = ref('')
const formError = ref('')
const formNotice = ref('')
const usageError = ref('')
const submitting = ref(false)

/** 本地心跳：唯一作用是让倒计时重算（store 不持有 timer，裁决 D2）。 */
const nowMs = ref(Date.now())
let heartbeat = null

/**
 * 距离可重试的剩余秒数：数值由 quota store 派生（裁决 D3），本地心跳只负责触发重算。
 * 为什么还要读 nowMs：getter 内部取 Date.now()，不是响应式依赖，
 * 少了它这个 computed 会永远停在第一次算出的数字。
 */
const countdown = computed(() => {
  void nowMs.value
  return quota.retrySecondsLeft
})

/** 角色中文名；未知角色显示原值，不做猜测。 */
const roleText = computed(() => {
  const role = auth.user?.role
  if (role === 'user') return '普通用户'
  if (role === 'admin') return '管理员'
  return role ?? '未知'
})

onMounted(async () => {
  heartbeat = setInterval(() => {
    nowMs.value = Date.now()
  }, 1000)
  try {
    await quota.loadUsage()
  } catch (error) {
    // 用量失败不阻塞改密/登出：页面明示失败原因，不显示任何编造数字
    usageError.value = error?.message ?? '用量加载失败'
  }
})

onBeforeUnmount(() => {
  if (heartbeat !== null) clearInterval(heartbeat)
})

/** 改密：本地先按码点校验，服务端错误（401/422/429）原样显示在本表单。 */
async function submitPassword() {
  formError.value = ''
  formNotice.value = ''
  if (!isValidNewPassword(newPassword.value)) {
    formError.value = '新密码需为 8～128 个字符（按 Unicode 码点计数）'
    return
  }
  submitting.value = true
  try {
    await auth.changePassword({
      currentPassword: currentPassword.value,
      newPassword: newPassword.value,
    })
    currentPassword.value = ''
    newPassword.value = ''
    formNotice.value = '密码已更新：其它设备上的登录已失效，当前会话保留。'
  } catch (error) {
    // 401 invalid_credentials（旧密错）、422 invalid_auth_request（策略）、429（限速）
    // 都必须留在本表单，不得触发全局跳转（裁决 D2、D4）
    formError.value = error?.message ?? '改密失败，请稍后重试'
  } finally {
    submitting.value = false
  }
}

/** 登出：后端 204 删 Cookie；失败也已回未登录态，随后回创作页。 */
async function handleLogout() {
  try {
    await auth.logout()
  } catch {
    // 静默：store 已清主体，界面不再显示任何账号信息
  }
  await router.push('/create').catch(() => {})
}
</script>

<template>
  <main class="me" data-test="me-view">
    <!-- 13d 新增：顶栏移除后必须给出显式返回创作的路径（裁决 D3），不能只靠浏览器后退 -->
    <router-link class="me-back" to="/create" data-test="me-back">← 返回创作</router-link>

    <h1 class="me-title">我的</h1>

    <section class="card me-section" data-test="me-identity">
      <h2 class="me-subtitle">账号</h2>
      <div class="me-row">
        <span class="me-key">邮箱</span>
        <span data-test="me-email">{{ auth.user?.email ?? '—' }}</span>
      </div>
      <div class="me-row">
        <span class="me-key">角色</span>
        <span data-test="me-role">{{ roleText }}</span>
      </div>
      <div class="me-row">
        <span class="me-key">额度策略</span>
        <span data-test="me-quota-policy">{{ auth.user?.quota_policy_key ?? '未启用' }}</span>
      </div>
    </section>

    <section class="card me-section" data-test="me-usage">
      <h2 class="me-subtitle">用量与成本</h2>
      <p v-if="usageError" class="error-text" data-test="usage-error">{{ usageError }}</p>
      <p v-else-if="!quota.usageRows.length" class="me-empty">后端尚未返回用量数据。</p>
      <template v-else>
        <div v-for="row in quota.usageRows" :key="row.key" class="me-row">
          <span class="me-key">{{ row.label }}</span>
          <span>{{ row.value }}</span>
        </div>
      </template>
    </section>

    <section class="card me-section" data-test="me-password">
      <h2 class="me-subtitle">修改密码</h2>
      <form @submit.prevent="submitPassword">
        <label class="field">
          当前密码
          <input
            v-model="currentPassword"
            type="password"
            autocomplete="current-password"
            data-test="current-password"
          />
        </label>
        <label class="field">
          新密码
          <input
            v-model="newPassword"
            type="password"
            autocomplete="new-password"
            data-test="new-password"
          />
        </label>
        <p class="me-hint">
          新密码 8～128 个字符，按 Unicode 码点计数（中文、emoji 都算一个），不要求复杂度。
        </p>
        <p v-if="formError" class="error-text" data-test="password-error">{{ formError }}</p>
        <p v-if="formNotice" class="ok-text" data-test="password-notice">{{ formNotice }}</p>
        <p v-if="countdown > 0" class="error-text" data-test="password-countdown">
          请求过于频繁，请在 {{ countdown }} 秒后重试
        </p>
        <button
          class="btn btn-primary"
          type="submit"
          data-test="password-submit"
          :disabled="submitting || countdown > 0"
        >
          更新密码
        </button>
      </form>
    </section>

    <section class="card me-section" data-test="me-account">
      <h2 class="me-subtitle">账户操作</h2>
      <p class="me-hint">登出后回到创作页，可随时以游客或其它账号重新进入。</p>
      <button class="btn" type="button" data-test="logout" @click="handleLogout">登出</button>
    </section>
  </main>
</template>

<style scoped>
/* 顶栏移除后“我的”是独立页，内容居中且不再是贴边窄条（裁决 D3） */
.me {
  flex: 1;
  min-width: 0;
  padding: var(--space-5);
  max-width: 46rem;
  margin: 0 auto;
}

.me-back {
  display: inline-block;
  margin-bottom: var(--space-3);
  font-size: var(--font-13);
  color: var(--color-accent);
  text-decoration: none;
}

.me-back:hover {
  text-decoration: underline;
}

.me-title {
  font-size: var(--font-22);
  margin-bottom: var(--space-4);
}

.me-section {
  margin-bottom: var(--space-4);
}

.me-subtitle {
  font-size: var(--font-15);
  color: var(--color-muted);
  font-weight: 500;
  margin-bottom: var(--space-3);
}

.me-row {
  display: flex;
  gap: var(--space-3);
  font-size: var(--font-13);
  padding: var(--space-1) 0;
}

.me-key {
  flex: 0 0 6rem;
  color: var(--color-muted);
}

.me-empty {
  font-size: var(--font-13);
  color: var(--color-muted);
}

.me-hint {
  font-size: var(--font-12);
  color: var(--color-muted);
  margin-bottom: var(--space-2);
}
</style>
