<script setup>
import { computed, ref, watch } from 'vue'

/**
 * 共创对话面板（裁决 D2/D6）：消息时间线、同步等待态、失败重试与每轮依据卡。
 * 组件只收 props/发 emits，不请求网络；消息排序/分页/发送失败保留都由 CreateView 编排。
 *
 * @property {Array} messages 已归一化的消息，按 sequence 升序
 * @property {boolean} sending 生成请求进行中（输入禁用 + spinner + “AI 正在写…”）
 * @property {string} sendError 发送失败或限流提示
 * @property {number} retrySeconds 429 倒计时剩余秒数（>0 时只恢复按钮，不自动重发）
 * @property {boolean} hasMore 还有更早一页
 * @property {boolean} loadingEarlier 更早一页请求中
 * @property {boolean} canSend 是否允许发送（方向已确认且无脏稿/无锁）
 * @property {string} lockedReason 不能发送的原因文案（空串表示没有额外说明）
 * @property {boolean} generationLocked 额度耗尽后锁生成
 * @property {boolean} canRetry 是否展示“重试”（保留原始四字段请求体时才为真）
 * @emits send 发送一条消息（携带输入原文）
 * @emits retry 用原请求重试
 * @emits load-earlier 以 next_cursor 加载更早一页
 */
const props = defineProps({
  messages: { type: Array, default: () => [] },
  sending: { type: Boolean, default: false },
  sendError: { type: String, default: '' },
  retrySeconds: { type: Number, default: 0 },
  hasMore: { type: Boolean, default: false },
  loadingEarlier: { type: Boolean, default: false },
  canSend: { type: Boolean, default: false },
  lockedReason: { type: String, default: '' },
  generationLocked: { type: Boolean, default: false },
  canRetry: { type: Boolean, default: false },
})

const emit = defineEmits(['send', 'retry', 'load-earlier'])

/** 心理词已知分数字段：只按存在性显示，缺就不显示（绝不补 0，裁决 §8）。 */
const SCORE_KEYS = ['score', 'total_score', 'C', 'H', 'R', 'explanation']

/** 心理词标题别名顺序（裁决 §8 逐字）。 */
const TITLE_KEYS = ['term', 'name', 'label', 'id']

const text = ref('')
const expanded = ref([])
const listEl = ref(null)
/** 上翻前记录的视口锚点；只在“加载更早”后恢复，追加新消息不动视口。 */
const pendingAnchor = ref(null)

/** 非空对象/数组/字符串才算“检测到你的改动”（空值不造提示）。 */
function hasEdits(message) {
  const value = message.turn?.detected_user_edits
  if (value === null || value === undefined) return false
  if (typeof value === 'string') return value.trim().length > 0
  if (Array.isArray(value)) return value.length > 0
  if (typeof value === 'object') return Object.keys(value).length > 0
  return Boolean(value)
}

/** 优先显示 `summary` 的标量项；没有 summary 时退回原始文本。 */
function editSummary(message) {
  const value = message.turn?.detected_user_edits
  if (typeof value === 'string') return value
  if (value && typeof value === 'object' && typeof value.summary === 'string' && value.summary.trim()) {
    return value.summary
  }
  return '已收到改动说明'
}

/** 有心理词或证据才挂依据卡，空数组不放假折叠面板。 */
function hasBasis(message) {
  const turn = message.turn
  if (!turn) return false
  const psychology = Array.isArray(turn.selected_psychology) ? turn.selected_psychology.length : 0
  const evidence = Array.isArray(turn.evidence_case_ids) ? turn.evidence_case_ids.length : 0
  return psychology > 0 || evidence > 0
}

/**
 * 归一化单个心理词：字符串直接显示；异常值写“字段不可识别”而不崩页。
 * @param {unknown} raw 原始项
 * @param {number} index 序号
 */
function buildPsychology(raw, index) {
  if (typeof raw === 'string' && raw.trim()) return { title: raw, scores: [], extras: [] }
  if (!raw || typeof raw !== 'object') return { title: '字段不可识别', scores: [], extras: [] }
  const titleKey = TITLE_KEYS.find((key) => {
    const value = raw[key]
    return typeof value === 'string' ? value.trim().length > 0 : typeof value === 'number' && Number.isFinite(value)
  })
  const titleValue = titleKey === undefined ? `心理词 ${index + 1}` : String(raw[titleKey])
  const scores = SCORE_KEYS.filter((key) => raw[key] !== undefined && raw[key] !== null).map((key) => ({
    key,
    value: String(raw[key]),
  }))
  const extras = Object.entries(raw)
    .filter(([key, value]) => !TITLE_KEYS.includes(key) && !SCORE_KEYS.includes(key) && (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean'))
    .map(([key, value]) => ({ key, value: String(value) }))
  return { title: titleValue, scores, extras }
}

/** 依据卡用的心理词列表（按到达顺序，不排序）。 */
function psychologyOf(message) {
  const list = message.turn?.selected_psychology
  return Array.isArray(list) ? list.map(buildPsychology) : []
}

/** 证据 id 列表：只列真实返回的 id，不伪造标题/摘要，也不追加详情请求。 */
function evidenceOf(message) {
  const list = message.turn?.evidence_case_ids
  return Array.isArray(list) ? list.filter((id) => id !== null && id !== undefined) : []
}

function isExpanded(message) {
  return expanded.value.includes(message.key)
}

function toggleBasis(message) {
  expanded.value = isExpanded(message)
    ? expanded.value.filter((key) => key !== message.key)
    : [...expanded.value, message.key]
}

/** 复制证据 id：只复制真实 id，失败静默（无剪贴板权限不影响创作）。 */
async function copyEvidence(id) {
  try {
    await navigator?.clipboard?.writeText?.(String(id))
  } catch {
    // 剪贴板不可用（http/权限）时用户仍可手动选中复制
  }
}

function submit() {
  if (!props.canSend || props.sending || props.retrySeconds > 0) return
  const value = text.value.trim()
  if (!value) return
  emit('send', value)
}

function onMessageKeydown(event) {
  if (event.isComposing || event.keyCode === 229 || event.shiftKey) return
  event.preventDefault()
  submit()
}

/** 点击“加载更早”前先记录锚点，父组件前插完成后由 watch 恢复。 */
function requestEarlier() {
  const el = listEl.value
  pendingAnchor.value = { top: el ? el.scrollTop : 0, height: el ? el.scrollHeight : 0 }
  emit('load-earlier')
}

// flush: 'post' —— 必须等 DOM 前插完成后再算高度差，否则锚点会算错
watch(
  () => props.messages.length,
  () => {
    if (!pendingAnchor.value) return
    const el = listEl.value
    if (el) el.scrollTop = pendingAnchor.value.top + (el.scrollHeight - pendingAnchor.value.height)
    pendingAnchor.value = null
  },
  { flush: 'post' },
)

// 成功发送后才清空输入；失败/限流时保留原文，用户可直接重试
watch(
  () => props.sending,
  (now, before) => {
    if (before && !now && !props.sendError && !props.generationLocked && props.retrySeconds === 0) {
      text.value = ''
    }
  },
)
</script>

<template>
  <section class="conversation" data-test="conversation">
    <div ref="listEl" class="message-list" data-test="message-list">
      <div v-if="hasMore" class="earlier">
        <button type="button" class="btn btn-small" data-test="load-earlier" :disabled="loadingEarlier" @click="requestEarlier">
          {{ loadingEarlier ? '加载中…' : '加载更早' }}
        </button>
      </div>
      <p v-if="!messages.length" class="empty" data-test="message-empty">还没有消息，先描述方向并确认，再开始共创。</p>
      <ul class="messages">
        <li v-for="message in messages" :key="message.key" class="message" data-test="message" :data-role="message.role">
          <div v-if="message.local" class="bubble bubble-user" data-test="message-local">
            <span>{{ message.content }}</span>
            <span v-if="message.sending" class="state" data-test="message-sending">发送中</span>
            <template v-else-if="message.failed">
              <span class="state state-bad" data-test="message-failed">发送失败</span>
              <button v-if="canRetry" type="button" class="btn btn-small" data-test="message-retry" @click="emit('retry')">
                重试
              </button>
            </template>
          </div>

          <div v-else-if="message.role === 'ASSISTANT'" class="bubble bubble-ai" data-test="message-assistant">
            <p class="content">{{ message.content }}</p>
            <p v-if="hasEdits(message)" class="edit-hint" data-test="edit-detected">
              检测到你的改动：{{ editSummary(message) }}
            </p>
            <p v-if="message.turn?.replayed" class="replayed" data-test="replayed-marker">已恢复同一轮结果</p>
            <div v-if="hasBasis(message)" class="basis">
              <button
                type="button"
                class="btn btn-small"
                data-test="basis-toggle"
                :aria-expanded="isExpanded(message)"
                @click="toggleBasis(message)"
              >
                本轮心理词 + 证据案例
              </button>
              <div v-if="isExpanded(message)" class="basis-card" data-test="basis-card">
                <p class="basis-title">本轮心理词</p>
                <p v-if="!psychologyOf(message).length" class="basis-empty">本轮未返回心理词</p>
                <ul class="psychology">
                  <li v-for="(item, index) in psychologyOf(message)" :key="index" data-test="psychology">
                    <span>{{ item.title }}</span>
                    <span v-for="score in item.scores" :key="score.key" class="score" data-test="psychology-score">
                      {{ score.key }} {{ score.value }}
                    </span>
                    <span v-for="extra in item.extras" :key="extra.key" class="extra">{{ extra.key }} {{ extra.value }}</span>
                  </li>
                </ul>
                <p class="basis-title">证据案例</p>
                <p v-if="!evidenceOf(message).length" class="basis-empty" data-test="evidence-empty">本轮未返回证据案例</p>
                <ul class="evidence">
                  <li v-for="id in evidenceOf(message)" :key="id" class="evidence-row">
                    <span data-test="evidence-id">{{ id }}</span>
                    <button type="button" class="btn btn-small" data-test="evidence-copy" @click="copyEvidence(id)">复制 ID</button>
                  </li>
                </ul>
              </div>
            </div>
          </div>

          <div v-else class="bubble bubble-user" data-test="message-user">{{ message.content }}</div>
        </li>
      </ul>
    </div>

    <div class="composer">
      <p v-if="generationLocked" class="lock" data-test="send-locked">
        体验额度已用完，登录或注册后继续
      </p>
      <p v-else-if="lockedReason" class="lock" data-test="send-locked">{{ lockedReason }}</p>
      <p v-if="retrySeconds > 0" class="lock" data-test="retry-countdown">
        请在 {{ retrySeconds }} 秒后重试
      </p>
      <p v-else-if="sendError" class="error-text" data-test="send-error">{{ sendError }}</p>
      <div v-if="sending" class="typing" data-test="ai-typing">
        <span class="spinner" aria-hidden="true"></span>
        AI 正在写…
      </div>

      <div class="message-input-wrap">
        <textarea
          v-model="text"
          id="message-input"
          class="message-input"
          data-test="message-input"
          rows="2"
          placeholder="说点什么"
          aria-label="共创消息输入"
          :disabled="!canSend || sending"
          @keydown.enter.exact="onMessageKeydown"
        ></textarea>
      </div>
      <button
        type="button"
        class="btn btn-primary"
        data-test="message-send"
        aria-label="发送"
        :disabled="!canSend || sending || retrySeconds > 0"
        @click="submit"
      >
        <svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">
          <path d="M5 12h13" />
          <path d="M13 6l6 6-6 6" />
        </svg>
      </button>
    </div>
  </section>
</template>

<style scoped>
.conversation {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  min-height: 0;
  flex: 1 1 auto;
  overflow: hidden;
}

.message-list {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  overflow-x: hidden;
}

.messages {
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.message {
  display: flex;
}

.bubble {
  border-radius: var(--radius-xl);
  padding: var(--space-2) var(--space-3);
  font-size: var(--font-13);
  max-width: 100%;
  overflow-wrap: anywhere;
}

.bubble-user {
  background: var(--color-msg-user);
  border: 1px solid var(--color-accent-line);
  margin-left: auto;
}

.bubble-ai {
  background: var(--color-msg-ai);
  border: 1px solid var(--color-line);
}

.state {
  font-size: var(--font-11);
  color: var(--color-muted);
  margin-left: var(--space-2);
}

.state-bad {
  color: var(--color-danger);
}

.edit-hint {
  margin-top: var(--space-2);
  font-size: var(--font-12);
  color: var(--color-status-pending);
}

.replayed {
  margin-top: var(--space-1);
  font-size: var(--font-12);
  color: var(--color-accent-strong);
}

.basis {
  margin-top: var(--space-2);
}

.basis-card {
  margin-top: var(--space-2);
  border: 1px solid var(--color-line);
  border-radius: var(--radius-lg);
  padding: var(--space-2) var(--space-3);
  background: var(--color-surface-center-card);
}

.basis-title {
  font-size: var(--font-12);
  font-weight: 600;
  color: var(--color-muted);
}

.basis-empty {
  font-size: var(--font-12);
  color: var(--color-muted);
}

.psychology,
.evidence {
  list-style: none;
  font-size: var(--font-12);
}

.psychology li,
.evidence-row {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  margin-bottom: var(--space-1);
}

.score,
.extra {
  color: var(--color-muted);
}

.content {
  white-space: pre-wrap;
}

.composer {
  flex: 0 0 auto;
  margin: 0 var(--space-2) var(--space-4);
  position: relative;
}

.message-input-wrap {
  width: 100%;
  box-sizing: border-box;
}

.message-input {
  display: block;
  width: 100%;
  box-sizing: border-box;
  padding-bottom: 44px;
}

.composer > button[data-test='message-send'] {
  position: absolute;
  right: var(--space-3);
  bottom: var(--space-3);
  display: grid;
  width: 34px;
  height: 34px;
  place-items: center;
  padding: 0;
  border-radius: var(--radius-pill);
}

.composer > button[data-test='message-send'] svg {
  width: 16px;
  height: 16px;
  fill: none;
  stroke: currentColor;
  stroke-width: 2;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.lock {
  font-size: var(--font-12);
  color: var(--color-status-pending);
  background: var(--color-status-pending-soft);
  border: 1px solid var(--color-hint-line);
  border-radius: var(--radius-lg);
  padding: var(--space-2) var(--space-3);
  margin-bottom: var(--space-2);
}

.typing {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--font-12);
  color: var(--color-muted);
  margin-bottom: var(--space-2);
}

/* 转圈只是同步等待的视觉提示，不做逐字渲染 */
.spinner {
  width: 12px;
  height: 12px;
  border: 2px solid var(--color-line-strong);
  border-top-color: var(--color-accent);
  border-radius: var(--radius-pill);
  animation: spin 0.9s linear infinite;
}

@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}

.earlier {
  margin-bottom: var(--space-2);
}
</style>
