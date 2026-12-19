import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory } from 'vue-router'

import { createAppRouter } from '../../frontend/src/router/index.js'
import { isValidNewPassword, useAuthStore } from '../../frontend/src/stores/auth.js'
import { useQuotaStore } from '../../frontend/src/stores/quota.js'
import MeView from '../../frontend/src/views/MeView.vue'
import {
  clearCookies,
  installFetchMock,
  jsonResponse,
  uninstallFetchMock,
} from './support/fetch-mock.js'

/**
 * 13a-07 我的：邮箱/角色/用量与成本、改密与登出两条 204 流程；
 * 新密码按 Unicode 码点校验 8～128，错误分流（401/422/429）留在表单
 * （任务卡 §2.7/§2.8，测试卡 §2.7）。
 */
const USER = {
  id: 9,
  email: 'user@example.com',
  role: 'user',
  quota_enabled: true,
  quota_policy_key: 'free',
}
const USAGE = { used: 3, limit: 10, cost: 0.12 }
const NO_CONTENT = { status: 204, ok: true, headers: { get: () => null }, text: async () => '', json: async () => null }

/** 挂载“我的”页：默认 usage 200、改密 204、登出 204。 */
async function mountMe(handler = null) {
  const pinia = createPinia()
  setActivePinia(pinia)
  const auth = useAuthStore()
  const quota = useQuotaStore()
  auth.$patch({ phase: 'user', restored: true, user: USER })
  const router = createAppRouter(createMemoryHistory())
  const mock = installFetchMock(
    handler ??
      ((url) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        return NO_CONTENT
      }),
  )
  await router.push('/me')
  const wrapper = mount(MeView, { global: { plugins: [pinia, router] } })
  await flushPromises()
  return { wrapper, auth, quota, router, mock }
}

/** 填改密表单并提交。 */
async function submitPassword(wrapper, current, next) {
  await wrapper.find('[data-test="current-password"]').setValue(current)
  await wrapper.find('[data-test="new-password"]').setValue(next)
  await wrapper.find('[data-test="me-password"] form').trigger('submit')
  await flushPromises()
}

describe('13a-07 我的', () => {
  beforeEach(() => {
    clearCookies()
  })

  afterEach(() => {
    uninstallFetchMock()
    clearCookies()
    vi.useRealTimers()
  })

  it('me_usage_password_logout', async () => {
    const { wrapper, auth, mock, router } = await mountMe()

    // 1. 身份：邮箱 + 角色；用量：后端原字段逐项展示（不编造数字）
    expect(wrapper.find('[data-test="me-email"]').text()).toBe(USER.email)
    expect(wrapper.find('[data-test="me-role"]').text()).toBe('普通用户')
    const usageText = wrapper.find('[data-test="me-usage"]').text()
    expect(usageText).toContain('用量与成本')
    expect(usageText).toContain('已用')
    expect(usageText).toContain('3')
    expect(usageText).toContain('总额度')
    expect(usageText).toContain('10')
    expect(usageText).toContain('成本')
    expect(usageText).toContain('0.12')
    expect(mock.calls.map((call) => call.url)).toContain('/api/v1/usage/me')

    // 2. 改密成功 204：清空密码字段并说明其它设备下线、当前会话保留
    await submitPassword(wrapper, 'old-password', 'new-password-1')
    const passwordCall = mock.calls.find((call) => call.url === '/api/v1/auth/password')
    expect(passwordCall.method).toBe('POST')
    expect(passwordCall.body).toEqual({
      current_password: 'old-password',
      new_password: 'new-password-1',
    })
    expect(wrapper.find('[data-test="current-password"]').element.value).toBe('')
    expect(wrapper.find('[data-test="new-password"]').element.value).toBe('')
    const notice = wrapper.find('[data-test="password-notice"]').text()
    expect(notice).toContain('其它设备')
    expect(notice).toContain('当前会话保留')

    // 3. 登出 204：回匿名态并离开 /me
    await wrapper.find('[data-test="logout"]').trigger('click')
    await flushPromises()
    expect(mock.calls.some((call) => call.url === '/api/v1/auth/logout' && call.method === 'POST')).toBe(true)
    expect(auth.phase).toBe('anonymous')
    expect(auth.user).toBeNull()
    expect(router.currentRoute.value.path).toBe('/create')
    wrapper.unmount()
  })

  it('password_unicode_and_error_states', async () => {
    // 1. 码点口径：8/128 边界含 emoji（Array.from 计数，不是 length）
    expect(isValidNewPassword('a'.repeat(7))).toBe(false)
    expect(isValidNewPassword('a'.repeat(8))).toBe(true)
    expect(isValidNewPassword('a'.repeat(128))).toBe(true)
    expect(isValidNewPassword('a'.repeat(129))).toBe(false)
    expect(isValidNewPassword('😀'.repeat(7))).toBe(false)
    expect(isValidNewPassword('😀'.repeat(8))).toBe(true)
    expect(isValidNewPassword('😀'.repeat(7) + 'a')).toBe(true)
    expect(isValidNewPassword('')).toBe(false)

    // 2. 本地校验不通过：提示留在表单，不发请求
    let { wrapper, auth, mock, router, quota } = await mountMe()
    await submitPassword(wrapper, 'old-password', 'a'.repeat(7))
    expect(wrapper.find('[data-test="password-error"]').text()).toContain('8～128')
    expect(mock.calls.some((call) => call.url.endsWith('/auth/password'))).toBe(false)
    wrapper.unmount()
    uninstallFetchMock()

    // 3. 旧密错 401 invalid_credentials：留在原表单，不触发全局跳转、不清主体
    ;({ wrapper, auth, mock, router } = await mountMe((url) => {
      if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
      return jsonResponse(401, { error: { code: 'invalid_credentials', message: '邮箱或密码不正确' } })
    }))
    await submitPassword(wrapper, 'wrong-old', 'new-password-1')
    expect(wrapper.find('[data-test="password-error"]').text()).toContain('邮箱或密码不正确')
    expect(auth.phase).toBe('user')
    expect(router.currentRoute.value.path).toBe('/me')
    wrapper.unmount()
    uninstallFetchMock()

    // 4. 策略错 422 invalid_auth_request：留在表单提示。
    // R02 起本地码表优先：该码在本地有策展文案，后端 message 只在本地缺码时生效。
    ;({ wrapper, auth } = await mountMe((url) => {
      if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
      return jsonResponse(422, {
        error: { code: 'invalid_auth_request', message: '新密码需为 8～128 个字符' },
      })
    }))
    await submitPassword(wrapper, 'old-password', 'new-password-1')
    expect(wrapper.find('[data-test="password-error"]').text()).toBe('请求内容不合规')
    wrapper.unmount()
    uninstallFetchMock()

    // 5. 429：整数秒倒计时、按钮禁用、截止时间由 quota store 持有并逐秒刷新
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    ;({ wrapper, quota } = await mountMe((url) => {
      if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
      return jsonResponse(
        429,
        { error: { code: 'quota_exceeded', message: '请求过于频繁' } },
        { 'Retry-After': '30' },
      )
    }))
    await submitPassword(wrapper, 'old-password', 'new-password-1')
    expect(quota.retryUntil).not.toBeNull()
    expect(wrapper.find('[data-test="password-countdown"]').text()).toContain('30')
    expect(wrapper.find('[data-test="password-submit"]').attributes('disabled')).toBeDefined()
    // 模拟 1 秒过去：截止时间前移 1s，再推进本地心跳让 computed 重算（timer 只在组件内）
    quota.retryUntil -= 1000
    vi.advanceTimersByTime(1000)
    await wrapper.vm.$nextTick()
    expect(wrapper.find('[data-test="password-countdown"]').text()).toContain('29')
    wrapper.unmount()
  })
})
