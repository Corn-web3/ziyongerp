import React, { useEffect, useId, useRef, useState } from 'react'
import { api, displayValue } from './ui'
import ResultGallery, { FailedEdits } from './ResultGallery'
import WritebackPanel from './WritebackPanel'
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
const generatedSections = [...previewSections, { key: 'writeback', label: '回传妙手' }]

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

function Specifications({ measurements, chart }) {
  const hasChart = chart && (chart.status || chart.rows?.length > 0)
  if (!measurements.length && !hasChart) return <Empty>本次返回未提供规格、尺寸或尺码表。</Empty>
  return <>
    {measurements.length > 0 && <section className="detail-section"><h3>规格与尺寸</h3>
      <div className="measurements">{measurements.map((m, i) => <div className="measure-row" key={i}>
        <span>{[m.sku, m.kind, m.label].filter(Boolean).join(' · ')}</span>
        <strong>{displayValue(m.value)} {m.unit}</strong>
      </div>)}</div>
    </section>}
    {hasChart && <section className="detail-section"><h3>尺码表</h3>
      {chart.status && <p>{chart.status}</p>}
      {chart.rows?.map((row, i) => <p key={i} className="chart-row">{displayValue(row)}</p>)}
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

export default function ResultContent({ result, raw, product, onReload }) {
  const sections = product?.has_generation ? generatedSections : previewSections
  const { titles = [], images = [], main_images: previewImages = [], measurements = [], size_chart: chart, reviews = [], attribute_review: attributes } = result
  const [historical, setHistorical] = useState(null)
  const [attributeError, setAttributeError] = useState('')
  const [attempt, setAttempt] = useState(0)
  const required = attributes?.filter(row => row.required && row.status !== 'inactive') ?? historical?.rows
  const failedEdits = images.filter(image => image.erase_failure)
  const originalCount = previewImages.filter(image => image.kind === '补充原图').length
  const imageShortfall = previewImages.length < 5 && product?.has_generation
    ? `回传需要 5 张主图，当前有 ${previewImages.length} 张，还缺 ${5 - previewImages.length} 张。` : ''
  const counts = {
    titles: titles.length,
    images: previewImages.length,
    specs: measurements.length + Number(Boolean(chart?.status || chart?.rows?.length)),
    attributes: required?.length,
    reviews: reviews.length,
  }
  const [selected, setSelected] = useState(() => sections.find(({ key }) => counts[key] > 0)?.key || 'other')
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
      {selected === key && <>
        {key === 'titles' && <Titles items={titles} />}
        {key === 'images' && <>
          {previewImages.length > 0 && <ResultGallery entries={previewImages} title="回传主图"
            summary={`AI 候选图 ${previewImages.length - originalCount} 张 · 补充原图 ${originalCount} 张`} />}
          {imageShortfall && <p className="result-type-empty">{imageShortfall}</p>}
          {failedEdits.length > 0 && <FailedEdits images={failedEdits} />}
          {!previewImages.length && !failedEdits.length && !imageShortfall && <Empty>暂无可预览的候选图或商品原图。</Empty>}
        </>}
        {key === 'specs' && <Specifications measurements={measurements} chart={chart} />}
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
        {key === 'writeback' && <WritebackPanel product={product} onReload={onReload} imageShortfall={imageShortfall}
          approvedPids={approvedPids} onToggleCorrection={toggleCorrection} />}
      </>}
    </div>)}
  </div>
}
