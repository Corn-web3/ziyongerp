export async function api(path, method = 'GET', signal, payload = {}) {
  const response = await fetch(path, method === 'GET' ? { signal, cache: 'no-store' } : {
    method, signal, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  })
  const body = await response.json().catch(() => ({}))
  if (!response.ok) {
    const error = new Error(body.error || body.detail || '请求未成功，请稍后再试。')
    error.status = response.status
    error.responseBody = body
    throw error
  }
  return body
}

export async function stopAllCoze() {
  let result
  try {
    result = await api('/api/coze/stop-all', 'POST')
  } catch (error) {
    if (error.status === 404) throw new Error('当前服务尚未加载全部停止功能，请重启工作台后刷新页面。')
    if (!error.status) throw new Error('未收到停止结果，请核对任务列表和扣子运行记录。')
    throw error
  }
  if (typeof result?.message !== 'string' || !result.message.trim() ||
      ![result.stopped, result.queued, result.unconfirmed].every(n => Number.isSafeInteger(n) && n >= 0)) {
    throw new Error('停止结果不完整，请核对任务列表和扣子运行记录。')
  }
  return result
}

// Only this exact GET reads a local SQLite snapshot. Never replay a submission
// or requests for original drafts and attributes, which can contact Miaoshou.
export function watchProductDetail(id, { onData, onError, pollAfter }) {
  const controller = new AbortController()
  const { signal } = controller
  const endpoint = '/api/products/' + encodeURIComponent(id)
  let timer
  let delay = 1000

  async function read() {
    let detail
    try {
      detail = await api(endpoint, 'GET', signal)
      if (signal.aborted) return
      // A truncated 200 response must not replace an existing result or receipt.
      if (detail?.id !== id || !('result' in detail) || !('writeback' in detail)) {
        throw new Error('商品详情响应不完整。')
      }
    } catch (error) {
      if (signal.aborted) return
      if (error.status && ![502, 503, 504].includes(error.status)) {
        onError(error.message)
        return
      }
      onError('暂时无法读取本机工作台的数据，正在自动重试。')
      timer = setTimeout(read, delay)
      delay = Math.min(delay * 2, 12000)
      return
    }
    delay = 1000
    onData(detail)
    const interval = pollAfter?.(detail)
    if (interval > 0) timer = setTimeout(read, interval)
  }

  read()
  return () => { controller.abort(); clearTimeout(timer) }
}
