import { afterEach, beforeEach, describe, expect, it } from 'vitest'

import { ApiError, http } from '../../frontend/src/api/http.js'
import * as creative from '../../frontend/src/api/creative.js'
import { clearCookies, installFetchMock, jsonResponse, uninstallFetchMock } from './support/fetch-mock.js'

/**
 * 13b BG-01 协议与 API 映射（测试卡 §2 BG-01）。
 * 冻结口径：`http.js` 只补 put/delete 便捷方法；`api/creative.js` 逐端点映射字段，
 * messages body 必须恰为四个字段，不得增删名字。
 */
describe('13b BG-01 协议与 API 映射', () => {
  beforeEach(() => {
    clearCookies()
    // 写请求（PUT/DELETE）必须带 CSRF：写死一份可读 Cookie，断言头值透传
    document.cookie = 'csrf_token=csrf-13b; path=/'
  })

  afterEach(() => {
    uninstallFetchMock()
    clearCookies()
  })

  it('api_put_delete_keep_http_protocol', async () => {
    // 1. PUT：沿用既有 credentials / CSRF / JSON body 协议
    const put = installFetchMock(() => jsonResponse(200, { version_id: 102 }))
    await http.put('/scripts/21/draft', { expected_version_id: 101, content: '改一句。' })
    expect(put.calls[0].method).toBe('PUT')
    expect(put.calls[0].url).toBe('/api/v1/scripts/21/draft')
    expect(put.calls[0].credentials).toBe('include')
    expect(put.calls[0].headers['X-CSRF-Token']).toBe('csrf-13b')
    expect(put.calls[0].headers['Content-Type']).toBe('application/json')
    expect(put.calls[0].body).toEqual({ expected_version_id: 101, content: '改一句。' })
    uninstallFetchMock()

    // 2. DELETE 允许带 body（会话删除用 expected_revision），仍是写请求
    const del = installFetchMock(() => jsonResponse(204, undefined))
    await expect(http.delete('/sessions/11', { expected_revision: 3 })).resolves.toBeNull()
    expect(del.calls[0].method).toBe('DELETE')
    expect(del.calls[0].url).toBe('/api/v1/sessions/11')
    expect(del.calls[0].credentials).toBe('include')
    expect(del.calls[0].headers['X-CSRF-Token']).toBe('csrf-13b')
    expect(del.calls[0].body).toEqual({ expected_revision: 3 })
    uninstallFetchMock()

    // 3. 204 不读 body：text()/json() 一旦被调用就抛错
    const text = () => {
      throw new Error('204 不应调用 text()')
    }
    const json = () => {
      throw new Error('204 不应调用 json()')
    }
    installFetchMock(() => ({ status: 204, ok: true, headers: { get: () => null }, text, json }))
    await expect(http.delete('/sessions/11', { expected_revision: 3 })).resolves.toBeNull()
  })

  it('creative_api_maps_frozen_routes_and_bodies', async () => {
    const { calls } = installFetchMock(() => jsonResponse(200, {}))

    await creative.createSession('新会话')
    await creative.listSessions({ cursor: 'c1' })
    await creative.getSession(11)
    await creative.renameSession(11, { title: '改名', expectedRevision: 3 })
    await creative.removeSession(11, { expectedRevision: 3 })
    await creative.fetchTrends(11, { userDirection: '我想写职场' })
    await creative.fetchTrends(11, { userDirection: '我想写职场', categoryId: 5, editorVersionId: 101 })
    await creative.confirmDirection(11, {
      proposalId: 9,
      expectedVersionId: 101,
      categoryId: 5,
      userDirection: '我想写职场',
    })
    await creative.sendMessage(11, {
      message: '帮我写开头',
      scriptId: 21,
      editorVersionId: 101,
      scoringRunId: 77,
    })
    await creative.listMessages(11, { cursor: 'm1' })
    await creative.saveDraft(21, { expectedVersionId: 101, content: '正文全文' })
    await creative.decideProposal(21, 9, { decision: 'ACCEPT', expectedVersionId: 101 })

    expect(calls.map((call) => `${call.method} ${call.url}`)).toEqual([
      'POST /api/v1/sessions',
      'GET /api/v1/sessions?cursor=c1',
      'GET /api/v1/sessions/11',
      'PATCH /api/v1/sessions/11',
      'DELETE /api/v1/sessions/11',
      'POST /api/v1/sessions/11/trends',
      'POST /api/v1/sessions/11/trends',
      'POST /api/v1/sessions/11/direction/confirm',
      'POST /api/v1/sessions/11/messages',
      'GET /api/v1/sessions/11/messages?cursor=m1',
      'PUT /api/v1/scripts/21/draft',
      'POST /api/v1/scripts/21/proposals/9/decision',
    ])

    expect(calls[0].body).toEqual({ title: '新会话' })
    // 可选项缺省时不得出现 undefined 键（后端按字段存在性判分支）
    expect(calls[5].body).toEqual({ user_direction: '我想写职场' })
    expect(calls[6].body).toEqual({ user_direction: '我想写职场', category_id: 5, editor_version_id: 101 })
    expect(calls[7].body).toEqual({
      proposal_id: 9,
      expected_version_id: 101,
      category_id: 5,
      user_direction: '我想写职场',
    })
    // messages 四字段，一个不多一个不少
    expect(Object.keys(calls[8].body).sort()).toEqual([
      'editor_version_id',
      'message',
      'scoring_run_id',
      'script_id',
    ])
    expect(calls[8].body).toEqual({
      message: '帮我写开头',
      script_id: 21,
      editor_version_id: 101,
      scoring_run_id: 77,
    })
    expect(calls[10].body).toEqual({ expected_version_id: 101, content: '正文全文' })
    expect(calls[11].body).toEqual({ decision: 'ACCEPT', expected_version_id: 101 })
  })

  it('api_preserves_error_envelope_413_and_retry_after', async () => {
    // 1. 409 冲突信封原样保留 status/code/details（组件按 code 走冲突分支）
    installFetchMock(() =>
      jsonResponse(409, {
        error: { code: 'version_conflict', message: '版本冲突', details: { current: 102 } },
      }),
    )
    const conflict = await creative
      .saveDraft(21, { expectedVersionId: 101, content: 'x' })
      .catch((error) => error)
    expect(conflict).toBeInstanceOf(ApiError)
    expect(conflict.status).toBe(409)
    expect(conflict.code).toBe('version_conflict')
    expect(conflict.details).toEqual({ current: 102 })
    uninstallFetchMock()

    // 2. 413 沿用既有文案，不由业务层另写
    installFetchMock(() => jsonResponse(413, { error: { code: 'payload_too_large' } }))
    const tooLarge = await creative
      .saveDraft(21, { expectedVersionId: 101, content: 'x' })
      .catch((error) => error)
    expect(tooLarge.status).toBe(413)
    expect(tooLarge.message).toContain('过大')
    uninstallFetchMock()

    // 3. 429 只接受合法非负整数秒
    for (const [raw, expected] of [
      ['12', 12],
      ['0', 0],
      ['-1', null],
      ['abc', null],
      ['1.5', null],
    ]) {
      installFetchMock(() =>
        jsonResponse(429, { error: { code: 'too_many_requests' } }, { 'Retry-After': raw }),
      )
      const throttled = await creative
        .sendMessage(11, { message: 'm', scriptId: 21, editorVersionId: 101, scoringRunId: 77 })
        .catch((error) => error)
      expect(throttled.status).toBe(429)
      expect(throttled.retryAfterSeconds, `Retry-After=${raw}`).toBe(expected)
      uninstallFetchMock()
    }
  })

  it('published_statistics_uses_local_readable_message_without_changing_error', async () => {
    installFetchMock(() =>
      jsonResponse(409, {
        error: {
          code: 'published_statistics_not_found',
          message: '请求无法完成',
          details: { reason: 'not_published' },
        },
      }),
    )
    const error = await creative
      .confirmDirection(11, {
        proposalId: 9,
        expectedVersionId: 101,
        categoryId: 5,
        userDirection: '我想写职场',
      })
      .catch((caught) => caught)

    expect(error).toBeInstanceOf(ApiError)
    expect(error.status).toBe(409)
    expect(error.code).toBe('published_statistics_not_found')
    expect(error.message).toBe('服务端缺少已发布的周统计')
    expect(error.details).toEqual({ reason: 'not_published' })
  })
})
