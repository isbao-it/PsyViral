<script setup>
import { onBeforeUnmount, onMounted, ref } from 'vue'

import { isValidEmail, isValidNewPassword, useAuthStore } from '../stores/auth.js'

/**
 * 认证弹窗：① 游客体验 ② 账号登录 ③ 注册 + “先随便逛逛”（裁决 D5、§4 逐字）。
 * 弹窗页签、表单输入与错误提示都是本次交互的一次性状态，留在组件内（裁决 D3）。
 * 关闭动作（遮罩/Escape/先随便逛逛）语义相同：必须真的 POST bootstrap 成功后才进入 GUEST，
 * 不允许悄悄关掉留下 anonymous 假游客。
 * @property {boolean} overlay 是否渲染遮罩层；登录页内嵌时传 false
 * @emits done 某种进入方式成功后通知父组件收起
 */
defineProps({
  overlay: { type: Boolean, default: true },
})

const emit = defineEmits(['done'])

const auth = useAuthStore()

/** 三模式之一：choices（四入口）/ login / register */
const mode = ref('choices')
const email = ref('')
const password = ref('')
const errorText = ref('')
const submitting = ref(false)

/** 游客体验与“先随便逛逛”走同一条路径。 */
async function chooseGuest() {
  if (submitting.value) return
  errorText.value = ''
  submitting.value = true
  try {
    await auth.bootstrapGuest()
    emit('done')
  } catch (error) {
    // 失败就留在弹窗并说明原因：不得假装已是游客
    errorText.value = error?.message ?? '游客进入失败，请稍后重试'
  } finally {
    submitting.value = false
  }
}

/** 提交登录或注册；失败必须留在本表单（裁决 D2、D4）。 */
async function submit() {
  if (submitting.value) return
  errorText.value = ''
  // 邮箱格式是体验层校验：不通过就留在表单提示、不发请求（后端契约仍宽松，见 stores/auth.js）
  if (!isValidEmail(email.value)) {
    errorText.value = '邮箱格式不正确'
    return
  }
  if (mode.value === 'register' && !isValidNewPassword(password.value)) {
    errorText.value = '密码需为 8～128 个字符（按 Unicode 码点计数）'
    return
  }
  submitting.value = true
  try {
    const credentials = { email: email.value, password: password.value }
    if (mode.value === 'login') {
      await auth.login(credentials)
    } else {
      await auth.register(credentials)
    }
    emit('done')
  } catch (error) {
    // invalid_credentials / invalid_auth_request / 429 都在这里显示，不触发全局跳转
    errorText.value = error?.message ?? '请求失败，请稍后重试'
  } finally {
    submitting.value = false
  }
}

function handleEscape(event) {
  if (event.key === 'Escape') chooseGuest()
}

onMounted(() => {
  window.addEventListener('keydown', handleEscape)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleEscape)
})
</script>

<template>
  <div class="auth-modal" :class="{ 'auth-modal-embedded': !overlay }">
    <div v-if="overlay" class="auth-overlay" data-test="overlay" @click="chooseGuest" />

    <section class="auth-panel" role="dialog" aria-modal="true" aria-labelledby="auth-title">
      <h2 id="auth-title" class="auth-title">开始创作</h2>
      <p class="auth-sub">三种方式进入，创作能力完全相同，只是额度与会话归属性不同。</p>

      <template v-if="mode === 'choices'">
        <div class="auth-opt" data-test="guest-entry" @click="chooseGuest">
          <b>① 游客体验</b>
          <span class="tag">不用注册</span>
          <p>立即开始，先看看好不好用</p>
          <div class="hintbox" data-test="guest-limits">
            总生成额度以后端返回为准，用完即止、不按天刷新 · 没有会话历史列表，也不能搜索、改名、
            删除或找回 · 只能使用公开演示案例 · 清除 Cookie 或更换设备可能失去当前会话 ·
            登录或注册不会迁移游客历史
          </div>
        </div>

        <div class="auth-opt" data-test="login-entry" @click="mode = 'login'">
          <b>② 账号登录</b>
          <p>已有账号，邮箱 + 密码</p>
        </div>

        <div class="auth-opt" data-test="register-entry" @click="mode = 'register'">
          <b>③ 注册新账号</b>
          <p>邮箱 + 密码（8～128 位，中文也算一个字符）</p>
        </div>

        <p class="auth-foot">
          还没想好？
          <button class="auth-link" type="button" data-test="browse" @click="chooseGuest">
            先随便逛逛
          </button>
          （以游客身份进入）
        </p>
      </template>

      <form v-else class="auth-form" @submit.prevent="submit">
        <div class="auth-tabs">
          <button
            class="auth-tab"
            :class="{ 'auth-tab-on': mode === 'login' }"
            type="button"
            data-test="tab-login"
            @click="mode = 'login'"
          >
            登录
          </button>
          <button
            class="auth-tab"
            :class="{ 'auth-tab-on': mode === 'register' }"
            type="button"
            data-test="tab-register"
            @click="mode = 'register'"
          >
            注册
          </button>
        </div>

        <label class="field">
          邮箱
          <input v-model="email" type="email" autocomplete="username" data-test="email" />
        </label>
        <label class="field">
          密码
          <input
            v-model="password"
            type="password"
            autocomplete="current-password"
            data-test="password"
          />
        </label>

        <p v-if="mode === 'register'" class="auth-hint">
          密码 8～128 个字符，按 Unicode 码点计数（中文、emoji 都算一个），不要求复杂度。
        </p>

        <div class="auth-actions">
          <button class="btn btn-primary" type="submit" data-test="submit" :disabled="submitting">
            {{ mode === 'login' ? '登录' : '注册并进入' }}
          </button>
          <button class="btn btn-ghost" type="button" @click="mode = 'choices'">返回</button>
        </div>
      </form>

      <!-- 错误提示放在两种模式之外：游客 bootstrap 失败时也必须在弹窗里说明原因 -->
      <p v-if="errorText" class="error-text" data-test="error">{{ errorText }}</p>
    </section>
  </div>
</template>

<style scoped>
.auth-modal {
  position: fixed;
  inset: 0;
  display: grid;
  place-items: center;
  z-index: var(--z-modal);
}

/* 登录页内嵌模式：不再覆盖全屏，交给页面自己排版 */
.auth-modal-embedded {
  position: static;
  inset: auto;
  display: block;
}

.auth-overlay {
  position: absolute;
  inset: 0;
  background: var(--color-overlay);
}

.auth-panel {
  position: relative;
  /* 模态框受视口约束：桌面取 32.5rem，窄屏最多留 1rem 边距 */
  width: min(var(--modal-max-width), calc(100vw - 2rem));
  max-height: calc(100vh - 2rem);
  overflow: auto;
  background: var(--color-panel);
  border-radius: var(--radius-2xl);
  padding: var(--space-6) var(--space-6);
  box-shadow: var(--shadow-modal);
}

.auth-title {
  font-size: var(--font-22);
  margin-bottom: var(--space-1);
}

.auth-sub {
  color: var(--color-muted);
  font-size: var(--font-13);
  margin-bottom: var(--space-5);
}

.auth-opt {
  border: 1px solid var(--color-line);
  border-radius: var(--radius-xl);
  padding: var(--space-3) var(--space-4);
  margin-bottom: var(--space-2);
  cursor: pointer;
}

.auth-opt:hover {
  border-color: var(--color-line-strong);
  background: var(--color-panel-soft);
}

.auth-opt b {
  font-size: var(--font-14);
}

.auth-opt p {
  font-size: var(--font-12);
  color: var(--color-muted);
  margin-top: var(--space-1);
}

.auth-foot {
  margin-top: var(--space-3);
  font-size: var(--font-12);
  color: var(--color-muted);
  text-align: center;
}

.auth-link {
  border: none;
  background: transparent;
  color: var(--color-accent);
  font-size: var(--font-12);
  cursor: pointer;
  padding: 0 var(--space-1);
}

.auth-tabs {
  display: flex;
  gap: var(--space-2);
  margin-bottom: var(--space-4);
}

.auth-tab {
  border: 1px solid var(--color-line);
  background: var(--color-panel);
  color: var(--color-muted);
  border-radius: var(--radius-sm);
  padding: var(--space-1) var(--space-3);
  font-size: var(--font-13);
  cursor: pointer;
}

.auth-tab-on {
  border-color: var(--color-accent-line);
  background: var(--color-accent-soft);
  color: var(--color-accent);
}

.auth-hint {
  font-size: var(--font-12);
  color: var(--color-muted);
}

.auth-actions {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  margin-top: var(--space-3);
}
</style>
