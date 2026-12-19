import { defineStore } from 'pinia'

import * as creativeApi from '../api/creative.js'

/**
 * 13b 窄会话 store（裁决 D8/§10）：只放跨页的会话索引 —— 列表、列表 cursor、当前会话 id。
 * 为什么这么窄：消息页、方向候选、编辑缓冲、pending 建议、勾选、保存与 409 状态互相有锁，
 * 塞进 store 会互相耦合且难以清理；它们全部留在创作视图与三个业务组件里。
 * 本 store 不持有正文、不写 localStorage，也不启动任何 timer。
 */

/**
 * 归一化会话条目：只保留索引需要的三个字段，缺字段填 null 不填 0。
 * @param {unknown} raw 后端会话对象
 * @returns {{id: unknown, title: string|null, revision: number|null}|null}
 */
function normalizeSession(raw) {
  if (!raw || typeof raw !== 'object') return null
  return {
    id: raw.id ?? null,
    title: raw.title ?? null,
    revision: raw.revision ?? null,
  }
}

/**
 * 归一化分页响应：兼容裸对象与 `{session:{...}}` 之外的常见包法，缺字段不猜。
 * @param {unknown} payload 列表响应体
 * @returns {{items: Array, nextCursor: string|null}}
 */
function normalizePage(payload) {
  const raw = payload && typeof payload === 'object' ? payload : {}
  const items = Array.isArray(raw.items) ? raw.items.map(normalizeSession).filter(Boolean) : []
  return { items, nextCursor: raw.next_cursor ?? null }
}

export const useSessionsStore = defineStore('sessions', {
  state: () => ({
    items: [],
    nextCursor: null,
    activeSessionId: null,
  }),
  getters: {
    /** 当前会话条目；未选中或已被删除时为 null。 */
    activeSession: (state) => state.items.find((item) => item.id === state.activeSessionId) ?? null,
  },
  actions: {
    /** 清空索引（切身份/登出时由编排者调用）。 */
    reset() {
      this.items = []
      this.nextCursor = null
      this.activeSessionId = null
    },
    /**
     * 设置当前会话。
     * @param {unknown} sessionId 会话 id；null 表示取消选中
     */
    setActive(sessionId) {
      this.activeSessionId = sessionId ?? null
    },
    /**
     * 建索引后按 id 去重合并（cursor 分页可能出现重复条目）。
     * @param {Array} incoming 新一页条目
     */
    mergeItems(incoming) {
      const seen = new Set(this.items.map((item) => item.id))
      for (const item of incoming) {
        if (seen.has(item.id)) continue
        seen.add(item.id)
        this.items.push(item)
      }
    },
    /** 加载第一页（替换现有索引）。 */
    async loadFirstPage() {
      const page = normalizePage(await creativeApi.listSessions())
      this.items = page.items
      this.nextCursor = page.nextCursor
    },
    /** 以当前 cursor 加载更早/更多一页并追加去重；没有 cursor 时不发请求。 */
    async loadMore() {
      if (this.nextCursor === null) return
      const page = normalizePage(await creativeApi.listSessions({ cursor: this.nextCursor }))
      this.mergeItems(page.items)
      this.nextCursor = page.nextCursor
    },
    /**
     * 新建会话：成功后才改索引并把新会话设为当前。
     * @param {string} title 会话标题
     * @returns {Promise<object|null>} 归一化后的新会话条目
     */
    async createSession(title) {
      const payload = await creativeApi.createSession(title)
      const session = normalizeSession(payload?.session ?? payload)
      if (!session || session.id === null) return null
      this.items = [session, ...this.items.filter((item) => item.id !== session.id)]
      this.activeSessionId = session.id
      return session
    },
    /**
     * 行内改名：PATCH 带 expected_revision，成功后才替换本地条目。
     * @param {number|string} sessionId 会话 id
     * @param {{title: string, expectedRevision: number}} payload
     * @returns {Promise<object|null>} 更新后的条目
     */
    async renameSession(sessionId, { title, expectedRevision }) {
      const payload = await creativeApi.renameSession(sessionId, { title, expectedRevision })
      const patch = normalizeSession(payload?.session ?? payload)
      const index = this.items.findIndex((item) => item.id === sessionId)
      if (index === -1) return null
      const current = this.items[index]
      // 后端未回版本号时保留原值，绝不猜一个 +1（猜错会让下次 PATCH 直接 409）
      this.items.splice(index, 1, {
        id: current.id,
        title: patch.title ?? title,
        revision: patch.revision ?? current.revision,
      })
      return this.items[index]
    },
    /**
     * 行内二次确认后删除：DELETE 带 expected_revision，成功后才移除本地条目。
     * @param {number|string} sessionId 会话 id
     * @param {number} expectedRevision 期望版本号
     */
    async removeSession(sessionId, expectedRevision) {
      await creativeApi.removeSession(sessionId, { expectedRevision })
      this.items = this.items.filter((item) => item.id !== sessionId)
      if (this.activeSessionId === sessionId) this.activeSessionId = null
    },
  },
})
