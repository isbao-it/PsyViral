<script setup>
import { computed, inject, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import * as creativeApi from '../api/creative.js'
import ConversationPanel from '../components/ConversationPanel.vue'
import DirectionPicker from '../components/DirectionPicker.vue'
import EntryCard from '../components/EntryCard.vue'
import PanelSeparator from '../components/PanelSeparator.vue'
import ScriptEditor from '../components/ScriptEditor.vue'
import SessionArea from '../components/SessionArea.vue'
import { ApiError } from '../api/http.js'
import { useAuthStore } from '../stores/auth.js'
import { useQuotaStore } from '../stores/quota.js'
import { useSessionsStore } from '../stores/sessions.js'

/**
 * 创作页外壳兼创作主线编排者（13d 外壳契约 + 13b 会话内创作闭环）。
 * 左栏 = 固定头（品牌/真实状态/身份额度）+ 中段滚动（功能→热点→心理词→会话）+ 固定尾（账户入口）；
 * 中栏 = 方向硬闸门 / 共创对话；右栏 = 当前稿、逐句建议、二值决策与 409 冲突。
 *
 * 状态归属（裁决 D8）：会话索引进窄 `sessions` store；当前详情、方向、消息、输入、
 * 编辑缓冲、pending 建议、勾选、保存/冲突全部留本视图与三个业务组件，绝不塞进 Pinia。
 * 宽度、钳制、持久化与 matchMedia 都留在本视图（禁止为其再建 composable/store，13d D5）。
 */
const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const quota = useQuotaStore()
const sessions = useSessionsStore()
const authModal = inject('authModal', null)

/** 允许的入口视图，白名单式判断，避免任意 query 被当成已实现页面。 */
const VIEWS = ['hotspots', 'terms']

const activeView = computed(() => (VIEWS.includes(route.query.view) ? route.query.view : null))

const panelTitle = computed(() => (activeView.value === 'terms' ? '心理词' : '热点推荐'))

/**
 * 切换中栏占位视图。
 * @param {'hotspots'|'terms'} view 入口标识
 */
function openView(view) {
  router.push({ path: '/create', query: { view } }).catch(() => {})
}

/** 宽度偏好键（13d 裁决 D5 冻结）：只存 left/right 两个有限正数。 */
const WIDTHS_STORAGE_KEY = 'bao-kuan-xin-fa:panel-widths:v1'

/** 窄屏断点：JS 与 CSS 必须是同一个值，否则会出现“分了栏却还能拖”的错位（13d D7）。 */
const NARROW_MEDIA_QUERY = '(max-width: 1099px)'

const shellEl = ref(null)
const widths = reactive({ left: 0, center: 0, right: 0 })
const containerWidth = ref(0)
const sizeTokens = ref(null)
const ready = ref(false)
const isNarrow = ref(false)
const usageFailed = ref(false)
let mediaQuery = null

/**
 * 解析 "200px"；解析不出来返回 null。
 * @param {string} value 计算样式里的原始文本
 * @returns {number|null}
 */
function parsePx(value) {
  const match = /^(-?\d+(?:\.\d+)?)px$/.exec(String(value ?? '').trim())
  return match ? Number.parseFloat(match[1]) : null
}

/**
 * 解析比例（如 "0.45"），必须为有限正数。
 * @param {string} value 计算样式里的原始文本
 * @returns {number|null}
 */
function parseRatio(value) {
  const number = Number.parseFloat(String(value ?? '').trim())
  return Number.isFinite(number) && number > 0 ? number : null
}

/**
 * 从 tokens 的 clamp(min, preferred, max) 里取出“首选值”并换算成像素。
 * @param {string} expression tokens 里的 clamp 表达式
 * @param {number} containerWidthPx 容器宽
 * @returns {number|null}
 */
function parsePreferredPx(expression, containerWidthPx) {
  const match = /^clamp\(\s*[^,]+,\s*([^,]+),\s*[^)]+\)$/.exec(String(expression ?? '').trim())
  if (!match) return null
  const term = match[1].trim()
  const vw = /^([\d.]+)vw$/.exec(term)
  if (vw) return (Number.parseFloat(vw[1]) / 100) * containerWidthPx
  return parsePx(term)
}

/**
 * 从计算样式读出钳制所需的全部尺寸（min/ratio/热区）与默认首选值。
 * @param {number} containerWidthPx 容器宽
 * @returns {object|null} 任一令牌缺失即返回 null（不启用第二套默认值）
 */
function readSizes(containerWidthPx) {
  const el = shellEl.value
  if (!el || !containerWidthPx) return null
  const style = window.getComputedStyle(el)
  const read = (name) => style.getPropertyValue(name)
  const leftMin = parsePx(read('--panel-left-min'))
  const centerMin = parsePx(read('--panel-center-min'))
  const rightMin = parsePx(read('--panel-right-min'))
  const hit = parsePx(read('--panel-separator-hit-width'))
  const ratio = parseRatio(read('--panel-side-max-ratio'))
  if ([leftMin, centerMin, rightMin, hit, ratio].some((item) => item === null)) return null
  return {
    leftMin,
    centerMin,
    rightMin,
    hit,
    ratio,
    leftDefault: parsePreferredPx(read('--panel-left-default'), containerWidthPx) ?? leftMin,
    rightDefault: parsePreferredPx(read('--panel-right-default'), containerWidthPx) ?? rightMin,
  }
}

/** 量取容器宽并写回响应式值；返回当前容器宽（未布局时为 0）。 */
function measure() {
  const rect = shellEl.value?.getBoundingClientRect()
  const width = rect ? Math.round(rect.width) : 0
  containerWidth.value = width
  return width
}

/**
 * 通用钳制：非有限数回下界；上界小于下界时保底取最小。
 * @param {number} value 目标值
 * @param {number} min 下界
 * @param {number} max 上界
 * @returns {number}
 */
function clampWidth(value, min, max) {
  if (!Number.isFinite(value)) return min
  if (max < min) return min
  return Math.min(max, Math.max(min, value))
}

/**
 * 扣掉两条热区后的可分配宽 P。
 * @param {number} width 容器宽
 * @param {object} sizes 尺寸令牌
 * @returns {number}
 */
function allocatable(width, sizes) {
  return width - sizes.hit * 2
}

/** 是否有限正数：0 / NaN / Infinity / 字符串 / null 都不是可恢复的宽度。 */
function isPositiveFinite(value) {
  return typeof value === 'number' && Number.isFinite(value) && value > 0
}

/**
 * 读取宽度偏好；坏 JSON、缺字段、非有限、非正数一律回 null。
 * @returns {{left: number, right: number}|null}
 */
function loadPrefs() {
  try {
    const raw = window.localStorage.getItem(WIDTHS_STORAGE_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw)
    if (!parsed || typeof parsed !== 'object') return null
    if (!isPositiveFinite(parsed.left) || !isPositiveFinite(parsed.right)) return null
    return { left: parsed.left, right: parsed.right }
  } catch {
    return null
  }
}

/** 写入偏好；写失败只影响刷新恢复，不阻断创作。 */
function savePrefs() {
  try {
    window.localStorage.setItem(
      WIDTHS_STORAGE_KEY,
      JSON.stringify({ left: widths.left, right: widths.right }),
    )
  } catch {
    // 隐私模式/配额错误：静默降级为内存态
  }
}

/** 复位要连偏好一起清掉，否则刷新后会又变回用户拖过的宽度。 */
function clearPrefs() {
  try {
    window.localStorage.removeItem(WIDTHS_STORAGE_KEY)
  } catch {
    // 同上：静默降级为内存态
  }
}

/** 按当前容器与令牌重算整组三栏。 */
function syncWidths() {
  const width = measure()
  const sizes = readSizes(width)
  if (!width || !sizes) return
  sizeTokens.value = sizes
  let preferredLeft = widths.left
  let preferredRight = widths.right
  if (!ready.value) {
    const stored = loadPrefs()
    preferredLeft = stored ? stored.left : sizes.leftDefault
    preferredRight = stored ? stored.right : sizes.rightDefault
  }
  const pool = allocatable(width, sizes)
  const left = clampWidth(
    preferredLeft,
    sizes.leftMin,
    Math.min(sizes.ratio * width, pool - preferredRight - sizes.centerMin),
  )
  const right = clampWidth(
    preferredRight,
    sizes.rightMin,
    Math.min(sizes.ratio * width, pool - left - sizes.centerMin),
  )
  widths.left = Math.round(left)
  widths.right = Math.round(right)
  widths.center = Math.round(Math.max(sizes.centerMin, pool - widths.left - widths.right))
  ready.value = true
}

/**
 * 消费分隔条位移：左条 L'=clamp(L+delta,200,min(.45V,P-R-360))、R 冻结；右条对称。
 * @param {'left'|'right'} axis 哪一条分隔条
 * @param {number} delta 本次位移（正数=边界右移）
 */
function onSeparatorDelta(axis, delta) {
  if (isNarrow.value) return
  const width = measure()
  const sizes = readSizes(width)
  if (!width || !sizes) return
  sizeTokens.value = sizes
  const pool = allocatable(width, sizes)
  if (axis === 'left') {
    const upper = Math.min(sizes.ratio * width, pool - widths.right - sizes.centerMin)
    widths.left = Math.round(clampWidth(widths.left + delta, sizes.leftMin, upper))
  } else {
    const upper = Math.min(sizes.ratio * width, pool - widths.left - sizes.centerMin)
    widths.right = Math.round(clampWidth(widths.right - delta, sizes.rightMin, upper))
  }
  widths.center = Math.round(Math.max(sizes.centerMin, pool - widths.left - widths.right))
  savePrefs()
}

/** 双击/Home：清偏好并把整组三栏还原成 tokens 默认值。 */
function resetWidths() {
  clearPrefs()
  if (sizeTokens.value) {
    widths.left = sizeTokens.value.leftDefault
    widths.right = sizeTokens.value.rightDefault
  }
  syncWidths()
}

/**
 * 窄屏切换：只改行为开关；离开窄屏时按已存偏好重新钳制。
 * @param {MediaQueryListEvent} event matchMedia 变更事件
 */
function onMediaChange(event) {
  isNarrow.value = event.matches
  if (!event.matches) syncWidths()
}

/* ------------------------------------------------------------------ *
 * 13b 创作主线状态
 * ------------------------------------------------------------------ */

/** 新建会话的固定初值：POST body 恰为 `{title}`（裁决 §4）。 */
const SESSION_TITLE = '新会话'

/** 800ms trailing debounce：连续输入停 800ms 才保存（用户拍板第 3 条、裁决 §6）。 */
const AUTOSAVE_DELAY = 800

const detail = ref(null)
const content = ref('')
const editing = ref(false)
const conflict = ref(null)
const pendingProposal = ref(null)
const messages = ref([])
const messagesNextCursor = ref(null)
const messagesLoading = ref(false)
const loadingEarlier = ref(false)
const sending = ref(false)
const sendError = ref('')
const lastRequest = ref(null)
const deciding = ref(false)
const closingFlow = ref(false)
const listError = ref('')
const searchOpen = ref(true)

const candidates = ref([])
const trendsProposal = ref(null)
const trendsReplayed = ref(false)
const trendsLoading = ref(false)
const trendsError = ref('')
const directionError = ref('')
const confirming = ref(false)
const scoringRunId = ref(null)
const confirmedDirection = ref(null)
const centerStep = ref('direction')

const generationLocked = ref(false)
const retryTick = ref(0)
let retryTimer = null

const saveState = ref('clean')
const savedAt = ref('')
const saveError = ref('')
let saveTimer = null
let localSeq = 0

const script = computed(() => detail.value?.script ?? null)

const dirty = computed(() => Boolean(script.value) && content.value !== (script.value.content ?? ''))

const directionConfirmed = computed(() => isValidScoringRunId(scoringRunId.value))

const canChangeDirection = computed(
  () =>
    directionConfirmed.value &&
    !dirty.value &&
    !conflict.value &&
    saveState.value !== 'saving' &&
    !deciding.value &&
    !sending.value &&
    !closingFlow.value,
)

const mutationBlocked = computed(() => Boolean(conflict.value) || deciding.value)

const canSave = computed(
  () =>
    editing.value &&
    dirty.value &&
    saveState.value !== 'saving' &&
    !conflict.value &&
    !sending.value &&
    !deciding.value &&
    script.value?.current_version_id !== undefined &&
    script.value?.current_version_id !== null,
)

const canSend = computed(
  () =>
    directionConfirmed.value &&
    Boolean(script.value) &&
    !dirty.value &&
    !mutationBlocked.value &&
    !sending.value &&
    saveState.value !== 'saving' &&
    !generationLocked.value &&
    !closingFlow.value,
)

/** 不能发送时的原因文案（诚实说明，不静默禁用）。 */
const lockedReason = computed(() => {
  if (!directionConfirmed.value) return '请先完成方向确认'
  if (conflict.value) return '请先处理版本冲突'
  if (dirty.value) return '请先保存你的改动'
  return ''
})

/**
 * 429 倒计时秒数：依赖 retryTick 触发重算。
 * 为什么不用 quota.retrySecondsLeft：Pinia getter 是 computed，只有 retryUntil 变化才失效，
 * 而时间是外部事实，不读 retryTick 的话倒计时会停在第一次的值上。
 */
const retrySeconds = computed(() => {
  if (!quota.retryUntil) {
    void retryTick.value
    return 0
  }
  void retryTick.value
  return Math.max(0, Math.ceil((quota.retryUntil - Date.now()) / 1000))
})

/** 身份文案；ADMIN 显式访问 /create 时是“管理员预览”。 */
const identityText = computed(() => {
  if (auth.isUser) return '普通用户'
  if (auth.isGuest) return '游客体验'
  if (auth.isAdmin) return '管理员预览'
  return '未登录'
})

/** 额度/用量摘要：GUEST 用真实剩余次数，USER 用 quota.usageRows 同源派生，都不编数。 */
const quotaText = computed(() => {
  if (auth.isGuest) {
    return `剩余 ${quota.remaining ?? '—'} 次`
  }
  if (auth.isUser) {
    if (usageFailed.value) return '用量暂不可用'
    const rows = quota.usageRows.slice(0, 2)
    if (!rows.length) return ''
    return rows.map((row) => `${row.label} ${row.value}`).join(' · ')
  }
  return ''
})

/** 当前稿版本：只来自会话详情；没有详情绝不编造版本号（13d 遗留契约）。 */
const versionText = computed(() => {
  const versionId = script.value?.current_version_id
  return versionId === undefined || versionId === null ? '未建稿' : `版本 ${versionId}`
})

/** 两条分隔条的 ARIA 数值。 */
const separatorBounds = computed(() => {
  const sizes = sizeTokens.value
  const width = containerWidth.value
  if (!sizes || !width || !ready.value) return null
  const pool = allocatable(width, sizes)
  const leftMax = Math.min(sizes.ratio * width, pool - widths.right - sizes.centerMin)
  const centerMax = pool - widths.left - sizes.rightMin
  return {
    left: {
      min: sizes.leftMin,
      now: widths.left,
      max: Math.max(sizes.leftMin, Math.round(leftMax)),
    },
    center: {
      min: sizes.centerMin,
      now: widths.center,
      max: Math.max(sizes.centerMin, Math.round(centerMax)),
    },
  }
})

/** 运行态只覆盖三个宽度变量；窄屏返回空对象，布局交回同值媒体查询。 */
const shellStyle = computed(() => {
  if (isNarrow.value || !ready.value) return {}
  return {
    '--panel-left-width': `${widths.left}px`,
    '--panel-center-width': `${widths.center}px`,
    '--panel-right-width': `${widths.right}px`,
  }
})

/** 打开认证弹窗：开关由 App 通过 provide 注入。 */
function openAuth() {
  authModal?.open()
}

/** 统一把异常转成可读文案；ApiError 已带策展消息。 */
function errorMessage(error) {
  if (error instanceof ApiError) return error.message
  return '请求失败，请稍后重试'
}

/** 从会话详情里容错提取评分运行 id（后端字段名未在卡面冻结，多个别名都接受）。 */
function extractScoringRunId(value) {
  if (!value || typeof value !== 'object') return null
  const scoringRunId = (
    value.selected_scoring_run_id ??
    value.scoring_run_id ??
    value.confirmed_direction?.selected_scoring_run_id ??
    null
  )
  return isValidScoringRunId(scoringRunId) ? scoringRunId : null
}

function isValidScoringRunId(value) {
  return (
    (typeof value === 'string' && value.trim().length > 0) ||
    (typeof value === 'number' && Number.isFinite(value))
  )
}

function clearSaveTimer() {
  if (saveTimer) {
    clearTimeout(saveTimer)
    saveTimer = null
  }
}

function formatClock() {
  const now = new Date()
  return `${String(now.getHours()).padStart(2, '0')}:${String(now.getMinutes()).padStart(2, '0')}`
}

/** 复位一整轮创作状态（切会话/新建时调用）；不动会话索引。 */
function resetCreativeState() {
  clearSaveTimer()
  detail.value = null
  content.value = ''
  editing.value = false
  conflict.value = null
  pendingProposal.value = null
  messages.value = []
  messagesNextCursor.value = null
  messagesLoading.value = false
  loadingEarlier.value = false
  sending.value = false
  sendError.value = ''
  lastRequest.value = null
  deciding.value = false
  candidates.value = []
  trendsProposal.value = null
  trendsReplayed.value = false
  trendsLoading.value = false
  trendsError.value = ''
  directionError.value = ''
  confirming.value = false
  scoringRunId.value = null
  confirmedDirection.value = null
  centerStep.value = 'direction'
  generationLocked.value = false
  saveState.value = 'clean'
  savedAt.value = ''
  saveError.value = ''
}

/** 脏稿/保存中/冲突时拦截生成、切换与新建（裁决 §6）。 */
function guardMutation() {
  if (conflict.value) {
    listError.value = '请先处理版本冲突'
    return false
  }
  if (dirty.value || saveState.value === 'saving') {
    listError.value = '请先保存你的改动'
    return false
  }
  listError.value = ''
  return true
}

/** 归一化服务端消息：只留渲染需要的字段。 */
function normalizeMessage(raw) {
  return {
    key: `server-${raw.id}`,
    id: raw.id ?? null,
    role: raw.role ?? null,
    content: raw.content ?? '',
    sequenceNo: raw.sequence_no ?? null,
    turn: raw.turn ?? null,
  }
}

/** 按 sequence_no 升序排序；缺序号排到最后（不猜位置）。 */
function sortMessages(list) {
  return [...list].sort((a, b) => {
    const left = a.sequenceNo ?? Number.MAX_SAFE_INTEGER
    const right = b.sequenceNo ?? Number.MAX_SAFE_INTEGER
    return left - right
  })
}

async function loadMessagesLatest(sessionId) {
  messagesLoading.value = true
  try {
    const page = await creativeApi.listMessages(sessionId)
    const items = Array.isArray(page?.items) ? page.items.map(normalizeMessage) : []
    messages.value = sortMessages(items)
    messagesNextCursor.value = page?.next_cursor ?? null
  } catch (error) {
    sendError.value = errorMessage(error)
  } finally {
    messagesLoading.value = false
  }
}

/** 以 next_cursor 取更早一页：前插后按 id 去重并按 sequence 排序。 */
async function loadEarlier() {
  if (messagesNextCursor.value === null || loadingEarlier.value) return
  loadingEarlier.value = true
  try {
    const page = await creativeApi.listMessages(sessions.activeSessionId, {
      cursor: messagesNextCursor.value,
    })
    const incoming = Array.isArray(page?.items) ? page.items.map(normalizeMessage) : []
    const seen = new Set(messages.value.map((message) => message.id))
    const merged = [...incoming.filter((message) => !seen.has(message.id)), ...messages.value]
    messages.value = sortMessages(merged)
    messagesNextCursor.value = page?.next_cursor ?? null
  } catch (error) {
    sendError.value = errorMessage(error)
  } finally {
    loadingEarlier.value = false
  }
}

/**
 * 打开一个会话：详情是当前稿唯一来源；只有拿到 scoring id 才继续拉消息。
 * @param {number|string} id 会话 id
 */
async function openSession(id) {
  resetCreativeState()
  sessions.setActive(id)
  const fresh = await creativeApi.getSession(id)
  detail.value = fresh
  content.value = fresh?.script?.content ?? ''
  scoringRunId.value = extractScoringRunId(fresh)
  if (directionConfirmed.value) {
    await loadMessagesLatest(id)
    centerStep.value = 'chat'
  }
}

/** 左栏切换会话：先过脏稿/冲突门。 */
async function onSelectSession(id) {
  if (id === sessions.activeSessionId) return
  if (!guardMutation()) return
  try {
    await openSession(id)
  } catch (error) {
    listError.value = errorMessage(error)
  }
}

/** 新建会话：anonymous 走现有认证入口；GUEST/USER 成功后直接打开。 */
async function createAndOpen() {
  if (auth.isAdmin) return
  if (!auth.isAuthenticated && !auth.isGuest) {
    openAuth()
    return
  }
  if (!guardMutation()) return
  closingFlow.value = true
  try {
    const created = await sessions.createSession(SESSION_TITLE)
    if (created) await openSession(created.id)
  } catch (error) {
    listError.value = errorMessage(error)
  } finally {
    closingFlow.value = false
  }
}

/** 拉取方向候选；失败保留旧候选（重新拉取失败也能重试）。 */
async function loadTrends(direction) {
  if (!sessions.activeSessionId || trendsLoading.value) return
  trendsLoading.value = true
  trendsError.value = ''
  directionError.value = ''
  try {
    const result = await creativeApi.fetchTrends(sessions.activeSessionId, { userDirection: direction })
    candidates.value = Array.isArray(result?.candidates) ? result.candidates : []
    trendsProposal.value = result?.proposal ?? null
    trendsReplayed.value = Boolean(result?.replayed)
  } catch (error) {
    trendsError.value = errorMessage(error)
  } finally {
    trendsLoading.value = false
  }
}

/**
 * 确认方向（硬闸门）：成功保存 `selected_scoring_run_id` 后才解锁并发消息。
 * @param {{index: number, direction: string}} payload 选中下标与输入原文
 */
async function confirmDirection({ index, direction }) {
  if (confirming.value || !trendsProposal.value) return
  const candidate = candidates.value[index]
  const categoryId = candidate?.category_id
  if (categoryId === undefined || categoryId === null) return
  confirming.value = true
  directionError.value = ''
  try {
    const result = await creativeApi.confirmDirection(sessions.activeSessionId, {
      proposalId: trendsProposal.value.proposal_id,
      expectedVersionId: script.value?.current_version_id,
      categoryId,
      userDirection: direction,
    })
    const scoringId = result?.selected_scoring_run_id
    if (!isValidScoringRunId(scoringId)) {
      directionError.value = '确认响应缺少评分运行标识，无法解锁共创'
      return
    }
    // 方向确认会让服务器稿本升版（写入方向稿并推进 current_version_id），必须刷新详情，
    // 否则后续发送/保存/决策仍带确认前的旧版本号，被后端乐观并发正确拒绝（409）。
    // 这里只做「取详情 + 更新 detail/content」，不复用 openSession（那会 resetCreativeState 清掉本轮候选/评分态）。
    const fresh = await creativeApi.getSession(sessions.activeSessionId)
    detail.value = fresh
    content.value = fresh?.script?.content ?? ''
    scoringRunId.value = scoringId
    confirmedDirection.value = {
      categoryName: result?.category_name ?? null,
      userDirection: direction,
    }
    await loadMessagesLatest(sessions.activeSessionId)
    centerStep.value = 'chat'
    await nextTick()
    document.querySelector('[data-test="message-input"]')?.focus()
  } catch (error) {
    directionError.value = errorMessage(error)
  } finally {
    confirming.value = false
  }
}

/** 回改只切换本地步骤；取消也不清理服务端已确认方向或触发生成。 */
function returnToDirection() {
  if (!canChangeDirection.value) return
  centerStep.value = 'direction'
}

function cancelDirectionChange() {
  if (!directionConfirmed.value || confirming.value) return
  centerStep.value = 'chat'
}

/** 组装 messages 的四字段请求体；缺任一字段就不发。 */
function buildSendPayload(text) {
  if (!script.value || !directionConfirmed.value) return null
  return {
    message: text,
    scriptId: script.value.id,
    editorVersionId: script.value.current_version_id,
    scoringRunId: scoringRunId.value,
  }
}

/** 真正发一条共创消息：本地发送态 → 同步等待 → 成功挂轮次/失败保留原请求。 */
async function dispatchSend(payload) {
  const localKey = `local-${(localSeq += 1)}`
  messages.value = [
    ...messages.value,
    { key: localKey, role: 'USER', content: payload.message, sequenceNo: null, local: true, sending: true, failed: false },
  ]
  sending.value = true
  sendError.value = ''
  try {
    const turn = await creativeApi.sendMessage(sessions.activeSessionId, {
      message: payload.message,
      scriptId: payload.scriptId,
      editorVersionId: payload.editorVersionId,
      scoringRunId: payload.scoringRunId,
    })
    applyTurn(localKey, turn)
    lastRequest.value = null
    await refreshQuotaAfterTurn()
  } catch (error) {
    applySendFailure(localKey, error)
  } finally {
    sending.value = false
  }
}

/** 把一轮结果挂到对应位置：本地气泡转正，助手消息携带轮次卡。 */
function applyTurn(localKey, turn) {
  const assistant = {
    key: `turn-${turn?.message_id ?? (localSeq += 1)}`,
    id: turn?.message_id ?? null,
    role: 'ASSISTANT',
    content: turn?.assistant_text ?? '',
    sequenceNo: null,
    turn: turn ?? null,
  }
  messages.value = messages.value
    .map((message) => (message.key === localKey ? { ...message, sending: false, failed: false } : message))
    .concat(assistant)
  if (turn?.proposal && turn.proposal.proposal_id !== undefined) pendingProposal.value = turn.proposal
}

/** 失败：保留原文与四字段请求体，只有用户点击才重试。 */
function applySendFailure(localKey, error) {
  messages.value = messages.value.map((message) =>
    message.key === localKey ? { ...message, sending: false, failed: true } : message,
  )
  if (error instanceof ApiError && error.status === 429) {
    handleRateLimit(error)
    return
  }
  sendError.value = errorMessage(error)
}

/** 429 分流：额度耗尽引导登录/注册，普通限流按 Retry-After 倒计时，都不自动重发。 */
function handleRateLimit(error) {
  if (error.code === 'quota_exceeded') {
    generationLocked.value = true
    sendError.value = ''
    if (auth.isGuest) {
      void quota.loadGuestQuota().catch(() => {})
    } else if (auth.isUser) {
      void quota.loadUsage().catch(() => {})
    }
    authModal?.open?.()
    return
  }
  if (error.retryAfterSeconds !== null) {
    quota.recordRetryAfter(error.retryAfterSeconds)
    ensureRetryTicker()
    sendError.value = ''
    return
  }
  sendError.value = '请求过于频繁，请稍后重试'
}

/** 只有存在合法倒计时才起 ticker；归零即停，绝不触发重发。 */
function ensureRetryTicker() {
  if (retryTimer || !quota.retryUntil) return
  retryTimer = setInterval(() => {
    retryTick.value += 1
    if (quota.retrySecondsLeft <= 0) stopRetryTicker()
  }, 1000)
}

function stopRetryTicker() {
  if (retryTimer) {
    clearInterval(retryTimer)
    retryTimer = null
  }
  retryTick.value += 1
}

/** 成功生成后刷新额度/用量；刷新失败不阻断创作（裁决 D7）。 */
async function refreshQuotaAfterTurn() {
  try {
    if (auth.isGuest) await quota.loadGuestQuota()
    else if (auth.isUser) await quota.loadUsage()
  } catch {
    // 用量刷新失败只影响顶栏数字，不影响本轮结果
  }
}

function onSend(text) {
  const payload = buildSendPayload(text)
  if (!payload || sending.value) return
  lastRequest.value = payload
  void dispatchSend(payload)
}

/** 显式重试：只重发原请求体，绝不自动重复扣费。 */
function retrySend() {
  if (!lastRequest.value || sending.value) return
  void dispatchSend(lastRequest.value)
}

/** 编辑缓冲变化：脏稿才排 debounce；不可保存时保持状态等锁释放。 */
function onContentUpdate(value) {
  content.value = value
  if (!editing.value) editing.value = true
  if (!dirty.value) {
    clearSaveTimer()
    saveState.value = 'clean'
    return
  }
  if (!canSave.value) {
    clearSaveTimer()
    return
  }
  saveState.value = 'pending'
  clearSaveTimer()
  saveTimer = setTimeout(() => {
    saveTimer = null
    void saveNow()
  }, AUTOSAVE_DELAY)
}

function startEdit() {
  if (conflict.value) return
  editing.value = true
}

function stopEdit() {
  editing.value = false
}

/** 保存成功：用返回的版本号推进本地版本；返回里没有版本号时保留原值（不猜 +1）。 */
function applySavedVersion(result, savedContent) {
  const detailScript = detail.value?.script
  if (!detailScript) return
  const nextVersion =
    result?.current_version_id ?? result?.version_id ?? result?.version?.id ?? null
  detail.value = {
    ...detail.value,
    script: {
      ...detailScript,
      current_version_id: nextVersion ?? detailScript.current_version_id,
      content: savedContent,
    },
  }
}

/** 保存草稿：手动与自动共用这一条路径（裁决 §6）。 */
async function saveNow() {
  clearSaveTimer()
  if (!canSave.value) return
  saveState.value = 'saving'
  saveError.value = ''
  try {
    const result = await creativeApi.saveDraft(script.value.id, {
      expectedVersionId: script.value.current_version_id,
      content: content.value,
    })
    applySavedVersion(result, content.value)
    saveState.value = 'saved'
    savedAt.value = formatClock()
  } catch (error) {
    if (error instanceof ApiError && error.status === 409) {
      await enterConflict()
      return
    }
    saveState.value = 'failed'
    saveError.value = errorMessage(error)
  }
}

/** 409：刷新会话详情拿最新版本，保留本地缓冲，暂停一切写操作（裁决 D5）。 */
async function enterConflict() {
  const localContent = content.value
  conflict.value = { localContent, serverContent: '', serverVersionId: null }
  saveState.value = 'failed'
  saveError.value = ''
  try {
    const fresh = await creativeApi.getSession(sessions.activeSessionId)
    detail.value = fresh
    conflict.value = {
      localContent,
      serverContent: fresh?.script?.content ?? '',
      serverVersionId: fresh?.script?.current_version_id ?? null,
    }
  } catch (error) {
    saveError.value = errorMessage(error)
  }
}

/** 保留我的改动：以刷新所得版本号再 PUT 本地全文，追加一个 USER_EDIT 版本。 */
async function keepMine() {
  if (!conflict.value) return
  const { localContent, serverVersionId } = conflict.value
  try {
    const result = await creativeApi.saveDraft(script.value.id, {
      expectedVersionId: serverVersionId,
      content: localContent,
    })
    content.value = localContent
    applySavedVersion(result, localContent)
    conflict.value = null
    saveState.value = 'saved'
    savedAt.value = formatClock()
  } catch (error) {
    if (error instanceof ApiError && error.status === 409) {
      await enterConflict()
      return
    }
    saveState.value = 'failed'
    saveError.value = errorMessage(error)
  }
}

/** 采用新版本：用服务器全文替换缓冲并清脏稿。 */
function adoptLatest() {
  if (!conflict.value) return
  content.value = conflict.value.serverContent ?? ''
  conflict.value = null
  saveState.value = 'clean'
  saveError.value = ''
  savedAt.value = ''
}

/** 取消：保留缓冲与脏标记，冲突提示常驻，写/生成/切换继续暂停。 */
function cancelConflict() {
  saveError.value = ''
}

/**
 * 二值决策：ACCEPT 刷新详情并以服务器稿替换缓冲；REJECT 不改稿，仍有脏稿则重排自动保存。
 * @param {'ACCEPT'|'REJECT'} decision 后端枚举
 */
async function decide(decision) {
  if (!pendingProposal.value || deciding.value || sending.value || conflict.value) return
  clearSaveTimer()
  deciding.value = true
  saveError.value = ''
  try {
    await creativeApi.decideProposal(script.value.id, pendingProposal.value.proposal_id, {
      decision,
      expectedVersionId: script.value.current_version_id,
    })
    pendingProposal.value = null
    if (decision === 'ACCEPT') {
      const fresh = await creativeApi.getSession(sessions.activeSessionId)
      detail.value = fresh
      content.value = fresh?.script?.content ?? content.value
      saveState.value = 'clean'
      savedAt.value = ''
    } else if (dirty.value) {
      onContentUpdate(content.value)
    }
  } catch (error) {
    saveError.value = errorMessage(error)
  } finally {
    deciding.value = false
  }
}

/** USER 进入创作页时拉真实用量；失败只改文案，不阻塞外壳。 */
async function loadUsageForUser() {
  if (!auth.isUser) return
  try {
    await quota.loadUsage()
  } catch {
    usageFailed.value = true
  }
}

/** 身份落位：只有 USER 预加载会话索引；GUEST 等用户主动新建；ADMIN/匿名零创作请求。 */
async function bootstrapIdentity() {
  if (!auth.restored || auth.isAdmin || auth.isAnonymous) return
  if (auth.isUser) {
    await loadUsageForUser()
    try {
      await sessions.loadFirstPage()
    } catch (error) {
      listError.value = errorMessage(error)
    }
  }
}

// 429 截止时间写进 quota store 后由本视图起 ticker；HTTP 层不启动任何定时器
watch(
  () => quota.retryUntil,
  (value) => {
    if (value) ensureRetryTicker()
    else stopRetryTicker()
  },
)

onMounted(() => {
  syncWidths()
  if (typeof window.matchMedia === 'function') {
    mediaQuery = window.matchMedia(NARROW_MEDIA_QUERY)
    isNarrow.value = mediaQuery.matches
    mediaQuery.addEventListener('change', onMediaChange)
  }
  window.addEventListener('resize', syncWidths)
  void bootstrapIdentity()
})

onBeforeUnmount(() => {
  mediaQuery?.removeEventListener('change', onMediaChange)
  mediaQuery = null
  window.removeEventListener('resize', syncWidths)
  clearSaveTimer()
  stopRetryTicker()
})
</script>

<template>
  <div ref="shellEl" class="shell" data-test="shell" :style="shellStyle">
    <aside class="shell-left" data-test="shell-left">
      <div class="shell-head">
        <div class="shell-brand" data-test="shell-brand">
          爆款<span class="shell-brand-accent">心法</span>
        </div>
        <p class="shell-status" data-test="shell-status">{{ versionText }}</p>
        <p class="shell-identity" data-test="shell-identity">
          <span data-test="shell-role">{{ identityText }}</span>
          <template v-if="quotaText"> · <span data-test="shell-quota">{{ quotaText }}</span></template>
        </p>
      </div>

      <div class="shell-body" data-test="shell-left-body">
        <!-- ADMIN 显式进创作页时不给任何创作导航入口（13d D2） -->
        <template v-if="!auth.isAdmin">
          <div class="shell-feat">
            <button
              type="button"
              class="btn btn-primary btn-small"
              data-test="new-session"
              :disabled="closingFlow"
              @click="createAndOpen"
            >
              ＋ 新建会话
            </button>
            <button
              type="button"
              class="btn btn-small"
              data-test="search-toggle"
              @click="searchOpen = !searchOpen"
            >
              搜索
            </button>
          </div>
          <p v-if="listError" class="shell-note shell-note-error" data-test="session-error">{{ listError }}</p>

          <EntryCard
            title="热点推荐"
            icon="🔥"
            description="选你感兴趣的领域，给你对应灵感"
            @open="openView('hotspots')"
          />
          <EntryCard
            title="心理词"
            icon="🧠"
            description="点选进会话，或进去看它的数据"
            @open="openView('terms')"
          />

          <SessionArea :search-open="searchOpen" @select="onSelectSession" />
        </template>
      </div>

      <div class="shell-foot" data-test="shell-account">
        <router-link
          v-if="auth.isUser"
          class="btn btn-small shell-account-btn"
          to="/me"
          data-test="shell-me"
        >
          我的
        </router-link>
        <router-link
          v-else-if="auth.isAdmin"
          class="btn btn-small shell-account-btn"
          to="/admin"
          data-test="shell-admin-back"
        >
          返回管理后台
        </router-link>
        <button
          v-else
          class="btn btn-small shell-account-btn"
          type="button"
          data-test="shell-auth-cta"
          @click="openAuth"
        >
          登录 / 注册
        </button>
      </div>
    </aside>

    <PanelSeparator
      v-if="!isNarrow && separatorBounds"
      label="调整左栏宽度"
      :min="separatorBounds.left.min"
      :now="separatorBounds.left.now"
      :max="separatorBounds.left.max"
      @delta="onSeparatorDelta('left', $event)"
      @reset="resetWidths"
    />

    <main class="shell-center" data-test="shell-center">
      <div class="vbar">共创对话</div>

      <div v-if="auth.isAdmin" class="empty" data-test="admin-preview">
        管理员预览：本页只作展示与说明，不加载会话、不调用方向/消息/剧本接口。请从左上角返回管理后台。
      </div>
      <div v-else-if="activeView" class="empty" data-test="under-construction">
        {{ panelTitle }} · 建设中（可扩展）
      </div>
      <div v-else-if="!auth.isAuthenticated && !auth.isGuest" class="empty" data-test="center-empty">
        登录或选择“游客体验”后即可开始创作。
      </div>
      <div v-else-if="!sessions.activeSessionId" class="empty" data-test="center-empty">
        {{
          auth.isGuest
            ? '点左栏“新建会话”开始一次体验创作。'
            : '从左侧选择一个会话，或点“新建会话”开始创作。'
        }}
      </div>
      <template v-else>
        <div class="center-workspace" data-test="center-workspace">
          <div v-if="centerStep === 'chat'" class="chat-heading">
            <p class="direction-summary" data-test="direction-summary">
              方向已确认<template v-if="confirmedDirection?.categoryName">：{{ confirmedDirection.categoryName }}</template>
            </p>
            <button
              type="button"
              class="btn btn-ghost btn-small"
              data-test="change-direction"
              :disabled="!canChangeDirection"
              @click="returnToDirection"
            >
              修改方向
            </button>
          </div>
          <button
            v-else-if="directionConfirmed"
            type="button"
            class="btn btn-ghost btn-small cancel-direction"
            data-test="cancel-direction-change"
            :disabled="confirming"
            @click="cancelDirectionChange"
          >
            取消修改并返回对话
          </button>
          <KeepAlive>
            <DirectionPicker
              v-if="centerStep === 'direction'"
              :key="`direction-${sessions.activeSessionId}`"
              :candidates="candidates"
              :proposal="trendsProposal"
              :replayed="trendsReplayed"
              :loading="trendsLoading"
              :confirming="confirming"
              :error="trendsError || directionError"
              :disabled="Boolean(conflict) || closingFlow"
              @fetch="loadTrends"
              @refresh="loadTrends"
              @confirm="confirmDirection"
            />
            <ConversationPanel
              v-else
              :key="`conversation-${sessions.activeSessionId}`"
              :messages="messages"
              :sending="sending"
              :send-error="sendError"
              :retry-seconds="retrySeconds"
              :has-more="messagesNextCursor !== null"
              :loading-earlier="loadingEarlier"
              :can-send="canSend"
              :locked-reason="lockedReason"
              :generation-locked="generationLocked"
              :can-retry="Boolean(lastRequest) && !sending"
              @send="onSend"
              @retry="retrySend"
              @load-earlier="loadEarlier"
            />
          </KeepAlive>
        </div>
      </template>
    </main>

    <PanelSeparator
      v-if="!isNarrow && separatorBounds"
      label="调整中栏宽度"
      :min="separatorBounds.center.min"
      :now="separatorBounds.center.now"
      :max="separatorBounds.center.max"
      @delta="onSeparatorDelta('right', $event)"
      @reset="resetWidths"
    />

    <aside class="shell-right" data-test="shell-right">
      <div class="vbar">剧本</div>

      <div v-if="auth.isAdmin" class="empty" data-test="admin-preview-right">
        管理员预览：不展示任何剧本内容，也不提供编辑与保存。
      </div>
      <div v-else-if="activeView" class="empty" data-test="under-construction">
        {{ panelTitle }} · 建设中（可扩展）
      </div>
      <template v-else-if="script">
        <ScriptEditor
          :script="script"
          :content="content"
          :proposal="pendingProposal"
          :editing="editing"
          :save-state="saveState"
          :saved-at="savedAt"
          :save-error="saveError"
          :conflict="conflict"
          :mutation-blocked="mutationBlocked || sending"
          :can-save="canSave"
          @update:content="onContentUpdate"
          @start-edit="startEdit"
          @stop-edit="stopEdit"
          @save="saveNow"
          @retry-save="saveNow"
          @decision="decide"
          @conflict-keep="keepMine"
          @conflict-adopt="adoptLatest"
          @conflict-cancel="cancelConflict"
        />
      </template>
      <div v-else class="empty" data-test="script-empty">
        选择一个会话后，这里显示当前稿与逐句建议。
      </div>
    </aside>
  </div>
</template>

<style scoped>
/*
 * 五列：左栏 / 分隔条 / 中栏 / 分隔条 / 右栏。
 * 首屏宽度由 tokens 的默认表达式给出，JS 只覆盖 --panel-*-width 三个变量（13d 裁决 D5/D8）；
 * 写死总宽会在 1280 以下顶出横向滚动条，所以每栏都保留 min-width: 0。
 */
.shell {
  --panel-left-width: var(--panel-left-default);
  --panel-center-width: var(--panel-center-default);
  --panel-right-width: var(--panel-right-default);
  display: grid;
  grid-template-columns:
    var(--panel-left-width)
    var(--panel-separator-hit-width)
    var(--panel-center-width)
    var(--panel-separator-hit-width)
    var(--panel-right-width);
  height: 100dvh;
  overflow: hidden;
  min-height: 0;
}

.shell-left,
.shell-center,
.shell-right {
  min-width: 0;
}

/* 左栏：固定头尾 + 中段滚动，矮屏也能滚到全部会话（13d D2） */
.shell-left {
  display: flex;
  flex-direction: column;
  min-height: 0;
  background: var(--color-surface-left);
}

.shell-head {
  flex: 0 0 auto;
  padding: var(--space-4);
  border-bottom: 1px solid var(--color-separator);
}

.shell-brand {
  font-size: var(--font-19);
  letter-spacing: 0.4px;
}

.shell-brand-accent {
  color: var(--color-accent);
}

.shell-status {
  margin-top: var(--space-1);
  font-size: var(--font-12);
  color: var(--color-muted);
}

/* 身份/额度是一张小卡：分区靠 surface，边框与阴影只作辅助（13d D4） */
.shell-identity {
  margin-top: var(--space-3);
  padding: var(--space-2) var(--space-3);
  border-radius: var(--radius-lg);
  background: var(--color-surface-left-card);
  box-shadow: var(--shadow-card);
  font-size: var(--font-12);
  color: var(--color-muted);
  overflow-wrap: anywhere;
}

.shell-body {
  flex: 1 1 auto;
  min-height: 0;
  overflow: auto;
  padding: var(--space-4);
}

/*
 * 栏内小模块必须与容器有色差（用户第 6 条：只靠细边框不够）。
 * EntryCard.vue 与 SessionArea.vue 不在本卡写入白名单之外，故从布局层用 :deep 覆盖其 surface。
 */
.shell-body :deep(.entry) {
  background: var(--color-surface-left-card);
  border-color: var(--color-separator);
  box-shadow: var(--shadow-card);
}

.shell-body :deep(.entry:hover) {
  background: var(--color-panel);
}

.shell-body :deep(.hintbox) {
  background: var(--color-surface-left-card);
  border-color: var(--color-separator);
}

.shell-feat {
  display: flex;
  gap: var(--space-2);
  margin-bottom: var(--space-2);
}

.shell-note {
  font-size: var(--font-11);
  color: var(--color-muted);
  margin-bottom: var(--space-3);
}

.shell-note-error {
  color: var(--color-danger);
}

.shell-foot {
  flex: 0 0 auto;
  padding: var(--space-3) var(--space-4);
  border-top: 1px solid var(--color-separator);
}

.shell-account-btn {
  display: block;
  width: 100%;
  text-align: center;
}

.shell-center {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  min-height: 0;
  overflow: hidden;
  padding: var(--space-4) var(--space-4) 0;
  background: var(--color-surface-center);
}

.center-workspace {
  display: flex;
  flex: 1 1 auto;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  overflow: hidden;
}

.chat-heading {
  display: flex;
  flex: 0 0 auto;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
}

.cancel-direction {
  align-self: flex-start;
  margin-bottom: var(--space-2);
}

.shell-right {
  min-height: 0;
  overflow: auto;
  padding: var(--space-4);
  background: var(--color-surface-right);
}

/* 中/右栏空态各换成本栏卡片 surface，否则白卡片贴在白/米色上仍分不出块 */
.shell-center .empty {
  background: var(--color-surface-center-card);
  border-color: var(--color-separator);
  box-shadow: var(--shadow-card);
}

.shell-right .empty {
  background: var(--color-surface-right-card);
  border-color: var(--color-separator);
  box-shadow: var(--shadow-card);
}

.direction-summary {
  font-size: var(--font-12);
  color: var(--color-muted);
}

.vbar {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--font-13);
  color: var(--color-muted);
}

/*
 * 窄屏（13d 裁决 D7）：与 JS 的 matchMedia 同用 `max-width: 1099px`。
 * 这里负责单列完整堆叠；separator 已由 v-if 移除，再用 CSS 兜底，
 * 使 JS 不可用时也不会多出两行空白。
 */
@media (max-width: 1099px) {
  .shell {
    grid-template-columns: minmax(0, 1fr);
    height: auto;
    min-height: 100dvh;
    overflow: visible;
  }

  .shell :deep(.separator) {
    display: none;
  }

  .shell-left {
    display: block;
  }

  .shell-body {
    overflow: visible;
  }
}
</style>
