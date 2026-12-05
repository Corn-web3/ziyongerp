import React, { useEffect, useRef, useState } from 'react'
import { api, formatTime, Icon, ProductImage, Status } from './ui'
import ResultContent, { writebackLabel } from './ResultContent'
import OriginalContent, { originalImageUrl } from './OriginalContent'

function Recovery({ id, options, onResolved }) {
  const [confirmNoWrite, setConfirmNoWrite] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const receipt = useRef(null)

  async function resolve(resolution) {
    if (busy) return
    const payload = { resolution }
    if (resolution === 'receipt') {
      try {
        payload.result = JSON.parse(receipt.current.value)
        if (!payload.result || typeof payload.result !== 'object' || Array.isArray(payload.result)) throw new Error()
      } catch {
        setError('请输入扣子结束节点输出的完整商品 JSON 对象。')
        receipt.current.focus()
        return
      }
    }
    setBusy(true)
    setError('')
    try {
      await api('/api/products/' + encodeURIComponent(id) + '/resolve', 'POST', undefined, payload)
      if (receipt.current) receipt.current.value = ''
      setConfirmNoWrite(false)
      await onResolved()
    } catch (e) {
      setError(e.message)
    } finally {
      setBusy(false)
    }
  }

  return <details className="recovery">
    <summary>异常处理</summary>
    <div className="recovery-options">
      {options.includes('regenerate') && <button className="run-btn" disabled={busy} onClick={() => resolve('regenerate')}>资料已更新，重新生成</button>}
      {options.includes('no_write') && (confirmNoWrite
        ? <div className="confirm-unlock"><p>请确认已在扣子运行记录中核实本次没有写入妙手。确认后会解锁这件商品，可回到列表手动执行。</p>
          <div><button className="run-btn" disabled={busy} onClick={() => resolve('no_write')}>已核实未写入，确认解锁</button>
            <button className="text-btn" disabled={busy} onClick={() => setConfirmNoWrite(false)}>取消</button></div>
        </div>
        : <button className="run-btn" disabled={busy} onClick={() => { setError(''); setConfirmNoWrite(true) }}>已核实未写入，解锁商品</button>)}
      {options.includes('receipt') && <form className="receipt" onSubmit={e => { e.preventDefault(); resolve('receipt') }}>
        <label>扣子结束节点的商品 JSON<textarea ref={receipt} required rows={3} spellCheck={false} placeholder="粘贴本次执行结果，可回读妙手核对" /></label>
        <button className="run-btn" disabled={busy}>回读核对结果</button>
      </form>}
      {error && <p className="token-error" role="alert">{error}</p>}
    </div>
  </details>
}

function Drawer({ title, onClose, opener, children }) {
  const dialog = useRef(null)
  useEffect(() => {
    const el = dialog.current
    const previousOverflow = document.body.style.overflow
    const trigger = opener || document.activeElement
    el.showModal()
    document.body.style.overflow = 'hidden'
    return () => {
      el.close()
      document.body.style.overflow = previousOverflow
      if (trigger?.isConnected) trigger.focus({ preventScroll: true })
    }
  }, [opener])
  return <dialog className="drawer" ref={dialog} aria-labelledby="drawer-title" onCancel={e => {
    if (e.currentTarget === e.target) { e.preventDefault(); onClose() }
  }} onClick={e => {
    if (e.target === dialog.current && e.clientX < dialog.current.getBoundingClientRect().left) onClose()
  }}>
    <header className="drawer-top"><h2 id="drawer-title">{title}</h2><button type="button" className="icon-btn" onClick={onClose} autoFocus aria-label="关闭详情"><Icon name="close" /></button></header>
    <div className="drawer-content">{children}</div>
  </dialog>
}

export function OriginalDrawer({ row, opener, onClose }) {
  const [draft, setDraft] = useState(null)
  const [error, setError] = useState('')
  const [retry, setRetry] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    api('/api/products/' + encodeURIComponent(row.id) + '/original', 'GET', controller.signal)
      .then(data => {
        if (controller.signal.aborted) return
        if (!data.draft || typeof data.draft !== 'object' || Array.isArray(data.draft)) throw new Error('妙手返回的草稿格式异常。')
        setDraft(data.draft)
      })
      .catch(e => { if (!controller.signal.aborted) setError(e.message) })
    return () => controller.abort()
  }, [row.id, retry])

  const draftTitle = typeof draft?.title === 'string' ? draft.title.trim() : ''
  const firstImage = Array.isArray(draft?.imgUrls) ? draft.imgUrls[0] : null
  const imageUrl = originalImageUrl(firstImage) || originalImageUrl(draft?.thumbnail) || row.image_url
  return <Drawer title="妙手商品原始详情" opener={opener} onClose={onClose}>
    <div className="detail-product"><ProductImage url={imageUrl} /><h3>{draftTitle || row.title || '无标题商品'}</h3></div>
    <dl className="metadata">
      <div><dt>店铺</dt><dd>{row.shop_name || row.shop_id}</dd></div>
      <div><dt>草稿 ID</dt><dd>{row.draft_id}</dd></div>
    </dl>
    {error ? <div className="notice warn" role="alert"><Icon name="info" size={16} /><span>{error}</span>
      <button type="button" className="text-btn" onClick={() => { setError(''); setRetry(n => n + 1) }}>重试</button></div>
      : draft ? <OriginalContent draft={draft} /> : <p className="muted" role="status">正在读取妙手原始详情…</p>}
  </Drawer>
}

export default function ProductDrawer({ id, row, onClose, onChanged }) {
  const [detail, setDetail] = useState(null)
  const [error, setError] = useState('')
  const [reload, setReload] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    let timer
    async function load() {
      try {
        const d = await api('/api/products/' + encodeURIComponent(id), 'GET', controller.signal)
        if (!controller.signal.aborted) {
          setDetail(d)
          setError('')
          if (d.job_status === 'running') timer = setTimeout(load, 1800)
        }
      } catch (e) {
        if (!controller.signal.aborted) setError(e.message)
      }
    }
    load()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [id, row?.status, row?.job_status, row?.last_run_at, row?.generated_at, reload])

  const p = detail || row
  return <Drawer title={p?.has_generation ? '扣子生成结果' : '商品执行详情'} onClose={onClose}>
      {p && <>
        <div className="detail-product"><ProductImage url={p.image_url} /><div><Status status={p.job_status === 'running' ? 'running' : p.status} /><h3>{p.title || '无标题商品'}</h3></div></div>
        <dl className="metadata">
          <div><dt>店铺</dt><dd>{p.shop_name || p.shop_id}</dd></div>
          <div><dt>草稿 ID</dt><dd>{p.draft_id}</dd></div>
          <div><dt>最近执行</dt><dd>{formatTime(p.last_run_at, true)}</dd></div>
          {p.generated_at && <div><dt>生成完成时间</dt><dd>{formatTime(p.generated_at, true)}</dd></div>}
          {detail?.result && <div><dt>扣子工作流写回</dt><dd>{writebackLabel(detail.result, detail.raw_result)}</dd></div>}
          {p.listed === false && <div><dt>采集箱</dt><dd>已移出，结果已保留</dd></div>}
        </dl>
        {p.stage && p.stage !== p.error && p.stage !== detail?.result?.message && <p className="stage-line"><Icon name={p.status === 'running' ? 'sync' : 'info'} size={16} />{p.stage}</p>}
        {p.error && p.error !== detail?.result?.message && <p className="notice warn"><Icon name="info" size={16} />{p.error}</p>}
      </>}
      {error ? <div className="notice warn" role="alert"><span>{error}</span><button className="text-btn" onClick={() => setReload(v => v + 1)}>重试</button></div>
        : !detail ? <p className="muted">正在读取详情…</p>
        : detail.result ? <ResultContent key={detail.generation_id} result={detail.result} raw={detail.raw_result} product={detail} onReload={() => setReload(n => n + 1)} />
        : detail.job_status === 'running' ? <p className="muted">任务进行中，结果会在此更新。</p>
        : !detail.error && <p className="muted">这件商品还没有生成结果。</p>}
      {!error && detail?.recovery_options?.length > 0 &&
        <Recovery id={id} options={detail.recovery_options} onResolved={async () => { setReload(v => v + 1); await onChanged() }} />}
  </Drawer>
}
