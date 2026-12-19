import { http } from './http.js'

/**
 * 用量端点：只描述路径与请求体（裁决 D2）。
 * 契约：usage me 200，返回后端原字段，前端不做字段改名。
 */

/** 读取当前账号的用量与成本；仅 USER 调用（ADMIN 无“我的”）。 */
export function me() {
  return http.get('/usage/me')
}
