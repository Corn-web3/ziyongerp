import React from 'react'

const paths = {
  layers: ['M4 8.5 12 4l8 4.5-8 4.5z', 'm4 12 8 4.5 8-4.5', 'm4 15.5 8 4.5 8-4.5'],
  grid: ['M3.5 3.5h6.8v6.8H3.5z M13.7 3.5h6.8v6.8h-6.8z M3.5 13.7h6.8v6.8H3.5z M13.7 13.7h6.8v6.8h-6.8z'],
  box: ['m3 7.4 9-5 9 5v9.2l-9 5-9-5z', 'm3 7.4 9 5 9-5 M12 12.4v9 M7.6 4.9l9 5'],
  clock: ['M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0Z', 'M12 6.8V12l3.6 2.2'],
  active: ['m13.2 2-8 12H11l-.4 8 8.2-13h-6z'],
  check: ['m5.2 12 4.4 4.5 9-9'],
  circled: ['M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0Z', 'm8 12 2.8 2.8 5.5-5.6'],
  sync: ['M20.5 6v5.5H15', 'M3.5 18v-5.5H9', 'M5.4 8a7.7 7.7 0 0 1 12.8-2l2.2 3 M3.7 15l2.1 3a7.7 7.7 0 0 0 12.8-2'],
  search: ['M16.7 10a6.7 6.7 0 1 1-13.4 0 6.7 6.7 0 1 1 13.4 0Z', 'm15 15 5.5 5.5'],
  next: ['m9 5 7 7-7 7'],
  close: ['m6 6 12 12 M18 6 6 18'],
  play: ['m7 4.5 12 7.5-12 7.5z'],
  info: ['M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0Z', 'M12 10.5v5 M12 7.2v.2'],
  shop: ['m4 9 1.4-5h13.2L20 9 M4 9h16 M5.5 10v9.5h13V10 M10 19.5v-6h4v6'],
  image: ['M4 4h16v16H4z', 'm4 16 5-5 4 4 2.3-2.3 4.7 4.7', 'M15.5 8.2v.3'],
  filter: ['M4 7h16 M7 12h10 M10 17h4'],
  arrow: ['M4 12h16 m-6-6 6 6-6 6'],
}

export function Icon({ name, size = 18, className = '' }) {
  return <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.65" strokeLinecap="round" strokeLinejoin="round" className={className} aria-hidden="true">
    {paths[name]?.map((d, i) => <path key={i} d={d} />)}
  </svg>
}

export const statuses = {
  pending: { label: '未生成', icon: 'clock' },
  running: { label: '生成中', icon: 'active' },
  completed: { label: 'AI 已完成', icon: 'circled' },
}

export function Status({ status }) {
  return <span className={'status ' + status}><i />{statuses[status]?.label || '未生成'}</span>
}

export function RerunButton({ product, pendingAction, onSubmit }) {
  if (!product.can_rerun) return null
  return <button type="button" className="run-btn" disabled={Boolean(pendingAction)}
    aria-label={'重新执行，' + (product.title || product.draft_id)} onClick={() => onSubmit(product, 'rerun')}>
    <Icon name="sync" size={13} />{pendingAction === 'rerun' ? '提交中' : '重新执行'}
  </button>
}

export function formatTime(value, full = false) {
  if (!value) return '—'
  const d = new Date(value)
  if (Number.isNaN(d.valueOf())) return String(value)
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit',
    ...(full && { year: 'numeric' }), hour: '2-digit', minute: '2-digit', hour12: false,
  }).format(d)
}

export function displayValue(v) {
  if (v === undefined || v === null || v === '') return '空'
  if (Array.isArray(v)) return v.map(displayValue).join('、') || '空'
  if (typeof v === 'object') return Object.entries(v).map(([k, item]) => k + '：' + displayValue(item)).join(' · ') || '空'
  return String(v)
}

export function ProductImage({ url, title }) {
  const [failedUrl, setFailedUrl] = React.useState(null)
  return <span className="product-img">
    {url && url !== failedUrl
      ? <img src={url} alt="" loading="lazy" referrerPolicy="no-referrer" onError={() => setFailedUrl(url)} />
      : <Icon name="box" size={24} />}
  </span>
}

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
