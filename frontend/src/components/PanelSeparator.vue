<script setup>
import { onBeforeUnmount, ref } from 'vue'

/**
 * 共享面板分隔条（裁决 D5）：只负责 pointer capture、键盘步进、ARIA 与事件派发，
 * 不持有任何面板宽度——钳制、持久化与三栏状态都留在 CreateView（禁止为其再建 store/composable）。
 * 两个实例（左↔中、中↔右）复用同一份实现，避免 pointer capture 与无障碍逻辑复制两份后漂移。
 *
 * @property {string} label 无障碍名称，说明这条分隔条调整哪一栏
 * @property {number} min aria-valuemin
 * @property {number} now aria-valuenow（左分隔条=左栏宽；右分隔条=中栏宽，裁决 §7）
 * @property {number} max aria-valuemax
 * @emits delta 需要移动的像素数（正数=边界向右）；父组件按相邻栏规则消费
 * @emits reset 双击/Home：整组三栏复位默认
 */

defineProps({
  label: { type: String, required: true },
  min: { type: Number, required: true },
  now: { type: Number, required: true },
  max: { type: Number, required: true },
})

const emit = defineEmits(['delta', 'reset'])

/** ←/→ 每次步长：交互常量来自裁决 §7「←/→ 按分隔条方向移动 8px」，不是设计令牌。 */
const ARROW_STEP = 8

/** 拖动期的根选择抑制类；定义在下方非 scoped 样式里，必须加在 <html> 上才能覆盖整页。 */
const SELECT_SUPPRESS_CLASS = 'panel-resizing'

const dragging = ref(false)
let activePointerId = null
let lastClientX = null
let captureTarget = null

/** 按下主键才开始拖动：右键/中键不应改布局。 */
function isPrimaryButton(event) {
  return event.button === undefined || event.button === 0
}

/**
 * 开始拖动：记录起点与 pointerId，并在当前元素上捕获指针。
 * 必须捕获指针，否则指针移出 12px 热区后事件会丢，拖动中途会“粘住”。
 */
function onPointerDown(event) {
  if (!isPrimaryButton(event)) return
  event.preventDefault()
  activePointerId = event.pointerId
  lastClientX = event.clientX
  captureTarget = event.currentTarget
  captureTarget.setPointerCapture?.(event.pointerId)
  dragging.value = true
  document.documentElement.classList.add(SELECT_SUPPRESS_CLASS)
}

/** 移动：只发「本次增量」，由父组件钳制；到达边界后往回拖能立刻响应，不会累积未消费位移。 */
function onPointerMove(event) {
  if (!dragging.value || event.pointerId !== activePointerId) return
  const delta = event.clientX - lastClientX
  lastClientX = event.clientX
  if (!Number.isFinite(delta) || delta === 0) return
  emit('delta', delta)
}

/** 结束/取消共用的清理：释放 capture、撤销选择抑制；up/cancel/unmount 三条路径都必须走这里。 */
function endDrag() {
  if (captureTarget && activePointerId !== null) {
    captureTarget.releasePointerCapture?.(activePointerId)
  }
  captureTarget = null
  activePointerId = null
  lastClientX = null
  dragging.value = false
  document.documentElement.classList.remove(SELECT_SUPPRESS_CLASS)
}

/** 方向键步进：把键盘移动换算成与 pointer 相同的 delta 语义。 */
function onKeydown(event) {
  if (event.key === 'ArrowLeft') {
    event.preventDefault()
    emit('delta', -ARROW_STEP)
    return
  }
  if (event.key === 'ArrowRight') {
    event.preventDefault()
    emit('delta', ARROW_STEP)
  }
}

onBeforeUnmount(endDrag)
</script>

<template>
  <div
    class="separator"
    :class="{ 'is-dragging': dragging }"
    data-test="panel-separator"
    role="separator"
    aria-orientation="vertical"
    :aria-label="label"
    :aria-valuemin="min"
    :aria-valuenow="now"
    :aria-valuemax="max"
    tabindex="0"
    @pointerdown="onPointerDown"
    @pointermove="onPointerMove"
    @pointerup="endDrag"
    @pointercancel="endDrag"
    @keydown="onKeydown"
    @keydown.home.prevent="emit('reset')"
    @dblclick="emit('reset')"
  >
    <span class="separator-line" aria-hidden="true"></span>
  </div>
</template>

<style scoped>
.separator {
  display: flex;
  align-items: center;
  justify-content: center;
  width: var(--panel-separator-hit-width);
  min-width: 0;
  background: var(--color-bg);
  cursor: col-resize;
  /* 触屏：拖动分隔条时不要触发页面滚动，否则 pointermove 会被浏览器吞掉 */
  touch-action: none;
}

.separator-line {
  width: var(--panel-separator-line-width);
  height: 100%;
  background: var(--color-separator);
}

.separator:hover .separator-line,
.separator:focus-visible .separator-line {
  background: var(--color-separator-hover);
}

.separator.is-dragging .separator-line {
  background: var(--color-separator-active);
}
</style>

<style>
/*
 * 非 scoped：拖动期给 <html> 加选择抑制类，必须能命中根元素整体（scoped 选择器做不到）。
 * 少了它，拖动会顺手选中三栏文字，视觉上像“整个界面被刷蓝”。
 */
html.panel-resizing,
html.panel-resizing * {
  user-select: none;
  cursor: col-resize;
}
</style>
