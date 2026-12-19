import { readFileSync, readdirSync } from 'node:fs'
import { join } from 'node:path'

import { flushPromises } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import viteConfig from '../../frontend/vite.config.js'
import { installFetchMock, jsonResponse, uninstallFetchMock } from './support/fetch-mock.js'
import { frontendDir, repoRoot } from './support/paths.js'

/**
 * 13a-01 脚手架与代理契约。
 * 断言 JS 入口、四个脚本、`/api` 原路径代理到 8012、changeOrigin:false、无 rewrite、
 * 依赖白名单与零 TypeScript（任务卡 §2.1，测试卡 §2.1）。
 */

/** 批准依赖清单（任务卡 §3 + 裁决 D8 的 coverage-v8 唯一例外）。 */
const APPROVED_RUNTIME_DEPS = ['pinia', 'vue', 'vue-router']
const APPROVED_DEV_DEPS = [
  '@vitejs/plugin-vue',
  '@vitest/coverage-v8',
  '@vue/test-utils',
  'jsdom',
  'vite',
  'vitest',
]

/** 递归列出目录下所有文件（跳过 node_modules/dist），用于零 TS 扫描。 */
function collectFiles(dir, acc = []) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    if (entry.name === 'node_modules' || entry.name === 'dist') continue
    const full = join(dir, entry.name)
    if (entry.isDirectory()) {
      collectFiles(full, acc)
    } else {
      acc.push(full)
    }
  }
  return acc
}

describe('13a-01 脚手架与代理', () => {
  it('proxy_and_package_contract', () => {
    const pkg = JSON.parse(readFileSync(join(frontendDir, 'package.json'), 'utf8'))

    // 四个脚本，名字逐字固定（任务卡 §2.1）
    expect(Object.keys(pkg.scripts).sort()).toEqual(['build', 'dev', 'test', 'test:coverage'])
    expect(pkg.type).toBe('module')

    // JS 入口：index.html 引用 /src/main.js，且没有 TS
    const html = readFileSync(join(frontendDir, 'index.html'), 'utf8')
    expect(html).toContain('type="module"')
    expect(html).toContain('src="/src/main.js"')
    expect(html).not.toContain('lang="ts"')

    // 代理：/api 原路径转发 8012，保留 Origin，不做 rewrite
    const proxy = viteConfig.server.proxy
    expect(Object.keys(proxy)).toEqual(['/api'])
    expect(proxy['/api'].target).toBe('http://127.0.0.1:8012')
    expect(proxy['/api'].changeOrigin).toBe(false)
    expect(proxy['/api'].rewrite).toBeUndefined()

    // 测试落 tests/frontend/（root 提到仓库根），环境 jsdom，覆盖率 provider 固定 v8
    expect(String(viteConfig.test.root).replace(/[\\/]+$/, '')).toBe(
      repoRoot.replace(/[\\/]+$/, ''),
    )
    expect(viteConfig.test.environment).toBe('jsdom')
    expect(viteConfig.test.include).toEqual(['tests/frontend/**/*.spec.js'])
    expect(viteConfig.test.coverage.provider).toBe('v8')
    expect(viteConfig.test.coverage.thresholds).toEqual({
      statements: 60,
      branches: 60,
      functions: 60,
      lines: 60,
    })

    // 依赖白名单：多一个都不行
    expect(Object.keys(pkg.dependencies).sort()).toEqual(APPROVED_RUNTIME_DEPS)
    expect(Object.keys(pkg.devDependencies).sort()).toEqual(APPROVED_DEV_DEPS)

    // 零 TypeScript：没有 TS/TSX 源文件，也没有 typescript 依赖
    const tsFiles = collectFiles(frontendDir).filter((file) => /\.(ts|tsx)$/.test(file))
    expect(tsFiles).toEqual([])
    expect(pkg.devDependencies.typescript).toBeUndefined()
  })

  it('js_entry_mounts_app_and_wires_session_expiry_redirect', async () => {
    document.body.innerHTML = '<div id="app"></div>'
    const { calls } = installFetchMock((url) => {
      const error = { error: { code: 'unauthenticated', message: '登录状态已失效' } }
      if (url === '/api/v1/auth/me' || url === '/api/v1/guest/quota') {
        return jsonResponse(401, error)
      }
      if (url === '/api/v1/usage/me') return jsonResponse(200, { used: 1 })
      return jsonResponse(404, { error: { code: 'not_found', message: '不存在' } })
    })

    // 入口只做装配：挂载应用、装配身份失效回调（任务卡 §4.2）
    await import('../../frontend/src/main.js')
    await flushPromises()
    expect(document.querySelector('#app').innerHTML).not.toBe('')

    // 身份失效类 401 触发一次全局跳转；invalid_credentials 不在此列（http.spec 覆盖）。
    // 先发一次成功请求复位“已上报”闸门（等价于重新登录成功），否则会被首屏 401 的闸门挡住。
    const { request } = await import('../../frontend/src/api/http.js')
    await request('get', '/usage/me')
    await request('get', '/auth/me').catch(() => {})
    await flushPromises()
    expect(window.location.pathname).toBe('/login')
    expect(calls.some((call) => call.url === '/api/v1/auth/me')).toBe(true)

    uninstallFetchMock()
  })
})
