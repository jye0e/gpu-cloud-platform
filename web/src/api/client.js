/**
 * API 客户端
 * 统一封装认证、错误解析、会话失效和后端接口调用
 */

const BASE_URL = ''
const TOKEN_KEY = 'token'
const ADMIN_TOKEN_KEY = 'adminToken'
let loginRedirectPending = false
const memoryValues = new Map()

function readStorage(storage, key) {
  if (memoryValues.has(key)) return memoryValues.get(key) || ''
  try {
    return storage.getItem(key) || ''
  } catch {
    return ''
  }
}

function writeStorage(storage, key, value) {
  memoryValues.set(key, value)
  try {
    storage.setItem(key, value)
  } catch {
    // 浏览器禁用存储时退化为当前页面内存会话
  }
}

function removeStorage(storage, key) {
  memoryValues.set(key, '')
  try {
    storage.removeItem(key)
  } catch {
    // 内存中的空值会遮蔽未能删除的旧存储值
  }
}

// 清理旧版本遗留的原始 API Key 和 localStorage 管理端 Token
try {
  localStorage.removeItem('savedTenantKey')
  localStorage.removeItem('savedAdminKey')
  localStorage.removeItem('adminToken')
  const oldTenantToken = localStorage.getItem(TOKEN_KEY)
  if (oldTenantToken?.startsWith('sk_')) {
    localStorage.removeItem(TOKEN_KEY)
  }
} catch {
  // ignore
}

export function getToken() {
  return readStorage(localStorage, TOKEN_KEY)
}

export function getAdminToken() {
  return readStorage(sessionStorage, ADMIN_TOKEN_KEY)
}

export function setTenantToken(token) {
  writeStorage(localStorage, TOKEN_KEY, token)
}

export function setAdminToken(token) {
  writeStorage(sessionStorage, ADMIN_TOKEN_KEY, token)
}

export function clearTenantSession() {
  removeStorage(localStorage, TOKEN_KEY)
  removeStorage(localStorage, 'savedTenantKey')
}

export function clearAdminSession() {
  removeStorage(sessionStorage, ADMIN_TOKEN_KEY)
  removeStorage(localStorage, ADMIN_TOKEN_KEY)
  removeStorage(localStorage, 'savedAdminKey')
}

export function hasTenantSession() {
  return Boolean(getToken())
}

export function hasAdminSession() {
  return Boolean(getAdminToken())
}

function makeError(message, status = 0) {
  const error = new Error(message || `请求失败${status ? ` (${status})` : ''}`)
  error.status = status
  return error
}

function formatDetail(detail) {
  if (typeof detail === 'string' && detail.trim()) return detail
  if (Array.isArray(detail)) {
    return detail
      .map(item => {
        if (typeof item === 'string') return item
        return item?.msg || item?.message || ''
      })
      .filter(Boolean)
      .join('；')
  }
  if (detail && typeof detail === 'object') {
    return detail.message || detail.msg || ''
  }
  return ''
}

function errorMessage(data, status) {
  const detail = formatDetail(data?.detail)
  const message = formatDetail(data?.message)
  if (detail) return detail
  if (message) return message
  if (typeof data === 'string' && data.trim()) return data.slice(0, 800)
  return `请求失败 (${status})`
}

function handleAuthFailure(status, isAdmin, skipRedirect) {
  const authFailed = status === 401 || (isAdmin && status === 403)
  if (!authFailed || skipRedirect) return

  if (isAdmin) clearAdminSession()
  else clearTenantSession()

  if (loginRedirectPending) return
  if (typeof window === 'undefined') return
  if (window.location.pathname.endsWith('/login')) return

  loginRedirectPending = true
  window.location.replace('/login')
}

async function responseError(resp) {
  const text = await resp.text().catch(() => '')
  let data = {}
  if (text) {
    try {
      data = JSON.parse(text)
    } catch {
      data = text
    }
  }
  return makeError(errorMessage(data, resp.status), resp.status)
}

async function request(url, options = {}) {
  const {
    skipAuthRedirect = false,
    authToken,
    ...fetchOptions
  } = options
  const isAdmin = url.startsWith('/admin/')
  const isPublicLogin = url === '/api/auth/login'
  const token = isPublicLogin
    ? ''
    : authToken !== undefined
      ? authToken
      : isAdmin ? getAdminToken() : getToken()

  const headers = {
    'Content-Type': 'application/json',
    ...(fetchOptions.headers || {}),
  }
  if (token) {
    if (isAdmin) headers['X-Admin-Token'] = token
    else headers.Authorization = `Bearer ${token}`
  }

  let resp
  try {
    resp = await fetch(`${BASE_URL}${url}`, {
      ...fetchOptions,
      headers,
    })
  } catch (err) {
    if (err.name === 'AbortError') throw err
    throw makeError('网络连接失败，请检查网络后重试', 0)
  }

  if (!resp.ok) {
    const err = await responseError(resp)
    handleAuthFailure(resp.status, isAdmin, skipAuthRedirect)
    throw err
  }

  if (resp.status === 204) return null
  const text = await resp.text()
  if (!text) return null
  try {
    return JSON.parse(text)
  } catch {
    return text
  }
}

function xhrError(xhr, fallback) {
  if (xhr.status === 0) return makeError('网络连接中断，请检查网络后重试', 0)
  let data = {}
  try {
    data = JSON.parse(xhr.responseText)
  } catch {
    data = xhr.responseText || {}
  }
  return makeError(errorMessage(data, xhr.status) || fallback, xhr.status)
}

function abortError() {
  const error = new Error('请求已中止')
  error.name = 'AbortError'
  return error
}

// ==================== 认证 API ====================

export const authApi = {
  login: (apiKey) =>
    request('/api/auth/login', {
      method: 'POST',
      body: JSON.stringify({ api_key: apiKey }),
      skipAuthRedirect: true,
    }),
}

// ==================== 管理端 API ====================

export const adminApi = {
  verify: (token) =>
    request('/admin/tenants', {
      authToken: token,
      skipAuthRedirect: true,
    }),

  createTenant: (body) =>
    request('/admin/tenants', { method: 'POST', body: JSON.stringify(body) }),

  listTenants: (includeDeleted) =>
    request(`/admin/tenants${includeDeleted ? '?include_deleted=true' : ''}`),

  getTenant: (tenantId) =>
    request(`/admin/tenants/${tenantId}`),

  rotateTenantKey: (tenantId) =>
    request(`/admin/tenants/${tenantId}/rotate-key`, { method: 'POST' }),

  updateTenantStatus: (tenantId, status) =>
    request(`/admin/tenants/${tenantId}/status?new_status=${status}`, { method: 'PATCH' }),

  getGpuOverview: () =>
    request('/admin/gpu/overview'),

  listNodes: () =>
    request('/admin/nodes'),

  removeNode: (nodeId) =>
    request(`/admin/nodes/${nodeId}`, { method: 'DELETE' }),

  updateTenantQuota: (tenantId, body) =>
    request(`/admin/tenants/${tenantId}/quota`, { method: 'PATCH', body: JSON.stringify(body) }),
}

// ==================== 租户端 - 模型上传 ====================

export const uploadApi = {
  init: (body, signal) =>
    request('/api/tenant/upload_model/init', { method: 'POST', body: JSON.stringify(body), signal }),

  uploadChunk: (taskId, chunkIndex, chunkData, onProgress, signal) =>
    // XHR 提供上传进度；非 2xx 必须读取 detail，失败不能继续推进进度
    new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest()
      const formData = new FormData()
      formData.append('file', chunkData)
      let settled = false

      const cleanup = () => {
        signal?.removeEventListener('abort', handleSignalAbort)
      }
      const finish = (callback, value) => {
        if (settled) return
        settled = true
        cleanup()
        callback(value)
      }
      const handleSignalAbort = () => {
        xhr.abort()
        finish(reject, abortError())
      }

      xhr.open(
        'POST',
        `${BASE_URL}/api/tenant/upload_model/chunk?task_id=${encodeURIComponent(taskId)}&chunk_index=${chunkIndex}`
      )
      const token = getToken()
      if (token) xhr.setRequestHeader('Authorization', `Bearer ${token}`)

      xhr.upload.onprogress = (e) => {
        if (!settled && e.lengthComputable && onProgress) onProgress(e.loaded, e.total)
      }
      xhr.onload = () => {
        if (xhr.status >= 200 && xhr.status < 300) {
          let data = {}
          try { data = JSON.parse(xhr.responseText) } catch { /* 非 JSON 成功响应 */ }
          finish(resolve, data)
          return
        }
        const err = xhrError(xhr, `分片上传失败 (${xhr.status})`)
        handleAuthFailure(xhr.status, false, false)
        finish(reject, err)
      }
      xhr.onerror = () => {
        finish(reject, makeError('分片上传网络错误，请检查网络后重试', 0))
      }
      xhr.ontimeout = () => {
        finish(reject, makeError('分片上传超时，请重试', 0))
      }
      xhr.onabort = () => finish(reject, abortError())

      if (signal) {
        if (signal.aborted) {
          finish(reject, abortError())
          return
        }
        signal.addEventListener('abort', handleSignalAbort, { once: true })
      }
      xhr.send(formData)
    }),

  complete: (taskId, signal) =>
    request(`/api/tenant/upload_model/complete?task_id=${encodeURIComponent(taskId)}`, { method: 'POST', signal }),

  getStatus: (taskId) =>
    request(`/api/tenant/upload_model/status?task_id=${encodeURIComponent(taskId)}`),

  cancel: (taskId) =>
    request(`/api/tenant/upload_model/cancel?task_id=${encodeURIComponent(taskId)}`, { method: 'DELETE' }),

  // ---- 模型库导入 ----
  importModel: (body) =>
    request('/api/tenant/models/import', { method: 'POST', body: JSON.stringify(body) }),

  listImports: () =>
    request('/api/tenant/models/import/tasks'),

  getImportStatus: (taskId) =>
    request(`/api/tenant/models/import/${taskId}`),

  cancelImport: (taskId) =>
    request(`/api/tenant/models/import/${taskId}/cancel`, { method: 'POST' }),
}

// ==================== 租户端 - 部署与服务管理 ====================

export const deployApi = {
  listModels: () =>
    request('/api/tenant/models'),

  deleteModel: (modelId) =>
    request(`/api/tenant/models/${modelId}`, { method: 'DELETE' }),

  listEngines: () =>
    request('/api/tenant/engines'),

  deploy: (body) =>
    request('/api/tenant/deploy', { method: 'POST', body: JSON.stringify(body) }),

  listServices: () =>
    request('/api/tenant/service_info'),

  getServiceDetail: (serviceId) =>
    request(`/api/tenant/service_info/${serviceId}`),

  operate: (body) =>
    request('/api/tenant/service_operate', { method: 'POST', body: JSON.stringify(body) }),

  getLogs: (serviceId, tail = 100) =>
    request(`/api/tenant/service_logs/${serviceId}?tail=${tail}`),
}

// ==================== 租户端 - 资源管理 ====================

export const resourceApi = {
  overview: () =>
    request('/api/tenant/resource_overview'),
}

// ==================== 租户端 - 推理测试 ====================

export const inferenceApi = {
  /**
   * 非流式对话；复用普通请求的 401、网络错误和 detail 解析
   */
  chat: (serviceName, messages, options = {}, modelName = '', signal) =>
    request(`/api/tenant/inference/${encodeURIComponent(serviceName)}/v1/chat/completions`, {
      method: 'POST',
      body: JSON.stringify({
        model: modelName || 'default',
        messages,
        ...options,
      }),
      signal,
    }),

  /**
   * 流式对话 (SSE)
   * 只有收到 [DONE] 才视为正常结束；abort、网络中断、非 2xx 和提前 EOF 分别报错。
   */
  chatStream: (serviceName, messages, options = {}, onChunk, signal, modelName = '') =>
    new Promise((resolve, reject) => {
      const url = `${BASE_URL}/api/tenant/inference/${encodeURIComponent(serviceName)}/v1/chat/completions`
      const xhr = new XMLHttpRequest()
      let settled = false
      let buffer = ''
      let lastIndex = 0

      const cleanup = () => {
        signal?.removeEventListener('abort', handleSignalAbort)
      }
      const finish = (callback, value) => {
        if (settled) return
        settled = true
        cleanup()
        callback(value)
      }
      const closeXhr = () => {
        if (xhr.readyState !== 4) xhr.abort()
      }
      const fail = (err) => {
        finish(reject, err)
        closeXhr()
      }
      const succeed = () => {
        finish(resolve)
        closeXhr()
      }
      const handleSignalAbort = () => {
        xhr.abort()
        fail(abortError())
      }

      xhr.open('POST', url, true)
      xhr.setRequestHeader('Content-Type', 'application/json')
      const token = getToken()
      if (token) xhr.setRequestHeader('Authorization', `Bearer ${token}`)
      xhr.setRequestHeader('Accept', 'text/event-stream')

      const body = JSON.stringify({
        model: modelName || 'default',
        messages,
        stream: true,
        ...options,
      })

      const handleSseLine = (rawLine) => {
        const line = rawLine.endsWith('\r') ? rawLine.slice(0, -1) : rawLine
        if (!line.startsWith('data:')) return
        const data = line.slice(5).trimStart()
        if (!data) return

        if (data === '[DONE]') {
          onChunk?.({ done: true })
          succeed()
          return
        }

        try {
          const parsed = JSON.parse(data)
          if (parsed.error) {
            const message = parsed.error.message || parsed.error.detail || '推理流返回错误'
            fail(makeError(message, xhr.status))
            return
          }
          const delta = parsed.choices?.[0]?.delta || {}
          onChunk?.({
            content: delta.content || '',
            reasoningContent: delta.reasoning_content || '',
            finishReason: parsed.choices?.[0]?.finish_reason,
          })
        } catch (err) {
          if (err instanceof SyntaxError) return // 忽略注释/心跳或不完整 JSON，最终 EOF 会判定失败
          fail(err)
        }
      }

      const consume = (final = false) => {
        const newData = xhr.responseText.slice(lastIndex)
        lastIndex = xhr.responseText.length
        buffer += newData

        const lines = buffer.split('\n')
        buffer = final ? '' : (lines.pop() || '')
        for (const line of lines) {
          if (settled) return
          handleSseLine(line)
        }
        if (final && buffer && !settled) {
          const lastLine = buffer
          buffer = ''
          handleSseLine(lastLine)
        }
      }

      xhr.onreadystatechange = () => {
        if (settled) return

        if (xhr.readyState === 4) {
          if (signal?.aborted) {
            fail(abortError())
            return
          }
          if (xhr.status === 0) {
            fail(makeError('推理网络连接中断，请重试', 0))
            return
          }
          if (xhr.status < 200 || xhr.status >= 300) {
            const err = xhrError(xhr, `推理请求失败 (${xhr.status})`)
            handleAuthFailure(xhr.status, false, false)
            fail(err)
            return
          }
        }

        if (xhr.readyState === 3 || xhr.readyState === 4) {
          consume(xhr.readyState === 4)
        }

        if (xhr.readyState === 4 && !settled) {
          fail(makeError('推理流在 [DONE] 前意外结束，请重试', xhr.status))
        }
      }

      xhr.onerror = () => {
        if (signal?.aborted) fail(abortError())
        else fail(makeError('推理网络错误，连接已中断', 0))
      }
      xhr.ontimeout = () => {
        fail(makeError('推理请求超时', 0))
      }
      xhr.onabort = () => {
        fail(signal?.aborted ? abortError() : makeError('推理请求已中止', 0))
      }

      if (signal) {
        if (signal.aborted) {
          fail(abortError())
          return
        }
        signal.addEventListener('abort', handleSignalAbort, { once: true })
      }

      xhr.send(body)
    }),
}
