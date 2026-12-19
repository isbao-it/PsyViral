import { existsSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'

/**
 * 测试支撑：定位仓库根与关键目录。
 * 为什么不用 `fileURLToPath(import.meta.url)`：Vitest 里测试文件的 import.meta.url
 * 不是 file: URL（转换后是 http:），直接转换会抛 ERR_INVALID_URL_SCHEME。
 * 这里从 cwd 向上找含 `frontend/package.json` 的目录，dev / build / test 三种启动方式都成立。
 * @param {string} start 起始目录
 * @returns {string} 仓库根绝对路径
 */
function findRepoRoot(start) {
  let dir = resolve(start)
  for (let depth = 0; depth < 6; depth += 1) {
    if (existsSync(join(dir, 'frontend', 'package.json'))) return dir
    const parent = dirname(dir)
    if (parent === dir) break
    dir = parent
  }
  throw new Error('找不到仓库根：向上未发现 frontend/package.json')
}

/** 仓库根绝对路径。 */
export const repoRoot = findRepoRoot(process.cwd())

/** 前端工程根（frontend/）。 */
export const frontendDir = join(repoRoot, 'frontend')

/** 前端源码根（frontend/src/）。 */
export const srcDir = join(frontendDir, 'src')

/** 前端测试根（tests/frontend/）。 */
export const testsDir = join(repoRoot, 'tests', 'frontend')
