import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { readFileSync, readdirSync } from 'node:fs'
import { join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory } from 'vue-router'

import PanelSeparator from '../../frontend/src/components/PanelSeparator.vue'
import { createAppRouter } from '../../frontend/src/router/index.js'
import { useAuthStore } from '../../frontend/src/stores/auth.js'
import AdminView from '../../frontend/src/views/AdminView.vue'
import CreateView from '../../frontend/src/views/CreateView.vue'
import MeView from '../../frontend/src/views/MeView.vue'
import {
  clearCookies,
  installFetchMock,
  jsonResponse,
  uninstallFetchMock,
} from './support/fetch-mock.js'
import { srcDir } from './support/paths.js'

/**
 * 13d-02～07 前端外壳改版与面板宽度（测试卡 §2）。
 * 全部交互确定性模拟：jsdom 无 PointerEvent 派发语义、无 setPointerCapture、无 matchMedia，
 * 因此 pointer 事件手动构造并定义属性、capture 显式 stub、matchMedia 用可主动切换的假件；
 * 视口宽通过 stub `getBoundingClientRect` 固定；禁用任何真实等待（只用 flushPromises/nextTick）。
 */
const KEY = 'bao-kuan-xin-fa:panel-widths:v1'
const NARROW_QUERY = '(max-width: 1099px)'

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

/** tokens.css 的尺寸契约值：测试主动注入到 documentElement，模拟生产环境 :root 的层叠结果。 */
const SIZE_TOKENS = {
  '--panel-left-default': 'clamp(200px,22vw,45vw)',
  '--panel-center-default': 'minmax(360px,1fr)',
  '--panel-right-default': 'clamp(200px,22vw,45vw)',
  '--panel-left-min': '200px',
  '--panel-center-min': '360px',
  '--panel-right-min': '200px',
  '--panel-side-max-ratio': '0.45',
  '--panel-separator-line-width': '2px',
  '--panel-separator-hit-width': '12px',
}

/** 注入尺寸令牌（jsdom 不加载 CSS，只能由测试提供；自定义属性会沿真实祖先链继承）。 */
function installSizeTokens() {
  for (const [name, value] of Object.entries(SIZE_TOKENS)) {
    document.documentElement.style.setProperty(name, value)
  }
}

/** 撤销注入的尺寸令牌，避免用例之间串味。 */
function clearSizeTokens() {
  for (const name of Object.keys(SIZE_TOKENS)) {
    document.documentElement.style.removeProperty(name)
  }
}

/**
 * 安装可控视口宽假件：只有 `.shell` 返回给定宽度，其它元素一律零矩形。
 * 直接挂自有属性而不用 vi.spyOn：同一用例里会多次重装，spyOn 叠加会污染断言。
 * @param {{width: number}} container 可变容器（用例中途改 width 即可模拟窗口变化）
 */
function stubContainerWidth(container) {
  window.HTMLElement.prototype.getBoundingClientRect = function () {
    const width = this.classList?.contains('shell') ? container.width : 0
    return {
      width,
      height: 0,
      top: 0,
      left: 0,
      right: width,
      bottom: 0,
      x: 0,
      y: 0,
      toJSON: () => ({}),
    }
  }
}

/** 撤销视口宽假件：删掉自有属性，回落到 jsdom 原型实现。 */
function restoreContainerWidth() {
  delete window.HTMLElement.prototype.getBoundingClientRect
}

/**
 * 安装可主动切换的 matchMedia 假件（jsdom 不提供 matchMedia，本卡也不允许真实等待）。
 * @param {boolean} matches 初始是否命中窄屏
 * @returns {{set: (matches: boolean) => void, listenerCount: () => number}}
 */
function installMatchMedia(matches) {
  let current = matches
  const listeners = new Set()
  const mql = {
    media: NARROW_QUERY,
    get matches() {
      return current
    },
    addEventListener(type, handler) {
      if (type === 'change') listeners.add(handler)
    },
    removeEventListener(type, handler) {
      if (type === 'change') listeners.delete(handler)
    },
  }
  window.matchMedia = vi.fn(() => mql)
  return {
    listenerCount: () => listeners.size,
    set(next) {
      current = next
      for (const handler of [...listeners]) handler({ matches: next, media: NARROW_QUERY })
    },
  }
}

/**
 * 手动构造 pointer 事件：jsdom 的指针事件不参与 Vue 的 @pointer* 语义，
 * 且 VTU 的 trigger 会在只读属性上赋值抛错，故显式定义 pointerId/clientX/button。
 * @param {string} type 事件名
 * @param {{pointerId?: number, clientX?: number, button?: number}} options 事件字段
 * @returns {Event} 可直接 dispatchEvent 的事件
 */
function pointerEvent(type, { pointerId = 1, clientX = 0, button = 0 } = {}) {
  const event = new Event(type, { bubbles: true, cancelable: true })
  Object.defineProperty(event, 'pointerId', { value: pointerId })
  Object.defineProperty(event, 'clientX', { value: clientX })
  Object.defineProperty(event, 'button', { value: button })
  return event
}

/** 手动构造键盘事件（KeyboardEvent 的 key 只读，同样不能用 trigger 的选项赋值）。 */
function keyEvent(key) {
  return new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true })
}

/**
 * 派发 pointer 事件并等一次渲染刷新。
 * 必须等：Vue 的 `:style` 更新是异步微任务，派发完立刻读 DOM 只能读到旧值。
 * 用 flushPromises 而不是直接 import vue 的 nextTick：测试文件在仓库根，
 * 只有 pinia/vue-router/@vue/test-utils 被 vite.config.js 别名回 frontend/node_modules。
 */
async function dispatchPointer(element, type, options) {
  element.dispatchEvent(pointerEvent(type, options))
  await flushPromises()
}

/** 派发键盘事件并等一次渲染刷新。 */
async function dispatchKey(element, key) {
  element.dispatchEvent(keyEvent(key))
  await flushPromises()
}

/** 读取 `.shell` 上的三个运行时宽度变量。 */
function shellVars(wrapper) {
  const style = wrapper.find('[data-test="shell"]').element.style
  return {
    left: style.getPropertyValue('--panel-left-width'),
    center: style.getPropertyValue('--panel-center-width'),
    right: style.getPropertyValue('--panel-right-width'),
  }
}

/** 两个 separator 的 DOM 包装（顺序即左↔中、中↔右）。 */
function separators(wrapper) {
  return wrapper.findAll('[data-test="panel-separator"]')
}

/** 给 separator 装上可断言的 capture 假件（jsdom 元素没有这两个方法）。 */
function stubCapture(wrapper) {
  const captured = { set: [], released: [] }
  for (const sep of separators(wrapper)) {
    sep.element.setPointerCapture = (pointerId) => captured.set.push(pointerId)
    sep.element.releasePointerCapture = (pointerId) => captured.released.push(pointerId)
  }
  return captured
}

/**
 * 挂载创作页外壳。
 * @param {object} [options] 配置
 * @param {string} [options.phase] 身份
 * @param {string|null} [options.stored] 预置的 localStorage 原始字符串
 * @param {number} [options.width] 容器宽
 * @param {boolean} [options.narrow] 初始是否窄屏
 */
async function mountCreate({ phase = 'user', stored = null, width = 1440, narrow = false } = {}) {
  const container = { width }
  stubContainerWidth(container)
  installSizeTokens()
  window.localStorage.clear()
  if (stored !== null) window.localStorage.setItem(KEY, stored)
  const media = installMatchMedia(narrow)

  const pinia = createPinia()
  setActivePinia(pinia)
  const auth = useAuthStore()
  auth.$patch({
    phase,
    restored: true,
    user: phase === 'user' ? USER : phase === 'admin' ? ADMIN : null,
  })

  const mock = installFetchMock((url) =>
    url === '/api/v1/usage/me' ? jsonResponse(200, USAGE) : jsonResponse(204, undefined),
  )
  const router = createAppRouter(createMemoryHistory())
  await router.push('/create')
  // attachTo：外壳必须挂进 document 才能继承 documentElement 上的尺寸令牌
  // （jsdom 的自定义属性继承只沿真实祖先链，脱离文档的挂载根读不到令牌）。
  const wrapper = mount(CreateView, { attachTo: document.body, global: { plugins: [pinia, router] } })
  await flushPromises()
  return { wrapper, container, media, mock }
}

/** 递归列出目录下的文件（跳过 node_modules/dist），用于「组件零色值」静态门。 */
function collectFiles(dir, acc = []) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    if (entry.name === 'node_modules' || entry.name === 'dist') continue
    const full = join(dir, entry.name)
    if (entry.isDirectory()) collectFiles(full, acc)
    else acc.push(full)
  }
  return acc
}

/** 所有组件与视图的源码文本（零色值门与样式门共用）。 */
function componentSources() {
  const files = [...collectFiles(join(srcDir, 'components')), ...collectFiles(join(srcDir, 'views'))]
  return files.map((file) => ({ file, source: readFileSync(file, 'utf8') }))
}

describe('13d-02～07 外壳改版与可拖拽面板宽度', () => {
  beforeEach(() => {
    clearCookies()
    window.localStorage.clear()
  })

  afterEach(() => {
    vi.restoreAllMocks()
    uninstallFetchMock()
    clearSizeTokens()
    clearCookies()
    window.localStorage.clear()
    restoreContainerWidth()
    document.documentElement.className = ''
    document.body.innerHTML = ''
    delete window.matchMedia
  })

  it('pointer_drag_updates_adjacent_widths', async () => {
    const { wrapper } = await mountCreate({ stored: '{"left":300,"right":400}' })
    const [leftSep, rightSep] = separators(wrapper)
    expect(separators(wrapper)).toHaveLength(2)
    // 两个分隔条必须来自同一个共享组件（裁决 D5）
    expect(wrapper.findAllComponents(PanelSeparator)).toHaveLength(2)
    expect(shellVars(wrapper)).toEqual({ left: '300px', center: '716px', right: '400px' })

    const captured = stubCapture(wrapper)
    const root = document.documentElement

    // 1) down -> move -> up：capture、三变量实时变化、拖动期根选择抑制
    await dispatchPointer(leftSep.element, 'pointerdown', { pointerId: 1, clientX: 300 })
    expect(captured.set).toEqual([1])
    expect(root.classList.contains('panel-resizing')).toBe(true)

    await dispatchPointer(leftSep.element, 'pointermove', { pointerId: 1, clientX: 350 })
    expect(shellVars(wrapper)).toEqual({ left: '350px', center: '666px', right: '400px' })
    expect(root.classList.contains('panel-resizing')).toBe(true)

    await dispatchPointer(leftSep.element, 'pointerup', { pointerId: 1, clientX: 350 })
    expect(captured.released).toEqual([1])
    expect(root.classList.contains('panel-resizing')).toBe(false)

    // 2) pointercancel 同样必须释放并清理选择抑制
    await dispatchPointer(leftSep.element, 'pointerdown', { pointerId: 2, clientX: 300 })
    await dispatchPointer(leftSep.element, 'pointermove', { pointerId: 2, clientX: 290 })
    expect(shellVars(wrapper).left).toBe('340px')
    await dispatchPointer(leftSep.element, 'pointercancel', { pointerId: 2, clientX: 290 })
    expect(captured.released).toEqual([1, 2])
    expect(root.classList.contains('panel-resizing')).toBe(false)

    // 3) 非拖动期的 pointermove 不得改值（避免悬停/滚动误改）
    await dispatchPointer(leftSep.element, 'pointermove', { pointerId: 9, clientX: 999 })
    expect(shellVars(wrapper).left).toBe('340px')

    // 4) 右分隔条只改中/右：边界右移（delta>0）中栏变窄、右栏变宽
    await dispatchPointer(rightSep.element, 'pointerdown', { pointerId: 3, clientX: 800 })
    await dispatchPointer(rightSep.element, 'pointermove', { pointerId: 3, clientX: 840 })
    expect(shellVars(wrapper)).toEqual({ left: '340px', center: '716px', right: '360px' })

    // 5) 卸载必须清理选择抑制（拖动中直接销毁组件）
    await dispatchPointer(leftSep.element, 'pointerdown', { pointerId: 4, clientX: 300 })
    expect(root.classList.contains('panel-resizing')).toBe(true)
    wrapper.unmount()
    expect(root.classList.contains('panel-resizing')).toBe(false)
  })

  it('resize_clamps_min_max_without_far_panel_drift', async () => {
    // 参数表：V 默认 1440 -> P=1416，热区 2×12，两侧上限 0.45×V
    const cases = [
      { name: '左拖到最小 200', axis: 'left', start: [300, 400], dx: -9999, want: [200, 816, 400] },
      { name: '左拖到 45vw 上限 648', axis: 'left', start: [300, 400], dx: 9999, want: [648, 368, 400] },
      { name: '右拖到最小 200', axis: 'right', start: [300, 400], dx: 9999, want: [300, 916, 200] },
      { name: '右拖到 45vw 上限 648', axis: 'right', start: [300, 400], dx: -9999, want: [300, 468, 648] },
      { name: '窄容器里中栏最小 360 先于 45% 生效', width: 1200, axis: 'left', start: [300, 400], dx: 9999, want: [416, 360, 400] },
    ]

    for (const item of cases) {
      const { wrapper } = await mountCreate({
        width: item.width ?? 1440,
        stored: JSON.stringify({ left: item.start[0], right: item.start[1] }),
      })
      const [leftSep, rightSep] = separators(wrapper)
      stubCapture(wrapper)
      const sep = item.axis === 'left' ? leftSep : rightSep
      const origin = item.axis === 'left' ? 300 : 800
      await dispatchPointer(sep.element, 'pointerdown', { pointerId: 1, clientX: origin })
      await dispatchPointer(sep.element, 'pointermove', { pointerId: 1, clientX: origin + item.dx })
      const vars = shellVars(wrapper)
      const got = [Number.parseInt(vars.left, 10), Number.parseInt(vars.center, 10), Number.parseInt(vars.right, 10)]
      expect(got, item.name).toEqual(item.want)
      // 中栏永不为 0，且始终不少于 360
      expect(got[1], item.name).toBeGreaterThanOrEqual(360)
      wrapper.unmount()
    }

    // 相邻性：左拖只改左/中，远端 R 逐次严格相等；右拖只改中/右，远端 L 逐次相等
    const drift = await mountCreate({ stored: '{"left":300,"right":400}' })
    const [dLeft, dRight] = separators(drift.wrapper)
    stubCapture(drift.wrapper)
    await dispatchPointer(dLeft.element, 'pointerdown', { pointerId: 1, clientX: 300 })
    for (const step of [10, 20, -5, 40]) {
      const before = Number.parseInt(shellVars(drift.wrapper).right, 10)
      await dispatchPointer(dLeft.element, 'pointermove', { pointerId: 1, clientX: 300 + step })
      expect(Number.parseInt(shellVars(drift.wrapper).right, 10)).toBe(before)
      expect(before).toBe(400)
    }
    await dispatchPointer(dLeft.element, 'pointerup', { pointerId: 1, clientX: 355 })
    const leftAfter = Number.parseInt(shellVars(drift.wrapper).left, 10)
    await dispatchPointer(dRight.element, 'pointerdown', { pointerId: 2, clientX: 900 })
    for (const step of [-10, -20, 5, -40]) {
      await dispatchPointer(dRight.element, 'pointermove', { pointerId: 2, clientX: 900 + step })
      expect(Number.parseInt(shellVars(drift.wrapper).left, 10)).toBe(leftAfter)
    }
    await dispatchPointer(dRight.element, 'pointerup', { pointerId: 2, clientX: 835 })
    drift.wrapper.unmount()

    // 窗口改宽后重新钳制：仍满足 左+中+右=可分配宽，且各自不越界
    const resized = await mountCreate({ stored: '{"left":400,"right":400}' })
    expect(shellVars(resized.wrapper)).toEqual({ left: '400px', center: '616px', right: '400px' })
    resized.container.width = 1150
    window.dispatchEvent(new Event('resize'))
    await flushPromises()
    const after = shellVars(resized.wrapper)
    const parsed = [after.left, after.center, after.right].map((value) => Number.parseInt(value, 10))
    expect(parsed).toEqual([366, 360, 400])
    expect(parsed[0] + parsed[1] + parsed[2]).toBe(1150 - 2 * 12)
    expect(parsed[0]).toBeGreaterThanOrEqual(200)
    expect(parsed[1]).toBeGreaterThanOrEqual(360)
    expect(parsed[2]).toBeGreaterThanOrEqual(200)
    resized.wrapper.unmount()
  })

  it('separator_keyboard_reset_and_accessibility', async () => {
    const { wrapper } = await mountCreate({ stored: '{"left":300,"right":400}' })
    const [leftSep, rightSep] = separators(wrapper)

    // 1) 固定 ARIA 契约 + 动态数值
    expect(leftSep.attributes('role')).toBe('separator')
    expect(leftSep.attributes('aria-orientation')).toBe('vertical')
    expect(leftSep.attributes('tabindex')).toBe('0')
    expect(leftSep.attributes('aria-label')).toBe('调整左栏宽度')
    expect(leftSep.attributes('aria-valuemin')).toBe('200')
    expect(leftSep.attributes('aria-valuenow')).toBe('300')
    expect(leftSep.attributes('aria-valuemax')).toBe('648')
    // 第二条描述中栏宽（裁决 §7）
    expect(rightSep.attributes('aria-label')).toBe('调整中栏宽度')
    expect(rightSep.attributes('aria-valuemin')).toBe('360')
    expect(rightSep.attributes('aria-valuenow')).toBe('716')
    expect(rightSep.attributes('aria-valuemax')).toBe('916')

    // 2) 方向键每次精确 8px，方向与视觉一致
    await dispatchKey(leftSep.element, 'ArrowRight')
    expect(shellVars(wrapper)).toEqual({ left: '308px', center: '708px', right: '400px' })
    expect(leftSep.attributes('aria-valuenow')).toBe('308')
    await dispatchKey(leftSep.element, 'ArrowLeft')
    expect(shellVars(wrapper).left).toBe('300px')

    // 右分隔条 ArrowRight 表示边界右移：右栏 -8、中栏 +8
    await dispatchKey(rightSep.element, 'ArrowRight')
    expect(shellVars(wrapper)).toEqual({ left: '300px', center: '724px', right: '392px' })

    // 3) 边界不越界
    for (let index = 0; index < 40; index += 1) await dispatchKey(leftSep.element, 'ArrowLeft')
    expect(shellVars(wrapper).left).toBe('200px')
    expect(leftSep.attributes('aria-valuenow')).toBe('200')

    // 4) Home 复位整组默认，并清掉持久化偏好
    await dispatchKey(leftSep.element, 'Home')
    const defaults = shellVars(wrapper)
    expect(defaults).toEqual({ left: '317px', center: '782px', right: '317px' })
    // 13d-R02：左右默认同为 clamp(200px, 22vw, 45vw)，1440 下换算出的像素必须逐字相等
    const leftDefault = defaults.left
    const rightDefault = defaults.right
    expect(leftDefault).toBe(rightDefault)
    expect(window.localStorage.getItem(KEY)).toBeNull()

    // 5) 双击任一分隔条恢复同一默认组
    await dispatchPointer(leftSep.element, 'pointerdown', { pointerId: 1, clientX: 300 })
    await dispatchPointer(leftSep.element, 'pointermove', { pointerId: 1, clientX: 400 })
    await dispatchPointer(leftSep.element, 'pointerup', { pointerId: 1, clientX: 400 })
    expect(shellVars(wrapper).left).not.toBe(defaults.left)
    rightSep.trigger('dblclick')
    await flushPromises()
    expect(shellVars(wrapper)).toEqual(defaults)
    expect(window.localStorage.getItem(KEY)).toBeNull()
    wrapper.unmount()
  })

  it('panel_width_persistence_and_storage_fallback', async () => {
    // 1) 有效偏好恢复后重钳制，且中栏由容器推导
    const restored = await mountCreate({ stored: '{"left":300,"right":400}' })
    expect(shellVars(restored.wrapper)).toEqual({ left: '300px', center: '716px', right: '400px' })
    // 挂载只读，不回写
    expect(window.localStorage.getItem(KEY)).toBe('{"left":300,"right":400}')
    // 越界值也必须按当前视口重钳制
    const oversized = await mountCreate({ stored: '{"left":5000,"right":400}' })
    expect(shellVars(oversized.wrapper)).toEqual({ left: '648px', center: '368px', right: '400px' })
    oversized.wrapper.unmount()

    // 2) 坏 JSON / 缺字段 / 非有限 / 非正数 一律回默认，不抛错
    const badValues = ['{坏JSON', '{"left":300}', '{"left":"300","right":400}', '{"left":0,"right":400}', '{"left":300,"right":-1}', 'null', '[]']
    for (const raw of badValues) {
      const wrapper = (await mountCreate({ stored: raw })).wrapper
      expect(shellVars(wrapper), raw).toEqual({ left: '317px', center: '782px', right: '317px' })
      wrapper.unmount()
    }

    // 3) 写入形状：键名冻结，JSON 只含有限正数 left/right，绝不带身份内容
    const saved = await mountCreate({ stored: '{"left":300,"right":400}' })
    const [leftSep] = separators(saved.wrapper)
    stubCapture(saved.wrapper)
    await dispatchPointer(leftSep.element, 'pointerdown', { pointerId: 1, clientX: 300 })
    await dispatchPointer(leftSep.element, 'pointermove', { pointerId: 1, clientX: 340 })
    await dispatchPointer(leftSep.element, 'pointerup', { pointerId: 1, clientX: 340 })
    const raw = window.localStorage.getItem(KEY)
    const parsed = JSON.parse(raw)
    expect(Object.keys(parsed).sort()).toEqual(['left', 'right'])
    expect(parsed).toEqual({ left: 340, right: 400 })
    expect(raw).not.toContain(USER.email)
    expect(raw).not.toContain('token')
    saved.wrapper.unmount()

    // 4) getItem 抛错：静默回默认，本次仍可拖
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new Error('storage denied')
    })
    const readFail = await mountCreate({ stored: null })
    expect(shellVars(readFail.wrapper)).toEqual({ left: '317px', center: '782px', right: '317px' })
    vi.restoreAllMocks()
    stubCapture(readFail.wrapper)
    const [readFailSep] = separators(readFail.wrapper)
    await dispatchPointer(readFailSep.element, 'pointerdown', { pointerId: 1, clientX: 300 })
    await dispatchPointer(readFailSep.element, 'pointermove', { pointerId: 1, clientX: 320 })
    expect(shellVars(readFail.wrapper).left).toBe('337px')
    readFail.wrapper.unmount()

    // 5) setItem 抛错：拖拽照常生效，不抛出
    const writeFail = await mountCreate({ stored: '{"left":300,"right":400}' })
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new Error('quota exceeded')
    })
    stubCapture(writeFail.wrapper)
    const [writeFailSep] = separators(writeFail.wrapper)
    await dispatchPointer(writeFailSep.element, 'pointerdown', { pointerId: 1, clientX: 300 })
    await dispatchPointer(writeFailSep.element, 'pointermove', { pointerId: 1, clientX: 325 })
    expect(shellVars(writeFail.wrapper).left).toBe('325px')
    writeFail.wrapper.unmount()
    // setItem 假件必须在这里撤掉：下一次挂载自己会 setItem 预置偏好，留着会误伤
    vi.restoreAllMocks()

    // 6) removeItem 抛错：复位仍生效（内存态），不抛出
    const removeFail = await mountCreate({ stored: '{"left":300,"right":400}' })
    vi.spyOn(Storage.prototype, 'removeItem').mockImplementation(() => {
      throw new Error('storage denied')
    })
    const [removeFailSep] = separators(removeFail.wrapper)
    await dispatchKey(removeFailSep.element, 'Home')
    expect(shellVars(removeFail.wrapper)).toEqual({ left: '317px', center: '782px', right: '317px' })
    removeFail.wrapper.unmount()
  })

  it('narrow_mode_stacks_and_disables_resizing', async () => {
    const { wrapper, media } = await mountCreate({
      stored: '{"left":5000,"right":400}',
      narrow: true,
    })

    // 1) 窄屏不呈现 separator，因此不可能有 pointer/键盘调宽入口
    expect(separators(wrapper)).toHaveLength(0)
    expect(shellVars(wrapper)).toEqual({ left: '', center: '', right: '' })
    await dispatchPointer(wrapper.find('[data-test="shell"]').element, 'pointerdown', { pointerId: 1, clientX: 500 })
    await dispatchKey(wrapper.find('[data-test="shell"]').element, 'ArrowRight')
    expect(shellVars(wrapper)).toEqual({ left: '', center: '', right: '' })

    // 2) 三栏 DOM 一个都不能少，顺序仍是 左→中→右；账户入口随左栏内容而非抽屉
    const html = wrapper.html()
    const left = html.indexOf('data-test="shell-left"')
    const center = html.indexOf('data-test="shell-center"')
    const right = html.indexOf('data-test="shell-right"')
    expect(left).toBeGreaterThan(-1)
    expect(left).toBeLessThan(center)
    expect(center).toBeLessThan(right)
    expect(wrapper.find('[data-test="shell-left"] [data-test="shell-account"]').exists()).toBe(true)
    expect(html).not.toContain('drawer')

    // 3) 窄屏由同值媒体查询切成单列（源码契约）
    const source = readFileSync(join(srcDir, 'views/CreateView.vue'), 'utf8')
    expect(source).toContain('max-width: 1099px')
    expect(source).toMatch(/grid-template-columns:\s*minmax\(0,\s*1fr\)/)

    // 4) 回桌面恢复已存偏好并重钳制
    media.set(false)
    await flushPromises()
    expect(separators(wrapper)).toHaveLength(2)
    expect(shellVars(wrapper)).toEqual({ left: '648px', center: '368px', right: '400px' })
    expect(media.listenerCount()).toBe(1)

    // 5) 再回窄屏：变量撤下（布局交回媒体查询），三栏仍在
    media.set(true)
    await flushPromises()
    expect(separators(wrapper)).toHaveLength(0)
    expect(shellVars(wrapper)).toEqual({ left: '', center: '', right: '' })
    expect(wrapper.find('[data-test="shell-center"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="shell-right"]').exists()).toBe(true)
    wrapper.unmount()
    expect(media.listenerCount()).toBe(0)
  })

  it('surface_tokens_me_return_and_logout_placement', async () => {
    // 1) tokens.css 是色值与尺寸的单一来源，逐字冻结
    const tokens = readFileSync(join(srcDir, 'styles/tokens.css'), 'utf8')
    for (const frozen of [
      '--color-surface-left: #e8e4dc',
      '--color-surface-center: #ffffff',
      '--color-surface-right: #fff2dc',
      '--color-surface-left-card: #f7f4ee',
      '--color-surface-center-card: #f3f6fa',
      '--color-surface-right-card: #fffdfa',
      '--color-ink: #14161a',
      '--color-muted: #5f6670',
      '--color-separator: #c6c0b6',
      '--color-separator-hover: #7ea6cd',
      '--color-separator-active: #1f4d7a',
      '--panel-left-default: clamp(200px, 22vw, 45vw)',
      '--panel-center-default: minmax(360px, 1fr)',
      '--panel-right-default: clamp(200px, 22vw, 45vw)',
      '--panel-left-min: 200px',
      '--panel-center-min: 360px',
      '--panel-right-min: 200px',
      '--panel-side-max-ratio: 0.45',
      '--panel-separator-line-width: 2px',
      '--panel-separator-hit-width: 12px',
    ]) {
      expect(tokens, `tokens.css 缺少 ${frozen}`).toContain(frozen)
    }

    // 2) 组件与视图零硬编码色值（视觉结论只由 tokens 与手测给出）
    const colorPattern = /#[0-9a-fA-F]{3,8}|rgba?\(|hsla?\(/g
    const sources = componentSources()
    expect(sources.length).toBeGreaterThan(0)
    for (const { file, source } of sources) {
      expect(source.match(colorPattern) ?? [], `${file} 不应出现硬编码色值`).toEqual([])
    }
    // 三栏底色确实被消费（不是只写进 tokens 就完事）
    const createSource = readFileSync(join(srcDir, 'views/CreateView.vue'), 'utf8')
    const allSources = sources.map((item) => item.source).join('\n')
    for (const used of [
      'var(--color-surface-left)',
      'var(--color-surface-center)',
      'var(--color-surface-right)',
      'var(--color-surface-left-card)',
      'var(--color-surface-center-card)',
      'var(--color-surface-right-card)',
    ]) {
      expect(allSources).toContain(used)
    }
    expect(createSource).toContain('--panel-separator-hit-width')

    // 3) /me 有显式返回创作；创作页没有登出
    const pinia = createPinia()
    setActivePinia(pinia)
    const auth = useAuthStore()
    auth.$patch({ phase: 'user', restored: true, user: USER })
    installFetchMock((url) => (url === '/api/v1/usage/me' ? jsonResponse(200, USAGE) : jsonResponse(204, undefined)))
    const router = createAppRouter(createMemoryHistory())
    await router.push('/me')
    const me = mount(MeView, { global: { plugins: [pinia, router] } })
    await flushPromises()
    const back = me.find('[data-test="me-back"]')
    expect(back.exists()).toBe(true)
    expect(back.attributes('href')).toBe('/create')
    await me.find('[data-test="logout"]').trigger('click')
    await flushPromises()
    expect(auth.phase).toBe('anonymous')
    expect(router.currentRoute.value.path).toBe('/create')
    me.unmount()

    const create = await mountCreate({ stored: '{"left":300,"right":400}' })
    expect(create.wrapper.find('[data-test="logout"]').exists()).toBe(false)
    create.wrapper.unmount()

    // 4) ADMIN 只在后台页保留退出，退出后回 /login
    uninstallFetchMock()
    const adminPinia = createPinia()
    setActivePinia(adminPinia)
    const adminAuth = useAuthStore()
    adminAuth.$patch({ phase: 'admin', restored: true, user: ADMIN })
    installFetchMock(() => jsonResponse(204, undefined))
    const adminRouter = createAppRouter(createMemoryHistory())
    await adminRouter.push('/admin')
    const admin = mount(AdminView, { global: { plugins: [adminPinia, adminRouter] } })
    await flushPromises()
    expect(admin.find('[data-test="admin-logout"]').exists()).toBe(true)
    await admin.find('[data-test="admin-logout"]').trigger('click')
    await flushPromises()
    expect(adminAuth.phase).toBe('anonymous')
    expect(adminRouter.currentRoute.value.path).toBe('/login')
    admin.unmount()
  })
})
