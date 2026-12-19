import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

import AuthModal from '../../frontend/src/components/AuthModal.vue'
import SessionArea from '../../frontend/src/components/SessionArea.vue'
import CreateView from '../../frontend/src/views/CreateView.vue'
import { useAuthStore } from '../../frontend/src/stores/auth.js'
import {
  clearCookies,
  installFetchMock,
  jsonResponse,
  uninstallFetchMock,
} from './support/fetch-mock.js'

/**
 * 13a-05 弹窗与游客态：先弹窗、明确选择后才 bootstrap；游客限制逐字可见
 * （任务卡 §2.5/§2.6，测试卡 §2.5）。
 */
const GUEST_QUOTA = {
  limit: 3,
  used: 0,
  reserved: 0,
  remaining: 3,
  registration_required: true,
}

/** 挂载认证弹窗：每个场景独立 pinia，避免身份串味。 */
function mountModal() {
  const pinia = createPinia()
  setActivePinia(pinia)
  const wrapper = mount(AuthModal, { global: { plugins: [pinia] } })
  return { wrapper, auth: useAuthStore() }
}

describe('13a-05 弹窗与游客态', () => {
  beforeEach(() => {
    clearCookies()
  })

  afterEach(() => {
    uninstallFetchMock()
    clearCookies()
  })

  it('first_entry_modal_and_guest_bootstrap', async () => {
    // 1. 四入口齐备，且渲染本身绝不触发 bootstrap
    let mock = installFetchMock(() => jsonResponse(201, GUEST_QUOTA))
    let { wrapper, auth } = mountModal()
    const text = wrapper.text()
    expect(text).toContain('游客体验')
    expect(text).toContain('账号登录')
    expect(text).toContain('注册')
    expect(text).toContain('先随便逛逛')
    // 弹窗内明示游客限制（裁决 D5）
    expect(text).toContain('用完即止')
    expect(text).toContain('不能搜索')
    expect(mock.calls).toHaveLength(0)
    expect(auth.phase).toBe('unknown')

    // 2. 三模式：游客选择 / 登录表单 / 注册表单
    expect(wrapper.find('[data-test="guest-entry"]').exists()).toBe(true)
    await wrapper.find('[data-test="login-entry"]').trigger('click')
    expect(wrapper.find('[data-test="email"]').exists()).toBe(true)
    await wrapper.find('[data-test="tab-register"]').trigger('click')
    expect(wrapper.text()).toContain('8～128')
    expect(mock.calls).toHaveLength(0)
    wrapper.unmount()
    uninstallFetchMock()

    // 3. 点“游客体验”才 POST bootstrap，成功后进入 GUEST
    mock = installFetchMock(() => jsonResponse(201, GUEST_QUOTA))
    ;({ wrapper, auth } = mountModal())
    await wrapper.find('[data-test="guest-entry"]').trigger('click')
    await flushPromises()
    expect(mock.calls.map((call) => `${call.method} ${call.url}`)).toEqual([
      'POST /api/v1/guest/bootstrap',
    ])
    expect(auth.phase).toBe('guest')
    expect(wrapper.emitted('done')).toHaveLength(1)
    wrapper.unmount()
    uninstallFetchMock()

    // 4. “先随便逛逛”语义相同：同样走 bootstrap，不是本地假游客
    mock = installFetchMock(() => jsonResponse(201, GUEST_QUOTA))
    ;({ wrapper, auth } = mountModal())
    await wrapper.find('[data-test="browse"]').trigger('click')
    await flushPromises()
    expect(mock.calls.map((call) => call.url)).toEqual(['/api/v1/guest/bootstrap'])
    expect(auth.phase).toBe('guest')
    wrapper.unmount()
    uninstallFetchMock()

    // 5. Escape 关闭等同“先随便逛逛”，不留 anonymous 假游客
    mock = installFetchMock(() => jsonResponse(201, GUEST_QUOTA))
    ;({ wrapper, auth } = mountModal())
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await flushPromises()
    expect(mock.calls.map((call) => call.url)).toEqual(['/api/v1/guest/bootstrap'])
    expect(auth.phase).toBe('guest')
    wrapper.unmount()
    uninstallFetchMock()

    // 6. 点遮罩同理
    mock = installFetchMock(() => jsonResponse(201, GUEST_QUOTA))
    ;({ wrapper, auth } = mountModal())
    await wrapper.find('[data-test="overlay"]').trigger('click')
    await flushPromises()
    expect(mock.calls.map((call) => call.url)).toEqual(['/api/v1/guest/bootstrap'])
    expect(auth.phase).toBe('guest')
    wrapper.unmount()
    uninstallFetchMock()

    // 7. bootstrap 失败：留在弹窗并提示，绝不假装已是游客
    // R02 起本地码表优先：permission_denied 显示策展文案（后端 message 只在本地缺码时生效）
    mock = installFetchMock(() =>
      jsonResponse(403, { error: { code: 'permission_denied', message: '来源不可信' } }),
    )
    ;({ wrapper, auth } = mountModal())
    await wrapper.find('[data-test="guest-entry"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="error"]').text()).toBe('没有权限执行该操作')
    expect(auth.phase).toBe('unknown')
    expect(wrapper.emitted('done')).toBeUndefined()
    wrapper.unmount()
  })

  it('guest_limits_and_session_area', async () => {
    // 1. 游客会话区：逐项限制可见、无历史请求、无假会话
    const mock = installFetchMock(() => jsonResponse(500, { error: { code: 'boom' } }))
    const pinia = createPinia()
    setActivePinia(pinia)
    const auth = useAuthStore()
    auth.$patch({ phase: 'guest', restored: true })
    let opened = false
    const wrapper = mount(SessionArea, {
      global: {
        plugins: [pinia],
        provide: { authModal: { open: () => { opened = true }, close: () => {} } },
      },
    })
    const text = wrapper.text()
    expect(text).toContain('用完即止')
    expect(text).toContain('不按天刷新')
    expect(text).toContain('不能搜索')
    expect(text).toContain('改名')
    expect(text).toContain('删除')
    expect(text).toContain('找回')
    expect(text).toContain('公开演示案例')
    expect(text).toContain('Cookie')
    expect(text).toContain('登录或注册不会迁移')
    // R03：登录方式只做纯文字指路，不再产生第二个可点击入口
    expect(text).toContain('左下角')
    // 不承诺自动迁移/同步（裁决 §6 用户批准记录）
    expect(text).not.toContain('自动同步')
    expect(text).not.toContain('同步')
    // 不放假会话条目
    expect(text).not.toContain('尼罗河')
    expect(text).not.toContain('露营装备')
    // 不请求会话列表
    expect(mock.calls).toHaveLength(0)
    // R03：会话区内的重复登录按钮已删除，组件里不得再有任何可点击入口
    expect(wrapper.find('[data-test="login-cta"]').exists()).toBe(false)
    expect(wrapper.findAll('button, a')).toHaveLength(0)
    wrapper.unmount()

    // R03：改用左栏底部账户入口（shell-account 内的按钮）触发弹窗，
    // 会话区那第二个入口删除后，登录入口仍能打开弹窗。
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/create', component: CreateView }],
    })
    await router.push('/create')
    const shell = mount(CreateView, {
      global: {
        plugins: [pinia, router],
        provide: { authModal: { open: () => { opened = true }, close: () => {} } },
      },
    })
    expect(
      shell.findAll('button, a').filter((node) => node.text().includes('登录 / 注册')),
    ).toHaveLength(1)
    await shell.find('[data-test="shell-account"] [data-test="shell-auth-cta"]').trigger('click')
    expect(opened).toBe(true)
    shell.unmount()

    // 2. USER：13b 已接入会话列表，空列表只显示诚实空态，同样不发请求
    installFetchMock(() => jsonResponse(500, { error: { code: 'boom' } }))
    const userPinia = createPinia()
    setActivePinia(userPinia)
    useAuthStore().$patch({ phase: 'user', restored: true })
    const userWrapper = mount(SessionArea, { global: { plugins: [userPinia] } })
    expect(userWrapper.find('[data-test="session-empty"]').exists()).toBe(true)
    expect(userWrapper.text()).toContain('还没有会话')
    expect(useAuthStore().phase).toBe('user')
    userWrapper.unmount()
  })

  it('email_format_rejected_before_request', async () => {
    // R02 ②：注册与登录共用同一份邮箱格式校验，必须在提交前拦住不完整地址且不发请求。
    // 边界表逐条断言：拒绝 8 个、通过 3 个。校验只是前端体验层，后端契约仍宽松。
    const REJECTED = ['a@qq', 'a@qq.', 'a@.com', 'a@qq..com', 'a qq.com', 'a@qq.c', '@qq.com', 'a@']
    const ACCEPTED = ['a@qq.com', 'a.b@qq.co', 'a+tag@qq.com']

    for (const bad of REJECTED) {
      const mock = installFetchMock(() => jsonResponse(201, { id: 1, email: bad, role: 'user' }))
      const { wrapper } = mountModal()
      await wrapper.find('[data-test="register-entry"]').trigger('click')
      await wrapper.find('[data-test="email"]').setValue(bad)
      await wrapper.find('[data-test="password"]').setValue('password-1')
      await wrapper.find('form').trigger('submit')
      await flushPromises()
      expect(wrapper.find('[data-test="error"]').text(), `应拒绝 ${bad}`).toBe('邮箱格式不正确')
      expect(mock.calls, `拒绝 ${bad} 时不得发请求`).toHaveLength(0)
      wrapper.unmount()
      uninstallFetchMock()
    }

    // 登录模式同样拦截：校验实现只有一份，两个表单都得用
    const loginMock = installFetchMock(() =>
      jsonResponse(200, { id: 1, email: 'a@qq', role: 'user' }),
    )
    const { wrapper: loginWrapper } = mountModal()
    await loginWrapper.find('[data-test="login-entry"]').trigger('click')
    await loginWrapper.find('[data-test="email"]').setValue('a@qq')
    await loginWrapper.find('[data-test="password"]').setValue('password-1')
    await loginWrapper.find('form').trigger('submit')
    await flushPromises()
    expect(loginWrapper.find('[data-test="error"]').text()).toBe('邮箱格式不正确')
    expect(loginMock.calls).toHaveLength(0)
    loginWrapper.unmount()
    uninstallFetchMock()

    // 合规地址必须真的提交，避免把校验写成“一律拒绝”的假绿
    for (const good of ACCEPTED) {
      const mock = installFetchMock(() => jsonResponse(201, { id: 1, email: good, role: 'user' }))
      const { wrapper } = mountModal()
      await wrapper.find('[data-test="register-entry"]').trigger('click')
      await wrapper.find('[data-test="email"]').setValue(good)
      await wrapper.find('[data-test="password"]').setValue('password-1')
      await wrapper.find('form').trigger('submit')
      await flushPromises()
      expect(mock.calls.map((call) => call.url), `应提交 ${good}`).toEqual([
        '/api/v1/auth/register',
      ])
      expect(wrapper.find('[data-test="error"]').exists()).toBe(false)
      wrapper.unmount()
      uninstallFetchMock()
    }
  })
})
