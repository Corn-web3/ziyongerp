import React, { useEffect, useId, useRef, useState } from 'react'
import { api, displayValue } from './ui'
import ResultGallery, { FailedEdits } from './ResultGallery'
import WritebackPanel from './WritebackPanel'
import ImageManager from './ImageManager'
import { needsSceneReview, target } from './imagePlan'
import AttributeReview from './AttributeReview'
import './result-content.css'

function Comparison({ label, before, after, current, verified }) {
  return <div className="comparison">
    <div className="comparison-heading">
      <strong>{label}</strong>
      <span className={'verification ' + (verified ? 'matched' : '')}>
        {verified === true ? '已核对' : verified === false ? '未核对一致' : '生成建议'}
      </span>
    </div>
    <div className="value-pair">
      <div><small>妙手原值</small><p>{displayValue(before)}</p></div>
      <div><small>生成值</small><p>{displayValue(after)}</p></div>
    </div>
    {verified === false && <p className="readback-value">当前回读值　{displayValue(current)}</p>}
  </div>
}

export function writebackLabel(result, raw) {
  if (result.outcome === 'complete') return '已核对一致'
  if (result.outcome === 'conflict') return '需要核对'
  if (result.outcome === 'pending') return '尚未全部写回'
  if (raw && !raw.writeback) return '未收到写回回执'
  return '待核对'
}

const previewSections = [
  { key: 'titles', label: '标题' },
  { key: 'attributes', label: '属性' },
  { key: 'images', label: '图片' },
  { key: 'specs', label: '规格' },
  { key: 'reviews', label: '复核事项' },
  { key: 'other', label: '其他结果' },
]
const generatedSections = [{ key: 'writeback', label: '回传妙手' }, ...previewSections]

function Empty({ children }) {
  return <p className="result-type-empty">{children}</p>
}

function Titles({ items }) {
  if (!items.length) return <Empty>本次返回未提供标题。</Empty>
  return <div className="preview-titles">{items.map((title, i) =>
    <article key={i} className="preview-title">
      <div><strong>{title.label}</strong>{title.before === title.after && <small>沿用原标题</small>}</div>
      <p>{displayValue(title.after)}</p>
    </article>)}</div>
}

function SizeChartRows({ rows }) {
  const fields = [...new Set(rows.flatMap(row => (row.cells || []).map(cell => cell.field)))]
  return <div className="size-chart-scroll"><table className="size-chart-table" aria-label="各尺码的测量值与来源">
    <thead><tr><th scope="col">尺码</th>{fields.map(field => <th key={field} scope="col">{field}</th>)}</tr></thead>
    <tbody>{rows.map(row => <tr key={row.size}><th scope="row">{row.size}</th>
      {fields.map(field => {
        const cell = row.cells?.find(item => item.field === field)
        if (!cell || (cell.g == null && cell.mm == null)) return <td key={field}>待补齐</td>
        const weight = cell.g != null
        const value = weight ? Number(cell.g) : Number(cell.mm) / 10
        const label = cell.basis === 'estimated' ? '推断' : cell.basis === 'reported' ? '资料值' : '来源未注明'
        return <td key={field}><strong>{value.toLocaleString('zh-CN', { maximumFractionDigits: 4 })} {weight ? 'g' : 'cm'}</strong>
          {cell.reason ? <details><summary>{label}</summary><p>{cell.reason}</p></details> : <small>{label}</small>}
        </td>
      })}
    </tr>)}</tbody>
  </table></div>
}

function Specifications({ measurements, chart, hasPackagingRepair }) {
  const hasChart = chart && (chart.status || chart.rows?.length || chart.size_rows?.length)
  if (!measurements.length && !hasChart) return <Empty>本次返回未提供规格、尺寸或尺码表。</Empty>
  return <>
    {measurements.length > 0 && <section className="detail-section"><h3>规格与尺寸</h3>
      {hasPackagingRepair && <p className="result-note">这里显示生成时的包装数据。请到「回传妙手」的「查看修复记录」核对预检重估后的数值和依据。</p>}
      <div className="measurements">{measurements.map((m, i) => <div className="measure-row" key={i}>
        <span>{[m.sku, m.kind, m.label].filter(Boolean).join(' · ')}</span>
        <strong>{displayValue(m.value)} {m.unit}</strong>
      </div>)}</div>
    </section>}
    {hasChart && <section className="detail-section"><h3>尺码表</h3>
      {chart.status && <p>{chart.status}</p>}
      {chart.size_rows?.length > 0 ? <SizeChartRows rows={chart.size_rows} />
        : chart.rows?.map((row, i) => <p key={i} className="chart-row">{displayValue(row)}</p>)}
      {chart.ready_for_writeback === false && chart.issues?.length > 0 &&
        <ul className="review-list">{chart.issues.map((issue, i) => <li key={i}>{displayValue(issue)}</li>)}</ul>}
      {chart.writeback_issues?.length > 0 &&
        <div><h4>回传妙手</h4><ul className="review-list">{chart.writeback_issues.map((issue, i) =>
          <li key={i}>{displayValue(issue)}</li>)}</ul></div>}
    </section>}
  </>
}

function OtherResults({ result, raw }) {
  return <>
    <section className="detail-section"><h3>扣子工作流的写回回执</h3>
      <p className="writeback-label">{writebackLabel(result, raw)}</p>
      {result.message && <p className="result-note">{result.message}</p>}
      {result.changes?.map((change, i) => <Comparison key={i} {...change} label={change.label || change.field} />)}
    </section>
    <section className="detail-section"><h3>扣子原始返回 JSON</h3>
      {raw == null ? <Empty>这条记录没有保存原始返回。</Empty> :
        <pre className="result-return-json" tabIndex={0} aria-label="扣子原始返回 JSON">{JSON.stringify(raw, null, 2)}</pre>}
    </section>
  </>
}

// A saved image changes the generation ID and invalidates every old approval.
// Keep just the tab location on that transition, never the old preflight state.
export default function ResultContent(props) {
  const [updated, setUpdated] = useState(null)
  const generation = props.product?.generation_id
  return <ResultRevision key={generation} {...props} feedback={updated?.generation === generation ? updated?.message : null}
    onSaved={(detail, message) => {
      setUpdated({ generation: detail.generation_id, message })
      props.onDetail(detail)
      props.onReload()
    }} />
}

function ResultRevision({ result, raw, product, onReload, onSaved, feedback }) {
  const [imageDraft, setImageDraft] = useState(null)
  const [imageBusy, setImageBusy] = useState('')
  const sections = product?.has_generation ? generatedSections : previewSections
  const { titles = [], images = [], main_images: previewImages = [], measurements = [], size_chart: chart, reviews = [], attribute_review: attributes } = result
  const [historical, setHistorical] = useState(null)
  const [attributeError, setAttributeError] = useState('')
  const [attempt, setAttempt] = useState(0)
  const required = attributes?.filter(row => row.required && row.status !== 'inactive') ?? historical?.rows
  const failedEdits = images.filter(image => image.erase_failure)
  const originalCount = previewImages.filter(image => image.kind === '补充原图').length
  const waitingScenes = Array.isArray(result.image_plan?.items) ? result.image_plan.items.filter(needsSceneReview).length : 0
  const imageShortfall = previewImages.length < target && product?.has_generation
    ? `回传需要 ${target} 张主图，当前有 ${previewImages.length} 张，还缺 ${target - previewImages.length} 张。` +
      (waitingScenes ? `请前往「图片」核对 ${waitingScenes} 张待确认的 AI 场景图。` : '') : ''
  const counts = {
    titles: titles.length,
    images: previewImages.length,
    specs: measurements.length + Number(Boolean(chart?.status || chart?.rows?.length || chart?.size_rows?.length)),
    attributes: required?.length,
    reviews: reviews.length,
  }
  const [selected, setSelected] = useState(() => feedback ? 'images' : product?.has_generation
    ? 'writeback'
    : previewSections.find(({ key }) => counts[key] > 0)?.key || 'other')
  const productId = product?.id
  const generation = product?.generation_id
  useEffect(() => {
    if (selected !== 'attributes' || attributes != null || historical || !productId || !generation) return
    const controller = new AbortController()
    setAttributeError('')
    api('/api/products/' + encodeURIComponent(productId) + '/attributes', 'GET', controller.signal)
      .then(data => {
        if (controller.signal.aborted) return
        if (data.generation_id !== generation) throw new Error('商品已有新的生成结果，请刷新页面。')
        setHistorical(data)
      })
      .catch(error => { if (!controller.signal.aborted) setAttributeError(error.message) })
    return () => controller.abort()
  }, [selected, attributes, historical, productId, generation, attempt])
  const [approvedPids, setApprovedPids] = useState([])
  // Keep acknowledgement across tab switches while inspecting the chart.
  const [viewedId, setViewedId] = useState(product?.preflight?.preflight_id)
  function toggleCorrection(pid) {
    setApprovedPids(current => current.includes(pid) ? current.filter(value => value !== pid) : [...current, pid])
  }
  const id = useId()
  const tabs = useRef(null)
  function navigate(event, index) {
    const last = sections.length - 1
    let next
    switch (event.key) {
      case 'ArrowRight': next = index === last ? 0 : index + 1; break
      case 'ArrowLeft': next = index === 0 ? last : index - 1; break
      case 'Home': next = 0; break
      case 'End': next = last; break
      default: return
    }
    event.preventDefault()
    setSelected(sections[next].key)
    tabs.current.querySelectorAll('[role=tab]')[next].focus()
  }

  return <div className="typed-result">
    <div className="result-type-tabs" ref={tabs} role="tablist" aria-label="生成结果类型">
      {sections.map(({ key, label }, index) => <button key={key} type="button" role="tab"
        id={id + '-tab-' + key} aria-label={label} aria-selected={selected === key}
        aria-controls={id + '-panel-' + key} tabIndex={selected === key ? 0 : -1}
        onClick={() => setSelected(key)} onKeyDown={event => navigate(event, index)}>
        {label}{(key === 'images' || (key === 'attributes' && required != null) || counts[key] > 0) && <small aria-hidden="true">{counts[key]}</small>}
      </button>)}
    </div>
    {sections.map(({ key }) => <div key={key} id={id + '-panel-' + key} role="tabpanel"
      aria-labelledby={id + '-tab-' + key} tabIndex={0} className="result-type-panel" hidden={selected !== key}>
      {(selected === key || (key === 'images' && (imageDraft || imageBusy))) && <>
        {key === 'titles' && <Titles items={titles} />}
        {key === 'images' && <ImageManager plan={result.image_plan} product={product || {}} onSaved={onSaved} onReload={onReload}
          feedback={feedback} draft={imageDraft} setDraft={setImageDraft} busy={imageBusy} setBusy={setImageBusy}>
          {previewImages.length > 0 && <ResultGallery entries={previewImages} title="回传主图"
            summary={`AI 候选图 ${previewImages.length - originalCount} 张 · 补充原图 ${originalCount} 张`} />}
          {imageShortfall && <p className="result-type-empty">{imageShortfall}</p>}
          {failedEdits.length > 0 && <FailedEdits images={failedEdits} />}
          {!previewImages.length && !failedEdits.length && !imageShortfall && <Empty>暂无可预览的候选图或商品原图。</Empty>}
        </ImageManager>}
        {key === 'specs' && <Specifications measurements={measurements} chart={chart}
          hasPackagingRepair={product?.preflight_available && product.preflight?.patches?.some(patch => patch.kind === 'packaging')} />}
        {key === 'attributes' && (required != null || !generation
          ? <AttributeReview rows={required} fromDraft={historical?.source === 'draft'} />
          : attributeError
            ? <div className="notice warn" role="alert"><span>{attributeError}</span>
                <button className="text-btn" onClick={() => setAttempt(n => n + 1)}>重新读取</button></div>
            : <p className="result-type-empty" role="status">正在读取类目必填属性…</p>)}
        {key === 'reviews' && (reviews.length
          ? <ul className="review-list">{reviews.map((text, i) => <li key={i}>{displayValue(text)}</li>)}</ul>
          : <Empty>本次返回没有待复核事项。</Empty>)}
        {key === 'other' && <OtherResults result={result} raw={raw} />}
        {key === 'writeback' && <WritebackPanel product={product} onReload={onReload} imageShortfall={imageBusy ? '图片正在处理，请稍后回传。'
          : imageDraft ? '图片选图尚未保存，请先到「图片」保存或撤销调整。' : imageShortfall}
          viewedId={viewedId} setViewedId={setViewedId}
          approvedPids={approvedPids} onToggleCorrection={toggleCorrection} />}
      </>}
    </div>)}
  </div>
}
