<script setup>
import { computed, ref } from 'vue'

/**
 * 剧本编辑器（裁决 D3/D4/D5）：当前稿、AI 逐句建议、摘取、二值与 409 冲突 UI。
 * 组件只收 props/发 emits，不请求网络；草稿缓冲由父组件持有（`content` + `update:content`），
 * 自动保存的 800ms 计时与 mutation lock 也在父组件，组件只负责“用户意图”与选区插入。
 *
 * @property {Object|null} script 会话详情里的剧本（`content` 是当前稿）
 * @property {string} content 当前缓冲全文
 * @property {Object|null} proposal 最近一轮建议（`diff` 定变化范围，`content` 是建议全文）
 * @property {boolean} editing 是否处于编辑态（默认只读）
 * @property {string} saveState clean/pending/saving/saved/failed
 * @property {string|null} savedAt 已保存时刻（HH:mm）
 * @property {string} saveError 保存失败原因
 * @property {Object|null} conflict 409 冲突信息 `{localContent, serverContent, serverVersionId}`
 * @property {boolean} mutationBlocked 父级 mutation lock（发送中/决策中/冲突）
 * @property {boolean} canSave 是否允许保存（父组件按 dirty/锁/版本综合判定）
 * @emits update:content 缓冲变化（含摘取插入）
 * @emits start-edit / stop-edit 进入/退出编辑态
 * @emits save / retry-save 手动保存 / 失败重试（同一保存路径）
 * @emits decision 二值决策（仅 ACCEPT/REJECT）
 * @emits conflict-keep / conflict-adopt / conflict-cancel 409 三选一
 */
const props = defineProps({
  script: { type: Object, default: null },
  content: { type: String, default: '' },
  proposal: { type: Object, default: null },
  editing: { type: Boolean, default: false },
  saveState: { type: String, default: 'clean' },
  savedAt: { type: String, default: null },
  saveError: { type: String, default: '' },
  conflict: { type: Object, default: null },
  mutationBlocked: { type: Boolean, default: false },
  canSave: { type: Boolean, default: false },
})

const emit = defineEmits([
  'update:content',
  'start-edit',
  'stop-edit',
  'save',
  'retry-save',
  'decision',
  'conflict-keep',
  'conflict-adopt',
  'conflict-cancel',
])

const mineOnly = ref(false)
const checked = ref([])
const conflictDiffOpen = ref(false)
const textareaEl = ref(null)
const composing = ref(false)
/** 最近一次有效选区；没有它说明用户从未在 textarea 里定位过 -> 换行追加。 */
const lastSelection = ref(null)

/**
 * 切句：按中英文句末标点（。！？!?.）与换行切分；纯空白片段丢弃。
 * @param {unknown} text 原文
 * @returns {string[]} 句子数组
 */
function splitSentences(text) {
  if (typeof text !== 'string' || !text.trim()) return []
  const matches = text.match(/[^。！？!?.\n]+[。！？!?.\n]*/g) ?? []
  return matches
    .map((piece) => piece.replace(/\n+$/, '').trim())
    .filter((piece) => piece.length > 0)
}

/** 比较用的归一化：去掉所有空白，避免“同一句不同空格”被当成两句。 */
function normalizeSentence(sentence) {
  return String(sentence ?? '').replace(/\s+/g, '')
}

/**
 * 解析 unified diff 的 hunk/增删行；解析不出返回 null（调用方退回全文 + 原始 diff）。
 * @param {unknown} diff 原始差异字符串
 * @returns {Array<{oldLines: string[], newLines: string[]}>|null}
 */
function parseDiffHunks(diff) {
  if (typeof diff !== 'string' || !diff.trim()) return null
  const hunks = []
  let current = null
  let sawHunk = false
  for (const line of diff.split('\n')) {
    if (line.startsWith('@@')) {
      if (current) hunks.push(current)
      current = { oldLines: [], newLines: [] }
      sawHunk = true
      continue
    }
    if (!current) continue
    // 文件头 +++/--- 不是内容行，跳过（否则旧句会多出文件名）
    if (line.startsWith('+++') || line.startsWith('---')) continue
    if (line.startsWith('+')) current.newLines.push(line.slice(1))
    else if (line.startsWith('-')) current.oldLines.push(line.slice(1))
    else if (line.startsWith(' ')) {
      current.oldLines.push(line.slice(1))
      current.newLines.push(line.slice(1))
    }
  }
  if (current) hunks.push(current)
  return sawHunk && hunks.length ? hunks : null
}

/**
 * 逐句对照行：旧句来自 diff 删除行，新句以 `proposal.content` 为权威来源。
 * 为什么新句优先从 content 取：diff 的 `+` 行可能被截断或无句末标点，
 * 而 content 是建议全文；只有 content 里匹配不到时才退回 `+` 行，绝不丢字段。
 * @returns {Array<{index:number, old:string, new:string}>|null}
 */
function buildRows(diff, content) {
  const hunks = parseDiffHunks(diff)
  if (!hunks) return null
  const contentSentences = splitSentences(content)
  const rows = []
  for (const hunk of hunks) {
    const oldSentences = splitSentences(hunk.oldLines.join('\n'))
    const addedSentences = splitSentences(hunk.newLines.join('\n'))
    const addedNormalized = addedSentences.map(normalizeSentence).filter(Boolean)
    const fromContent = contentSentences.filter((sentence) => {
      const normalized = normalizeSentence(sentence)
      return normalized && addedNormalized.some((added) => added.includes(normalized) || normalized.includes(added))
    })
    const newSentences = fromContent.length ? fromContent : addedSentences
    const total = Math.max(oldSentences.length, newSentences.length)
    for (let i = 0; i < total; i += 1) {
      rows.push({ index: rows.length, old: oldSentences[i] ?? '', new: newSentences[i] ?? '' })
    }
  }
  return rows.length ? rows : null
}

const comparison = computed(() => (props.proposal ? buildRows(props.proposal.diff, props.proposal.content) : null))
const rows = computed(() => comparison.value ?? [])
const selectedSentences = computed(() =>
  rows.value.filter((row) => checked.value.includes(row.index)).map((row) => row.new).filter(Boolean),
)

/** 409 差异只在前端按行计算，不请求任何新接口（裁决 D5）。 */
const conflictRows = computed(() => {
  if (!props.conflict) return []
  const local = String(props.conflict.localContent ?? '').split('\n')
  const server = String(props.conflict.serverContent ?? '').split('\n')
  const total = Math.max(local.length, server.length)
  return Array.from({ length: total }, (_, index) => ({
    index,
    local: local[index] ?? '',
    server: server[index] ?? '',
  }))
})

const saveStatusText = computed(() => {
  switch (props.saveState) {
    case 'pending':
      return '等待保存'
    case 'saving':
      return '保存中'
    case 'saved':
      return props.savedAt ? `已保存 ${props.savedAt}` : '已保存'
    case 'failed':
      return props.saveError ? `保存失败：${props.saveError}` : '保存失败'
    default:
      return '未修改'
  }
})

function onInput(event) {
  // IME 组字中的 input 不能算一次修改：compositionend 后统一提交，否则 800ms 会从错点起算
  if (composing.value) return
  emit('update:content', event.target.value)
}

function onCompositionStart() {
  composing.value = true
}

function onCompositionEnd(event) {
  composing.value = false
  emit('update:content', event.target.value)
}

/** 记录 textarea 的光标/选区，供“摘取”按当前位置插入。 */
function rememberSelection() {
  const el = textareaEl.value
  if (!el) return
  lastSelection.value = { start: el.selectionStart ?? 0, end: el.selectionEnd ?? 0 }
}

/**
 * 摘取选中句：有选区替换选区，有光标在光标处插入，无定位则换行追加。
 * 只发 `update:content`（本地脏稿），绝不发 decision（裁决 D3 逐字）。
 */
function extract() {
  const sentences = selectedSentences.value
  if (!sentences.length || !props.editing) return
  const text = sentences.join('\n')
  const el = textareaEl.value
  if (el && document.activeElement === el) {
    lastSelection.value = { start: el.selectionStart ?? 0, end: el.selectionEnd ?? 0 }
  }
  if (!lastSelection.value) {
    emit('update:content', `${props.content}\n${text}`)
    return
  }
  const { start, end } = lastSelection.value
  emit('update:content', props.content.slice(0, start) + text + props.content.slice(end))
}

function toggleMineOnly() {
  mineOnly.value = !mineOnly.value
}

function toggleRow(index) {
  checked.value = checked.value.includes(index)
    ? checked.value.filter((item) => item !== index)
    : [...checked.value, index]
}
</script>

<template>
  <section class="script-editor" data-test="script-editor">
    <div class="toolbar">
      <button
        type="button"
        class="btn btn-small"
        data-test="edit-toggle"
        @click="emit(editing ? 'stop-edit' : 'start-edit')"
      >
        {{ editing ? '完成编辑' : '编辑' }}
      </button>
      <button type="button" class="btn btn-small" data-test="save-btn" :disabled="!canSave" @click="emit('save')">
        保存
      </button>
      <span class="status" data-test="save-status">{{ saveStatusText }}</span>
      <button
        v-if="saveState === 'failed' && !conflict"
        type="button"
        class="btn btn-small"
        data-test="save-retry"
        @click="emit('retry-save')"
      >
        重试保存
      </button>
    </div>

    <textarea
      v-if="editing"
      ref="textareaEl"
      class="script-textarea"
      data-test="script-textarea"
      :value="content"
      placeholder="在这里写下剧本"
      aria-label="剧本全文"
      @input="onInput"
      @compositionstart="onCompositionStart"
      @compositionend="onCompositionEnd"
      @select="rememberSelection"
      @keyup="rememberSelection"
      @click="rememberSelection"
    ></textarea>
    <div v-else class="script-content" data-test="script-content">{{ content }}</div>

    <div v-if="proposal" class="proposal">
      <div class="proposal-head">
        <span class="proposal-title">AI 建议</span>
        <button
          type="button"
          class="btn btn-small"
          data-test="mine-only"
          :aria-pressed="mineOnly"
          @click="toggleMineOnly"
        >
          只看我的稿
        </button>
      </div>

      <template v-if="!mineOnly">
        <ul v-if="comparison" class="compare">
          <li v-for="row in rows" :key="row.index" class="compare-row" data-test="compare-row">
            <span class="old" data-test="old-sentence">{{ row.old }}</span>
            <label class="new">
              <input
                type="checkbox"
                data-test="pick-sentence"
                :checked="checked.includes(row.index)"
                @change="toggleRow(row.index)"
              />
              <span data-test="new-sentence">{{ row.new }}</span>
            </label>
          </li>
        </ul>
        <template v-else>
          <p class="full" data-test="proposal-full">{{ proposal.content }}</p>
          <details class="raw">
            <summary>原始差异</summary>
            <pre data-test="raw-diff">{{ proposal.diff }}</pre>
          </details>
        </template>

        <button
          type="button"
          class="btn btn-small"
          data-test="extract-btn"
          :disabled="!editing || !selectedSentences.length"
          @click="extract"
        >
          摘取选中句
        </button>
      </template>

      <div class="decision">
        <button
          type="button"
          class="btn btn-primary btn-small"
          data-test="accept-btn"
          :disabled="mutationBlocked"
          @click="emit('decision', 'ACCEPT')"
        >
          采纳建议
        </button>
        <button
          type="button"
          class="btn btn-small"
          data-test="reject-btn"
          :disabled="mutationBlocked"
          @click="emit('decision', 'REJECT')"
        >
          拒绝建议
        </button>
      </div>
    </div>

    <div v-if="conflict" class="conflict" data-test="conflict-panel">
      <p class="conflict-title">有新版本</p>
      <p class="conflict-hint">保留我的改动会以最新版本号再保存一次；采用新版本会丢弃本地缓冲。</p>
      <div class="conflict-actions">
        <button type="button" class="btn btn-small" data-test="view-conflict-diff" @click="conflictDiffOpen = !conflictDiffOpen">
          查看差异
        </button>
        <button type="button" class="btn btn-primary btn-small" data-test="keep-mine" @click="emit('conflict-keep')">
          保留我的改动
        </button>
        <button type="button" class="btn btn-small" data-test="adopt-latest" @click="emit('conflict-adopt')">
          采用新版本
        </button>
        <button type="button" class="btn btn-small" data-test="cancel-conflict" @click="emit('conflict-cancel')">
          取消
        </button>
      </div>
      <ul v-if="conflictDiffOpen" class="compare" data-test="conflict-diff">
        <li v-for="row in conflictRows" :key="row.index" class="compare-row">
          <span class="old">我的：{{ row.local }}</span>
          <span class="new">新版本：{{ row.server }}</span>
        </li>
      </ul>
    </div>
  </section>
</template>

<style scoped>
.script-editor {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  min-height: 0;
}

.toolbar {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.status {
  font-size: var(--font-12);
  color: var(--color-muted);
}

.script-content,
.script-textarea {
  border: 1px solid var(--color-line);
  border-radius: var(--radius-lg);
  background: var(--color-surface-right-card);
  padding: var(--space-2) var(--space-3);
  font-size: var(--font-13);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  min-height: 120px;
  font-family: inherit;
  color: var(--color-ink);
  width: 100%;
}

.proposal-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
}

.proposal-title {
  font-size: var(--font-12);
  font-weight: 600;
}

.compare {
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  margin: var(--space-2) 0;
}

.compare-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: var(--space-2);
  font-size: var(--font-12);
}

.old {
  color: var(--color-muted);
}

.new {
  display: flex;
  gap: var(--space-1);
  align-items: flex-start;
}

.full {
  font-size: var(--font-12);
  white-space: pre-wrap;
  margin: var(--space-2) 0;
}

.raw pre {
  font-size: var(--font-11);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.decision {
  display: flex;
  gap: var(--space-2);
  margin-top: var(--space-2);
}

.conflict {
  border: 1px solid var(--color-danger-line);
  background: var(--color-danger-soft);
  border-radius: var(--radius-lg);
  padding: var(--space-3);
}

.conflict-title {
  font-size: var(--font-13);
  font-weight: 600;
  color: var(--color-danger);
}

.conflict-hint {
  font-size: var(--font-12);
  color: var(--color-muted);
  margin: var(--space-1) 0 var(--space-2);
}

.conflict-actions {
  display: flex;
  gap: var(--space-2);
  flex-wrap: wrap;
}
</style>
