import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { readFileSync, readdirSync } from 'node:fs'
import { join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory } from 'vue-router'

import { createAppRouter } from '../../frontend/src/router/index.js'
import { useAuthStore } from '../../frontend/src/stores/auth.js'
import { useQuotaStore } from '../../frontend/src/stores/quota.js'
import { useSessionsStore } from '../../frontend/src/stores/sessions.js'
import CreateView from '../../frontend/src/views/CreateView.vue'
import {
  clearCookies,
  installFetchMock,
  jsonResponse,
  uninstallFetchMock,
} from './support/fetch-mock.js'
import { srcDir } from './support/paths.js'

/**
 * 13b 创作主线（BG-02/03/05/06/07/08，测试卡 §2）。
 * 全部请求确定性假件；等待只用微任务排空（`settle`）与 fake timers，不做真实等待、不联网。
 */
const USER = { id: 1, email: 'u@example.com', role: 'user', quota_enabled: true, quota_policy_key: 'free' }
const ADMIN = { id: 2, email: 'a@example.com', role: 'admin', quota_enabled: true, quota_policy_key: 'free' }
const USAGE = { used: 3, limit: 10 }
const GUEST_QUOTA = { limit: 3, used: 1, reserved: 0, remaining: 2, registration_required: true }

const SCRIPT = { id: 21, current_version_id: 101, last_ai_version_id: 100, content: '旧稿第一句。' }
const DETAIL = { id: 11, title: '会话一', revision: 3, selected_scoring_run_id: 77, script: SCRIPT }
const DETAIL_FRESH = { id: 11, title: '会话一', revision: 3, script: SCRIPT }
const SESSION_ITEM = { id: 11, title: '会话一', revision: 3 }

const TRENDS = {
  session_id: 11,
  proposal: { proposal_id: 9, based_on_version_id: 101, status: 'PENDING', content: '', diff: '' },
  replayed: false,
  candidates: [{ category_id: 5, title: '职场压力', description: '写职场里的压力' }],
}

const TURN = {
  message_id: 501,
  assistant_text: '先说一个具体场景。',
  detected_user_edits: null,
  selected_psychology: [],
  proposal: {
    proposal_id: 9,
    based_on_version_id: 101,
    status: 'PENDING',
    content: '新建议第一句。',
    diff: ['@@ -1 +1 @@', '-旧稿第一句。', '+新建议第一句。'].join('\n'),
  },
  evidence_case_ids: [],
  replayed: false,
}

/** jsdom 无 matchMedia；本文件只关心桌面行为，给恒为桌面的假件。 */
function installDesktopMediaQuery() {
  window.matchMedia = () => ({
    matches: false,
    media: '(max-width: 1099px)',
    addEventListener() {},
    removeEventListener() {},
  })
}

/** 排空微任务链：不依赖 setTimeout，fake/real timers 下都成立。 */
async function settle(times = 20) {
  for (let i = 0; i < times; i += 1) await Promise.resolve()
}

/** 从请求体字符串安全解析 JSON。 */
function body(init) {
  return init.body === undefined || init.body === null ? null : JSON.parse(init.body)
}

/**
 * 挂载创作页外壳。
 * @param {{phase?: string, handler?: Function, fakeTimers?: boolean, query?: object}} [options]
 */
async function mountCreate({ phase = 'user', handler, fakeTimers = false, query } = {}) {
  if (fakeTimers) vi.useFakeTimers()
  installDesktopMediaQuery()
  const pinia = createPinia()
  setActivePinia(pinia)
  if (phase === 'guest') useQuotaStore().$patch({ guestQuota: GUEST_QUOTA })
  const auth = useAuthStore()
  auth.$patch({
    phase,
    restored: true,
    user: phase === 'user' ? USER : phase === 'admin' ? ADMIN : null,
  })
  const mock = installFetchMock(handler ?? (() => jsonResponse(404, { error: { code: 'not_found' } })))
  const router = createAppRouter(createMemoryHistory())
  await router.push(query ? { path: '/create', query } : '/create')
  const authModal = { open: vi.fn(), close: vi.fn() }
  const wrapper = mount(CreateView, {
    global: { plugins: [pinia, router], provide: { authModal } },
  })
  await settle()
  return { wrapper, mock, pinia, auth, authModal }
}

/** 打开左栏某个会话（触发器在条目内的“打开”按钮上）。 */
async function openSession(wrapper, id = 11) {
  await wrapper.find(`[data-test="session-item"][data-id="${id}"] [data-test="session-open"]`).trigger('click')
  await settle()
}

/** 记录调用次数的通用统计。 */
function countCalls(mock, method, url) {
  return mock.calls.filter((call) => call.method === method && call.url === url).length
}

/** 递归列出组件/视图源码（BG-08 静态门用）。 */
function collectFiles(dir, acc = []) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    if (entry.name === 'node_modules' || entry.name === 'dist') continue
    const full = join(dir, entry.name)
    if (entry.isDirectory()) collectFiles(full, acc)
    else acc.push(full)
  }
  return acc
}

describe('13b 创作主线', () => {
  beforeEach(() => {
    clearCookies()
    window.localStorage.clear()
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
    uninstallFetchMock()
    clearCookies()
    window.localStorage.clear()
    document.body.innerHTML = ''
    delete window.matchMedia
  })

  it('user_session_list_pages_and_guest_admin_do_not_load', async () => {
    const { wrapper, mock } = await mountCreate({
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, {
            items: [
              { id: 11, title: '会话一', revision: 3 },
              { id: 12, title: '会话二', revision: 1 },
            ],
            next_cursor: 'c2',
          })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions?cursor=c2') {
          return jsonResponse(200, {
            items: [
              { id: 12, title: '会话二', revision: 1 },
              { id: 13, title: '会话三', revision: 1 },
            ],
            next_cursor: null,
          })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    const sessions = useSessionsStore()
    expect(sessions.items.map((item) => item.id)).toEqual([11, 12])
    expect(sessions.nextCursor).toBe('c2')
    expect(mock.calls.map((call) => `${call.method} ${call.url}`)).toEqual([
      'GET /api/v1/usage/me',
      'GET /api/v1/sessions',
    ])

    // cursor 加载更多：前插/追加后按 id 去重
    await sessions.loadMore()
    expect(sessions.items.map((item) => item.id)).toEqual([11, 12, 13])
    expect(sessions.nextCursor).toBeNull()

    // 已加载项本地搜索：只过滤，不再发请求
    const listCalls = countCalls(mock, 'GET', '/api/v1/sessions')
    await wrapper.find('[data-test="session-search"]').setValue('三')
    const titles = wrapper.findAll('[data-test="session-item"]').map((node) => node.text())
    expect(titles.some((text) => text.includes('会话三'))).toBe(true)
    expect(titles.some((text) => text.includes('会话一'))).toBe(false)
    expect(countCalls(mock, 'GET', '/api/v1/sessions')).toBe(listCalls)
    wrapper.unmount()

    // GUEST：不请求任何创作/列表接口
    const guest = await mountCreate({ phase: 'guest', handler: () => jsonResponse(200, {}) })
    expect(guest.mock.calls).toHaveLength(0)
    guest.wrapper.unmount()

    // ADMIN：显式 /create 只预览，零创作请求
    const admin = await mountCreate({ phase: 'admin', handler: () => jsonResponse(200, {}) })
    expect(admin.mock.calls).toHaveLength(0)
    expect(admin.wrapper.find('[data-test="admin-preview"]').exists()).toBe(true)
    expect(admin.wrapper.find('[data-test="session-area"]').exists()).toBe(false)
    admin.wrapper.unmount()

    // anonymous：点新建只打开现有认证入口，零创作请求
    const anon = await mountCreate({ phase: 'anonymous', handler: () => jsonResponse(200, {}) })
    await anon.wrapper.find('[data-test="new-session"]').trigger('click')
    await settle()
    expect(anon.authModal.open).toHaveBeenCalledTimes(1)
    expect(anon.mock.calls).toHaveLength(0)
    anon.wrapper.unmount()
  })

  it('session_create_rename_delete_use_revision_and_update_after_success', async () => {
    const { wrapper, mock } = await mountCreate({
      handler: (url, init) => {
        const method = init.method
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        if (method === 'POST' && url === '/api/v1/sessions') {
          return jsonResponse(201, { id: 31, title: '新会话', revision: 1 })
        }
        if (method === 'GET' && url === '/api/v1/sessions/31') {
          return jsonResponse(200, {
            id: 31,
            title: '新会话',
            revision: 1,
            script: { id: 41, current_version_id: 201, last_ai_version_id: null, content: '' },
          })
        }
        if (method === 'GET' && url === '/api/v1/sessions/31/messages') {
          return jsonResponse(200, { items: [], next_cursor: null })
        }
        if (method === 'PATCH' && url === '/api/v1/sessions/11') {
          const payload = body(init)
          if (payload.title === '会冲突') return jsonResponse(409, { error: { code: 'version_conflict' } })
          return jsonResponse(200, { id: 11, title: payload.title, revision: payload.expected_revision + 1 })
        }
        if (method === 'DELETE' && url === '/api/v1/sessions/11') return jsonResponse(204, undefined)
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    const sessions = useSessionsStore()

    // 1) 新建：body 精确 {title}，成功后才进 store 并打开
    await wrapper.find('[data-test="new-session"]').trigger('click')
    await settle()
    expect(mock.calls.find((call) => call.method === 'POST' && call.url === '/api/v1/sessions').body).toEqual({
      title: '新会话',
    })
    expect(sessions.items.map((item) => item.id)).toEqual([31, 11])
    expect(sessions.activeSessionId).toBe(31)

    // 2) 改名：行内输入 + PATCH expected_revision，成功才改 store
    const row11 = () => wrapper.find('[data-test="session-item"][data-id="11"]')
    await row11().find('[data-test="session-rename"]').trigger('click')
    expect(wrapper.find('[data-test="rename-input"]').attributes('placeholder')).toBeTruthy()
    await wrapper.find('[data-test="rename-input"]').setValue('改名后')
    await wrapper.find('[data-test="rename-confirm"]').trigger('click')
    await settle()
    expect(mock.calls.find((call) => call.method === 'PATCH').body).toEqual({
      title: '改名后',
      expected_revision: 3,
    })
    expect(sessions.items.find((item) => item.id === 11).title).toBe('改名后')

    // 3) 409：保留原行，不先改 store
    await row11().find('[data-test="session-rename"]').trigger('click')
    await wrapper.find('[data-test="rename-input"]').setValue('会冲突')
    await wrapper.find('[data-test="rename-confirm"]').trigger('click')
    await settle()
    expect(sessions.items.find((item) => item.id === 11).title).toBe('改名后')
    expect(wrapper.find('[data-test="session-error"]').text().length).toBeGreaterThan(0)
    await wrapper.find('[data-test="rename-cancel"]').trigger('click')

    // 4) 删除：行内二次确认；取消不发请求
    await row11().find('[data-test="session-delete"]').trigger('click')
    expect(countCalls(mock, 'DELETE', '/api/v1/sessions/11')).toBe(0)
    expect(row11().find('[data-test="delete-confirm"]').exists()).toBe(true)
    await row11().find('[data-test="delete-cancel"]').trigger('click')
    expect(row11().find('[data-test="delete-confirm"]').exists()).toBe(false)
    await row11().find('[data-test="session-delete"]').trigger('click')
    await row11().find('[data-test="delete-confirm-yes"]').trigger('click')
    await settle()
    expect(mock.calls.find((call) => call.method === 'DELETE').body).toEqual({ expected_revision: 4 })
    expect(sessions.items.some((item) => item.id === 11)).toBe(false)
    wrapper.unmount()

    // 5) GUEST：无改名/删除控件，零请求
    const guest = await mountCreate({ phase: 'guest', handler: () => jsonResponse(200, {}) })
    expect(guest.wrapper.find('[data-test="session-rename"]').exists()).toBe(false)
    expect(guest.wrapper.find('[data-test="session-delete"]').exists()).toBe(false)
    expect(guest.mock.calls).toHaveLength(0)
    guest.wrapper.unmount()
  })

  it('new_session_direction_only_and_candidates_tolerate_unknown_fields', async () => {
    const { wrapper } = await mountCreate({
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11') return jsonResponse(200, DETAIL_FRESH)
        if (init.method === 'GET' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(200, { items: [], next_cursor: null })
        }
        if (init.method === 'POST' && url === '/api/v1/sessions/11/trends') {
          return jsonResponse(200, {
            ...TRENDS,
            candidates: [
              { name: '别名标题', reason: '别名描述', category_id: 5, extra_scalar: 7, nested: { a: 1 } },
              '纯字符串候选',
              { category_name: '', label: '标签标题' },
              { foo: 1 },
            ],
          })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await openSession(wrapper)
    expect(wrapper.find('[data-test="direction-picker"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="message-input"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="direction-input"]').attributes('placeholder')).toBeTruthy()
    expect(wrapper.find('[data-test="direction-fetch"]').attributes('disabled')).toBeDefined()

    await wrapper.find('[data-test="direction-input"]').setValue('我想写职场')
    await wrapper.find('[data-test="direction-fetch"]').trigger('click')
    await settle()

    const cards = wrapper.findAll('[data-test="candidate"]')
    expect(wrapper.find('[data-test="candidate-scroll"]').exists()).toBe(true)
    expect(cards.map((card) => card.find('[data-test="candidate-title"]').text())).toEqual([
      '别名标题',
      '纯字符串候选',
      '标签标题',
      '方向候选 4',
    ])
    expect(cards[0].find('[data-test="candidate-description"]').text()).toBe('别名描述')
    // 未知标量可展开；对象不强行猜语义
    await cards[0].find('[data-test="candidate-more"]').trigger('click')
    const card0 = wrapper.findAll('[data-test="candidate"]')[0]
    expect(card0.find('[data-test="candidate-extra"]').text()).toContain('7')
    expect(card0.find('[data-test="candidate-extra"]').text()).not.toContain('nested')
    // 缺 category_id 可查看但不可确认
    expect(cards[2].text()).toContain('缺少分类标识')
    expect(cards[3].text()).toContain('缺少分类标识')
    await cards[2].find('[data-test="candidate-radio"]').setValue(true)
    expect(wrapper.find('[data-test="direction-confirm"]').attributes('disabled')).toBeDefined()
    await cards[0].find('[data-test="candidate-radio"]').setValue(true)
    expect(wrapper.findAll('[data-test="candidate-radio"]:checked')).toHaveLength(1)
    expect(wrapper.find('[data-test="direction-confirm"]').attributes('disabled')).toBeUndefined()
    await wrapper.find('[data-test="direction-refresh"]').trigger('click')
    await settle()
    expect(wrapper.findAll('[data-test="candidate-radio"]:checked')).toHaveLength(0)
    expect(wrapper.find('[data-test="direction-confirm"]').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it('direction_confirm_unlocks_messages_only_after_scoring_run', async () => {
    let releaseConfirm = null
    const { wrapper, mock } = await mountCreate({
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11') return jsonResponse(200, DETAIL_FRESH)
        if (init.method === 'GET' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(200, { items: [], next_cursor: null })
        }
        if (init.method === 'POST' && url === '/api/v1/sessions/11/trends') return jsonResponse(200, TRENDS)
        if (init.method === 'POST' && url === '/api/v1/sessions/11/direction/confirm') {
          return new Promise((resolve) => {
            releaseConfirm = () =>
              resolve(
                jsonResponse(200, {
                  selected_scoring_run_id: 77,
                  category_id: 5,
                  category_name: '职场压力',
                }),
              )
          })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await openSession(wrapper)
    // 未确认：输入禁用、按钮禁用，且绝不发 messages
    expect(wrapper.find('[data-test="direction-picker"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="message-input"]').exists()).toBe(false)
    expect(countCalls(mock, 'POST', '/api/v1/sessions/11/messages')).toBe(0)
    expect(countCalls(mock, 'GET', '/api/v1/sessions/11/messages')).toBe(0)

    await wrapper.find('[data-test="direction-input"]').setValue('我想写职场')
    await wrapper.find('[data-test="direction-fetch"]').trigger('click')
    await settle()
    await wrapper.find('[data-test="candidate-radio"]').setValue(true)
    await wrapper.find('[data-test="direction-confirm"]').trigger('click')
    await settle()
    // 请求中禁按钮
    expect(wrapper.find('[data-test="direction-confirm"]').attributes('disabled')).toBeDefined()
    expect(mock.calls.find((call) => call.url === '/api/v1/sessions/11/direction/confirm').body).toEqual({
      proposal_id: 9,
      expected_version_id: 101,
      category_id: 5,
      user_direction: '我想写职场',
    })

    releaseConfirm()
    await settle()
    expect(countCalls(mock, 'GET', '/api/v1/sessions/11/messages')).toBe(1)
    expect(wrapper.find('[data-test="direction-picker"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="message-input"]').attributes('disabled')).toBeUndefined()
    // 确认后的发送使用同一 scoring id（四字段之一）
    wrapper.unmount()

    // 确认失败：仍锁
    const failed = await mountCreate({
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11') return jsonResponse(200, DETAIL_FRESH)
        if (init.method === 'POST' && url === '/api/v1/sessions/11/trends') return jsonResponse(200, TRENDS)
        if (init.method === 'POST' && url === '/api/v1/sessions/11/direction/confirm') {
          return jsonResponse(409, {
            error: { code: 'published_statistics_not_found', message: '请求无法完成', details: {} },
          })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await openSession(failed.wrapper)
    await failed.wrapper.find('[data-test="direction-input"]').setValue('我想写职场')
    await failed.wrapper.find('[data-test="direction-fetch"]').trigger('click')
    await settle()
    await failed.wrapper.find('[data-test="candidate-radio"]').setValue(true)
    await failed.wrapper.find('[data-test="direction-confirm"]').trigger('click')
    await settle()
    expect(failed.wrapper.find('[data-test="direction-picker"]').exists()).toBe(true)
    expect(failed.wrapper.find('[data-test="message-input"]').exists()).toBe(false)
    expect(failed.wrapper.find('[data-test="direction-error"]').text()).toBe('服务端缺少已发布的周统计')
    expect(countCalls(failed.mock, 'GET', '/api/v1/sessions/11/messages')).toBe(0)
    failed.wrapper.unmount()
  })

  it('direction_confirm_refreshes_detail_before_send', async () => {
    // 缺陷回归：direction/confirm 会让服务器稿本升版（current_version_id 前进），
    // 若确认后不刷新会话详情，发送仍带确认前的旧版本号 → 后端乐观并发正确返回 409。
    // 本用例让第 2 次 GET /sessions/11 返回新版本号 202，断言确认后确实刷新且发送用新版本。
    let detailCount = 0
    const { wrapper, mock } = await mountCreate({
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11') {
          detailCount += 1
          if (detailCount === 1) return jsonResponse(200, DETAIL_FRESH)
          return jsonResponse(200, {
            ...DETAIL_FRESH,
            script: { ...SCRIPT, current_version_id: 202, content: '确认后的服务器稿。' },
          })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(200, { items: [], next_cursor: null })
        }
        if (init.method === 'POST' && url === '/api/v1/sessions/11/trends') return jsonResponse(200, TRENDS)
        if (init.method === 'POST' && url === '/api/v1/sessions/11/direction/confirm') {
          return jsonResponse(200, { selected_scoring_run_id: 77, category_id: 5, category_name: '职场压力' })
        }
        if (init.method === 'POST' && url === '/api/v1/sessions/11/messages') return jsonResponse(200, TURN)
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await openSession(wrapper)
    expect(countCalls(mock, 'GET', '/api/v1/sessions/11')).toBe(1)

    await wrapper.find('[data-test="direction-input"]').setValue('我想写职场')
    await wrapper.find('[data-test="direction-fetch"]').trigger('click')
    await settle()
    await wrapper.find('[data-test="candidate-radio"]').setValue(true)
    await wrapper.find('[data-test="direction-confirm"]').trigger('click')
    await settle()

    // ① 确认成功后必须重新拉一次会话详情，否则本地版本号停在确认前
    expect(countCalls(mock, 'GET', '/api/v1/sessions/11')).toBe(2)
    // ② 编辑器缓冲采用服务器稿（版本已升，本地缓冲不得残留旧稿造成脏稿误判）
    expect(wrapper.find('[data-test="script-content"]').text()).toBe('确认后的服务器稿。')
    expect(wrapper.find('[data-test="save-btn"]').attributes('disabled')).toBeDefined()

    const conversation = wrapper.find('[data-test="conversation"]')
    const messageList = conversation.find('[data-test="message-list"]')
    const composer = conversation.find('.composer')
    expect(messageList.exists()).toBe(true)
    expect(messageList.element.contains(composer.element)).toBe(false)
    const sendButton = wrapper.find('[data-test="message-send"]')
    expect(sendButton.attributes('aria-label')).toBe('发送')
    expect(sendButton.find('svg').attributes('viewBox')).toBe('0 0 24 24')
    expect(sendButton.findAll('path').map((path) => path.attributes('d'))).toEqual([
      'M5 12h13',
      'M13 6l6 6-6 6',
    ])
    expect(wrapper.find('[data-test="message-input"]').attributes('placeholder')).toBe('说点什么')

    await wrapper.find('[data-test="message-input"]').setValue('帮我写开头')
    await wrapper.find('[data-test="message-input"]').trigger('keydown', {
      key: 'Enter',
      keyCode: 229,
      isComposing: true,
    })
    expect(countCalls(mock, 'POST', '/api/v1/sessions/11/messages')).toBe(0)
    await wrapper.find('[data-test="message-send"]').trigger('click')
    await settle()

    // ③ 发送必须带确认后的新版本号，而不是确认前的 101
    const posted = mock.calls.find((call) => call.method === 'POST' && call.url === '/api/v1/sessions/11/messages')
    expect(posted.body.editor_version_id).toBe(202)

    await wrapper.find('[data-test="message-input"]').setValue('保留这段聊天草稿')
    await wrapper.find('[data-test="change-direction"]').trigger('click')
    expect(wrapper.find('[data-test="message-input"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="direction-picker"]').exists()).toBe(true)
    await wrapper.find('[data-test="cancel-direction-change"]').trigger('click')
    expect(wrapper.find('[data-test="message-input"]').element.value).toBe('保留这段聊天草稿')
    expect(countCalls(mock, 'POST', '/api/v1/sessions/11/messages')).toBe(1)
    wrapper.unmount()
  })

  it('direction_replayed_and_refresh_failure_are_honest', async () => {
    let shouldFail = false
    const { wrapper } = await mountCreate({
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11') return jsonResponse(200, DETAIL_FRESH)
        if (init.method === 'POST' && url === '/api/v1/sessions/11/trends') {
          if (shouldFail) return jsonResponse(500, { error: { code: 'boom' } })
          return jsonResponse(200, { ...TRENDS, replayed: true })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await openSession(wrapper)
    await wrapper.find('[data-test="direction-input"]').setValue('我想写职场')
    await wrapper.find('[data-test="direction-fetch"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-test="direction-replayed"]').text()).toBe(
      '已返回相同请求的已保存结果，未重复生成',
    )
    expect(wrapper.findAll('[data-test="candidate"]')).toHaveLength(1)

    // 重新拉取失败：保留旧卡 + 可重试
    shouldFail = true
    await wrapper.find('[data-test="direction-refresh"]').trigger('click')
    await settle()
    expect(wrapper.findAll('[data-test="candidate"]')).toHaveLength(1)
    expect(wrapper.find('[data-test="direction-error"]').text().length).toBeGreaterThan(0)
    expect(wrapper.find('[data-test="direction-refresh"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('messages_prepend_by_cursor_dedupe_and_keep_sequence', async () => {
    const { wrapper, mock } = await mountCreate({
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11') return jsonResponse(200, DETAIL)
        if (init.method === 'GET' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(200, {
            items: [
              { id: 2, role: 'ASSISTANT', content: 'A2', sequence_no: 2, created_at: '2026-09-21T10:00:02' },
              { id: 1, role: 'USER', content: 'U1', sequence_no: 1, created_at: '2026-09-21T10:00:01' },
            ],
            next_cursor: 'm0',
          })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11/messages?cursor=m0') {
          return jsonResponse(200, {
            items: [
              { id: 0, role: 'USER', content: 'U0', sequence_no: 0, created_at: '2026-09-21T10:00:00' },
              { id: 1, role: 'USER', content: 'U1', sequence_no: 1, created_at: '2026-09-21T10:00:01' },
            ],
            next_cursor: null,
          })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await openSession(wrapper)
    const texts = () => wrapper.findAll('[data-test="message"]').map((node) => node.text())
    expect(texts()).toEqual(['U1', 'A2'])

    const list = wrapper.find('[data-test="message-list"]').element
    list.scrollTop = 120
    await wrapper.find('[data-test="load-earlier"]').trigger('click')
    await settle()
    const after = wrapper.findAll('[data-test="message"]').map((node) => node.text())
    expect(after).toHaveLength(3)
    expect(after.join('|')).toContain('U0')
    expect(after.join('|')).toContain('U1')
    expect(after.join('|')).toContain('A2')
    // 去重后按 sequence 升序，锚点保持
    expect(wrapper.findAll('[data-test="message"]')[0].text()).toContain('U0')
    expect(list.scrollTop).toBe(120)
    expect(countCalls(mock, 'GET', '/api/v1/sessions/11/messages?cursor=m0')).toBe(1)
    wrapper.unmount()
  })

  it('message_send_has_synchronous_waiting_state_without_streaming', async () => {
    let releaseSend = null
    const { wrapper, mock } = await mountCreate({
      fakeTimers: true,
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11') return jsonResponse(200, DETAIL)
        if (init.method === 'GET' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(200, { items: [], next_cursor: null })
        }
        if (init.method === 'POST' && url === '/api/v1/sessions/11/messages') {
          return new Promise((resolve) => {
            releaseSend = () => resolve(jsonResponse(200, TURN))
          })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await openSession(wrapper)
    await wrapper.find('[data-test="message-input"]').setValue('帮我写开头')
    await wrapper.find('[data-test="message-send"]').trigger('click')
    await settle()

    expect(wrapper.find('[data-test="message-local"]').text()).toContain('发送中')
    expect(wrapper.find('[data-test="message-input"]').attributes('disabled')).toBeDefined()
    expect(wrapper.find('[data-test="ai-typing"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="ai-typing"]').text()).toContain('AI 正在写')
    expect(mock.calls.find((call) => call.method === 'POST' && call.url === '/api/v1/sessions/11/messages').body).toEqual({
      message: '帮我写开头',
      script_id: 21,
      editor_version_id: 101,
      scoring_run_id: 77,
    })

    // 无假流式：推进 5 秒也不产生逐字助手文本、不再发请求
    const before = mock.calls.length
    await vi.advanceTimersByTimeAsync(5000)
    await settle()
    expect(wrapper.find('[data-test="message-assistant"]').exists()).toBe(false)
    expect(mock.calls.length).toBe(before)
    expect(typeof globalThis.EventSource).toBe('undefined')

    releaseSend()
    await settle()
    expect(wrapper.find('[data-test="message-assistant"]').text()).toContain('先说一个具体场景。')
    expect(wrapper.find('[data-test="message-input"]').attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('message_failure_keeps_exact_payload_for_retry', async () => {
    const { wrapper, mock } = await mountCreate({
      fakeTimers: true,
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11') return jsonResponse(200, DETAIL)
        if (init.method === 'GET' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(200, { items: [], next_cursor: null })
        }
        if (init.method === 'POST' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(500, { error: { code: 'boom' } })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await openSession(wrapper)
    await wrapper.find('[data-test="message-input"]').setValue('帮我写开头')
    await wrapper.find('[data-test="message-send"]').trigger('click')
    await settle()

    const postCount = () => countCalls(mock, 'POST', '/api/v1/sessions/11/messages')
    expect(postCount()).toBe(1)
    expect(wrapper.find('[data-test="message-local"]').text()).toContain('发送失败')
    expect(wrapper.find('[data-test="message-input"]').element.value).toBe('帮我写开头')
    expect(wrapper.find('[data-test="message-retry"]').exists()).toBe(true)

    // 不自动重发
    await vi.advanceTimersByTimeAsync(5000)
    await settle()
    expect(postCount()).toBe(1)

    // 显式重试：只发一次同 payload
    await wrapper.find('[data-test="message-retry"]').trigger('click')
    await settle()
    expect(postCount()).toBe(2)
    const posts = mock.calls.filter((call) => call.method === 'POST' && call.url === '/api/v1/sessions/11/messages')
    expect(posts[0].body).toEqual(posts[1].body)
    wrapper.unmount()
  })

  it('creative_turn_renders_edit_detection_and_replayed_marker', async () => {
    let sendIndex = 0
    const { wrapper } = await mountCreate({
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11') return jsonResponse(200, DETAIL)
        if (init.method === 'GET' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(200, { items: [], next_cursor: null })
        }
        if (init.method === 'POST' && url === '/api/v1/sessions/11/messages') {
          sendIndex += 1
          if (sendIndex === 1) {
            return jsonResponse(200, {
              ...TURN,
              message_id: 501,
              detected_user_edits: { summary: '你改了第二句', note: 'x' },
              replayed: true,
            })
          }
          return jsonResponse(200, { ...TURN, message_id: 502, detected_user_edits: null, replayed: false })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await openSession(wrapper)
    await wrapper.find('[data-test="message-input"]').setValue('第一轮')
    await wrapper.find('[data-test="message-send"]').trigger('click')
    await settle()

    let assistant = wrapper.find('[data-test="message-assistant"]')
    expect(assistant.text()).toContain('先说一个具体场景。')
    expect(assistant.find('[data-test="edit-detected"]').text()).toContain('检测到你的改动')
    expect(assistant.find('[data-test="edit-detected"]').text()).toContain('你改了第二句')
    expect(assistant.find('[data-test="replayed-marker"]').text()).toContain('已恢复同一轮结果')

    await wrapper.find('[data-test="message-input"]').setValue('第二轮')
    await wrapper.find('[data-test="message-send"]').trigger('click')
    await settle()
    const assistants = wrapper.findAll('[data-test="message-assistant"]')
    const second = assistants[assistants.length - 1]
    expect(second.find('[data-test="edit-detected"]').exists()).toBe(false)
    expect(second.find('[data-test="replayed-marker"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('proposal_decision_accept_or_reject_only', async () => {
    let detailCount = 0
    let sendIndex = 0
    const { wrapper, mock } = await mountCreate({
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11') {
          detailCount += 1
          const current = detailCount >= 2 ? { ...SCRIPT, current_version_id: 102, content: '服务器新稿。' } : SCRIPT
          return jsonResponse(200, { ...DETAIL, script: current })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(200, { items: [], next_cursor: null })
        }
        if (init.method === 'POST' && url === '/api/v1/sessions/11/messages') {
          sendIndex += 1
          return jsonResponse(200, { ...TURN, message_id: 500 + sendIndex })
        }
        if (init.method === 'POST' && url === '/api/v1/scripts/21/proposals/9/decision') {
          return jsonResponse(200, { status: 'ACCEPTED' })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await openSession(wrapper)
    await wrapper.find('[data-test="message-input"]').setValue('第一轮')
    await wrapper.find('[data-test="message-send"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-test="script-editor"]').text()).toContain('新建议第一句。')

    // ACCEPT：二值 body + 刷新详情并更新稿
    await wrapper.find('[data-test="accept-btn"]').trigger('click')
    await settle()
    const allDecisions = () =>
      mock.calls.filter((call) => call.url === '/api/v1/scripts/21/proposals/9/decision')
    expect(allDecisions()[0].body).toEqual({ decision: 'ACCEPT', expected_version_id: 101 })
    expect(detailCount).toBe(2)
    expect(wrapper.find('[data-test="script-content"]').text()).toContain('服务器新稿。')

    // REJECT：不改稿、不再刷新详情
    await wrapper.find('[data-test="message-input"]').setValue('第二轮')
    await wrapper.find('[data-test="message-send"]').trigger('click')
    await settle()
    const before = detailCount
    await wrapper.find('[data-test="reject-btn"]').trigger('click')
    await settle()
    expect(allDecisions()[1].body).toEqual({ decision: 'REJECT', expected_version_id: 102 })
    expect(detailCount).toBe(before)
    expect(wrapper.find('[data-test="script-content"]').text()).toContain('服务器新稿。')
    wrapper.unmount()
  })

  it('autosave_waits_800ms_after_composition', async () => {
    const { wrapper, mock } = await mountCreate({
      fakeTimers: true,
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11') return jsonResponse(200, DETAIL)
        if (init.method === 'GET' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(200, { items: [], next_cursor: null })
        }
        if (init.method === 'PUT' && url === '/api/v1/scripts/21/draft') {
          return jsonResponse(200, { version_id: 102 })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await openSession(wrapper)
    await wrapper.find('[data-test="edit-toggle"]').trigger('click')
    const area = () => wrapper.find('[data-test="script-textarea"]')
    area().element.focus()
    await area().trigger('compositionstart')
    await area().setValue('改后全文。')
    await vi.advanceTimersByTimeAsync(799)
    await settle()
    expect(countCalls(mock, 'PUT', '/api/v1/scripts/21/draft')).toBe(0)

    await area().trigger('compositionend')
    await settle()
    expect(wrapper.find('[data-test="save-status"]').text()).toBe('等待保存')
    await vi.advanceTimersByTimeAsync(799)
    await settle()
    expect(countCalls(mock, 'PUT', '/api/v1/scripts/21/draft')).toBe(0)
    await vi.advanceTimersByTimeAsync(1)
    await settle()
    expect(countCalls(mock, 'PUT', '/api/v1/scripts/21/draft')).toBe(1)
    expect(mock.calls.find((call) => call.method === 'PUT').body).toEqual({
      expected_version_id: 101,
      content: '改后全文。',
    })
    wrapper.unmount()
  })

  it('manual_save_cancels_debounce_and_reuses_one_path', async () => {
    const { wrapper, mock } = await mountCreate({
      fakeTimers: true,
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11') return jsonResponse(200, DETAIL)
        if (init.method === 'GET' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(200, { items: [], next_cursor: null })
        }
        if (init.method === 'PUT' && url === '/api/v1/scripts/21/draft') {
          return jsonResponse(200, { version_id: 102 })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await openSession(wrapper)
    await wrapper.find('[data-test="edit-toggle"]').trigger('click')
    await wrapper.find('[data-test="script-textarea"]').setValue('手动保存全文。')
    await settle()
    expect(wrapper.find('[data-test="save-status"]').text()).toBe('等待保存')

    await wrapper.find('[data-test="save-btn"]').trigger('click')
    await settle()
    expect(countCalls(mock, 'PUT', '/api/v1/scripts/21/draft')).toBe(1)
    await vi.advanceTimersByTimeAsync(800)
    await settle()
    expect(countCalls(mock, 'PUT', '/api/v1/scripts/21/draft')).toBe(1)
    wrapper.unmount()
  })

  it('save_status_and_locks_block_races', async () => {
    let releaseSave = null
    let saveMode = 'defer'
    const { wrapper, mock } = await mountCreate({
      fakeTimers: true,
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11') return jsonResponse(200, DETAIL)
        if (init.method === 'GET' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(200, { items: [], next_cursor: null })
        }
        if (init.method === 'PUT' && url === '/api/v1/scripts/21/draft') {
          if (saveMode === 'fail') return jsonResponse(500, { error: { code: 'boom' } })
          if (saveMode === 'defer') {
            return new Promise((resolve) => {
              releaseSave = () => resolve(jsonResponse(200, { version_id: 102 }))
            })
          }
          return jsonResponse(200, { version_id: 102 })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await openSession(wrapper)
    await wrapper.find('[data-test="edit-toggle"]').trigger('click')
    await wrapper.find('[data-test="script-textarea"]').setValue('保存中全文。')
    await settle()

    // 保存中：状态可见，重复点击不并发
    await wrapper.find('[data-test="save-btn"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-test="save-status"]').text()).toBe('保存中')
    await wrapper.find('[data-test="save-btn"]').trigger('click')
    await settle()
    expect(countCalls(mock, 'PUT', '/api/v1/scripts/21/draft')).toBeLessThanOrEqual(1)
    releaseSave()
    await settle()
    expect(wrapper.find('[data-test="save-status"]').text()).toContain('已保存')

    // 失败：保存失败 + 重试，重试复用同一路径
    saveMode = 'fail'
    await wrapper.find('[data-test="script-textarea"]').setValue('会失败全文。')
    await wrapper.find('[data-test="save-btn"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-test="save-status"]').text()).toContain('保存失败')
    saveMode = 'ok'
    const before = countCalls(mock, 'PUT', '/api/v1/scripts/21/draft')
    await wrapper.find('[data-test="save-retry"]').trigger('click')
    await settle()
    expect(countCalls(mock, 'PUT', '/api/v1/scripts/21/draft')).toBe(before + 1)
    wrapper.unmount()
  })

  it('accept_cancels_stale_autosave_and_refreshes_server_script', async () => {
    let detailCount = 0
    const { wrapper, mock } = await mountCreate({
      fakeTimers: true,
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11') {
          detailCount += 1
          const current =
            detailCount >= 2 ? { ...SCRIPT, current_version_id: 102, content: '服务器新稿。' } : SCRIPT
          return jsonResponse(200, { ...DETAIL, script: current })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(200, { items: [], next_cursor: null })
        }
        if (init.method === 'POST' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(200, TURN)
        }
        if (init.method === 'POST' && url === '/api/v1/scripts/21/proposals/9/decision') {
          return jsonResponse(200, { status: 'ACCEPTED' })
        }
        if (init.method === 'PUT' && url === '/api/v1/scripts/21/draft') {
          return jsonResponse(200, { version_id: 102 })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await openSession(wrapper)
    await wrapper.find('[data-test="message-input"]').setValue('第一轮')
    await wrapper.find('[data-test="message-send"]').trigger('click')
    await settle()

    // 脏稿 + 待触发的自动保存
    await wrapper.find('[data-test="edit-toggle"]').trigger('click')
    await wrapper.find('[data-test="script-textarea"]').setValue('本地脏稿。')
    await settle()
    expect(wrapper.find('[data-test="save-status"]').text()).toBe('等待保存')

    await wrapper.find('[data-test="accept-btn"]').trigger('click')
    await settle()
    // 旧 timer 被清：推进 800ms 不得写出旧稿
    await vi.advanceTimersByTimeAsync(800)
    await settle()
    expect(countCalls(mock, 'PUT', '/api/v1/scripts/21/draft')).toBe(0)
    expect(
      mock.calls.find((call) => call.url === '/api/v1/scripts/21/proposals/9/decision').body,
    ).toEqual({ decision: 'ACCEPT', expected_version_id: 101 })
    expect(detailCount).toBe(2)
    // 最终以服务器稿为准
    expect(wrapper.find('[data-test="script-textarea"]').element.value).toBe('服务器新稿。')
    wrapper.unmount()
  })

  it('conflict_fetches_latest_and_shows_local_diff', async () => {
    let detailCount = 0
    const { wrapper, mock } = await mountCreate({
      fakeTimers: true,
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11') {
          detailCount += 1
          const current =
            detailCount >= 2 ? { ...SCRIPT, current_version_id: 102, content: '更新版全文。' } : SCRIPT
          return jsonResponse(200, { ...DETAIL, script: current })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(200, { items: [], next_cursor: null })
        }
        if (init.method === 'PUT' && url === '/api/v1/scripts/21/draft') {
          return jsonResponse(409, { error: { code: 'version_conflict' } })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await openSession(wrapper)
    await wrapper.find('[data-test="edit-toggle"]').trigger('click')
    await wrapper.find('[data-test="script-textarea"]').setValue('我的本地全文。')
    await wrapper.find('[data-test="save-btn"]').trigger('click')
    await settle()

    expect(countCalls(mock, 'PUT', '/api/v1/scripts/21/draft')).toBe(1)
    expect(detailCount).toBe(2)
    const panel = wrapper.find('[data-test="conflict-panel"]')
    expect(panel.exists()).toBe(true)
    expect(panel.text()).toContain('有新版本')
    await wrapper.find('[data-test="view-conflict-diff"]').trigger('click')
    const diff = wrapper.find('[data-test="conflict-diff"]')
    expect(diff.exists()).toBe(true)
    expect(diff.text()).toContain('我的本地全文。')
    expect(diff.text()).toContain('更新版全文。')
    wrapper.unmount()
  })

  it('keep_mine_appends_user_edit_on_latest_version', async () => {
    let detailCount = 0
    let putCount = 0
    const { wrapper, mock } = await mountCreate({
      fakeTimers: true,
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11') {
          detailCount += 1
          return jsonResponse(200, {
            ...DETAIL,
            script: { ...SCRIPT, current_version_id: detailCount >= 2 ? 102 : 101, content: '更新版全文。' },
          })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(200, { items: [], next_cursor: null })
        }
        if (init.method === 'PUT' && url === '/api/v1/scripts/21/draft') {
          putCount += 1
          if (putCount === 1) return jsonResponse(409, { error: { code: 'version_conflict' } })
          return jsonResponse(409, { error: { code: 'version_conflict' } })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await openSession(wrapper)
    await wrapper.find('[data-test="edit-toggle"]').trigger('click')
    await wrapper.find('[data-test="script-textarea"]').setValue('我的本地全文。')
    await wrapper.find('[data-test="save-btn"]').trigger('click')
    await settle()

    const beforeKeep = detailCount
    await wrapper.find('[data-test="keep-mine"]').trigger('click')
    await settle()
    const puts = mock.calls.filter((call) => call.method === 'PUT')
    // 第二次 PUT：expected id 用刷新所得（102），content 是本地全文
    expect(puts[1].body).toEqual({ expected_version_id: 102, content: '我的本地全文。' })
    // 再 409：重新进入同一流程（再次刷新详情）
    expect(wrapper.find('[data-test="conflict-panel"]').exists()).toBe(true)
    expect(detailCount).toBeGreaterThan(beforeKeep)
    wrapper.unmount()
  })

  it('adopt_latest_replaces_buffer_and_clears_dirty', async () => {
    let detailCount = 0
    const { wrapper, mock } = await mountCreate({
      fakeTimers: true,
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11') {
          detailCount += 1
          const current =
            detailCount >= 2 ? { ...SCRIPT, current_version_id: 102, content: '更新版全文。' } : SCRIPT
          return jsonResponse(200, { ...DETAIL, script: current })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(200, { items: [], next_cursor: null })
        }
        if (init.method === 'PUT' && url === '/api/v1/scripts/21/draft') {
          return jsonResponse(409, { error: { code: 'version_conflict' } })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await openSession(wrapper)
    await wrapper.find('[data-test="edit-toggle"]').trigger('click')
    await wrapper.find('[data-test="script-textarea"]').setValue('我的本地全文。')
    await wrapper.find('[data-test="save-btn"]').trigger('click')
    await settle()
    const putsBefore = countCalls(mock, 'PUT', '/api/v1/scripts/21/draft')

    await wrapper.find('[data-test="adopt-latest"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-test="conflict-panel"]').exists()).toBe(false)
    expect(countCalls(mock, 'PUT', '/api/v1/scripts/21/draft')).toBe(putsBefore)
    expect(wrapper.find('[data-test="script-textarea"]').element.value).toBe('更新版全文。')
    expect(wrapper.find('[data-test="save-status"]').text()).toBe('未修改')
    wrapper.unmount()
  })

  it('cancel_conflict_keeps_buffer_and_blocks_mutations', async () => {
    let detailCount = 0
    const { wrapper, mock } = await mountCreate({
      fakeTimers: true,
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, {
            items: [
              { ...SESSION_ITEM },
              { id: 12, title: '会话二', revision: 1 },
            ],
            next_cursor: null,
          })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11') {
          detailCount += 1
          const current =
            detailCount >= 2 ? { ...SCRIPT, current_version_id: 102, content: '更新版全文。' } : SCRIPT
          return jsonResponse(200, { ...DETAIL, script: current })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/12') {
          return jsonResponse(200, { ...DETAIL, id: 12, script: SCRIPT })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(200, { items: [], next_cursor: null })
        }
        if (init.method === 'PUT' && url === '/api/v1/scripts/21/draft') {
          return jsonResponse(409, { error: { code: 'version_conflict' } })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await openSession(wrapper)
    await wrapper.find('[data-test="edit-toggle"]').trigger('click')
    await wrapper.find('[data-test="script-textarea"]').setValue('我的本地全文。')
    await wrapper.find('[data-test="save-btn"]').trigger('click')
    await settle()

    await wrapper.find('[data-test="cancel-conflict"]').trigger('click')
    expect(wrapper.find('[data-test="conflict-panel"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="script-textarea"]').element.value).toBe('我的本地全文。')
    // 冲突期间暂停保存/发送/切换
    expect(wrapper.find('[data-test="save-btn"]').attributes('disabled')).toBeDefined()
    expect(wrapper.find('[data-test="message-send"]').attributes('disabled')).toBeDefined()
    await wrapper.find('[data-test="session-item"][data-id="12"] [data-test="session-open"]').trigger('click')
    await settle()
    expect(countCalls(mock, 'GET', '/api/v1/sessions/12')).toBe(0)
    // 继续编辑不丢文本
    await wrapper.find('[data-test="script-textarea"]').setValue('冲突期间继续改。')
    await settle()
    expect(wrapper.find('[data-test="script-textarea"]').element.value).toBe('冲突期间继续改。')
    wrapper.unmount()
  })

  it('turn_card_tolerates_psychology_shapes_and_lists_real_evidence_ids', async () => {
    const { wrapper, mock } = await mountCreate({
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11') return jsonResponse(200, DETAIL)
        if (init.method === 'GET' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(200, { items: [], next_cursor: null })
        }
        if (init.method === 'POST' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(200, {
            ...TURN,
            selected_psychology: [
              { term: '回避型依恋', score: 0.8 },
              '直接字符串',
              { name: '缺分数' },
              null,
            ],
            evidence_case_ids: ['CASE-1', 'CASE-2'],
          })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await openSession(wrapper)
    await wrapper.find('[data-test="message-input"]').setValue('看看依据')
    await wrapper.find('[data-test="message-send"]').trigger('click')
    await settle()

    const before = mock.calls.length
    await wrapper.find('[data-test="basis-toggle"]').trigger('click')
    const card = wrapper.find('[data-test="basis-card"]')
    const psychology = card.findAll('[data-test="psychology"]').map((node) => node.text())
    expect(psychology[0]).toContain('回避型依恋')
    expect(psychology[0]).toContain('0.8')
    expect(psychology[1]).toContain('直接字符串')
    // 缺分数不补 0
    expect(psychology[2]).toContain('缺分数')
    expect(card.find('[data-test="psychology"] [data-test="psychology-score"]').exists()).toBe(true)
    expect(card.findAll('[data-test="psychology"]')[2].find('[data-test="psychology-score"]').exists()).toBe(false)
    expect(psychology[3]).toContain('字段不可识别')
    const evidence = card.findAll('[data-test="evidence-id"]').map((node) => node.text())
    expect(evidence.join('|')).toContain('CASE-1')
    expect(evidence.join('|')).toContain('CASE-2')
    expect(card.find('[data-test="evidence-copy"]').exists()).toBe(true)
    // 证据展开不追加详情请求
    expect(mock.calls.length).toBe(before)
    wrapper.unmount()
  })

  it('guest_quota_exhaustion_refreshes_and_opens_auth', async () => {
    const { wrapper, mock, authModal } = await mountCreate({
      phase: 'guest',
      handler: (url, init) => {
        if (init.method === 'POST' && url === '/api/v1/sessions') {
          return jsonResponse(201, { id: 31, title: '新会话', revision: 1 })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/31') {
          return jsonResponse(200, {
            id: 31,
            title: '新会话',
            revision: 1,
            selected_scoring_run_id: 77,
            script: { id: 41, current_version_id: 201, last_ai_version_id: null, content: '' },
          })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/31/messages') {
          return jsonResponse(200, { items: [], next_cursor: null })
        }
        if (url === '/api/v1/guest/quota') return jsonResponse(200, GUEST_QUOTA)
        if (init.method === 'POST' && url === '/api/v1/sessions/31/messages') {
          return jsonResponse(429, { error: { code: 'quota_exceeded' } }, { 'Retry-After': '30' })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await wrapper.find('[data-test="new-session"]').trigger('click')
    await settle()
    await wrapper.find('[data-test="message-input"]').setValue('体验一下')
    await wrapper.find('[data-test="message-send"]').trigger('click')
    await settle()

    expect(countCalls(mock, 'GET', '/api/v1/guest/quota')).toBe(1)
    expect(authModal.open).toHaveBeenCalledTimes(1)
    expect(wrapper.find('[data-test="send-locked"]').text()).toContain('体验额度已用完，登录或注册后继续')
    expect(wrapper.find('[data-test="message-send"]').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it('rate_limit_counts_down_without_auto_retry', async () => {
    const { wrapper, mock } = await mountCreate({
      fakeTimers: true,
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11') return jsonResponse(200, DETAIL)
        if (init.method === 'GET' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(200, { items: [], next_cursor: null })
        }
        if (init.method === 'POST' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(429, { error: { code: 'too_many_requests' } }, { 'Retry-After': '30' })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await openSession(wrapper)
    await wrapper.find('[data-test="message-input"]').setValue('限额了')
    await wrapper.find('[data-test="message-send"]').trigger('click')
    await settle()

    const postCount = () => countCalls(mock, 'POST', '/api/v1/sessions/11/messages')
    expect(postCount()).toBe(1)
    expect(wrapper.find('[data-test="retry-countdown"]').text()).toContain('30')
    expect(wrapper.find('[data-test="retry-countdown"]').text()).toContain('秒后重试')
    expect(wrapper.find('[data-test="message-send"]').attributes('disabled')).toBeDefined()

    // 倒计时归零只恢复按钮，绝不自动重发
    await vi.advanceTimersByTimeAsync(30000)
    await settle()
    expect(postCount()).toBe(1)
    expect(wrapper.find('[data-test="message-send"]').attributes('disabled')).toBeUndefined()
    wrapper.unmount()

    // 非法 Retry-After：通用提示，不猜秒数
    const invalid = await mountCreate({
      fakeTimers: true,
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11') return jsonResponse(200, DETAIL)
        if (init.method === 'GET' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(200, { items: [], next_cursor: null })
        }
        if (init.method === 'POST' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(429, { error: { code: 'too_many_requests' } }, { 'Retry-After': 'abc' })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await openSession(invalid.wrapper)
    await invalid.wrapper.find('[data-test="message-input"]').setValue('限额了')
    await invalid.wrapper.find('[data-test="message-send"]').trigger('click')
    await settle()
    expect(invalid.wrapper.find('[data-test="send-error"]').text()).toContain('稍后重试')
    expect(invalid.wrapper.find('[data-test="retry-countdown"]').exists()).toBe(false)
    invalid.wrapper.unmount()
  })

  it('admin_preview_makes_zero_creative_requests', async () => {
    const { wrapper, mock } = await mountCreate({ phase: 'admin', handler: () => jsonResponse(200, {}) })
    expect(wrapper.find('[data-test="admin-preview"]').text()).toContain('管理员预览')
    expect(wrapper.find('[data-test="shell-admin-back"]').attributes('href')).toBe('/admin')
    expect(wrapper.find('[data-test="new-session"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="session-area"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="message-input"]').exists()).toBe(false)
    expect(mock.calls).toHaveLength(0)
    wrapper.unmount()
  })

  it('creative_state_stays_out_of_pinia', () => {
    const storeDir = join(srcDir, 'stores')
    expect(readdirSync(storeDir).sort()).toEqual(['auth.js', 'quota.js', 'sessions.js'])
    const sessions = useSessionsStore()
    expect(Object.keys(sessions.$state).sort()).toEqual(['activeSessionId', 'items', 'nextCursor'])

    const source = readdirSync(storeDir)
      .map((file) => readFileSync(join(storeDir, file), 'utf8'))
      .join('\n')
    for (const forbidden of [
      'draft',
      'proposal',
      'conflict',
      'composing',
      'saveTimer',
      'debounce',
      'searchText',
      'modalOpen',
      'activeTab',
      'toast',
      'formError',
    ]) {
      expect(source, `store 不得承载 ${forbidden}`).not.toContain(forbidden)
    }
    // 消息/方向/编辑器/提案/勾选/冲突/timer 一律留组件
    expect(readdirSync(storeDir)).not.toContain('creative.js')
  })

  it('components_never_fetch_and_colors_only_live_in_tokens', () => {
    const files = [...collectFiles(join(srcDir, 'components')), ...collectFiles(join(srcDir, 'views'))]
    expect(files.length).toBeGreaterThan(0)
    const colorPattern = /#[0-9a-fA-F]{3,8}|rgba?\(|hsla?\(/g
    for (const file of files) {
      const source = readFileSync(file, 'utf8')
      expect(source.match(colorPattern) ?? [], `${file} 不应出现硬编码色值`).toEqual([])
      // 业务组件不得直接 fetch（统一走 api/*）
      expect(/\bfetch\s*\(/.test(source), `${file} 不得直接 fetch`).toBe(false)
    }

    const tokens = readFileSync(join(srcDir, 'styles/tokens.css'), 'utf8')
    for (const token of [
      '--color-msg-user',
      '--color-msg-ai',
      '--color-danger',
      '--color-danger-soft',
      '--color-status-pending',
      '--color-status-ok',
    ]) {
      expect(tokens, `tokens.css 缺少 ${token}`).toContain(token)
    }
    // 创作组件确实消费状态 token，而不是只写进 tokens
    const sources = files.map((file) => readFileSync(file, 'utf8')).join('\n')
    expect(sources).toContain('var(--color-msg-user)')
    expect(sources).toContain('var(--color-danger)')
  })

  it('creation_controls_have_names_focus_and_non_color_status', async () => {
    const { wrapper } = await mountCreate({
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        if (init.method === 'GET' && url === '/api/v1/sessions/11') return jsonResponse(200, DETAIL)
        if (init.method === 'GET' && url === '/api/v1/sessions/11/messages') {
          return jsonResponse(200, { items: [], next_cursor: null })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    await openSession(wrapper)
    // 每个按钮都有可访问名称（文本或 aria-label）
    for (const button of wrapper.findAll('button')) {
      const name = (button.attributes('aria-label') ?? '') + button.text()
      expect(name.trim().length, `按钮缺少可访问名称：${button.html()}`).toBeGreaterThan(0)
    }
    // 状态不只靠颜色：保存状态与等待态都是文字
    expect(wrapper.find('[data-test="save-status"]').text()).toBe('未修改')
    expect(wrapper.find('[data-test="send-locked"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('existing_shell_and_resizer_contract_survives', async () => {
    const { wrapper } = await mountCreate({
      handler: (url, init) => {
        if (url === '/api/v1/usage/me') return jsonResponse(200, USAGE)
        if (init.method === 'GET' && url === '/api/v1/sessions') {
          return jsonResponse(200, { items: [{ ...SESSION_ITEM }], next_cursor: null })
        }
        return jsonResponse(404, { error: { code: 'not_found' } })
      },
    })
    const html = wrapper.html()
    const order = [
      'data-test="shell-brand"',
      'data-test="shell-status"',
      'data-test="new-session"',
      'data-test="search-toggle"',
      '热点推荐',
      '心理词',
      'data-test="session-area"',
      'data-test="shell-account"',
    ]
    const positions = order.map((needle) => html.indexOf(needle))
    for (const [index, position] of positions.entries()) {
      expect(position, `左栏缺少或顺序不对：${order[index]}`).toBeGreaterThan(-1)
      if (index > 0) expect(position).toBeGreaterThan(positions[index - 1])
    }
    expect(wrapper.find('[data-test="shell-center"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="shell-right"]').exists()).toBe(true)
    expect(wrapper.findAll('[data-test="panel-separator"]').length).toBe(0)

    const createSource = readFileSync(join(srcDir, 'views/CreateView.vue'), 'utf8')
    expect(createSource).toContain('max-width: 1099px')
    expect(createSource).toMatch(/grid-template-columns:\s*minmax\(0,\s*1fr\)/)
    expect(createSource).toContain('--panel-separator-hit-width')
    expect(createSource).toContain('PanelSeparator')
    expect(createSource).toContain('--color-surface-left')
    expect(createSource).toContain('--color-surface-right')
    wrapper.unmount()
  })

  it('creation_textareas_are_full_width_and_chat_uses_internal_scroll', () => {
    const directionSource = readFileSync(join(srcDir, 'components/DirectionPicker.vue'), 'utf8')
    const conversationSource = readFileSync(join(srcDir, 'components/ConversationPanel.vue'), 'utf8')
    const createSource = readFileSync(join(srcDir, 'views/CreateView.vue'), 'utf8')

    expect(directionSource).toContain('.direction-input')
    expect(directionSource).toMatch(/\.direction-input\s*\{[^}]*width:\s*100%[^}]*box-sizing:\s*border-box/s)
    expect(directionSource).not.toContain('<label class="field" for="direction-input">')
    expect(conversationSource).toContain('.message-input')
    expect(conversationSource).toMatch(/\.message-input\s*\{[^}]*width:\s*100%[^}]*box-sizing:\s*border-box/s)
    expect(conversationSource).not.toContain('<label class="field" for="message-input">')
    expect(createSource).toMatch(/\.shell\s*\{[^}]*height:\s*100dvh[^}]*overflow:\s*hidden/s)
    expect(createSource).toMatch(/\.shell-center\s*\{[^}]*min-height:\s*0[^}]*overflow:\s*hidden/s)
    expect(conversationSource).toMatch(/\.message-list\s*\{[^}]*flex:\s*1\s+1\s+auto[^}]*overflow-y:\s*auto/s)
    expect(conversationSource).toMatch(/\.composer\s*\{[^}]*flex:\s*0\s+0\s+auto/s)
  })
})
