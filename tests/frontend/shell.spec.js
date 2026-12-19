import { readFileSync, readdirSync } from 'node:fs'
import { join } from 'node:path'

import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory } from 'vue-router'

import App from '../../frontend/src/App.vue'
import { createAppRouter, landingPathFor } from '../../frontend/src/router/index.js'
import { useAuthStore } from '../../frontend/src/stores/auth.js'
import { useQuotaStore } from '../../frontend/src/stores/quota.js'
import { clearCookies, installFetchMock, jsonResponse, uninstallFetchMock } from './support/fetch-mock.js'
import { srcDir } from './support/paths.js'

/**
 * 13d-01 外壳与角色落位（13a-06 的顶栏契约已被本卡取代）：
 * 全局顶栏移除，创作页左栏固定七段顺序（品牌→状态→功能→热点→心理词→会话→账户）；
 * USER 显示真实用量（失败写“用量暂不可用”），GUEST 显示真实剩余次数，ADMIN 无创作导航入口；
 * 无真实版本一律“未建稿”，绝不伪造“第 N 版”（裁决 D1/D2/D6 逐字）。
 */
const USER = {
  id: 1,
  email: 'u@example.com',
  role: 'user',
  quota_enabled: true,
  quota_policy_key: 'free',
}
const ADMIN = {
  id: 2,
  email: 'a@example.com',
  role: 'admin',
  quota_enabled: true,
  quota_policy_key: 'free',
}
const USAGE = { used: 3, limit: 10 }

/**
 * jsdom 不提供 matchMedia（探针确认），而外壳靠它判断窄屏；这里给恒为桌面的确定性假件。
 * 本用例只关心桌面结构，窄屏行为由 panel-resizer.spec.js 的可切换假件覆盖。
 */
function installDesktopMediaQuery() {
  window.matchMedia = () => ({
    matches: false,
    media: '(max-width: 1099px)',
    addEventListener() {},
    removeEventListener() {},
  })
}

/** 递归列出目录下的文件（跳过 node_modules/dist）。 */
function collectFiles(dir, acc = []) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    if (entry.name === 'node_modules' || entry.name === 'dist') continue
    const full = join(dir, entry.name)
    if (entry.isDirectory()) collectFiles(full, acc)
    else acc.push(full)
  }
  return acc
}

/**
 * 在指定路由上挂载整壳，返回 wrapper 与 store。
 * @param {string} path 目标路由
 * @param {object} [query] 查询参数
 * @param {string} [phase] 身份
 * @param {Function} [handler] 用量请求处理函数
 * @param {number|null} [remaining] GUEST 剩余次数
 */
async function mountShell(path, query = undefined, phase = 'user', handler = null, remaining = 3) {
  installDesktopMediaQuery()
  const pinia = createPinia()
  setActivePinia(pinia)
  const auth = useAuthStore()
  const quota = useQuotaStore()
  auth.$patch({
    phase,
    restored: true,
    user: phase === 'user' ? USER : phase === 'admin' ? ADMIN : null,
  })
  if (phase === 'guest') quota.$patch({ guestQuota: { remaining } })
  const mock = installFetchMock(
    handler ??
      ((url) => (url === '/api/v1/usage/me' ? jsonResponse(200, USAGE) : jsonResponse(404, {}))),
  )
  const router = createAppRouter(createMemoryHistory())
  await router.push(query ? { path, query } : { path })
  const wrapper = mount(App, { global: { plugins: [pinia, router] } })
  await flushPromises()
  return { wrapper, quota, mock }
}

describe('13d-01 外壳与角色落位', () => {
  beforeEach(() => {
    clearCookies()
  })

  afterEach(() => {
    uninstallFetchMock()
    clearCookies()
    delete window.matchMedia
  })

  it('13d_shell_order_roles_and_no_header', async () => {
    // 1) USER：无顶栏；左栏七段顺序固定；用量来自后端真实字段
    const user = await mountShell('/create')
    const html = user.wrapper.html()
    expect(html).not.toContain('data-test="app-header"')

    const sections = [
      'data-test="shell-brand"',
      'data-test="shell-status"',
      '新建会话',
      '搜索',
      '热点推荐',
      '心理词',
      'data-test="session-area"',
      'data-test="shell-account"',
    ]
    const positions = sections.map((needle) => html.indexOf(needle))
    for (const [index, position] of positions.entries()) {
      expect(position, `左栏缺少或顺序不对：${sections[index]}`).toBeGreaterThan(-1)
      if (index > 0) expect(position, `左栏顺序不对：${sections[index]}`).toBeGreaterThan(positions[index - 1])
    }

    // 无真实版本写“未建稿”，绝不编造“第 N 版”
    expect(user.wrapper.find('[data-test="shell-status"]').text()).toBe('未建稿')
    expect(html).not.toContain('第 2 版')

    // USER 身份 + 真实用量（quota.usageRows 的同源派生）
    expect(user.wrapper.find('[data-test="shell-role"]').text()).toBe('普通用户')
    expect(user.wrapper.find('[data-test="shell-quota"]').text()).toBe('已用 3 · 总额度 10')
    expect(user.mock.calls.map((call) => call.url)).toEqual(['/api/v1/usage/me', '/api/v1/sessions'])

    // USER 底部“我的”直达 /me；创作页任何位置都不得出现登出
    expect(user.wrapper.find('[data-test="shell-me"]').attributes('href')).toBe('/me')
    expect(html).not.toContain('data-test="logout"')

    // 中栏与右栏：13b 已接入真实编排，未打开会话时是诚实空态，不是假聊天/假剧本
    const center = user.wrapper.find('[data-test="shell-center"]')
    const right = user.wrapper.find('[data-test="shell-right"]')
    expect(center.text()).toContain('共创对话')
    expect(center.text()).toContain('新建会话')
    expect(right.text()).toContain('剧本')
    expect(right.text()).toContain('当前稿')
    for (const fake of ['AI 建议', '回避型依恋', '尼罗河', '露营装备']) {
      expect(html).not.toContain(fake)
    }
    user.wrapper.unmount()

    // 2) 用量失败：写“用量暂不可用”，不编数字、不阻塞外壳
    const failed = await mountShell('/create', undefined, 'user', () =>
      Promise.reject(new Error('用量接口不可达')),
    )
    expect(failed.wrapper.find('[data-test="shell-quota"]').text()).toBe('用量暂不可用')
    expect(failed.wrapper.find('[data-test="shell-status"]').text()).toBe('未建稿')
    expect(failed.wrapper.find('[data-test="shell-center"]').exists()).toBe(true)
    failed.wrapper.unmount()

    // 3) 热点 / 心理词只显示“建设中 / 可扩展”，不伪装已实现
    const hotspots = await mountShell('/create', { view: 'hotspots' })
    const hotspotPanel = hotspots.wrapper.find('[data-test="under-construction"]')
    expect(hotspotPanel.exists()).toBe(true)
    expect(hotspotPanel.text()).toContain('热点推荐')
    expect(hotspotPanel.text()).toContain('建设中')
    expect(hotspotPanel.text()).toContain('可扩展')
    hotspots.wrapper.unmount()

    const terms = await mountShell('/create', { view: 'terms' })
    const termPanel = terms.wrapper.find('[data-test="under-construction"]')
    expect(termPanel.exists()).toBe(true)
    expect(termPanel.text()).toContain('心理词')
    expect(termPanel.text()).toContain('建设中')
    expect(termPanel.text()).toContain('可扩展')
    terms.wrapper.unmount()

    // 4) GUEST：同位置给“登录 / 注册”，剩余次数来自 store；缺数据不编数
    const guest = await mountShell('/create', undefined, 'guest')
    expect(guest.wrapper.find('[data-test="shell-auth-cta"]').text()).toContain('登录')
    expect(guest.wrapper.find('[data-test="shell-identity"]').text()).toBe('游客体验 · 剩余 3 次')
    expect(guest.wrapper.find('[data-test="shell-account"]').text()).toContain('登录 / 注册')
    // R03：游客视图只允许一个可点击「登录 / 注册」入口，且必须是左栏底部账户入口——
    // 会话区里那个重复入口已删除，这里数一遍防止以后又冒出来（卡面 §要求 2/3）。
    const authEntries = guest.wrapper
      .findAll('button, a')
      .filter((node) => node.text().includes('登录 / 注册'))
    expect(authEntries).toHaveLength(1)
    expect(authEntries[0].attributes('data-test')).toBe('shell-auth-cta')
    // 会话区内部不得再有任何可点击入口（按钮/链接归零）
    expect(
      guest.wrapper.find('[data-test="session-area"]').findAll('button, a'),
    ).toHaveLength(0)
    expect(guest.mock.calls).toHaveLength(0)
    guest.quota.$patch({ guestQuota: { remaining: null } })
    await flushPromises()
    expect(guest.wrapper.find('[data-test="shell-identity"]').text()).toBe('游客体验 · 剩余 — 次')
    guest.wrapper.unmount()

    // 5) anonymous：同位同样给登录/注册入口
    const anonymous = await mountShell('/create', undefined, 'anonymous')
    expect(anonymous.wrapper.find('[data-test="shell-auth-cta"]').exists()).toBe(true)
    expect(anonymous.wrapper.find('[data-test="shell-identity"]').text()).toBe('未登录')
    anonymous.wrapper.unmount()

    // 6) ADMIN：默认落点后台；显式进创作页只给返回后台，不给任何创作导航入口
    expect(landingPathFor('admin')).toBe('/admin')
    const admin = await mountShell('/create', undefined, 'admin')
    const adminHtml = admin.wrapper.html()
    expect(admin.wrapper.find('[data-test="shell-role"]').text()).toBe('管理员预览')
    expect(admin.wrapper.find('[data-test="shell-admin-back"]').attributes('href')).toBe('/admin')
    for (const forbidden of ['新建会话', '热点推荐', 'data-test="session-area"', 'data-test="shell-me"']) {
      expect(adminHtml, `ADMIN 不应出现 ${forbidden}`).not.toContain(forbidden)
    }
    // 中/右栏仍保留（不等于封禁创作页），只是没有创作导航入口
    expect(admin.wrapper.find('[data-test="shell-center"]').exists()).toBe(true)
    expect(admin.wrapper.find('[data-test="shell-right"]').exists()).toBe(true)
    admin.wrapper.unmount()
  })

  it('tokens_and_responsive_contract', async () => {
    // 1. 组件与视图零硬编码色值
    const componentFiles = [
      ...collectFiles(join(srcDir, 'components')),
      ...collectFiles(join(srcDir, 'views')),
    ]
    expect(componentFiles.length).toBeGreaterThan(0)
    const colorPattern = /#[0-9a-fA-F]{3,8}|rgba?\(|hsla?\(/g
    for (const file of componentFiles) {
      const hits = readFileSync(file, 'utf8').match(colorPattern) ?? []
      expect(hits, `${file} 不应出现硬编码色值`).toEqual([])
    }

    // 2. tokens.css 是语义令牌唯一来源，13a 基准色仍在、13d 分区色已加入
    const tokens = readFileSync(join(srcDir, 'styles/tokens.css'), 'utf8')
    for (const token of [
      '--color-bg',
      '--color-panel',
      '--color-ink',
      '--color-muted',
      '--color-line',
      '--color-accent',
      '--color-accent-soft',
      '--color-success',
      '--color-warning',
      '--color-hot',
      '--color-overlay',
      '--space-',
      '--radius-',
      '--font-',
      '--shadow-',
      '--z-',
      '--color-surface-left',
      '--color-surface-right',
      '--panel-left-min',
      '--panel-separator-hit-width',
      '--panel-side-max-ratio',
    ]) {
      expect(tokens, `tokens.css 缺少 ${token}`).toContain(token)
    }
    expect(tokens).toContain('#1f4d7a')
    expect(tokens).toContain('#fbfbf9')
    expect(tokens).toContain('#14161a')

    // 3. 三栏由 CSS 变量驱动、可收缩，窄屏断点为同值 1099px，不写死总宽
    const styleSource = [...collectFiles(srcDir), tokens, join(srcDir, 'styles/base.css')]
      .filter((file) => /\.(vue|css)$/.test(file))
      .map((file) => readFileSync(file, 'utf8'))
      .join('\n')
    expect(styleSource).toContain('clamp(')
    expect(styleSource).toContain('minmax(')
    expect(styleSource).toMatch(/min-width:\s*0/)
    expect(styleSource).toContain('1099px')
    expect(styleSource).toContain('--panel-left-width')
    expect(styleSource).toContain('--panel-center-width')
    expect(styleSource).toContain('--panel-right-width')

    // 4. 模态框受视口约束
    const modal = readFileSync(join(srcDir, 'components/AuthModal.vue'), 'utf8')
    expect(modal).toContain('100vw')
    expect(modal).toContain('min(var(--modal-max-width)')
  })

  it('card20_login_route_keeps_one_authentication_instance', async () => {
    const login = await mountShell('/login', undefined, 'anonymous')
    expect(login.wrapper.findAll('[data-test="login-page"]')).toHaveLength(1)
    expect(login.wrapper.findAll('[data-test="guest-entry"]')).toHaveLength(1)
    expect(login.wrapper.findAll('[data-test="overlay"]')).toHaveLength(0)
    expect(login.wrapper.findAll('[role="dialog"]')).toHaveLength(1)
    login.wrapper.unmount()

    const create = await mountShell('/create', undefined, 'anonymous')
    expect(create.wrapper.findAll('[data-test="guest-entry"]')).toHaveLength(1)
    expect(create.wrapper.findAll('[data-test="overlay"]')).toHaveLength(1)
    create.wrapper.unmount()
  })

  it('card20_startup_401s_do_not_consume_the_real_expiry_callback', async () => {
    vi.resetModules()
    document.body.innerHTML = '<div id="app"></div>'
    const me = deferredResponse()
    const quota = deferredResponse()
    let meCalls = 0
    let quotaCalls = 0
    let startupComplete = false
    installFetchMock((url) => {
      if (url === '/api/v1/auth/me') {
        meCalls += 1
        return me.promise
      }
      if (url === '/api/v1/guest/quota') {
        quotaCalls += 1
        return quota.promise
      }
      return startupComplete
        ? jsonResponse(401, { error: { code: 'invalid_token' } })
        : jsonResponse(200, { used: 0, limit: 3 })
    })

    await import('../../frontend/src/main.js')
    await vi.waitFor(() => expect(meCalls).toBe(1))
    me.resolve(jsonResponse(401, { error: { code: 'invalid_token' } }))
    await vi.waitFor(() => expect(quotaCalls).toBe(1))
    expect(window.location.pathname).not.toBe('/login')
    quota.resolve(jsonResponse(401, { error: { code: 'invalid_token' } }))
    await flushPromises()
    await vi.waitFor(() => expect(window.location.pathname).toBe('/create'))

    startupComplete = true
    const { request } = await import('../../frontend/src/api/http.js')
    await request('get', '/usage/me').catch(() => {})
    await vi.waitFor(() => expect(window.location.pathname).toBe('/login'))
    expect(window.location.search).toContain('reason=expired')
    await request('get', '/usage/me').catch(() => {})
    expect(window.location.search).toContain('reason=expired')
  })
})

function deferredResponse() {
  let resolve
  const promise = new Promise((done) => {
    resolve = done
  })
  return { promise, resolve }
}
