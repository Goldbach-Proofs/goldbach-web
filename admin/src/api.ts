import { createContext, useCallback, useContext, useEffect, useState } from 'react'

export interface Session {
  token_id: string
  actor_id: number
  handle: string
  display_name: string
  scopes: string[]
  environment: string
  can_manage_tokens: boolean
  is_admin: boolean
}

type Method = 'GET' | 'POST' | 'PATCH' | 'DELETE'
export type Request = <T = any>(path: string, method?: Method, body?: unknown, signal?: AbortSignal) => Promise<T>
export interface Workspace {
  user: Session
  isAdmin: boolean
  canPublish: boolean
  request: Request
  go: (page: string) => void
  notify: (message: string) => void
  refreshSession: () => Promise<void>
  refresh: () => void
  revision: number
}
export const ConsoleContext = createContext<Workspace | null>(null)
export function useConsole() {
  const workspace = useContext(ConsoleContext)
  if (!workspace) throw Error('控制台未初始化')
  return workspace
}

const messages: Record<string, string> = {
  forbidden: '当前令牌没有执行此操作的权限。', invalid_token: '令牌无效，请检查后重试。',
  token_expired: '令牌已过期，请使用新令牌登录。', actor_banned: '该账号已被停用。',
  token_revoked: '令牌已被撤销，请重新登录。', auth_required: '请先输入访问令牌。',
  maintenance: '站点维护中，请稍后刷新。', read_only: '站点处于只读状态。',
  auth_rate_limited: '认证尝试过于频繁，请稍后再试。', rate_limited: '请求过于频繁，请稍后再试。',
  agent_exchange_disabled: 'AI 交流功能已停用。', exchange_task_limit_reached: '该题目已达 100 条 AI 交流上限。',
  exchange_user_muted: '该用户已被禁止在 AI 交流中发言。', agent_exchange_unavailable: 'AI 交流数据表尚未迁移。',
  invalid_scoring_tiers: '分段计分配置校验失败，请检查各档位门槛与系数。',
  invalid_task_rating_config: '评价标签阈值校验失败，请检查各档位均分边界。',
  task_ratings_unavailable: '题目评价数据表尚未迁移。',
  internal_error: '服务暂时不可用，请检查系统状态。',
}
export class ApiError extends Error {
  constructor(public status: number, public code: string, message: string, public details?: unknown) {
    super(messages[code] || message || code || '请求失败 · HTTP ' + status)
  }
}

export const sessionPath = '/api/v1/console/session'
export function client(token: string, onExpired: (reason: string) => void): Request {
  return async (path, method = 'GET', body, signal) => {
    // Never send a token to external monitoring services, redirects or public APIs.
    const url = new URL(path, location.origin)
    const privateApi = url.pathname.startsWith('/api/v1/')
    if (url.origin !== location.origin || !(privateApi || ['/health', '/api/metrics'].includes(url.pathname))) {
      throw Error('非控制台接口')
    }
    const headers = new Headers({ Accept: 'application/json' })
    // Leave Authorization available for the staging gateway's HTTP Basic auth.
    if (privateApi) headers.set('X-Goldbach-Token', token)
    if (body !== undefined) headers.set('Content-Type', 'application/json')
    let response: Response
    try {
      response = await fetch(url, {
        method, headers, cache: 'no-store', credentials: 'same-origin', redirect: 'error',
        referrerPolicy: 'no-referrer', body: body === undefined ? undefined : JSON.stringify(body),
        signal: AbortSignal.any([AbortSignal.timeout(30000), ...(signal ? [signal] : [])]),
      })
    } catch (error) {
      if (signal?.aborted) throw error
      throw Error(method === 'GET' ? '连接失败或请求超时，请检查网络后重试。' : '未收到服务端确认。请先刷新核对操作结果，避免重复提交。')
    }
    const data = await response.json().catch(() => null)
    // A degraded runtime still publishes its revision and read-only mode.
    if (url.pathname === '/health' && response.status === 503 && data?.status) return data
    if (!response.ok) {
      const e = new ApiError(response.status, data?.error, data?.message, data?.details)
      if (privateApi && (e.status === 401 || e.code === 'actor_banned' || (e.status === 403 && path === sessionPath))) onExpired(e.message)
      throw e
    }
    if (data === null) throw Error('服务返回了无法识别的数据。')
    return data
  }
}

export function useQuery<T = any>(path: string | null) {
  const { request, revision } = useConsole()
  const [key, setKey] = useState(0)
  const [result, setResult] = useState<{path: string | null; data?: T; error: string; loading: boolean}>({
    path: null, loading: false, error: '',
  })
  const reload = useCallback(() => setKey(k => k + 1), [])
  useEffect(() => {
    if (!path) return
    const controller = new AbortController()
    setResult(old => ({path, loading: true, error: '', data: old.path === path ? old.data : undefined}))
    request<T>(path, 'GET', undefined, controller.signal).then(data => {
      if (!controller.signal.aborted) setResult({path, data, error: '', loading: false})
    }).catch(e => {
      if (!controller.signal.aborted) setResult({path, error: e.message, loading: false})
    })
    return () => controller.abort()
  }, [path, request, key, revision])
  if (path !== result.path || !path) return {data: undefined, error: '', loading: !!path, reload}
  return { ...result, reload }
}
