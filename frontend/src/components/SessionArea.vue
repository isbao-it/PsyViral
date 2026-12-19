<script setup>
import { computed, ref } from 'vue'

import { ApiError } from '../api/http.js'
import { useAuthStore } from '../stores/auth.js'
import { useSessionsStore } from '../stores/sessions.js'

/**
 * 左栏会话区（外壳顺序的最后一段，裁决 §10）。
 * USER：真实会话列表 —— 新建入口在外壳功能段，这里负责搜索（只过滤已加载项）、切换、
 * 行内改名与行内二次确认删除；成功响应后才改 store，409/失败保留原行。
 * GUEST/anonymous：保持 13a 限制空态，不请求列表、不提供改名删除（登录入口唯一收口在左栏底部）。
 *
 * @property {boolean} searchOpen 搜索框是否展开（由外壳“搜索”按钮切换）
 * @emits select 切换会话（携带 id）
 */
defineProps({
  searchOpen: { type: Boolean, default: true },
})

const emit = defineEmits(['select'])

const auth = useAuthStore()
const sessions = useSessionsStore()

const query = ref('')
const renamingId = ref(null)
const renameText = ref('')
const pendingDeleteId = ref(null)
const errorText = ref('')

/** 没有“我的会话”的两种身份：GUEST 与尚未进入的 anonymous。 */
const hasNoSessionHistory = computed(() => auth.isGuest || auth.isAnonymous || !auth.restored)

/** 只过滤已加载项；不伪装服务端全库搜索（裁决 §10）。 */
const filteredItems = computed(() => {
  const keyword = query.value.trim()
  if (!keyword) return sessions.items
  return sessions.items.filter((item) => String(item.title ?? '').includes(keyword))
})

function errorMessage(error) {
  if (error instanceof ApiError) return error.message
  return '请求失败，请稍后重试'
}

/**
 * 进入行内改名：把当前标题放进输入框；不改 store。
 * @param {object} item 会话条目
 */
function startRename(item) {
  errorText.value = ''
  renamingId.value = item.id
  renameText.value = item.title ?? ''
}

/** 提交改名：PATCH 带 expected_revision；失败/409 保留原行。 */
async function confirmRename(item) {
  errorText.value = ''
  try {
    await sessions.renameSession(item.id, { title: renameText.value, expectedRevision: item.revision })
    renamingId.value = null
  } catch (error) {
    errorText.value = errorMessage(error)
  }
}

/** 第一次点删除只进入二次确认，绝不直接发请求。 */
function askDelete(id) {
  errorText.value = ''
  pendingDeleteId.value = id
}

/** 二次确认后删除：DELETE 带 expected_revision，成功才移除本地条目。 */
async function confirmDelete(item) {
  errorText.value = ''
  try {
    await sessions.removeSession(item.id, item.revision)
    pendingDeleteId.value = null
  } catch (error) {
    errorText.value = errorMessage(error)
  }
}

/** “加载更多”失败时把错误留在本组件，不动已加载列表。 */
async function loadMore() {
  errorText.value = ''
  try {
    await sessions.loadMore()
  } catch (error) {
    errorText.value = errorMessage(error)
  }
}
</script>

<template>
  <section class="session-area" data-test="session-area">
    <div class="label">会话</div>

    <template v-if="hasNoSessionHistory">
      <div class="hintbox" data-test="guest-limits">
        <p class="hint-title">游客没有“我的会话”</p>
        <ul class="hint-list">
          <li>生成额度以后端返回为准，用完即止、不按天刷新</li>
          <li>没有会话历史列表，也不能搜索、改名、删除或找回</li>
          <li>只能使用公开演示案例</li>
          <li>清除 Cookie 或更换设备可能失去当前会话</li>
          <li>登录或注册不会迁移游客历史（本版本不支持迁移）</li>
        </ul>
        <!-- R03：登录入口唯一收口在左栏底部账户段，这里只留纯文字指路，不得再放按钮 -->
        <p class="hint-guide">用左下角入口登录 / 注册</p>
      </div>
    </template>

    <template v-else>
      <input
        v-if="searchOpen"
        v-model="query"
        class="search"
        data-test="session-search"
        type="search"
        placeholder="搜索已加载会话"
        aria-label="搜索已加载会话"
      />

      <ul v-if="filteredItems.length" class="session-list">
        <li
          v-for="item in filteredItems"
          :key="item.id"
          class="session-item"
          data-test="session-item"
          :data-id="item.id"
        >
          <template v-if="renamingId !== item.id">
            <button
              type="button"
              class="session-title"
              :class="{ 'is-active': item.id === sessions.activeSessionId }"
              data-test="session-open"
              @click="emit('select', item.id)"
            >
              {{ item.title ?? '未命名会话' }}
            </button>
            <button
              type="button"
              class="btn btn-ghost btn-small"
              data-test="session-rename"
              :aria-label="`改名 ${item.title ?? '未命名会话'}`"
              @click="startRename(item)"
            >
              改名
            </button>
            <button
              type="button"
              class="btn btn-ghost btn-small"
              data-test="session-delete"
              :aria-label="`删除 ${item.title ?? '未命名会话'}`"
              @click="askDelete(item.id)"
            >
              删除
            </button>
          </template>
          <template v-else>
            <input v-model="renameText" class="rename-input" data-test="rename-input" aria-label="会话新标题" placeholder="输入新的会话名称" />
            <button type="button" class="btn btn-small" data-test="rename-confirm" @click="confirmRename(item)">确认</button>
            <button type="button" class="btn btn-ghost btn-small" data-test="rename-cancel" @click="renamingId = null">取消</button>
          </template>

          <div v-if="pendingDeleteId === item.id" class="confirm" data-test="delete-confirm">
            <span>确认删除该会话？</span>
            <button type="button" class="btn btn-small" data-test="delete-confirm-yes" @click="confirmDelete(item)">确认删除</button>
            <button type="button" class="btn btn-ghost btn-small" data-test="delete-cancel" @click="pendingDeleteId = null">取消</button>
          </div>
        </li>
      </ul>

      <div v-else class="empty" data-test="session-empty">
        {{ query.trim() ? '没有匹配的已加载会话。' : '还没有会话，点上方“新建会话”开始。' }}
      </div>

      <button v-if="sessions.nextCursor" type="button" class="btn btn-small" data-test="session-more" @click="loadMore">
        加载更多
      </button>
      <p v-if="errorText" class="error-text" data-test="session-error">{{ errorText }}</p>
    </template>
  </section>
</template>

<style scoped>
.session-area {
  margin-top: var(--space-4);
  min-width: 0;
}

.hint-title {
  font-weight: 600;
  margin-bottom: var(--space-1);
}

.hint-list {
  margin: 0;
  padding-left: var(--space-4);
  list-style: disc;
}

.hint-list li {
  margin-bottom: var(--space-1);
}

/* 纯文字指路：弱化色调，确保看起来不像按钮（R03 去重要求） */
.hint-guide {
  margin-top: var(--space-2);
  color: var(--color-muted);
}

.search,
.rename-input {
  width: 100%;
  border: 1px solid var(--color-line);
  border-radius: var(--radius-md);
  padding: var(--space-1) var(--space-2);
  font-family: inherit;
  font-size: var(--font-12);
  background: var(--color-panel);
  color: var(--color-ink);
  margin-bottom: var(--space-2);
}

.session-list {
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
}

.session-item {
  border: 1px solid var(--color-separator);
  border-radius: var(--radius-lg);
  background: var(--color-surface-left-card);
  padding: var(--space-1) var(--space-2);
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-1);
}

.session-title {
  flex: 1 1 auto;
  text-align: left;
  border: none;
  background: transparent;
  color: var(--color-ink);
  font-size: var(--font-12);
  cursor: pointer;
  overflow-wrap: anywhere;
}

.session-title.is-active {
  font-weight: 600;
  color: var(--color-accent);
}

.confirm {
  flex: 1 1 100%;
  display: flex;
  align-items: center;
  gap: var(--space-1);
  font-size: var(--font-11);
  color: var(--color-status-pending);
}
</style>
