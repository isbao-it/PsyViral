import { readdirSync, readFileSync } from 'node:fs'
import { join } from 'node:path'

import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'

import { useAuthStore } from '../../frontend/src/stores/auth.js'
import { useQuotaStore } from '../../frontend/src/stores/quota.js'
import {
  clearCookies,
  installFetchMock,
  jsonResponse,
  uninstallFetchMock,
} from './support/fetch-mock.js'
import { srcDir } from './support/paths.js'

/**
 * 13a-03 store 边界：只保留跨页主体与额度，表单/弹窗页签/搜索词留组件内
 * （任务卡 §2.3，测试卡 §2.3）。
 */
const storeDir = join(srcDir, 'stores')

/** 后端 me 契约字段（裁决 D3 逐字）：多余字段一律不进 store。 */
const CONTRACT_USER = {
  id: 7,
  email: 'u@example.com',
  role: 'user',
  quota_enabled: true,
  quota_policy_key: 'free',
}

const GUEST_QUOTA = {
  limit: 3,
  used: 1,
  reserved: 0,
  remaining: 2,
  registration_required: true,
}

const UNAUTHENTICATED = { error: { code: 'unauthenticated', message: '登录状态已失效' } }

/** 一次 204 响应（登出）：无 body，不得解析。 */
const NO_CONTENT = { status: 204, ok: true, headers: { get: () => null }, text: async () => '', json: async () => null }

describe('13a-03 store 边界', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    clearCookies()
  })

  afterEach(() => {
    uninstallFetchMock()
    clearCookies()
  })

  it('stores_keep_cross_page_state_only', async () => {
    const auth = useAuthStore()
    const quota = useQuotaStore()

    // 1. 恢复：me 200 -> USER，且只保留契约字段
    let mock = installFetchMock(() => jsonResponse(200, { ...CONTRACT_USER, created_at: '2026-01-01' }))
    await auth.restore()
    expect(auth.phase).toBe('user')
    expect(auth.restored).toBe(true)
    expect(auth.user).toEqual(CONTRACT_USER)
    expect(mock.calls[0].url).toBe('/api/v1/auth/me')
    uninstallFetchMock()

    // 2. ADMIN 用同一恢复路径
    installFetchMock(() => jsonResponse(200, { ...CONTRACT_USER, role: 'admin' }))
    await auth.restore()
    expect(auth.phase).toBe('admin')
    uninstallFetchMock()

    // 3. me 401 + guest/quota 200 -> GUEST，且绝不静默 bootstrap
    mock = installFetchMock((url) =>
      url === '/api/v1/auth/me' ? jsonResponse(401, UNAUTHENTICATED) : jsonResponse(200, GUEST_QUOTA),
    )
    await auth.restore()
    expect(auth.phase).toBe('guest')
    expect(auth.user).toBeNull()
    expect(quota.guestQuota).toEqual(GUEST_QUOTA)
    expect(mock.calls.map((call) => call.url)).toEqual(['/api/v1/auth/me', '/api/v1/guest/quota'])
    expect(mock.calls.some((call) => call.url.includes('/guest/bootstrap'))).toBe(false)
    uninstallFetchMock()

    // 4. me 401 + quota 401 -> anonymous
    mock = installFetchMock(() => jsonResponse(401, UNAUTHENTICATED))
    await auth.restore()
    expect(auth.phase).toBe('anonymous')
    expect(mock.calls.some((call) => call.url.includes('/guest/bootstrap'))).toBe(false)
    uninstallFetchMock()

    // 5. 网络故障不假装身份：保持 unknown 且标记恢复完成，避免外壳卡死
    installFetchMock(() => Promise.reject(new TypeError('网络不可用')))
    await auth.restore()
    expect(auth.phase).toBe('unknown')
    expect(auth.restored).toBe(true)
    uninstallFetchMock()

    // 6. 只有明确选择游客入口才 bootstrap（POST + CSRF 头）
    document.cookie = 'csrf_token=tok-guest; path=/'
    mock = installFetchMock(() => jsonResponse(201, GUEST_QUOTA))
    await auth.bootstrapGuest()
    expect(auth.phase).toBe('guest')
    expect(quota.guestQuota.remaining).toBe(2)
    expect(mock.calls[0].method).toBe('POST')
    expect(mock.calls[0].url).toBe('/api/v1/guest/bootstrap')
    expect(mock.calls[0].headers['X-CSRF-Token']).toBe('tok-guest')
    uninstallFetchMock()

    // 7. 登录：按角色落点，并把 restored 置真
    installFetchMock(() => jsonResponse(200, { ...CONTRACT_USER, role: 'admin' }))
    await auth.login({ email: 'admin@example.com', password: 'p'.repeat(8) })
    expect(auth.phase).toBe('admin')
    expect(auth.restored).toBe(true)
    uninstallFetchMock()

    // 8. 登出 204：清主体回到 anonymous
    installFetchMock(() => NO_CONTENT)
    await auth.logout()
    expect(auth.phase).toBe('anonymous')
    expect(auth.user).toBeNull()
    uninstallFetchMock()

    // 9. 429 截止时间由 quota store 持有（HTTP 层不启动 timer）
    const before = Date.now()
    quota.recordRetryAfter(30)
    expect(quota.retryUntil).toBeGreaterThanOrEqual(before + 30_000)
    expect(quota.retryUntil).toBeLessThanOrEqual(Date.now() + 30_000)

    // 10. 源码扫描：13b 新增窄会话索引 store，状态字段只有跨页主体/额度/会话索引
    expect(readdirSync(storeDir).sort()).toEqual(['auth.js', 'quota.js', 'sessions.js'])
    expect(auth.$id).toBe('auth')
    expect(quota.$id).toBe('quota')
    expect(Object.keys(auth.$state).sort()).toEqual(['phase', 'restored', 'user'])
    expect(Object.keys(quota.$state).sort()).toEqual(['guestQuota', 'retryUntil', 'usage'])

    const storeSource = readdirSync(storeDir)
      .map((file) => readFileSync(join(storeDir, file), 'utf8'))
      .join('\n')
    for (const forbidden of ['modalOpen', 'activeTab', 'searchText', 'draft', 'toast', 'formError']) {
      expect(storeSource).not.toContain(forbidden)
    }
  })
})
