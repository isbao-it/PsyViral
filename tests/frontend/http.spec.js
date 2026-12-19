import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  ApiError,
  http,
  parseRetryAfterSeconds,
  request,
  resetUnauthorizedState,
  setUnauthorizedHandler,
} from '../../frontend/src/api/http.js'
import {
  clearCookies,
  installFetchMock,
  jsonResponse,
  setCsrfCookie,
  uninstallFetchMock,
} from './support/fetch-mock.js'

/**
 * 13a-02 HTTP 协议：统一 client 负责 base URL、Cookie 凭证、CSRF、错误信封、
 * 413、429 整数 Retry-After 与身份失效 401 回调（任务卡 §2.2，测试卡 §2.2）。
 */
describe('13a-02 HTTP 协议', () => {
  beforeEach(() => {
    clearCookies()
    resetUnauthorizedState()
  })

  afterEach(() => {
    uninstallFetchMock()
    clearCookies()
    setUnauthorizedHandler(null)
    resetUnauthorizedState()
  })

  it('http_cookie_csrf_and_errors', async () => {
    // 1. 读请求：带凭证、带 /api/v1 前缀、不带 CSRF 头
    const read = installFetchMock(() => jsonResponse(200, { id: 1, email: 'a@b.c', role: 'user' }))
    await request('get', '/auth/me')
    expect(read.calls[0].url).toBe('/api/v1/auth/me')
    expect(read.calls[0].credentials).toBe('include')
    expect(read.calls[0].headers['X-CSRF-Token']).toBeUndefined()
    uninstallFetchMock()

    // 2. 写请求：从可读 csrf_token Cookie 取值发头，body 为 JSON
    setCsrfCookie('tok-123')
    const write = installFetchMock(() => jsonResponse(200, { ok: true }))
    await http.post('/auth/login', { email: 'a@b.c', password: 'p'.repeat(8) })
    expect(write.calls[0].method).toBe('POST')
    expect(write.calls[0].url).toBe('/api/v1/auth/login')
    expect(write.calls[0].headers['X-CSRF-Token']).toBe('tok-123')
    expect(write.calls[0].headers['Content-Type']).toBe('application/json')
    expect(write.calls[0].body).toEqual({ email: 'a@b.c', password: 'p'.repeat(8) })
    uninstallFetchMock()

    // 3. 缺 token 仍发请求交后端裁决，不伪造头
    clearCookies()
    const noToken = installFetchMock(() =>
      jsonResponse(403, { error: { code: 'permission_denied', message: '来源不可信' } }),
    )
    await expect(http.post('/auth/logout')).rejects.toBeInstanceOf(ApiError)
    expect(noToken.calls).toHaveLength(1)
    expect(noToken.calls[0].headers['X-CSRF-Token']).toBeUndefined()
    uninstallFetchMock()

    // 4. 固定错误信封 -> status/code/message/details。
    // R02 起本地码表优先：permission_denied 有策展文案，后端 message 只在本地缺码时生效。
    installFetchMock(() =>
      jsonResponse(403, {
        error: { code: 'permission_denied', message: '来源不可信', details: { origin: 'x' } },
      }),
    )
    const denied = await request('get', '/me').catch((error) => error)
    expect(denied.status).toBe(403)
    expect(denied.code).toBe('permission_denied')
    expect(denied.message).toBe('没有权限执行该操作')
    expect(denied.details).toEqual({ origin: 'x' })
    uninstallFetchMock()

    // 5. 413 明确提示请求体过大
    installFetchMock(() =>
      jsonResponse(413, { error: { code: 'request_too_large', message: '请求体过大' } }),
    )
    const tooLarge = await request('post', '/auth/login', { body: { a: 1 } }).catch((e) => e)
    expect(tooLarge.status).toBe(413)
    expect(tooLarge.message).toContain('过大')
    uninstallFetchMock()

    // 6. 信封缺 message 时用错误码兜底文案，仍然可读
    installFetchMock(() => jsonResponse(401, { error: { code: 'invalid_credentials' } }))
    const badPassword = await request('post', '/auth/login', { body: {} }).catch((e) => e)
    expect(badPassword.status).toBe(401)
    expect(badPassword.code).toBe('invalid_credentials')
    expect(badPassword.message).toBe('邮箱或密码不正确')
    // 登录失败必须留在原表单：不触发全局身份失效回调
    expect(badPassword.code).not.toBe('unauthenticated')
  })

  it('error_message_precedence_local_code_first', async () => {
    // R02 ①：取值顺序必须是 本地 CODE_MESSAGES -> 后端 message -> STATUS_MESSAGES -> '请求失败'。
    // 为什么本地优先：后端 _MESSAGE_BY_CODE 未覆盖的码（如 email_already_registered）会兜底成
    // “请求无法完成”这类通用文案，用户就看不到“该邮箱已注册”的精确原因。

    // 1. 本地码表命中：即使后端 message 是通用兜底，也必须显示本地精确文案
    installFetchMock(() =>
      jsonResponse(409, { error: { code: 'email_already_registered', message: '请求无法完成' } }),
    )
    const duplicate = await request('post', '/auth/register', { body: {} }).catch((error) => error)
    expect(duplicate.status).toBe(409)
    expect(duplicate.message).toBe('该邮箱已注册')
    uninstallFetchMock()

    // 2. 本地码表命中时后端 message 不得反超（curated 文案是唯一来源）
    installFetchMock(() =>
      jsonResponse(403, { error: { code: 'permission_denied', message: '来源不可信' } }),
    )
    const curated = await request('get', '/admin/users').catch((error) => error)
    expect(curated.message).toBe('没有权限执行该操作')
    uninstallFetchMock()

    // 3. 本地缺码 -> 用后端 message
    installFetchMock(() =>
      jsonResponse(400, { error: { code: 'unknown_code', message: '后端精确说明' } }),
    )
    const fromBackend = await request('get', '/no-such-endpoint').catch((error) => error)
    expect(fromBackend.message).toBe('后端精确说明')
    uninstallFetchMock()

    // 4. 本地缺码、后端无 message -> 状态码表
    installFetchMock(() => jsonResponse(413, { error: { code: 'request_too_large' } }))
    const fromStatus = await request('post', '/auth/login', { body: {} }).catch((error) => error)
    expect(fromStatus.message).toBe('请求体过大，请减少内容后重试')
    uninstallFetchMock()

    // 5. 三者都取不到 -> '请求失败'
    expect(new ApiError(418, {}).message).toBe('请求失败')

    // 6. R02 补齐的六个码逐个可读，不得再落回通用文案
    for (const [code, message] of [
      ['email_already_registered', '该邮箱已注册'],
      ['invalid_email', '邮箱格式不正确'],
      ['too_many_requests', '请求过于频繁，请稍后再试'],
      ['payload_too_large', '请求体过大'],
      ['not_found', '资源不存在'],
      ['invalid_token', '登录状态已失效，请重新登录'],
    ]) {
      installFetchMock(() => jsonResponse(400, { error: { code } }))
      const error = await request('get', '/probe').catch((caught) => caught)
      expect(error.message).toBe(message)
      uninstallFetchMock()
    }

    // 7. invalid_credentials 语义不变：仍是表单错误，不触发全局登出/跳登录回调
    const onUnauthorized = vi.fn()
    setUnauthorizedHandler(onUnauthorized)
    installFetchMock(() => jsonResponse(401, { error: { code: 'invalid_credentials' } }))
    const badPassword = await request('post', '/auth/login', { body: {} }).catch((error) => error)
    expect(badPassword.message).toBe('邮箱或密码不正确')
    expect(onUnauthorized).not.toHaveBeenCalled()
    setUnauthorizedHandler(null)
  })

  it('http_204_and_retry_after', async () => {
    // 1. 204 直接返回 null，完全不解析 body
    const text = vi.fn(() => {
      throw new Error('204 不应调用 text()')
    })
    const json = vi.fn(() => {
      throw new Error('204 不应调用 json()')
    })
    installFetchMock(() => ({
      status: 204,
      ok: true,
      headers: { get: () => null },
      text,
      json,
    }))
    await expect(http.post('/auth/logout')).resolves.toBeNull()
    expect(text).not.toHaveBeenCalled()
    expect(json).not.toHaveBeenCalled()
    uninstallFetchMock()

    // 2. 429 只接受非负整数秒
    installFetchMock(() =>
      jsonResponse(429, { error: { code: 'quota_exceeded', message: '额度已用完' } }, { 'Retry-After': '30' }),
    )
    const throttled = await http.post('/usage/me', {}).catch((error) => error)
    expect(throttled.status).toBe(429)
    expect(throttled.retryAfterSeconds).toBe(30)

    // 3. 非整数/负数/HTTP-date 一律视为无倒计时，不得瞎猜
    for (const [raw, expected] of [
      ['30', 30],
      ['0', 0],
      ['1.5', null],
      ['abc', null],
      ['-3', null],
      ['', null],
      [null, null],
      ['Wed, 21 Oct 2015 07:28:00 GMT', null],
    ]) {
      expect(parseRetryAfterSeconds(raw)).toBe(expected)
    }
  })

  it('unauthorized_callback_once', async () => {
    const onUnauthorized = vi.fn()
    setUnauthorizedHandler(onUnauthorized)
    const expired = { error: { code: 'unauthenticated', message: '登录状态已失效' } }
    const { calls } = installFetchMock(() => jsonResponse(401, expired))

    // 1. 连续两次身份失效 401，回调只触发一次（防重定向风暴）
    await request('get', '/auth/me').catch(() => {})
    await request('get', '/usage/me').catch(() => {})
    expect(calls).toHaveLength(2)
    expect(onUnauthorized).toHaveBeenCalledTimes(1)

    // 2. invalid_credentials 留在登录/改密表单，绝不触发全局跳转
    uninstallFetchMock()
    installFetchMock(() => jsonResponse(401, { error: { code: 'invalid_credentials' } }))
    await request('post', '/auth/login', { body: {} }).catch(() => {})
    expect(onUnauthorized).toHaveBeenCalledTimes(1)

    // 3. 403 不清主体、也不当身份失效
    uninstallFetchMock()
    installFetchMock(() => jsonResponse(403, { error: { code: 'permission_denied' } }))
    await request('get', '/admin/users').catch(() => {})
    expect(onUnauthorized).toHaveBeenCalledTimes(1)

    // 4. 会话恢复（有成功响应）后闸门复位，再次失效仍能上报
    uninstallFetchMock()
    installFetchMock(() => jsonResponse(200, { ok: true }))
    await request('post', '/auth/login', { body: {} })
    uninstallFetchMock()
    installFetchMock(() => jsonResponse(401, expired))
    await request('get', '/auth/me').catch(() => {})
    expect(onUnauthorized).toHaveBeenCalledTimes(2)
  })
})
