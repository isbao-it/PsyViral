import { defineStore } from 'pinia'

import * as guestApi from '../api/guest.js'
import * as usageApi from '../api/usage.js'

/**
 * 额度 store：只承载跨页的额度与用量（裁决 D3）。
 * 表单、弹窗页签、搜索词等一次性 UI 状态一律留组件内，禁止塞进这里。
 */

/** 游客额度契约字段（裁决 D3 逐字）：多余字段不进 store。 */
const GUEST_QUOTA_FIELDS = ['limit', 'used', 'reserved', 'remaining', 'registration_required']

/**
 * 用量字段 -> 中文标签。后端字段名未在前端冻结，未知键直接显示原名，
 * 不猜、不补 0 —— 缺数据就显示空，绝不伪造用量与成本。
 */
const USAGE_LABELS = {
  used: '已用',
  limit: '总额度',
  remaining: '剩余',
  reserved: '预占',
  cost: '成本',
  total_cost: '累计成本',
  generated_count: '生成次数',
}

/**
 * 归一化后端游客额度响应：兼容裸对象与 `{quota:{...}}` 两种包法，
 * 缺字段填 null 不填 0（0 会被误读成“真的用完了”）。
 * @param {unknown} payload 响应体
 * @returns {Record<string, unknown>|null}
 */
export function normalizeGuestQuota(payload) {
  const raw =
    payload && typeof payload === 'object' && payload.quota ? payload.quota : payload
  if (!raw || typeof raw !== 'object') return null
  const normalized = {}
  for (const field of GUEST_QUOTA_FIELDS) {
    normalized[field] = raw[field] ?? null
  }
  return normalized
}

/** 把任意值渲染成一行文本：对象转 JSON，其余转字符串。 */
function formatUsageValue(value) {
  if (value === null || value === undefined) return '—'
  if (typeof value === 'object') return JSON.stringify(value)
  return String(value)
}

export const useQuotaStore = defineStore('quota', {
  state: () => ({
    guestQuota: null,
    usage: null,
    retryUntil: null,
  }),
  getters: {
    /** 游客剩余次数；非游客或未加载时为 null（不冒充 0）。 */
    remaining: (state) => state.guestQuota?.remaining ?? null,
    /**
     * 距离可重试的剩余秒数（派生，不持有 timer）。
     * 组件用本地 tick 触发重算，HTTP 层绝不启动定时器（裁决 D2/D3）。
     */
    retrySecondsLeft: (state) => {
      if (!state.retryUntil) return 0
      return Math.max(0, Math.ceil((state.retryUntil - Date.now()) / 1000))
    },
    /** 用量明细行：顶栏与“我的”共用同一份派生，避免两处各写一套字段名。 */
    usageRows: (state) =>
      Object.entries(state.usage ?? {}).map(([key, value]) => ({
        key,
        label: USAGE_LABELS[key] ?? key,
        value: formatUsageValue(value),
      })),
  },
  actions: {
    /**
     * 写入游客额度（bootstrap 响应或 quota 响应）。
     * @param {unknown} payload 响应体
     */
    setGuestQuota(payload) {
      this.guestQuota = normalizeGuestQuota(payload)
    },
    /** 主动拉取游客额度；失败由调用方决定如何降级。 */
    async loadGuestQuota() {
      this.setGuestQuota(await guestApi.quota())
    },
    /** 拉取当前账号用量与成本；原样保存后端字段。 */
    async loadUsage() {
      this.usage = (await usageApi.me()) ?? null
    },
    /**
     * 记录 429 的可重试截止时间。
     * @param {number} seconds 后端 Retry-After（非负整数秒，已在 HTTP 层校验）
     */
    recordRetryAfter(seconds) {
      this.retryUntil = Date.now() + Number(seconds) * 1000
    },
  },
})
