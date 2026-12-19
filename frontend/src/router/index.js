import { createRouter, createWebHistory } from 'vue-router'

import { useAuthStore } from '../stores/auth.js'
import AdminView from '../views/AdminView.vue'
import CreateView from '../views/CreateView.vue'
import LoginView from '../views/LoginView.vue'
import MeView from '../views/MeView.vue'

/**
 * 五条固定路由（裁决 D4）：热点与心理词复用 `/create?view=hotspots|terms`，不扩路由。
 * 组件静态导入：首屏只有这五页，代码分割在本卡没有收益。
 */
export const routes = [
  { path: '/', name: 'home', component: CreateView },
  { path: '/login', name: 'login', component: LoginView },
  { path: '/me', name: 'me', component: MeView },
  { path: '/admin', name: 'admin', component: AdminView },
  { path: '/create', name: 'create', component: CreateView },
]

/**
 * 登录态落点：ADMIN 直达后台，其余（USER/GUEST/anonymous）进创作页（裁决 D4）。
 * 为什么单独抽出来：守卫与“登录成功后跳转”必须同源，否则两处各写一份角色判断必然漂移。
 * @param {string} phase auth store 的 phase
 * @returns {string} 目标路径
 */
export function landingPathFor(phase) {
  return phase === 'admin' ? '/admin' : '/create'
}

/**
 * 装配全局守卫：只做身份恢复与角色准入，不做服务端跳转（裁决 D4）。
 * @param {import('vue-router').Router} router 目标 router 实例
 */
export function installGuards(router) {
  router.beforeEach(async (to) => {
    const auth = useAuthStore()
    // 首次导航先恢复身份（先 me 后 guest/quota），恢复完成前不渲染角色相关内容
    if (!auth.restored) await auth.restore()

    if (to.path === '/') return landingPathFor(auth.phase)

    if (to.path === '/login') {
      // 已登录用户不需要登录页，直接回自己的落点
      return auth.isAuthenticated ? landingPathFor(auth.phase) : true
    }

    if (to.path === '/me') {
      if (auth.isUser) return true
      if (auth.isAdmin) return '/admin'
      return { path: '/login', query: { reason: 'me', redirect: '/me' } }
    }

    if (to.path === '/admin') {
      if (auth.isAdmin) return true
      // USER 回创作页并留下无权限标记；GUEST/anonymous 进登录
      if (auth.isUser) return { path: '/create', query: { denied: 'admin' } }
      return { path: '/login', query: { reason: 'admin', redirect: '/admin' } }
    }

    // /create：anonymous/GUEST 允许浏览外壳，由页面自己弹认证窗（裁决 D4）
    return true
  })
}

/**
 * 创建应用 router。
 * @param {import('vue-router').RouterHistory} [history] 默认浏览器 history；测试传内存 history
 * @returns {import('vue-router').Router}
 */
export function createAppRouter(history = createWebHistory()) {
  const router = createRouter({ history, routes })
  installGuards(router)
  return router
}

export default createAppRouter()
