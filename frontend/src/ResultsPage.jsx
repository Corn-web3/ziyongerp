import React, { useEffect, useRef, useState } from 'react'
import Pagination, { PAGE_SIZE, paginate } from './Pagination'
import ResultContent from './ResultContent'
import { watchProductDetail } from './api'
import { formatTime, Icon, isQueued, isRunning, ProductImage, RerunButton } from './ui'
import './results-page.css'

const preflightLabels = { running: '预检中', passed: '预检通过', review: '待确认', failed: '预检未完成' }
const writebackLabels = { success: '已回传妙手', running: '回传中', failed: '回传失败', unknown: '回传待确认' }
const writebackFilterLabels = { all: '已完成商品', pending: '未回传商品', written: '已回传妙手' }
const isWrittenBack = product => product.writeback_status === 'success'

function ResultPreview({ product, onOpenDetails, pendingAction, submissionError, onRun, onChanged }) {
  const [detail, setDetail] = useState(null)
  const [error, setError] = useState('')
  const [retry, setRetry] = useState(0)
  const { id, generated_at, job_status, last_run_at, stage } = product

  useEffect(() => {
    setError('')
    return watchProductDetail(id, {
      onData(data) { setDetail(data); setError('') },
      onError: setError,
      pollAfter: data => data.preflight?.status === 'running' ? 2000 : 0,
    })
  }, [id, generated_at, job_status, last_run_at, stage, product.preflight_status, product.preflight_id, product.writeback_status, retry])

  const displayedGenerationTime = detail ? detail.generated_at : generated_at
  const time = displayedGenerationTime || detail?.last_run_at || last_run_at
  return <article className="results-preview" aria-labelledby="result-product-name">
    <header className="results-preview-head">
      <div className="results-preview-title">
        <h2 id="result-product-name">{product.title || '无标题商品'}</h2>
        <div className="results-preview-actions">
          <RerunButton product={product} pendingAction={pendingAction} onSubmit={onRun} />
          {onOpenDetails && <button className="text-btn" onClick={() => onOpenDetails(id)}>执行详情 <Icon name="next" size={13} /></button>}
        </div>
      </div>
      <div className="results-preview-meta">
        {product.draft_id && <span>草稿 ID {product.draft_id}</span>}
        {(product.shop_name || product.shop_id) && <span><Icon name="shop" size={14} />{product.shop_name || product.shop_id}</span>}
        {time && <span><Icon name="clock" size={14} />{displayedGenerationTime ? '生成时间' : '执行时间'} <time dateTime={time}>{formatTime(time, true)}</time></span>}
      </div>
    </header>
    {isRunning(product) && <p className={'results-pending' + (isQueued(product) ? ' queued' : '')} role="status">
      <Icon name={isQueued(product) ? 'clock' : 'active'} size={15} />
      {isQueued(product)
        ? (product.queue_position != null
          ? `排队重新生成中（第 ${product.queue_position} 位），当前展示最近一次成功返回的结果。`
          : '排队重新生成中，当前展示最近一次成功返回的结果。')
        : `正在执行${stage ? `（${stage}）` : ''}，当前展示最近一次成功返回的结果。`}
    </p>}
    {submissionError && <p className="notice warn" role="alert">{submissionError}</p>}
    {error && <div className="notice warn" role="alert"><Icon name="info" size={17} /><span>读取生成结果失败。{error}</span>
      <button className="text-btn" onClick={() => setRetry(n => n + 1)}>重新读取</button></div>}
    {detail?.result ? <ResultContent onDetail={setDetail} result={detail.result} raw={detail.raw_result} product={detail}
      onReload={() => { setRetry(n => n + 1); onChanged() }} />
      : !error && <div className="results-preview-state" role="status">
        <Icon name={detail ? 'info' : 'sync'} className={detail ? '' : 'spin'} size={19} />
        {detail ? '这次执行没有可预览的返回内容。' : '正在读取扣子返回内容…'}
      </div>}
  </article>
}

export default function ResultsPage({ items, loading, error, onGoToProducts, onChanged, productId, onSelectProduct, onOpenDetails, pendingActions, rowErrors, onRun, initialWritebackFilter = 'all' }) {
  const [writebackFilter, setWritebackFilter] = useState(initialWritebackFilter)
  const [query, setQuery] = useState('')
  const term = query.trim().toLowerCase()
  const writtenCount = items.filter(isWrittenBack).length
  const pendingCount = items.length - writtenCount
  const writebackTabs = [
    { value: 'all', label: '全部', count: items.length },
    { value: 'pending', label: '未回传', count: pendingCount, tone: 'pending' },
    { value: 'written', label: '已回传妙手', count: writtenCount, tone: 'written' },
  ]
  const visible = items.filter(p => {
    const matchesWriteback = writebackFilter === 'all'
      || (writebackFilter === 'written' ? isWrittenBack(p) : !isWrittenBack(p))
    return matchesWriteback && (!term || [p.title, p.draft_id, p.shop_name, p.shop_id]
      .some(value => String(value ?? '').toLowerCase().includes(term)))
  })
  const selectedIndex = Math.max(0, visible.findIndex(p => productId != null && String(p.id) === productId))
  const selected = visible[selectedIndex]
  const { page, pages, rows } = paginate(visible, Math.floor(selectedIndex / PAGE_SIZE) + 1)
  const list = useRef(null)
  function changeQuery(value) {
    setQuery(value)
    onSelectProduct?.(null)
  }
  function changeWritebackFilter(value) {
    setWritebackFilter(value)
    onSelectProduct?.(null)
  }
  function handleWritebackKey(event, index) {
    const last = writebackTabs.length - 1
    const next = { ArrowLeft: (index + last) % writebackTabs.length, ArrowRight: (index + 1) % writebackTabs.length, Home: 0, End: last }[event.key]
    if (next === undefined) return
    event.preventDefault()
    event.currentTarget.parentElement.children[next].focus()
    changeWritebackFilter(writebackTabs[next].value)
  }
  useEffect(() => {
    const panel = list.current
    const active = panel?.querySelector('[aria-pressed="true"]')
    if (!active) return
    const top = active.getBoundingClientRect().top - panel.getBoundingClientRect().top
    if (top < 0 || top + active.offsetHeight > panel.clientHeight) panel.scrollTop += top - 6
  }, [selected?.id, selectedIndex, query, writebackFilter])

  if (!items.length) return <section className="results-blank empty" aria-label="AI 生成结果">
    <div className="empty-symbol"><Icon name={error ? 'info' : loading ? 'sync' : 'layers'} className={loading && !error ? 'spin' : ''} size={26} /></div>
    {error ? <><h2>暂时无法读取已完成商品</h2><p role="alert">{error}</p><button className="text-btn" onClick={onChanged}>重新读取</button></>
      : loading ? <h2 role="status">正在读取已完成商品…</h2>
      : <><h2>还没有已完成的商品</h2><p>扣子成功返回后，商品会出现在这里。</p>
        <button className="text-btn" onClick={onGoToProducts}>前往商品列表 <Icon name="arrow" size={15} /></button></>}
  </section>

  const emptyMessage = term
    ? '没有符合条件的商品'
    : writebackFilter === 'pending'
    ? '当前全部已完成商品均已回传妙手'
    : writebackFilter === 'written'
    ? '还没有已回传妙手的商品'
    : '没有符合条件的商品'

  return <>
    {error && <div className="notice warn" role="alert"><Icon name="info" size={17} /><span>已完成商品列表未能更新。{error}</span>
      <button className="text-btn" onClick={onChanged}>重新读取</button></div>}
    <div className="results-toolbar">
      <div className="results-writeback-tabs" role="tablist" aria-label="按回传妙手状态筛选">
        {writebackTabs.map((option, i) => <button type="button" key={option.value} role="tab"
          className={'writeback-tab' + (option.tone ? ' ' + option.tone : '')}
          aria-selected={writebackFilter === option.value}
          tabIndex={writebackFilter === option.value ? 0 : -1}
          onClick={() => changeWritebackFilter(option.value)}
          onKeyDown={e => handleWritebackKey(e, i)}>
          {option.tone && <i aria-hidden="true" />}
          {option.label}
          <span>{option.count.toLocaleString('zh-CN')}</span>
        </button>)}
      </div>
    </div>
    <div className="results-browser">
      <aside className="results-index" aria-labelledby="result-list-title">
        <header className="results-index-head">
          <div className="list-title"><h2 id="result-list-title">{writebackFilterLabels[writebackFilter]}</h2><span>{visible.length} 件</span></div>
          <label className="search"><Icon name="search" size={16} />
            <input type="search" value={query} placeholder="搜索商品名称或 ID" aria-label="搜索已完成商品名称、店铺或草稿 ID" onChange={event => changeQuery(event.target.value)} />
          </label>
        </header>
        <Pagination label="已完成商品" page={page} pages={pages} onChange={n => onSelectProduct(visible[(n - 1) * PAGE_SIZE].id)} />
        {visible.length > 0 && <ul className="results-index-list" ref={list} key={writebackFilter + ':' + page}>{rows.map(p => {
          const wbLabel = writebackLabels[p.writeback_status]
          const pfLabel = preflightLabels[p.preflight_status]
          return <li key={p.id}>
            <button className="results-index-item" aria-pressed={p.id === selected?.id} onClick={() => onSelectProduct(p.id)}>
              <ProductImage url={p.image_url} />
              <span className="results-index-item-text"><strong>{p.title || '无标题商品'}</strong>
                <small>草稿 ID {p.draft_id}{wbLabel
                  ? <span className={'writeback-state ' + p.writeback_status}> · {wbLabel}</span>
                  : pfLabel
                  ? <span className={'preflight-state ' + p.preflight_status}> · {pfLabel}</span>
                  : <span className="writeback-state pending"> · 未回传</span>}</small>
              </span>
              <Icon name="next" size={15} />
            </button>
          </li>
        })}</ul>}
      </aside>
      {selected ? <ResultPreview key={selected.id} product={selected} onOpenDetails={onOpenDetails} onChanged={onChanged}
        pendingAction={pendingActions[selected.id]} submissionError={rowErrors[selected.id]} onRun={onRun} /> : <section className="results-blank empty" role="status">
        <div className="empty-symbol"><Icon name={term ? 'search' : 'layers'} size={25} /></div><h2>{emptyMessage}</h2>
        <button className="text-btn" onClick={() => term ? changeQuery('') : changeWritebackFilter('all')}>
          {term ? '清除搜索' : '查看全部已完成商品'}
        </button>
      </section>}
    </div>
  </>
}
