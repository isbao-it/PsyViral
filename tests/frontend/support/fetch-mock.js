import { vi } from 'vitest'

/**
 * 测试支撑：确定性 fetch 假件。
 * 全部 HTTP 行为都在 jsdom 内用假 Response 驱动，禁止真实联网请求（测试卡 §1）。
 */

/**
 * 构造只实现 http.js 真正用到字段的假 Response。
 * @param {number} status HTTP 状态码
 * @param {unknown} body JSON 响应体；undefined 表示无 body
 * @param {Record<string,string>} headers 响应头（键名大小写不敏感）
 */
export function jsonResponse(status, body, headers = {}) {
  const headerMap = new Map(Object.entries(headers).map(([key, value]) => [key.toLowerCase(), value]))
  return {
    status,
    ok: status >= 200 && status < 300,
    headers: { get: (name) => headerMap.get(String(name).toLowerCase()) ?? null },
    text: async () => (body === undefined ? '' : JSON.stringify(body)),
    json: async () => body,
  }
}

/**
 * 安装 fetch 假件并记录每次调用，供断言 URL/方法/头/凭证模式/请求体。
 * @param {(url: string, init: object) => object|Promise<object>} handler 按请求返回假 Response
 * @returns {{mock: import('vitest').Mock, calls: Array<object>}}
 */
export function installFetchMock(handler) {
  const calls = []
  const mock = vi.fn(async (url, init = {}) => {
    calls.push({
      url: String(url),
      method: String(init.method ?? 'GET').toUpperCase(),
      headers: init.headers ?? {},
      credentials: init.credentials ?? null,
      body: init.body === undefined ? null : JSON.parse(init.body),
    })
    return handler(String(url), init)
  })
  vi.stubGlobal('fetch', mock)
  return { mock, calls }
}

/** 卸载 fetch 假件（每个用例后调用，避免跨用例污染）。 */
export function uninstallFetchMock() {
  vi.unstubAllGlobals()
}

/** 写入可读的 csrf_token Cookie（后端契约 HttpOnly=false，见 12f §4）。 */
export function setCsrfCookie(value) {
  document.cookie = `csrf_token=${value}; path=/`
}

/** 清空全部 Cookie，避免用例间串味。 */
export function clearCookies() {
  for (const pair of document.cookie.split(';')) {
    const name = pair.split('=')[0].trim()
    if (name) {
      document.cookie = `${name}=; path=/; expires=Thu, 01 Jan 1970 00:00:00 GMT`
    }
  }
}
