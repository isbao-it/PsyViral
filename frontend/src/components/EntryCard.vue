<script setup>
/**
 * 左栏入口卡：热点推荐 / 心理词（裁决 §4 逐字“可扩展占位”）。
 * 只负责展示与派发点击，不含任何数据获取 —— 这两个页面的数据归后续卡，
 * 本卡绝不在这里塞示例条目冒充已实现。
 * @property {string} title 卡片标题
 * @property {string} icon 图标字符（不引入图标库）
 * @property {string} description 一句话说明
 * @emits open 点击或回车时通知父组件切换 /create 的 view
 */
defineProps({
  title: { type: String, required: true },
  icon: { type: String, default: '' },
  description: { type: String, default: '' },
})

const emit = defineEmits(['open'])
</script>

<template>
  <div
    class="entry"
    data-test="entry-card"
    role="button"
    tabindex="0"
    @click="emit('open')"
    @keydown.enter="emit('open')"
    @keydown.space.prevent="emit('open')"
  >
    <div class="entry-head">
      <span class="entry-icon">{{ icon }}</span>
      <b>{{ title }}</b>
      <span class="entry-ext">可扩展</span>
    </div>
    <p class="entry-desc">{{ description }}</p>
  </div>
</template>

<style scoped>
.entry {
  border: 1px solid var(--color-line);
  background: var(--color-panel);
  border-radius: var(--radius-xl);
  padding: var(--space-3) var(--space-3);
  margin-bottom: var(--space-2);
  cursor: pointer;
  min-width: 0;
}

.entry:hover {
  border-color: var(--color-line-strong);
  background: var(--color-panel-soft);
}

.entry-head {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--font-13);
  min-width: 0;
}

.entry-ext {
  margin-left: auto;
  font-size: var(--font-11);
  color: var(--color-muted);
  border: 1px dashed var(--color-line);
  border-radius: var(--radius-pill);
  padding: 1px var(--space-2);
}

.entry-desc {
  font-size: var(--font-12);
  color: var(--color-muted);
  margin-top: var(--space-1);
}
</style>
