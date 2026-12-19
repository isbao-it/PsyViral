import { http } from './http.js'

/**
 * 13b 创作/会话端点的字段级映射（裁决 §10、模块文档 §5）。
 * 职责边界：只把前端 camelCase 参数翻译成后端冻结的 snake_case 请求体，
 * 不改字段名、不拼业务文案、不做重试；协议（base URL/CSRF/错误信封）全部由 `http.js` 负责。
 * 组件不得直接 fetch，一律经这里；本模块禁止 import store/router。
 */

/**
 * 新建会话。
 * @param {string} title 会话标题（POST body 恰为 `{title}`）
 */
export function createSession(title) {
  return http.post('/sessions', { title })
}

/**
 * 会话列表分页。
 * @param {{cursor?: string|null}} [options] 上一页返回的 cursor；首页不传
 */
export function listSessions({ cursor } = {}) {
  const query = {}
  if (cursor !== undefined && cursor !== null) query.cursor = cursor
  return http.get('/sessions', { query })
}

/** 会话详情：`script.id/current_version_id/last_ai_version_id/content` 是当前稿唯一来源。 */
export function getSession(sessionId) {
  return http.get(`/sessions/${sessionId}`)
}

/**
 * 会话改名（乐观锁）。
 * @param {number|string} sessionId 会话 id
 * @param {{title: string, expectedRevision: number}} payload 新标题与期望版本号
 */
export function renameSession(sessionId, { title, expectedRevision }) {
  return http.patch(`/sessions/${sessionId}`, { title, expected_revision: expectedRevision })
}

/**
 * 会话删除（乐观锁）。
 * @param {number|string} sessionId 会话 id
 * @param {{expectedRevision: number}} payload 期望版本号
 */
export function removeSession(sessionId, { expectedRevision }) {
  return http.delete(`/sessions/${sessionId}`, { expected_revision: expectedRevision })
}

/**
 * 拉取方向候选与提案（创作链路第一步）。
 * @param {number|string} sessionId 会话 id
 * @param {{userDirection: string, categoryId?: number, editorVersionId?: number}} payload
 * 仅 `user_direction` 必填；可选项无值时整个键不出现（后端按字段存在性判分支）
 */
export function fetchTrends(sessionId, { userDirection, categoryId, editorVersionId }) {
  const body = { user_direction: userDirection }
  if (categoryId !== undefined && categoryId !== null) body.category_id = categoryId
  if (editorVersionId !== undefined && editorVersionId !== null) body.editor_version_id = editorVersionId
  return http.post(`/sessions/${sessionId}/trends`, body)
}

/**
 * 确认方向（硬闸门）：只有响应里的 `selected_scoring_run_id` 能解锁共创消息。
 * @param {number|string} sessionId 会话 id
 * @param {{proposalId: number, expectedVersionId: number, categoryId: number, userDirection: string}} payload
 */
export function confirmDirection(sessionId, { proposalId, expectedVersionId, categoryId, userDirection }) {
  return http.post(`/sessions/${sessionId}/direction/confirm`, {
    proposal_id: proposalId,
    expected_version_id: expectedVersionId,
    category_id: categoryId,
    user_direction: userDirection,
  })
}

/**
 * 发一条共创消息（同步返回整轮结果）。
 * @param {number|string} sessionId 会话 id
 * @param {{message: string, scriptId: number, editorVersionId: number, scoringRunId: number}} payload
 * body 冻结为恰好四个字段，不得增删名字
 */
export function sendMessage(sessionId, { message, scriptId, editorVersionId, scoringRunId }) {
  return http.post(`/sessions/${sessionId}/messages`, {
    message,
    script_id: scriptId,
    editor_version_id: editorVersionId,
    scoring_run_id: scoringRunId,
  })
}

/**
 * 消息分页：首页取最新，用返回的 `next_cursor` 继续取更早页。
 * @param {number|string} sessionId 会话 id
 * @param {{cursor?: string|null}} [options]
 */
export function listMessages(sessionId, { cursor } = {}) {
  const query = {}
  if (cursor !== undefined && cursor !== null) query.cursor = cursor
  return http.get(`/sessions/${sessionId}/messages`, { query })
}

/**
 * 保存草稿全文（版本追加；冲突 409）。
 * @param {number|string} scriptId 剧本 id
 * @param {{expectedVersionId: number, content: string}} payload
 */
export function saveDraft(scriptId, { expectedVersionId, content }) {
  return http.put(`/scripts/${scriptId}/draft`, { expected_version_id: expectedVersionId, content })
}

/**
 * 提案决策：只有二值 ACCEPT/REJECT；部分采纳走前端摘取，绝不经过这里。
 * @param {number|string} scriptId 剧本 id
 * @param {number|string} proposalId 提案 id
 * @param {{decision: 'ACCEPT'|'REJECT', expectedVersionId: number}} payload
 */
export function decideProposal(scriptId, proposalId, { decision, expectedVersionId }) {
  return http.post(`/scripts/${scriptId}/proposals/${proposalId}/decision`, {
    decision,
    expected_version_id: expectedVersionId,
  })
}
