import React, { useEffect, useRef, useState } from 'react'
import { api, formatTime, Icon } from './ui'
import { AttributeWriteback } from './AttributeReview'

const statusLabels = {
  success: '回传成功',
  failed: '回传失败',
  unknown: '回传结果待核实',
  running: '正在回传',
}

function SkuSubmission({ preview }) {
  if (!preview) return null
  if (preview.error) return <p className="notice warn" role="status">{preview.error}</p>
  if (!preview.rows?.length) return null
  return <section className="sku-submission" aria-label="待回传的 SKU 明细">
    <h3>待回传的 SKU 明细 <small>{preview.rows.length} 款</small></h3>
    <ul>{preview.rows.map(row => <li key={row.key}>
      <strong>{row.name}</strong>
      <div>{row.price != null && <span>供货价 {row.original_price} → {row.price} 元</span>}
        {row.quantity != null && <span>SKU 分类 {row.classification === 1 ? '单品' : '同款多件装'} · 分类数量 {row.quantity} 件 · 共计内含 {row.total} 件</span>}</div>
    </li>)}</ul>
  </section>
}

export default function WritebackPanel({ product, onReload, approvedPids, onToggleCorrection, imageShortfall }) {
  const endpoint = '/api/products/' + encodeURIComponent(product.id)
  const generation = product.generation_id
  const [record, setRecord] = useState(product.writeback)
  const [inventory, setInventory] = useState(product.inventory_warning)
  const [skuPreview, setSkuPreview] = useState(product.result?.sku_submission)
  const [acceptedSignature, setAcceptedSignature] = useState(null)
  const [outdated, setOutdated] = useState(false)
  const [checking, setChecking] = useState(true)
  const [readError, setReadError] = useState('')
  const [revision, setRevision] = useState(0)
  const [sending, setSending] = useState(false)
  const sendingRef = useRef(false)

  // A user can leave this panel while the server is still saving the draft.
  useEffect(() => {
    const controller = new AbortController()
    let timer
    async function readReceipt() {
      try {
        const detail = await api(endpoint, 'GET', controller.signal)
        if (controller.signal.aborted) return
        const currentGeneration = generation && detail.generation_id === generation
        const writeback = currentGeneration ? detail.writeback : null
        setOutdated(!currentGeneration)
        setSkuPreview(currentGeneration ? detail.result?.sku_submission : null)
        setInventory(detail.inventory_warning)
        setRecord(writeback || null)
        setChecking(false)
        setReadError('')
        if (writeback?.status === 'running') timer = setTimeout(readReceipt, 2000)
      } catch (e) {
        if (controller.signal.aborted) return
        setReadError(e.message)
        setChecking(false)
      }
    }
    readReceipt()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [endpoint, generation, revision])

  function refreshReceipt() {
    setChecking(true)
    setRevision(n => n + 1)
  }

  async function submit() {
    if (sendingRef.current || checking || outdated || !generation || imageShortfall || (inventory && !inventoryAccepted)) return
    sendingRef.current = true
    setSending(true)
    try {
      const payload = { generation_id: generation }
      if (approvedPids.length) payload.approved_attribute_pids = approvedPids
      if (inventory && inventoryAccepted) payload.inventory_signature = inventory.signature
      const { writeback } = await api(endpoint + '/writeback', 'POST', undefined, payload)
      if (!statusLabels[writeback?.status]) throw new Error('服务端尚未返回可确认的回传结果。')
      setRecord(writeback)
      if (writeback.status === 'running') refreshReceipt()
      else onReload()
    } catch (e) {
      const saved = e.responseBody?.writeback
      const rejected = e.status >= 400 && e.status < 500 && e.responseBody?.error
      setRecord(saved || { status: rejected ? 'failed' : 'unknown', message: e.message })
      if (saved?.status === 'running') refreshReceipt()
      else if (saved) onReload()
    } finally {
      sendingRef.current = false
      setSending(false)
    }
  }

  const status = sending ? 'running' : record?.status
  const inventoryAccepted = Boolean(inventory?.signature && acceptedSignature === inventory.signature)
  const needsInventoryConsent = Boolean(inventory && !inventoryAccepted)
  const busy = checking || status === 'running'
  const unsuccessful = status === 'failed' || status === 'unknown'
  const chart = product.result?.size_chart
  const changes = product.raw_result?.writeback?.changes
  const hasNativeChart = Array.isArray(changes) && changes.some(change =>
    change?.path?.length === 1 && change.path[0] === 'sizeCharts' && Array.isArray(change.value) && change.value.length > 0)
  const recordedAt = record?.finished_at || record?.updated_at
  const waitingForConsent = needsInventoryConsent && !busy && !readError && !imageShortfall && status !== 'success'
  const buttonLabel = {
    success: '已回传', running: '回传中…', failed: '重新回传妙手', unknown: '核对后重新回传',
  }[status] || '回传妙手'
  return <section className="writeback-panel" aria-label="回传当前商品">
    <p>将本次生成的商品资料保存到妙手采集箱草稿 <strong>{product.draft_id}</strong>。</p>
    {!outdated && status !== 'success' && <SkuSubmission preview={skuPreview} />}
    {status && <div className={'notice' + (unsuccessful ? ' warn' : '')} role={unsuccessful ? 'alert' : 'status'}>
      <Icon name={status === 'success' ? 'circled' : status === 'running' ? 'sync' : 'info'} size={17} className={status === 'running' ? 'spin' : ''} />
      <div><strong>{status === 'failed' && recordedAt ? '上次回传失败' : statusLabels[status]}</strong>
        {!sending && record.message && <p>{record.message}</p>}
        {!sending && recordedAt && <small>{formatTime(recordedAt, true)}</small>}
      </div>
    </div>}
    {readError && <p role="alert">读取回传记录失败。{readError}</p>}
    {outdated && <p role="alert">请重新读取这件商品的生成结果后再回传。</p>}
    {!outdated && status !== 'success' && imageShortfall && <p className="notice warn" role="status">{imageShortfall}</p>}
    {!outdated && status !== 'success' && !hasNativeChart && chart?.ready_for_writeback === false &&
      <p>{chart.generation_complete || chart.required ? '回传时会按妙手当前模板检查每个尺码，并自动补齐可估算的必填值。可在「规格」查看补齐后的数值和依据。'
        : '尺码表待核实。回传时会保留草稿已有的尺码表。'}</p>}
    {!outdated && status !== 'success' && !hasNativeChart && chart?.ready_for_writeback !== false &&
      chart?.size_rows?.length > 0 && <p>本次将按妙手模板回传 {chart.size_rows.length} 个尺码。可在「规格」查看各项数值及推断依据。</p>}
    {!outdated && status !== 'success' && chart?.status === '待补齐' && chart.ready_for_writeback !== false && !chart.rows?.length && !chart.size_rows?.length && !hasNativeChart &&
      <p>{chart.required ? '这件商品的尺码表为必填，请重新生成完整尺码表后回传。'
        : '扣子本次未生成尺码行。回传会保留草稿已有的尺码表。'}</p>}
    {!outdated && status !== 'success' && <AttributeWriteback rows={product.result?.attribute_review || []}
      approved={approvedPids} onToggle={onToggleCorrection} disabled={checking || status === 'running' || !!readError} />}
    {inventory && !outdated && status !== 'success' && <label className="inventory-consent">
      <input type="checkbox" checked={inventoryAccepted} disabled={checking || status === 'running'}
        onChange={event => setAcceptedSignature(event.target.checked ? inventory.signature : null)} />
      <span>妙手保存这件草稿可能清空 {inventory.sku_count} 个 SKU 的库存。我接受本次回传的库存风险。</span>
    </label>}
    <div className="writeback-actions">
      {outdated ? <button type="button" className="run-btn" onClick={onReload}>重新读取商品结果</button>
        : <button type="button" className="sync-btn" aria-busy={busy}
            disabled={busy || !!readError || !!imageShortfall || status === 'success' || needsInventoryConsent} onClick={submit}>
            {checking ? '正在读取…' : waitingForConsent ? '请先勾选库存风险确认' : buttonLabel}
          </button>}
      {!outdated && (readError || unsuccessful) && <button type="button" className="text-btn" disabled={checking}
        onClick={refreshReceipt}>查看最新回传记录</button>}
    </div>
  </section>
}
