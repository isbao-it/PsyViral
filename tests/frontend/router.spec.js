import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { createMemoryHistory } from 'vue-router'

import { createAppRouter, landingPathFor } from '../../frontend/src/router/index.js'
import { useAuthStore } from '../../frontend/src/stores/auth.js'
import {
  clearCookies,
  installFetchMock,
  jsonResponse,
  uninstallFetchMock,
} from './support/fetch-mock.js'

/**
 * 13a-04 路由分流：守卫只做身份恢复与角色准入，不做后端跳转
 * （任务卡 §2.4，测试卡 §2.4）。
 */

/**
 * 在指定身份下导航到目标路径，返回落点路由。
 * 每个场景重建 pinia 与 router，避免用例间导航状态串味。
 * @param {string} phase unknown|anonymous|guest|user|admin
 * @param {string} path 目标路径
 * @param {object} [query] 查询参数
 * @param {boolean} [restored] 是否已恢复身份（false 时由守卫触发 restore）
 */
async function navigateAs(phase, path, query = undefined, restored = true) {
  setActivePinia(createPinia())
  const auth = useAuthStore()
  auth.$patch({ phase, restored })
  const router = createAppRouter(createMemoryHistory())
  await router.push(query ? { path, query } : { path })
  return router.currentRoute.value
}

describe('13a-04 路由分流', () => {
  beforeEach(() => {
    clearCookies()
  })

  afterEach(() => {
    uninstallFetchMock()
    clearCookies()
  })

  it('role_landing_and_direct_create', async () => {
    // `/` 落点：ADMIN -> 后台，其余 -> 创作页
    expect((await navigateAs('admin', '/')).path).toBe('/admin')
    expect((await navigateAs('user', '/')).path).toBe('/create')
    expect((await navigateAs('guest', '/')).path).toBe('/create')
    expect((await navigateAs('anonymous', '/')).path).toBe('/create')

    // ADMIN 登录后直达后台，但显式输入 /create 仍可访问（不等于封禁）
    expect((await navigateAs('admin', '/create')).path).toBe('/create')
    expect((await navigateAs('admin', '/create', { view: 'hotspots' })).fullPath).toBe(
      '/create?view=hotspots',
    )

    // 登录成功后的落点函数与守卫同一来源，避免两处写死
    expect(landingPathFor('admin')).toBe('/admin')
    expect(landingPathFor('user')).toBe('/create')
    expect(landingPathFor('guest')).toBe('/create')
    expect(landingPathFor('anonymous')).toBe('/create')
  })

  it('protected_route_degradation', async () => {
    // /me 仅 USER；ADMIN 降级后台；GUEST/anonymous 去登录并带回来路
    expect((await navigateAs('user', '/me')).path).toBe('/me')
    expect((await navigateAs('admin', '/me')).path).toBe('/admin')
    const guestMe = await navigateAs('guest', '/me')
    expect(guestMe.path).toBe('/login')
    expect(guestMe.query).toEqual({ reason: 'me', redirect: '/me' })
    expect((await navigateAs('anonymous', '/me')).path).toBe('/login')

    // /admin 非 ADMIN：USER 回创作页并提示无权限，GUEST/anonymous 进登录
    const denied = await navigateAs('user', '/admin')
    expect(denied.path).toBe('/create')
    expect(denied.query.denied).toBe('admin')
    expect((await navigateAs('guest', '/admin')).path).toBe('/login')
    expect((await navigateAs('anonymous', '/admin')).path).toBe('/login')
    expect((await navigateAs('admin', '/admin')).path).toBe('/admin')

    // anonymous 不被守卫禁止浏览 create（由页面弹认证窗）
    expect((await navigateAs('anonymous', '/create')).path).toBe('/create')
    expect((await navigateAs('guest', '/create')).path).toBe('/create')

    // 已登录用户访问 /login 直接回到自己的落点
    expect((await navigateAs('user', '/login')).path).toBe('/create')
    expect((await navigateAs('admin', '/login')).path).toBe('/admin')

    // 守卫触发的身份恢复：403 不等于 401，不得当成游客/匿名而误探游客额度
    const mock = installFetchMock(() =>
      jsonResponse(403, { error: { code: 'permission_denied', message: '没有权限' } }),
    )
    const afterForbidden = await navigateAs('unknown', '/', undefined, false)
    expect(afterForbidden.path).toBe('/create')
    expect(mock.calls.map((call) => call.url)).toEqual(['/api/v1/auth/me'])
  })
})
