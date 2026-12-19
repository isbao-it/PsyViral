import { defineStore } from 'pinia'

import * as authApi from '../api/auth.js'
import * as guestApi from '../api/guest.js'
import { ApiError } from '../api/http.js'
import { useQuotaStore } from './quota.js'

/**
 * 认证 store：只承载跨页主体（phase/user/restored）与身份动作（裁决 D3）。
 * 表单、弹窗页签、搜索词、创作草稿一律留组件内；13a 不建创作会话 store。
 */

/** me 契约字段（裁决 D3 逐字）：后端多返回的字段一律丢弃，避免内部实现细节泄漏到上层。 */
const USER_FIELDS = ['id', 'email', 'role', 'quota_enabled', 'quota_policy_key']

/**
 * 新密码策略：8～128 个 Unicode code point，无复杂度要求（裁决 §4）。
 * 为什么用 Array.from 而不是 value.length：emoji 等增补平面字符的 length 是 2，
 * 用 length 会把 4 个 emoji 误判成“够长”，与后端按码点的校验口径不一致。
 * @param {unknown} value 新密码明文
 * @returns {boolean} 是否合规
 */
export function isValidNewPassword(value) {
  const length = Array.from(String(value ?? '')).length
  return length >= 8 && length <= 128
}

/**
 * 邮箱格式校验：注册与登录表单提交前共用同一份实现（若各自写一份必然漂移）。
 * 为什么需要它：`type="email"` 与卡04 冻结的后端 `_normalize_email` 都只校验
 * 「ASCII + 恰好一个 @ + 两侧非空」，`a@qq` 这类不完整地址会一路发到后端，
 * 用户只能拿到通用错误。这里只做体验层拦截——**后端契约仍宽松，未收紧**。
 * 规则（全部满足才算合规）：整体可见 ASCII、无空白、总长 ≤254（RFC 5321 上限）、
 * 恰好一个 @、local 非空且不以 . 开头/结尾、domain 至少一个 . 且不以 . 或 - 开头/结尾、
 * 禁连续点、顶级后缀 ≥2 个字母。
 * @param {unknown} value 邮箱原文
 * @returns {boolean} 是否通过
 */
export function isValidEmail(value) {
  const text = String(value ?? '')
  // 1. 长度与字符集：\x21-\x7e 是可见 ASCII，一次性排除空白、非 ASCII 与控制字符
  if (text.length === 0 || text.length > 254) return false
  if (!/^[\x21-\x7e]+$/.test(text)) return false
  // 2. 恰好一个 @（用 indexOf/lastIndexOf 比对，避免正则转义噪音）
  const at = text.indexOf('@')
  if (at === -1 || at !== text.lastIndexOf('@')) return false
  const local = text.slice(0, at)
  const domain = text.slice(at + 1)
  // 3. local 非空且点只能在中间（连续点由第 5 步统一拦掉）
  if (!local || local.startsWith('.') || local.endsWith('.')) return false
  // 4. domain 至少一个点，且首尾不能是 . 或 -
  if (!domain.includes('.')) return false
  if (domain.startsWith('.') || domain.startsWith('-')) return false
  if (domain.endsWith('.') || domain.endsWith('-')) return false
  // 5. 任意位置禁止连续点（local 与 domain 都适用）
  if (text.includes('..')) return false
  // 6. 顶级后缀至少 2 个字母：`a@qq.c` 就是被这条挡住的
  const tld = domain.slice(domain.lastIndexOf('.') + 1)
  return /^[A-Za-z]{2,}$/.test(tld)
}

/**
 * 归一化 me/login 响应，只保留契约字段；缺字段填 null 不填 0。
 * @param {unknown} payload 响应体
 * @returns {Record<string, unknown>|null}
 */
function normalizeUser(payload) {
  if (!payload || typeof payload !== 'object') return null
  const user = {}
  for (const field of USER_FIELDS) {
    user[field] = payload[field] ?? null
  }
  return user
}

/**
 * 统一处理认证类请求：429 把截止时间写进 quota store（HTTP 层不启动 timer，裁决 D2），
 * 其它错误原样抛出，由调用方决定文案与落点。
 * @template T
 * @param {ReturnType<typeof useQuotaStore>} quota 额度 store
 * @param {() => Promise<T>} loader 真正发请求的函数
 * @returns {Promise<T>}
 */
async function runIdentityRequest(quota, loader) {
  try {
    return await loader()
  } catch (error) {
    if (error instanceof ApiError && error.status === 429 && error.retryAfterSeconds !== null) {
      quota.recordRetryAfter(error.retryAfterSeconds)
    }
    throw error
  }
}

export const useAuthStore = defineStore('auth', {
  state: () => ({
    /** unknown=尚未确认；anonymous=无任何凭证；guest/user/admin=已确认身份 */
    phase: 'unknown',
    user: null,
    /** 是否已完成一次身份恢复；外壳据此决定渲染与弹窗时机 */
    restored: false,
  }),
  getters: {
    isAuthenticated: (state) => state.phase === 'user' || state.phase === 'admin',
    isUser: (state) => state.phase === 'user',
    isAdmin: (state) => state.phase === 'admin',
    isGuest: (state) => state.phase === 'guest',
    isAnonymous: (state) => state.phase === 'anonymous',
  },
  actions: {
    /**
     * 写入已确认主体：phase 由 role 推导，避免两处各写一份角色判断。
     * @param {unknown} payload me/login/register 响应体；空值表示未登录
     */
    applyUser(payload) {
      const user = normalizeUser(payload)
      this.user = user
      if (!user) {
        this.phase = 'anonymous'
        return
      }
      this.phase = user.role === 'admin' ? 'admin' : 'user'
      this.restored = true
    },
    /**
     * 首次身份恢复：GET /auth/me -> 401 才继续探游客额度（模块文档 §5）。
     * 顺序不能反：先 me 后 guest/quota，否则刷新会被误判成游客。
     * 绝不在这里静默 bootstrap —— 那会绕过“先弹窗、明确选择”的裁决 D5。
     */
    async restore() {
      const quota = useQuotaStore()
      try {
        this.applyUser(await authApi.me())
      } catch (error) {
        if (error instanceof ApiError && error.status === 401) {
          try {
            await quota.loadGuestQuota()
            this.user = null
            this.phase = 'guest'
          } catch {
            this.user = null
            this.phase = 'anonymous'
          }
        } else {
          // 网络故障或 403：不假装任何身份（403 不等于未登录，不得当成 401 处理）
          this.user = null
          this.phase = 'unknown'
        }
      } finally {
        this.restored = true
      }
    },
    /**
     * 账号登录；成功后按角色进入 USER/ADMIN。
     * @param {{email: string, password: string}} credentials
     */
    async login(credentials) {
      const quota = useQuotaStore()
      this.applyUser(await runIdentityRequest(quota, () => authApi.login(credentials)))
    },
    /**
     * 注册并自动进入 USER。
     * @param {{email: string, password: string}} credentials
     */
    async register(credentials) {
      const quota = useQuotaStore()
      this.applyUser(await runIdentityRequest(quota, () => authApi.register(credentials)))
    },
    /**
     * 游客 bootstrap：只有用户明确选择游客入口后才调用（裁决 D5）。
     * 成功后 phase 才是 guest；失败时保持原 phase，由调用方留在弹窗提示。
     */
    async bootstrapGuest() {
      const quota = useQuotaStore()
      const payload = await runIdentityRequest(quota, () => guestApi.bootstrap())
      quota.setGuestQuota(payload)
      this.user = null
      this.phase = 'guest'
      this.restored = true
    },
    /** 身份失效：清主体回匿名（由 main.js 装配的 401 回调调用）。 */
    invalidate() {
      this.user = null
      this.phase = 'anonymous'
      this.restored = true
    },
    /** 登出：后端 204 删除 Cookie；无论后端是否可达都回到未登录态，本地不留假主体。 */
    async logout() {
      try {
        await authApi.logout()
      } finally {
        this.invalidate()
      }
    },
    /**
     * 自助改密。错误语义：401 `invalid_credentials`（旧密错）、422 `invalid_auth_request`（策略）、
     * 429（限速）都在调用方的表单里提示，不触发全局跳转。
     * @param {{currentPassword: string, newPassword: string}} payload
     */
    async changePassword({ currentPassword, newPassword }) {
      const quota = useQuotaStore()
      return runIdentityRequest(quota, () =>
        authApi.changePassword({ currentPassword, newPassword }),
      )
    },
  },
})
