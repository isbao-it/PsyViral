import { http } from './http.js'

/**
 * 游客端点：只描述路径与请求体（裁决 D2）。
 * 契约：bootstrap 201、quota 200。
 */

/**
 * 游客 bootstrap：只有用户明确选择“游客体验/先随便逛逛”后才调用。
 * 成功 201，响应体为服务端额度。
 */
export function bootstrap() {
  return http.post('/guest/bootstrap')
}

/** 读取游客额度；401 表示当前不是有效游客（用于刷新恢复判定）。 */
export function quota() {
  return http.get('/guest/quota')
}
