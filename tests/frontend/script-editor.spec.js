import { mount } from '@vue/test-utils'
import { afterEach, describe, expect, it } from 'vitest'

import ScriptEditor from '../../frontend/src/components/ScriptEditor.vue'

/**
 * 13b BG-04 提案、逐句 diff 与摘取（测试卡 §2 BG-04，组件级）。
 * 冻结口径：`diff` 定变化范围与旧句，`content` 是建议全文与新句的权威来源；
 * 摘取只改本地稿（update:content），绝不发 decision，也绝不自行请求网络。
 */
const SCRIPT = {
  id: 21,
  current_version_id: 101,
  last_ai_version_id: 100,
  content: '旧稿第一句。旧稿第二句。',
}

const PROPOSAL = {
  proposal_id: 9,
  based_on_version_id: 101,
  status: 'PENDING',
  content: '新建议第一句。\n新建议第二句。',
  diff: ['@@ -1,2 +1,2 @@', '-旧稿第一句。', '-旧稿第二句。', '+新建议第一句。', '+新建议第二句。'].join(
    '\n',
  ),
}

/**
 * 挂载剧本编辑器，未显式给出的 prop 全部填既有的确定性默认值。
 * @param {object} [props] 覆盖项
 * @returns {import('@vue/test-utils').VueWrapper}
 */
function mountEditor(props = {}) {
  return mount(ScriptEditor, {
    // 必须挂进 document：jsdom 只有真实文档中的元素才能 focus，
    // 而“按选区/光标插入 vs 无焦点换行追加”正是靠 document.activeElement 区分。
    attachTo: document.body,
    props: {
      script: SCRIPT,
      content: SCRIPT.content,
      proposal: null,
      editing: false,
      saveState: 'clean',
      savedAt: null,
      saveError: null,
      conflict: null,
      mutationBlocked: false,
      canSave: false,
      ...props,
    },
  })
}

describe('13b BG-04 提案逐句对照与摘取', () => {
  afterEach(() => {
    document.body.innerHTML = ''
  })

  it('proposal_uses_diff_and_content_for_sentence_comparison', () => {
    // 1. 中文句末：旧句来自 diff 的删除行，新句来自 proposal.content
    const wrapper = mountEditor({ proposal: PROPOSAL })
    const rows = wrapper.findAll('[data-test="compare-row"]')
    expect(rows).toHaveLength(2)
    expect(rows[0].find('[data-test="old-sentence"]').text()).toBe('旧稿第一句。')
    expect(rows[0].find('[data-test="new-sentence"]').text()).toBe('新建议第一句。')
    expect(rows[1].find('[data-test="old-sentence"]').text()).toBe('旧稿第二句。')
    expect(rows[1].find('[data-test="new-sentence"]').text()).toBe('新建议第二句。')
    expect(wrapper.find('[data-test="save-status"]').text()).toBe('未修改')
    wrapper.unmount()

    // 2. 英文句末 + 换行切句
    const english = mountEditor({
      proposal: {
        proposal_id: 9,
        status: 'PENDING',
        content: 'New one. New two!',
        diff: ['@@ -1,2 +1,2 @@', '-Old one. Old two!', '+New one. New two!'].join('\n'),
      },
    })
    const enRows = english.findAll('[data-test="compare-row"]')
    expect(enRows).toHaveLength(2)
    expect(enRows[0].find('[data-test="old-sentence"]').text()).toBe('Old one.')
    expect(enRows[1].find('[data-test="old-sentence"]').text()).toBe('Old two!')
    expect(enRows[1].find('[data-test="new-sentence"]').text()).toBe('New two!')
    english.unmount()

    // 3. diff 解析失败：仍显示 content 全文与只读原始 diff，两个字段都不丢
    const broken = mountEditor({
      proposal: { proposal_id: 9, status: 'PENDING', content: '建议全文。', diff: '这不是 diff' },
    })
    expect(broken.findAll('[data-test="compare-row"]')).toHaveLength(0)
    expect(broken.find('[data-test="proposal-full"]').text()).toContain('建议全文。')
    expect(broken.find('[data-test="raw-diff"]').text()).toContain('这不是 diff')
    broken.unmount()
  })

  it('mine_only_toggle_does_not_mutate_proposal', async () => {
    const proposal = JSON.parse(JSON.stringify(PROPOSAL))
    const snapshot = JSON.parse(JSON.stringify(proposal))
    const wrapper = mountEditor({ proposal })

    // 先勾一句，验证往返不丢选择
    await wrapper.find('[data-test="pick-sentence"]').setValue(true)
    expect(wrapper.find('[data-test="pick-sentence"]').element.checked).toBe(true)

    await wrapper.find('[data-test="mine-only"]').trigger('click')
    expect(wrapper.findAll('[data-test="compare-row"]')).toHaveLength(0)

    await wrapper.find('[data-test="mine-only"]').trigger('click')
    expect(wrapper.findAll('[data-test="compare-row"]')).toHaveLength(2)
    expect(wrapper.find('[data-test="pick-sentence"]').element.checked).toBe(true)

    // 只隐藏对照：提案 prop 一个字节都不能变，也没有任何 decision/请求
    expect(proposal).toEqual(snapshot)
    expect(wrapper.emitted('decision')).toBeUndefined()
    wrapper.unmount()
  })

  it('extract_selected_sentences_at_selection_or_cursor', async () => {
    const proposal = {
      proposal_id: 9,
      status: 'PENDING',
      content: '新建议第一句。',
      diff: ['@@ -1 +1 @@', '-旧稿第一句。', '+新建议第一句。'].join('\n'),
    }
    const SENTENCE = '新建议第一句。'

    // 1. 有选区：替换 textarea 的 selectionStart..selectionEnd
    const replacing = mountEditor({ proposal, content: '正文开头', editing: true })
    expect(replacing.find('[data-test="script-textarea"]').attributes('placeholder')).toBeTruthy()
    await replacing.find('[data-test="pick-sentence"]').setValue(true)
    const replacingArea = replacing.find('[data-test="script-textarea"]').element
    replacingArea.focus()
    replacingArea.setSelectionRange(1, 3)
    await replacing.find('[data-test="extract-btn"]').trigger('click')
    expect(replacing.emitted('update:content').at(-1)[0]).toBe(`正${SENTENCE}头`)
    expect(replacing.emitted('decision')).toBeUndefined()
    replacing.unmount()

    // 2. 无选区但有光标：在光标处插入
    const atCursor = mountEditor({ proposal, content: '正文开头', editing: true })
    await atCursor.find('[data-test="pick-sentence"]').setValue(true)
    const cursorArea = atCursor.find('[data-test="script-textarea"]').element
    cursorArea.focus()
    cursorArea.setSelectionRange(2, 2)
    await atCursor.find('[data-test="extract-btn"]').trigger('click')
    expect(atCursor.emitted('update:content').at(-1)[0]).toBe(`正文${SENTENCE}开头`)
    atCursor.unmount()

    // 3. 未聚焦：以换行追加
    const appended = mountEditor({ proposal, content: '正文开头', editing: true })
    await appended.find('[data-test="pick-sentence"]').setValue(true)
    await appended.find('[data-test="extract-btn"]').trigger('click')
    expect(appended.emitted('update:content').at(-1)[0]).toBe(`正文开头\n${SENTENCE}`)
    expect(appended.emitted('decision')).toBeUndefined()
    appended.unmount()
  })
})
