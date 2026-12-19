import { http } from './http.js'

/**
 * 认证端点：只描述路径与请求体，Cookie/CSRF/错误信封全部由 http.js 负责（裁决 D2）。
 * 后端契约为 12f 已冻结的 38 条路由之一：register 201、login 200、logout 204、
 * me 200、password 204。
 */

/** 读取当前主体；401 表示既非 USER/ADMIN（后续由 store 继续探游客额度）。 */
export function me() {
  return http.get('/auth/me')
}

/**
 * 注册新账号。
 * @param {{email: string, password: string}} credentials 邮箱与明文密码（仅走 HTTPS/同源）
 */
export function register({ email, password }) {
  return http.post('/auth/register', { email, password })
}

/**
 * 账号登录。
 * @param {{email: string, password: string}} credentials 邮箱与明文密码
 */
export function login({ email, password }) {
  return http.post('/auth/login', { email, password })
}

/** 登出：删除身份与 CSRF Cookie（12f §4），204。 */
export function logout() {
  return http.post('/auth/logout')
}

/**
 * 自助改密：只有 current_password/new_password 两个字段，成功 204。
 * 旧密错 401 `invalid_credentials`；不合规 422 `invalid_auth_request`。
 * @param {{currentPassword: string, newPassword: string}} payload 前后端字段名不同，在这里映射
 */
export function changePassword({ currentPassword, newPassword }) {
  return http.post('/auth/password', {
    current_password: currentPassword,
    new_password: newPassword,
  })
}
