/**
 * 13a 前端唯一的 HTTP 协议入口。
 * 职责：base URL、Cookie 凭证、JSON、CSRF 头、204、固定错误信封、413、429 Retry-After，
 * 以及身份失效 401 回调（裁决 D2）。
 * 领域文件（auth/guest/usage）只声明端点与请求体；组件不得直接 fetch。
 * 依赖方向固定为 外壳 -> store -> api：本模块禁止 import router / store。
 */

/** 后端冻结前缀（架构 12f §5）：Vite 开发代理按原路径转发到 8012，前端始终用相对路径。 */
export const API_BASE = '/api/v1'

/** CSRF double-submit 的 Cookie 名（12f §4 冻结：HttpOnly=false，前端可读）。 */
const CSRF_COOKIE = 'csrf_token'

/** 与后端 `require_csrf` 对照的头名（12f §4）。 */
const CSRF_HEADER = 'X-CSRF-Token'

/** 读请求不需要 CSRF；写请求（POST/PUT/PATCH/DELETE）必须带。 */
const READ_METHODS = new Set(['GET', 'HEAD'])

/**
 * 错误码 -> 中文文案。**取值优先级最高：本地码表优先**（R02 修正）。
 * 后端 `_MESSAGE_BY_CODE` 未覆盖的码会兜底成通用文案（如 `email_already_registered`
 * 变成“请求无法完成”），用户就看不到“该邮箱已注册”这类精确原因；本地码表是策展过的，
 * 因此取值顺序固定为：本地码表 -> 后端 message -> 状态码表 -> '请求失败'。
 * 本地缺码时才轮到后端 message，保证登录弹窗与“我的”不各写一份同样的映射。
 */
const CODE_MESSAGES = {
  invalid_credentials: '邮箱或密码不正确',
  invalid_auth_request: '请求内容不合规',
  permission_denied: '没有权限执行该操作',
  quota_exceeded: '额度已用完',
  unauthenticated: '登录状态已失效，请重新登录',
  // R02 补齐：用户手测报“重复邮箱注册只看到通用错误”，根因是这几个码没有本地文案。
  // 来源：任务卡 13a §16 表格第 3 行；改动后果 = 这些码一律显示这里的策展文案。
  email_already_registered: '该邮箱已注册',
  invalid_email: '邮箱格式不正确',
  too_many_requests: '请求过于频繁，请稍后再试',
  payload_too_large: '请求体过大',
  not_found: '资源不存在',
  invalid_token: '登录状态已失效，请重新登录',
  published_statistics_not_found: '服务端缺少已发布的周统计',
}

/** 状态码 -> 兜底文案；413 明确提示请求体过大（裁决 §4）。 */
const STATUS_MESSAGES = {
  401: '登录状态已失效，请重新登录',
  403: '没有权限执行该操作',
  413: '请求体过大，请减少内容后重试',
  429: '请求过于频繁，请稍后再试',
}

/**
 * 统一 API 错误。字段固定为 status/code/message/details/retryAfterSeconds
 * （裁决 D2），组件按 code 分支、按 retryAfterSeconds 倒计时。
 */
export class ApiError extends Error {
  /**
   * @param {number} status HTTP 状态码
   * @param {{code?: string|null, message?: string|null, details?: unknown, retryAfterSeconds?: number|null}} [payload]
   */
  constructor(status, payload = {}) {
    const { code = null, message = null, details = null, retryAfterSeconds = null } = payload
    // 取值顺序（R02 冻结）：本地码表 -> 后端 message -> 状态码表 -> 兜底文案
    super(CODE_MESSAGES[code] || message || STATUS_MESSAGES[status] || '请求失败')
    this.name = 'ApiError'
    this.status = status
    this.code = code
    this.details = details
    this.retryAfterSeconds = retryAfterSeconds
  }
}

/** 身份失效回调（main.js 只装配一次）。 */
let unauthorizedHandler = null

/** 同一次身份失效只上报一次的闸门：避免并发请求引发重定向风暴。 */
let unauthorizedReported = false

/**
 * 装配身份失效回调。传入 null 可卸载（测试用）。
 * @param {((error: ApiError) => void)|null} handler
 */
export function setUnauthorizedHandler(handler) {
  unauthorizedHandler = handler
}

/** 复位“已上报”闸门：登出/重新登录后或测试用例之间调用。 */
export function resetUnauthorizedState() {
  unauthorizedReported = false
}

/**
 * 解析 429 的 Retry-After：只接受非负整数秒（裁决 D2 冻结）。
 * 小数、负数、HTTP-date、空值一律返回 null —— 宁可没有倒计时，也不猜一个数字。
 * @param {string|null|undefined} raw 响应头原文
 * @returns {number|null} 秒数
 */
export function parseRetryAfterSeconds(raw) {
  if (raw === null || raw === undefined) return null
  const text = String(raw).trim()
  if (!/^\d+$/.test(text)) return null
  return Number(text)
}

/**
 * 读取可读 Cookie。jsdom 与浏览器都用 document.cookie，格式一致。
 * @param {string} name Cookie 名
 * @returns {string|null} 值；不存在返回 null
 */
function readCookie(name) {
  if (typeof document === 'undefined') return null
  const pattern = new RegExp(`(?:^|;\\s*)${name}=([^;]*)`)
  const matched = document.cookie.match(pattern)
  return matched ? decodeURIComponent(matched[1]) : null
}

/**
 * 拼接请求 URL：路径 + 可选查询串，前缀固定 API_BASE。
 * @param {string} path 以 `/` 开头的端点路径
 * @param {Record<string, unknown>|undefined} query 查询参数，null/undefined 项被丢弃
 */
function buildUrl(path, query) {
  const normalized = path.startsWith('/') ? path : `/${path}`
  const search = new URLSearchParams()
  if (query) {
    for (const [key, value] of Object.entries(query)) {
      if (value !== undefined && value !== null) search.set(key, String(value))
    }
  }
  const queryString = search.toString()
  return `${API_BASE}${normalized}${queryString ? `?${queryString}` : ''}`
}

/**
 * 解析响应体：204 已在上游返回；空 body 返回 null，坏 JSON 也返回 null（错误路径不因解析再炸）。
 * @param {Response} response
 * @returns {Promise<unknown>} 解析结果
 */
async function parseBody(response) {
  const text = await response.text()
  if (!text) return null
  try {
    return JSON.parse(text)
  } catch {
    return null
  }
}

/**
 * 把非 2xx 响应转成 ApiError：只消费 `{error:{code,message,details}}` 信封。
 * @param {Response} response
 * @returns {Promise<ApiError>}
 */
async function toApiError(response) {
  const envelope = await parseBody(response).catch(() => null)
  const error = envelope && typeof envelope === 'object' ? envelope.error : null
  return new ApiError(response.status, {
    code: error?.code ?? null,
    message: error?.message ?? null,
    details: error?.details ?? null,
    retryAfterSeconds:
      response.status === 429 ? parseRetryAfterSeconds(response.headers?.get?.('Retry-After')) : null,
  })
}

/**
 * 身份失效类 401 才通知外壳：`invalid_credentials` 属于表单错误，必须留在登录/改密表单；
 * 403 保留主体，也不在此处理（裁决 D2、D4）。
 * @param {ApiError} error
 */
function notifySessionExpired(error) {
  if (error.status !== 401 || error.code === 'invalid_credentials') return
  if (unauthorizedReported) return
  unauthorizedReported = true
  if (unauthorizedHandler) unauthorizedHandler(error)
}

/**
 * 发起一次 API 请求。
 * @param {string} method HTTP 方法（大小写不敏感）
 * @param {string} path 端点路径，如 `/auth/login`
 * @param {{body?: unknown, query?: Record<string, unknown>}} [options] JSON 请求体与查询参数
 * @returns {Promise<unknown>} 解析后的响应体；204 返回 null
 * @throws {ApiError} 非 2xx
 */
export async function request(method, path, options = {}) {
  const upperMethod = String(method).toUpperCase()
  const headers = {}
  let payload

  if (options.body !== undefined && options.body !== null) {
    headers['Content-Type'] = 'application/json'
    payload = JSON.stringify(options.body)
  }

  if (!READ_METHODS.has(upperMethod)) {
    const token = readCookie(CSRF_COOKIE)
    // 缺 token 仍发请求，由后端按 12f 契约回 403；前端不伪造 token、不自造错误
    if (token) headers[CSRF_HEADER] = token
  }

  const response = await fetch(buildUrl(path, options.query), {
    method: upperMethod,
    credentials: 'include',
    headers,
    body: payload,
  })

  // 204 无 body：绝不能调用 text()/json()，否则会在空流上报错
  if (response.status === 204) {
    unauthorizedReported = false
    return null
  }

  if (!response.ok) {
    const error = await toApiError(response)
    notifySessionExpired(error)
    throw error
  }

  // 有成功响应说明会话可用，复位闸门（例如刚重新登录）
  unauthorizedReported = false
  return parseBody(response)
}

/** 便捷方法集：领域文件只关心端点与请求体。 */
export const http = {
  /**
   * @param {string} path 端点路径
   * @param {{query?: Record<string, unknown>}} [options]
   */
  get(path, options = {}) {
    return request('GET', path, options)
  },
  /**
   * @param {string} path 端点路径
   * @param {unknown} [body] JSON 请求体
   * @param {{query?: Record<string, unknown>}} [options]
   */
  post(path, body, options = {}) {
    return request('POST', path, { ...options, body })
  },
  /**
   * @param {string} path 端点路径
   * @param {unknown} [body] JSON 请求体
   * @param {{query?: Record<string, unknown>}} [options]
   */
  patch(path, body, options = {}) {
    return request('PATCH', path, { ...options, body })
  },
  /**
   * 13b 草稿保存用；协议与 post/patch 完全一致。
   * @param {string} path 端点路径
   * @param {unknown} [body] JSON 请求体
   * @param {{query?: Record<string, unknown>}} [options]
   */
  put(path, body, options = {}) {
    return request('PUT', path, { ...options, body })
  },
  /**
   * 13b 会话删除用；DELETE 也允许带 body（后端按 `expected_revision` 校验）。
   * @param {string} path 端点路径
   * @param {unknown} [body] JSON 请求体
   * @param {{query?: Record<string, unknown>}} [options]
   */
  delete(path, body, options = {}) {
    return request('DELETE', path, { ...options, body })
  },
}
