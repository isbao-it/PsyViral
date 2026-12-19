import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vite'

/**
 * 13a 前端构建与测试配置（裁决 D1/D8）。
 * 开发期 Vite 把 `/api` 原路径代理到本机后端 8012：浏览器视角同源，
 * 因此不需要 CORS；`changeOrigin:false` 保留 5173 Origin，后端白名单才能匹配。
 * 不配置 rewrite：前端统一请求 `/api/v1/...`。
 */

/**
 * 配置目录（frontend/）的绝对路径。
 * 为什么不用 fileURLToPath(import.meta.url)：Vite 正常加载配置时它是 file: URL，
 * 但单元测试里 import 本文件时会被转成 http: URL，直接转换会抛 ERR_INVALID_URL_SCHEME。
 * 测试与 dev/build 都由 frontend/ 目录启动（package.json 四个脚本），故回退 cwd 是安全的。
 * @returns {string} frontend/ 的绝对路径（无尾部分隔符）
 */
function configDir() {
  const url = import.meta.url
  if (url.startsWith('file:')) return dirname(fileURLToPath(url))
  return process.cwd()
}

const frontendDir = configDir()

export default defineConfig({
  plugins: [vue()],
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8012',
        changeOrigin: false,
      },
    },
  },
  test: {
    environment: 'jsdom',
    // 测试目录固定在仓库根 `tests/frontend/`（仓库约定）。
    // 为什么把 root 提到仓库根：Vitest 加载不了 root 之外的测试文件（会被解析成 /@fs/... 而报错），
    // 因此 root 设为仓库根、include 相对它书写；构建与 dev 的 root 仍是 frontend/。
    root: resolve(frontendDir, '..'),
    include: ['tests/frontend/**/*.spec.js'],
    coverage: {
      provider: 'v8',
      include: ['frontend/src/**/*.{js,vue}'],
      reporter: ['text', 'json-summary'],
      // 报告目录显式钉在 frontend/ 内：test.root 是仓库根，默认值会在仓库根建 coverage/，
      // 那既是越界写入，也会污染交付清单。
      reportsDirectory: resolve(frontendDir, 'coverage'),
      // 展现层门槛 60%（测试覆盖率约定）
      thresholds: {
        statements: 60,
        branches: 60,
        functions: 60,
        lines: 60,
      },
    },
  },
  resolve: {
    alias: [
      // 测试文件在仓库根 tests/frontend/，其祖先目录没有 node_modules，
      // 所以把只有测试会裸导入的三个包显式指回 frontend/node_modules（其余依赖由各自包内解析）。
      {
        find: /^(pinia|vue-router|@vue\/test-utils)$/,
        replacement: `${resolve(frontendDir, 'node_modules')}/$1`,
      },
    ],
  },
})
