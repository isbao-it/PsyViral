<script setup>
import { computed, ref, watch } from 'vue'

/**
 * 方向选择器（裁决 D1 / §3）：描述输入 → 拉取三候选 → 单选 → 确认（硬闸门）。
 * 组件只收 props/发 emits，不请求网络、不持有 scoring 结果；确认所需 id 全部由 CreateView 组装。
 *
 * @property {Array} candidates 后端原始候选（顺序即渲染顺序，不做排序）
 * @property {Object|null} proposal 本轮提案（仅用于说明来源，确认时由父组件取 proposal_id）
 * @property {boolean} replayed 是否服务端回放同一请求的已保存结果
 * @property {boolean} loading trends 请求中
 * @property {boolean} confirming 确认请求中
 * @property {string} error 错误文案（含重新拉取失败）
 * @property {boolean} disabled 父级互斥锁（脏稿/冲突）打开时整体禁用
 * @emits fetch 拉取候选（携带输入原文）
 * @emits refresh 用当前输入原文重新拉取
 * @emits confirm 确认方向（携带选中下标与输入原文）
 */
const props = defineProps({
  candidates: { type: Array, default: () => [] },
  proposal: { type: Object, default: null },
  replayed: { type: Boolean, default: false },
  loading: { type: Boolean, default: false },
  confirming: { type: Boolean, default: false },
  error: { type: String, default: '' },
  disabled: { type: Boolean, default: false },
})

const emit = defineEmits(['fetch', 'refresh', 'confirm'])

/** 候选标题别名顺序（裁决 §3 逐字）：先命中的非空标量胜出。 */
const TITLE_KEYS = ['title', 'name', 'category_name', 'label']

/** 候选描述别名顺序（裁决 §3 逐字）。 */
const DESCRIPTION_KEYS = ['description', 'reason', 'summary']

/** 已知语义字段不重复进“更多信息”，避免同一信息出现两遍。 */
const KNOWN_KEYS = new Set([...TITLE_KEYS, ...DESCRIPTION_KEYS, 'category_id'])

const direction = ref('')
const selectedIndex = ref(null)
const expandedIndex = ref(null)

/**
 * 取第一个非空标量：字符串要 trim 后非空，数字取有限值。
 * 为什么把数字也当标量：后端未知字段里数字很常见（如权重），显示原文比猜语义安全。
 * @param {object} raw 原始对象
 * @param {string[]} keys 候选键名（按优先级）
 * @returns {string|null}
 */
function pickScalar(raw, keys) {
  for (const key of keys) {
    const value = raw?.[key]
    if (typeof value === 'string' && value.trim()) return value
    if (typeof value === 'number' && Number.isFinite(value)) return String(value)
  }
  return null
}

/**
 * 把任意候选归一化成可渲染形状（未知字段不崩）。
 * 标题：`title/name/category_name/label` -> 缺失写“方向候选 N”；字符串候选直接用它本身。
 * 描述：`description/reason/summary`。`category_id` 是确认必需值，缺失可看不可确认。
 * 其余标量放“更多信息”；对象/数组不强行猜语义。
 * @param {unknown} raw 原始候选
 * @param {number} index 序号（从 0 起）
 */
function buildCandidate(raw, index) {
  const label = `方向候选 ${index + 1}`
  if (typeof raw === 'string' && raw.trim()) {
    return { key: index, title: raw, description: null, categoryId: null, extras: [] }
  }
  if (!raw || typeof raw !== 'object') {
    return { key: index, title: label, description: null, categoryId: null, extras: [] }
  }
  const extras = Object.entries(raw)
    .filter(([key, value]) => {
      if (KNOWN_KEYS.has(key)) return false
      return typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean'
    })
    .map(([key, value]) => ({ key, value: String(value) }))
  return {
    key: index,
    title: pickScalar(raw, TITLE_KEYS) ?? label,
    description: pickScalar(raw, DESCRIPTION_KEYS),
    categoryId: raw.category_id ?? null,
    extras,
  }
}

const items = computed(() => props.candidates.map(buildCandidate))

const selected = computed(() =>
  selectedIndex.value === null ? null : (items.value[selectedIndex.value] ?? null),
)

/** 缺分类标识的候选可查看但不可确认（裁决 §3）。 */
const selectedLacksCategory = computed(
  () => selected.value !== null && (selected.value.categoryId === null || selected.value.categoryId === undefined),
)

const canConfirm = computed(
  () =>
    !props.disabled &&
    !props.loading &&
    !props.confirming &&
    direction.value.trim().length > 0 &&
    selected.value !== null &&
    !selectedLacksCategory.value,
)

// 新候选到达时清掉旧选择，避免“选中的卡已经换了一批”造成误确认
watch(
  () => props.candidates,
  () => {
    selectedIndex.value = null
    expandedIndex.value = null
  },
)

function onFetch() {
  if (props.disabled || props.loading || props.confirming) return
  if (!direction.value.trim()) return
  emit('fetch', direction.value)
}

function onConfirm() {
  if (!canConfirm.value) return
  emit('confirm', { index: selectedIndex.value, direction: direction.value })
}

function select(index) {
  selectedIndex.value = index
}
</script>

<template>
  <section class="direction-picker" data-test="direction-picker">
    <p class="label">创作方向</p>

    <div class="direction-input-wrap">
      <textarea
        v-model="direction"
        id="direction-input"
        class="direction-input"
        data-test="direction-input"
        rows="2"
        placeholder="说说你想创作的方向"
        aria-label="我想创作什么"
        :disabled="disabled || confirming"
      ></textarea>
    </div>

    <div class="actions">
      <button
        type="button"
        class="btn btn-primary btn-small"
        data-test="direction-fetch"
        :disabled="disabled || loading || confirming || !direction.trim()"
        @click="onFetch"
      >
        {{ loading ? '拉取中…' : '拉取方向候选' }}
      </button>
      <button
        v-if="candidates.length"
        type="button"
        class="btn btn-small"
        data-test="direction-refresh"
        :disabled="disabled || loading || confirming || !direction.trim()"
        @click="emit('refresh', direction)"
      >
        重新拉取
      </button>
    </div>

    <p v-if="replayed" class="replayed" data-test="direction-replayed">
      已返回相同请求的已保存结果，未重复生成
    </p>
    <p v-if="error" class="error-text" data-test="direction-error">{{ error }}</p>

    <div class="candidate-scroll" data-test="candidate-scroll">
      <ul v-if="items.length" class="candidates">
        <li v-for="item in items" :key="item.key" class="candidate" data-test="candidate">
          <label class="candidate-main">
            <input
              type="radio"
              name="direction-candidate"
              data-test="candidate-radio"
              :value="item.key"
              :checked="selectedIndex === item.key"
              :disabled="disabled || confirming"
              @change="select(item.key)"
            />
            <span data-test="candidate-title">{{ item.title }}</span>
          </label>
          <p v-if="item.description" class="candidate-desc" data-test="candidate-description">
            {{ item.description }}
          </p>
          <p v-if="item.categoryId === null || item.categoryId === undefined" class="candidate-warn">
            缺少分类标识
          </p>
          <button
            v-if="item.extras.length"
            type="button"
            class="btn btn-ghost btn-small"
            data-test="candidate-more"
            :aria-expanded="expandedIndex === item.key"
            @click="expandedIndex = expandedIndex === item.key ? null : item.key"
          >
            更多信息
          </button>
          <dl v-if="expandedIndex === item.key && item.extras.length" class="candidate-extra" data-test="candidate-extra">
            <template v-for="extra in item.extras" :key="extra.key">
              <dt>{{ extra.key }}</dt>
              <dd>{{ extra.value }}</dd>
            </template>
          </dl>
        </li>
      </ul>
    </div>

    <button
      type="button"
      class="btn btn-primary"
      data-test="direction-confirm"
      :disabled="!canConfirm"
      @click="onConfirm"
    >
      {{ confirming ? '确认中…' : '确认这个方向' }}
    </button>
  </section>
</template>

<style scoped>
.direction-picker {
  display: flex;
  flex: 1 1 auto;
  flex-direction: column;
  min-height: 0;
  overflow: hidden;
  border: 1px solid var(--color-line);
  border-radius: var(--radius-xl);
  background: var(--color-panel);
  padding: var(--space-3) var(--space-4);
}

.direction-input-wrap {
  flex: 0 0 auto;
  width: 100%;
  margin-bottom: var(--space-3);
}

.direction-input {
  display: block;
  width: 100%;
  box-sizing: border-box;
}

.actions {
  display: flex;
  gap: var(--space-2);
  margin-bottom: var(--space-3);
}

.replayed {
  background: var(--color-accent-soft);
  border: 1px solid var(--color-accent-line);
  border-radius: var(--radius-lg);
  color: var(--color-accent-strong);
  font-size: var(--font-12);
  padding: var(--space-2) var(--space-3);
  margin-bottom: var(--space-3);
}

.candidates {
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  padding: 0;
  margin: 0 0 var(--space-3);
}

.candidate-scroll {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
}

.candidate {
  border: 1px solid var(--color-line);
  border-radius: var(--radius-lg);
  padding: var(--space-2) var(--space-3);
}

.candidate-main {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--font-13);
}

.candidate-desc {
  font-size: var(--font-12);
  color: var(--color-muted);
  margin-top: var(--space-1);
}

.candidate-warn {
  font-size: var(--font-12);
  color: var(--color-status-pending);
  margin-top: var(--space-1);
}

.candidate-extra {
  font-size: var(--font-12);
  color: var(--color-muted);
  margin-top: var(--space-1);
}

.candidate-extra dt {
  font-weight: 600;
}
</style>
