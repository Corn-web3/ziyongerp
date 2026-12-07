import React from 'react'

const paths = {
  guide: ['M12 6C9 4 6 4 2 5v14c4-1 7-1 10 1 3-2 6-2 10-1V5c-4-1-7-1-10 1v14'],
  external: ['M14 4h6v6 M20 4 10 14 M10 5H5v14h14v-5'],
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
  stop: ['M7 5h10a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2Z'],
  info: ['M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0Z', 'M12 10.5v5 M12 7.2v.2'],
  shop: ['m4 9 1.4-5h13.2L20 9 M4 9h16 M5.5 10v9.5h13V10 M10 19.5v-6h4v6'],
  image: ['M4 4h16v16H4z', 'm4 16 5-5 4 4 2.3-2.3 4.7 4.7', 'M15.5 8.2v.3'],
  filter: ['M4 7h16 M7 12h10 M10 17h4'],
  arrow: ['M4 12h16 m-6-6 6 6-6 6'],
  key: ['M15 7a4 4 0 1 1-7.8 1.2L3 12.4V16h3.6l1.2-1.2V13h2l1.1-1.1A4 4 0 0 1 15 7Z', 'M14.5 7.5h.01'],
  plus: ['M12 5v14 M5 12h14'],
  edit: ['M12 20h9', 'M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z'],
  trash: ['M3 6h18', 'M8 6V4h8v2', 'M19 6l-1 14H6L5 6', 'M10 11v6 M14 11v6'],
  database: ['M12 3c4.4 0 8 1.3 8 3s-3.6 3-8 3-8-1.3-8-3 3.6-3 8-3Z', 'M4 6v6c0 1.7 3.6 3 8 3s8-1.3 8-3V6', 'M4 12v6c0 1.7 3.6 3 8 3s8-1.3 8-3v-6'],
  eye: ['M2 12s3.6-6 10-6 10 6 10 6-3.6 6-10 6-10-6-10-6Z', 'M12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6Z'],
  eyeOff: ['M3 3l18 18', 'M10.6 10.6a2.5 2.5 0 0 0 3.5 3.5', 'M9.9 5.2A10.3 10.3 0 0 1 12 5c6.4 0 10 7 10 7a16.7 16.7 0 0 1-4.1 4.6', 'M6.6 6.6A16.2 16.2 0 0 0 2 12s3.6 7 10 7a10 10 0 0 0 3.5-.6'],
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

const statusBadges = {
  ...statuses,
  queued: { label: '排队中', icon: 'clock' },
}

const queuedStages = new Set(['等候处理', '等候重新生成', '排队等待扣子空闲'])

export const isRunning = product => product?.job_status === 'running'
export const isQueued = product => isRunning(product) && (
  product.run_state === 'queued'
  || (product.run_state == null && (product.phase === 'queued' || queuedStages.has(product.stage)))
)
export const isGenerating = product => isRunning(product) && !isQueued(product)
export const displayStatus = product => isRunning(product)
  ? (isQueued(product) ? 'queued' : 'running')
  : product?.status

export function Status({ status, queuePosition }) {
  const key = status || 'pending'
  const badge = <span className={'status ' + key}><i />{statusBadges[key]?.label || '未生成'}</span>
  if (key !== 'queued' || queuePosition == null) return badge
  return <span className="status-group">{badge}<span className="queue-order">第 {queuePosition} 位</span></span>
}

export function RerunButton({ product, pendingAction, onSubmit }) {
  if (!product.can_rerun) return null
  return <button type="button" className="run-btn" disabled={Boolean(pendingAction)}
    aria-label={'重新执行，' + (product.title || product.draft_id)} onClick={() => onSubmit(product, 'rerun')}>
    <Icon name="sync" size={13} />{pendingAction === 'rerun' ? '检查中' : '重新执行'}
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

// Conflicts describe a transient state in another request or tab. Do not let
// those notices hide its eventual result or remain after the operation ends.
export function useRequestError(serverError) {
  const [error, setError] = React.useState(null)
  React.useEffect(() => {
    if (error?.status !== 409) return
    const timer = setTimeout(() => setError(null), 5000)
    return () => clearTimeout(timer)
  }, [error])
  const message = error?.status === 409 ? serverError || error.message : error?.message || serverError
  return [message, setError]
}

export { api } from './api'
