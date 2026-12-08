import React, { useEffect, useRef, useState } from 'react'
import { api, watchProductDetail } from './api'
import { formatTime, Icon } from './ui'
import { GuideNotice, useGuideSettings } from './GuideSettings'
import { AttributeWriteback, conflictApprovalKeys } from './AttributeReview'
import { preflightRequest, preflightSnapshot, writebackPlan } from './preflight'

const statusLabels = {
  success: '回传成功',
  failed: '回传失败',
  unknown: '回传结果待核实',
  running: '正在回传',
}

const preflightLabels = {
  running: '正在预检并尝试修复',
  passed: '回传预检通过',
  review: '预检发现待确认项',
  failed: '预检未完成',
  stale: '请重新预检',
}

// Saved image preflights may still contain directions to the retired review queue.
function preflightText(text) {
  return text?.startsWith('图片预检未通过') ? text.replace('请逐张审核或补充图片。', '') : text
}

function Preflight({ report, pending, disabled, onCheck, error, stale, onReview }) {
  const status = pending ? 'running' : stale ? 'stale' : report?.status
  const running = status === 'running'
  const warn = status === 'review' || status === 'failed' || status === 'stale' || onReview
  const patches = report?.patches || []
  const hasPackagingRepair = patches.some(patch => patch.kind === 'packaging')
  const message = preflightText(report?.message)
  const issues = (report?.issues || []).map(preflightText).filter(issue => issue !== message)
  const imageShortage = status === 'review' && message?.startsWith('图片预检未通过') && !issues.length
  return <section aria-label="回传预检" className={'notice preflight' + (warn ? ' warn' : status === 'passed' ? '' : ' neutral')}>
    <Icon name={running ? 'sync' : status === 'passed' ? 'circled' : 'info'} size={17} className={running ? 'spin' : ''} />
    <div className="preflight-body">
      <div className="preflight-head">
        <div role="status">
          <strong>{imageShortage ? '图片预检未通过' : preflightLabels[status] || '尚未进行回传预检'}</strong>
          {!running && report?.rounds > 0 && <span> · {report.rounds} 轮检查</span>}
          {!running && report?.updated_at && <time dateTime={report.updated_at}>{formatTime(report.updated_at)}</time>}
        </div>
        {!running && onCheck && <button type="button" className="text-btn" disabled={disabled} onClick={onCheck}>
          <Icon name="sync" size={13} />{report ? '重新检查' : '开始预检'}
        </button>}
      </div>
      {status === 'stale' ? <p role="alert">{stale}</p>
        : !status || running ? <p>预检会核对类目说明书要求。缺少售卖件数时，AI 会逐款重新识图。预检会检查包装尺寸和毛重，尝试补齐缺失的尺寸或重新估算超出允许范围的数值，修复后自动复检。预检不会保存到妙手。</p>
        : <>
          {message && message !== preflightLabels[status] && <p>{imageShortage ? message.replace(/^图片预检未通过，/, '') : message}</p>}
          {issues.length > 0 && <ul>{issues.map((issue, i) => <li key={i}>{issue}</li>)}</ul>}
          {report.package_attempts?.length > 0 && <details>
            <summary>包装重估记录（{report.package_attempts.length} 轮）</summary>
            <ul>{report.package_attempts.map(item => <li key={item.attempt}>
              第 {item.attempt} 轮 · {item.image_count ? `参考 ${item.image_count} 张原图` : '仅参考文字资料'}
              {' · '}通过包装校验 {item.accepted}/{item.requested} 款{item.reason && ' · ' + item.reason}
            </li>)}</ul>
          </details>}
          {onReview && <p role="alert">预检记录已更新，请核对最新结果后再回传。</p>}
          {patches.length > 0 && <details key={report.preflight_id} open={onReview || hasPackagingRepair ? true : undefined}>
            <summary>查看修复记录（{patches.length} 项）</summary>
            <ul>{patches.map((patch, i) => <li key={i}>
              {patch.label || [patch.target, patch.field_label].filter(Boolean).join(' · ')}
              {patch.kind === 'packaging' ? '　' : ' → '}<strong>{patch.value_label ?? patch.value}</strong>
              <div>{patch.kind === 'packaging'
                ? (patch.source === 'rule' ? '规则收敛' : 'AI 重新估算')
                : ({ quantity: 'AI 重新识图', sale_value: '规则精简' })[patch.kind] ||
                  ({ ai: 'AI 判断', default: '默认值', rule: '规则补填' })[patch.source] || '自动补填'}
                {patch.reason && ' · ' + patch.reason}</div>
            </li>)}</ul>
          </details>}
          {onReview && <button type="button" className="text-btn" disabled={disabled} onClick={onReview}>已核对最新结果</button>}
        </>}
      {error && <p role="alert">{error}</p>}
    </div>
  </section>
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

export default function WritebackPanel({ product, onReload, imageShortfall, viewedId, setViewedId }) {
  const endpoint = '/api/products/' + encodeURIComponent(product.id)
  const generation = product.generation_id
  const attributeRows = product.result?.attribute_review || []
  const approvedPids = conflictApprovalKeys(attributeRows)
  const [record, setRecord] = useState(product.writeback)
  const { revision: guideRevision } = useGuideSettings()
  const guide = product.guide
  const preflight = product.preflight
  const snapshot = preflightSnapshot(product)
  const [observed, setObserved] = useState(null)
  const [starting, setStarting] = useState(false)
  const [preflightError, setPreflightError] = useState('')
  const skuPreview = product.result?.sku_submission
  const [outdated, setOutdated] = useState(false)
  const [checking, setChecking] = useState(true)
  const [readError, setReadError] = useState('')
  const [revision, setRevision] = useState(0)
  const [sending, setSending] = useState(false)
  const sendingRef = useRef(false)

  // Keep the report and previews in the parent's single detail snapshot.
  // A newer receipt read must not unlock submission with an old size chart.
  useEffect(() => watchProductDetail(product.id, {
    onData(detail) {
      const currentGeneration = generation && detail.generation_id === generation
      setOutdated(!currentGeneration)
      setRecord(currentGeneration ? detail.writeback : null)
      const latest = preflightSnapshot(detail)
      setObserved(latest)
      const nextStatus = currentGeneration ? (detail.writeback?.status || '') : ''
      const prevStatus = product.writeback?.status || ''
      if (currentGeneration && (latest !== snapshot || nextStatus !== prevStatus)) onReload()
      if (currentGeneration) setViewedId(previous => previous || detail.preflight?.preflight_id)
      setChecking(false)
      setReadError('')
    },
    onError(message) {
      setReadError(message)
      setChecking(false)
    },
    pollAfter: detail => detail.writeback?.status === 'running' && preflightSnapshot(detail) === snapshot ? 2000 : 0,
  }), [snapshot, revision, guideRevision])

  function refreshReceipt() {
    setChecking(true)
    setRevision(n => n + 1)
  }

  async function startPreflight() {
    if (sendingRef.current || busy || outdated || !generation || readError || product.job_status === 'running') return
    sendingRef.current = true
    setStarting(true)
    setPreflightError('')
    try {
      const reply = await api(endpoint + '/preflight', 'POST', undefined, preflightRequest(generation, approvedPids))
      if (!preflightLabels[reply.preflight?.status]) throw new Error('未能确认预检状态，请查看最新结果。')
      setViewedId(reply.preflight.preflight_id)
      setObserved(null)
      onReload()
    } catch (e) {
      setPreflightError(e.message)
      refreshReceipt()
    } finally {
      sendingRef.current = false
      setStarting(false)
    }
  }

  async function submit() {
    if (sendingRef.current || !canSubmit) return
    sendingRef.current = true
    setSending(true)
    try {
      setPreflightError('')
      const { writeback } = await api(endpoint + '/writeback', 'POST', undefined, plan.payload)
      if (!statusLabels[writeback?.status]) throw new Error('服务端尚未返回可确认的回传结果。')
      setRecord(writeback)
      if (writeback.status === 'running') refreshReceipt()
      else onReload()
    } catch (e) {
      const saved = e.responseBody?.writeback
      if (e.status === 409 && !saved) {
        setPreflightError(e.message)
        refreshReceipt()
        onReload()
        return
      }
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
  const inspecting = starting || preflight?.status === 'running'
  const syncing = !outdated && !readError && observed !== snapshot
  const busy = checking || syncing || status === 'running' || inspecting
  const plan = writebackPlan(generation, approvedPids, product.preflight_available, preflight, viewedId)
  const canSubmit = generation && !outdated && !busy && !readError && !imageShortfall && !(guide?.missing && product.preflight_available) &&
    status !== 'success' && product.job_status !== 'running' && product.listed !== false && !!plan.payload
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
    {!outdated && generation && product.preflight_available && (status !== 'success' || preflight?.patches?.length > 0) &&
      <Preflight report={preflight} pending={starting} disabled={busy || !!readError || product.job_status === 'running'}
        onCheck={status === 'success' || product.listed === false ? null : startPreflight} error={preflightError}
        stale={status !== 'success' && (guide?.missing && preflight?.status === 'passed'
          ? '该类目缺少必填说明书，请补充后重新检查。' : plan.stale)}
        onReview={status !== 'success' && plan.replaced ? () => { setViewedId(preflight.preflight_id); setPreflightError('') } : null} />}
    {!outdated && status !== 'success' && guide?.cid && <GuideNotice guide={guide}
      disabled={busy || product.job_status === 'running' || product.listed === false} />}
    {!outdated && status !== 'success' && !inspecting && skuPreview?.error &&
      !preflight?.issues?.includes(skuPreview.error) && preflight?.message !== skuPreview.error &&
      <p className="notice warn" role="status">{skuPreview.error}</p>}
    {!outdated && status !== 'success' && imageShortfall && <p className="notice warn" role="status">{imageShortfall}</p>}
    {!outdated && status !== 'success' && saleSizeAutofill && <div className={'notice' + (saleSizeAutofill.warning ? ' warn' : '')} role="status">
      <Icon name="info" size={17} />
      <div><strong>{saleSizeAutofill.mode === 'split'
        ? `回传时将自动拆分销售规格「${saleSizeAutofill.axis_name}：${saleSizeAutofill.option_name}」`
        : `回传时将自动补填销售规格「${saleSizeAutofill.axis_name} = ${saleSizeAutofill.option_name}」`}</strong>
        <p>{saleSizeAutofill.mode === 'split'
          ? `原草稿该必填规格为空，本次回传将${saleSizeAutofill.source === 'manual' ? '按已确认的映射' : '自动'}拆分规格并同步更新 ${saleSizeAutofill.sku_count} 个 SKU。`
          : `原草稿该必填规格为空，本次回传将自动补填为 ${saleSizeAutofill.option_name}，并同步更新 ${saleSizeAutofill.sku_count} 个 SKU。`}</p>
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
    {!outdated && status !== 'success' && <AttributeWriteback rows={attributeRows} />}
    <div className="writeback-actions">
      {outdated ? <button type="button" className="run-btn" onClick={onReload}>重新读取商品结果</button>
        : <button type="button" className="sync-btn" aria-busy={busy}
            disabled={!canSubmit} onClick={submit}>
            {inspecting ? '预检中…' : checking || syncing ? '正在读取…' : buttonLabel}
          </button>}
      {!outdated && (readError || unsuccessful) && <button type="button" className="text-btn" disabled={checking}
        onClick={refreshReceipt}>查看最新回传记录</button>}
    </div>
    {!outdated && status !== 'success' && !inspecting && !plan.stale && <SkuSubmission preview={skuPreview} />}
  </section>
}
