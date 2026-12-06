import React, { useEffect, useRef, useState } from 'react'
import { api, watchProductDetail } from './api'
import { formatTime, Icon } from './ui'
import { AttributeWriteback } from './AttributeReview'

const statusLabels = {
  success: '回传成功',
  failed: '回传失败',
  unknown: '回传结果待核实',
  running: '正在回传',
}

function SkuSubmission({ preview }) {
  if (!preview?.rows?.length || preview.error) return null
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
  const [skuPreview, setSkuPreview] = useState(product.result?.sku_submission)
  const [outdated, setOutdated] = useState(false)
  const [checking, setChecking] = useState(true)
  const [readError, setReadError] = useState('')
  const [revision, setRevision] = useState(0)
  const [sending, setSending] = useState(false)
  const sendingRef = useRef(false)

  // A user can leave this panel while the server is still saving the draft.
  useEffect(() => watchProductDetail(product.id, {
    onData(detail) {
      const currentGeneration = generation && detail.generation_id === generation
      setOutdated(!currentGeneration)
      setSkuPreview(currentGeneration ? detail.result?.sku_submission : null)
      setRecord(currentGeneration ? detail.writeback : null)
      setChecking(false)
      setReadError('')
    },
    onError(message) {
      setReadError(message)
      setChecking(false)
    },
    pollAfter: detail => generation && detail.generation_id === generation && detail.writeback?.status === 'running' ? 2000 : 0,
  }), [product.id, generation, revision])

  function refreshReceipt() {
    setChecking(true)
    setRevision(n => n + 1)
  }

  async function submit() {
    if (sendingRef.current || checking || outdated || !generation || imageShortfall) return
    sendingRef.current = true
    setSending(true)
    try {
      const payload = { generation_id: generation }
      if (approvedPids.length) payload.approved_attribute_pids = approvedPids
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
  const busy = checking || status === 'running'
  const unsuccessful = status === 'failed' || status === 'unknown'
  const chart = product.result?.size_chart
  const saleSizeAutofill = product.result?.sale_size_autofill
  const changes = product.raw_result?.writeback?.changes
  const hasNativeChart = Array.isArray(changes) && changes.some(change =>
    change?.path?.length === 1 && change.path[0] === 'sizeCharts' && Array.isArray(change.value) && change.value.length > 0)
  const noSizeTemplate = (!hasNativeChart && chart?.template_required === false
    && chart?.ready_for_writeback !== true && chart?.status !== '沿用妙手已有尺码表')
  const sizeRefImages = Array.isArray(chart?.reference_images)
    ? chart.reference_images.filter(img => typeof img?.url === 'string' && /^https?:\/\//i.test(img.url)) : []
  const missingSizeRefs = sizeRefImages.filter(img => !img.in_main_images)
  const recordedAt = record?.finished_at || record?.updated_at
  const buttonLabel = {
    success: '已回传', running: '回传中…', failed: '重新回传妙手', unknown: '核对后重新回传',
  }[status] || '回传妙手'
  return <section className="writeback-panel" aria-label="回传当前商品">
    <p>将本次生成的商品资料保存到妙手采集箱草稿 <strong>{product.draft_id}</strong>。</p>
    {status && <div className={'notice' + (unsuccessful ? ' warn' : '')} role={unsuccessful ? 'alert' : 'status'}>
      <Icon name={status === 'success' ? 'circled' : status === 'running' ? 'sync' : 'info'} size={17} className={status === 'running' ? 'spin' : ''} />
      <div><strong>{status === 'failed' && recordedAt ? '上次回传失败' : statusLabels[status]}</strong>
        {!sending && record.message && <p>{record.message}</p>}
        {!sending && recordedAt && <small>{formatTime(recordedAt, true)}</small>}
      </div>
    </div>}
    {readError && <p role="alert">读取回传记录失败。{readError}</p>}
    {outdated && <p role="alert">请重新读取这件商品的生成结果后再回传。</p>}
    {!outdated && status !== 'success' && skuPreview?.error && <p className="notice warn" role="status">{skuPreview.error}</p>}
    {!outdated && status !== 'success' && imageShortfall && <p className="notice warn" role="status">{imageShortfall}</p>}
    {!outdated && status !== 'success' && saleSizeAutofill && <div className={'notice' + (saleSizeAutofill.warning ? ' warn' : '')} role="status">
      <Icon name="info" size={17} />
      <div><strong>回传时将自动补填销售规格「{saleSizeAutofill.axis_name} = {saleSizeAutofill.option_name}」</strong>
        <p>原草稿该必填规格为空，本次回传将自动补填为 {saleSizeAutofill.option_name}，并同步更新 {saleSizeAutofill.sku_count} 个 SKU。</p>
        {saleSizeAutofill.warning && <p>{saleSizeAutofill.warning}</p>}
      </div>
    </div>}
    {!outdated && status !== 'success' && noSizeTemplate && <div className="notice" role="status">
      <Icon name="info" size={17} />
      <div><strong>该类目在妙手不强制尺码表模板</strong>
        <p>若妙手未提供该类目的尺码模板，本次回传将跳过尺码表字段；发布到 Temu 前请确认轮播图包含合规的尺寸图。</p>
        {sizeRefImages.length > 0 && (missingSizeRefs.length === 0
          ? <p>本次 5 张主图中已包含原资料尺寸参考图，请确认无中文文字。</p>
          : <div className="size-ref-images">
              <p>原资料中发现 {missingSizeRefs.length} 张尺寸参考图未在本次 5 张主图中，可在妙手补传或翻译后加入轮播图：</p>
              <ul>{missingSizeRefs.map((img, i) => <li key={img.url}>
                <a href={img.url} target="_blank" rel="noopener noreferrer">
                  <img src={img.url} alt={`尺寸参考图 ${i + 1}`} loading="lazy" />
                  <span>尺寸参考图 {i + 1}</span>
                </a>
              </li>)}</ul>
            </div>)}
      </div>
    </div>}
    {!outdated && status !== 'success' && !hasNativeChart && !noSizeTemplate && chart?.ready_for_writeback === false &&
      <p>{chart.generation_complete || chart.required ? '回传时会按妙手当前模板检查每个尺码，并自动补齐可估算的必填值。可在「规格」查看补齐后的数值和依据。'
        : '尺码表待核实。回传时会保留草稿已有的尺码表。'}</p>}
    {!outdated && status !== 'success' && !hasNativeChart && chart?.ready_for_writeback !== false &&
      chart?.size_rows?.length > 0 && <p>本次将按妙手模板回传 {chart.size_rows.length} 个尺码。可在「规格」查看各项数值及推断依据。</p>}
    {!outdated && status !== 'success' && !noSizeTemplate && chart?.status === '待补齐' && chart.ready_for_writeback !== false && !chart.rows?.length && !chart.size_rows?.length && !hasNativeChart &&
      <p>{chart.required ? '这件商品的尺码表为必填，请重新生成完整尺码表后回传。'
        : '扣子本次未生成尺码行。回传会保留草稿已有的尺码表。'}</p>}
    {!outdated && status !== 'success' && <AttributeWriteback rows={product.result?.attribute_review || []}
      approved={approvedPids} onToggle={onToggleCorrection} disabled={checking || status === 'running' || !!readError} />}
    <div className="writeback-actions">
      {outdated ? <button type="button" className="run-btn" onClick={onReload}>重新读取商品结果</button>
        : <button type="button" className="sync-btn" aria-busy={busy}
            disabled={busy || !!readError || !!imageShortfall || status === 'success'} onClick={submit}>
            {checking ? '正在读取…' : buttonLabel}
          </button>}
      {!outdated && (readError || unsuccessful) && <button type="button" className="text-btn" disabled={checking}
        onClick={refreshReceipt}>查看最新回传记录</button>}
    </div>
    {!outdated && status !== 'success' && <SkuSubmission preview={skuPreview} />}
  </section>
}
