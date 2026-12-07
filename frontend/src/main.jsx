import React, { useCallback, useEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { stopAllCoze } from './api'
import ProductDrawer, { OriginalDrawer } from './ProductDrawer'
import ResultsPage from './ResultsPage'
import GuideSettingsButton, { GuideSettingsProvider } from './GuideSettings'
import ImageSettingsButton, { ImageSettingsProvider } from './ImageSettings'
import MiaoshouSidebar from './MiaoshouSidebar'
import Pagination, { usePagination } from './Pagination'
import TemplatePrompt, { submitGeneration } from './TemplatePrompt'
import { api, displayStatus, formatTime, Icon, isGenerating, isQueued, isRunning, ProductImage, RerunButton, statuses, Status, useRequestError } from './ui'
import './styles.css'

const filters = [
  ...Object.entries(statuses).map(([value, options]) => ({ value, ...options })),
  { value: 'all', label: '全部商品', icon: 'layers' },
]
const actionLabels = { run: '执行', retry: '重试', check: '核对结果', review: '查看建议', details: '查看结果' }
const inCollection = product => product.listed !== false

function initialSelection() {
  const params = new URLSearchParams(globalThis.location?.search)
  const status = params.get('status')
  if (params.get('tab') === 'results' || status === 'completed') {
    return { filter: 'completed', runFilter: 'all', productId: params.get('product') }
  }
  if (status === 'queued') return { filter: 'running', runFilter: 'queued', productId: null }
  return { filter: ['pending', 'running'].includes(status) ? status : 'all', runFilter: 'all', productId: null }
}

function compareRunning(a, b) {
  const aQueued = isQueued(a) ? 1 : 0
  const bQueued = isQueued(b) ? 1 : 0
  if (aQueued !== bQueued) return aQueued - bQueued
  if (aQueued && bQueued) {
    const aPos = a.queue_position ?? Number.MAX_SAFE_INTEGER
    const bPos = b.queue_position ?? Number.MAX_SAFE_INTEGER
    if (aPos !== bPos) return aPos - bPos
  }
  const timeDiff = (a.last_run_at || '').localeCompare(b.last_run_at || '')
  if (timeDiff !== 0) return timeDiff
  return String(a.id).localeCompare(String(b.id))
}

function StatusTabs({ selected, counts, queueBreakdown, onChange }) {
  function handleKey(event, index) {
    const last = filters.length - 1
    const next = { ArrowLeft: (index + last) % filters.length, ArrowRight: (index + 1) % filters.length, Home: 0, End: last }[event.key]
    if (next === undefined) return
    event.preventDefault()
    event.currentTarget.parentElement.children[next].focus()
    onChange(filters[next].value)
  }

  return <div className="filters" role="tablist" aria-label="商品生成状态">
    {filters.map(({ value, label, icon }, i) => {
      const showBreakdown = value === 'running' && counts[value] > 0 && queueBreakdown?.queued > 0
      const ariaLabel = counts[value] != null
        ? label + '，' + counts[value] + ' 件' + (showBreakdown ? `（生成中 ${queueBreakdown.generating} 件，排队中 ${queueBreakdown.queued} 件）` : '')
        : label
      return <button type="button" key={value} role="tab" id={'tab-' + value}
        className={'filter ' + value} aria-selected={selected === value} aria-controls="status-panel"
        tabIndex={selected === value ? 0 : -1} aria-label={ariaLabel}
        onClick={() => onChange(value)} onKeyDown={e => handleKey(e, i)}>
        <span className="filter-label">{label}</span><span className="filter-icon"><Icon name={icon} size={18} /></span>
        <div className="filter-value">
          <b>{counts[value]?.toLocaleString('zh-CN') ?? '—'}</b>
          {showBreakdown && <span className="filter-breakdown">
            <span className="breakdown-generating">{queueBreakdown.generating} 生成</span>
            <span className="breakdown-sep" aria-hidden="true">·</span>
            <span className="breakdown-queued">{queueBreakdown.queued} 排队</span>
          </span>}
        </div>
      </button>
    })}
  </div>
}

function CozeSetup({ onSaved, configured = false, envManaged = false }) {
  const [open, setOpen] = useState(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const input = useRef(null)

  async function save(event) {
    event.preventDefault()
    const token = input.current.value.trim()
    if (saving) return
    if (!token) { setError('请输入扣子访问令牌。'); input.current.focus(); return }
    setSaving(true)
    setError('')
    try {
      await api('/api/config/coze', 'POST', undefined, { token })
      if (input.current) input.current.value = ''
      setOpen(false)
      await onSaved()
    } catch (e) {
      setError(e.message.replaceAll(token, '＊＊＊'))
    } finally {
      setSaving(false)
    }
  }

  return <section className={configured ? 'header-setup' : 'coze-setup'} aria-label="扣子服务配置">
    <div className="setup-heading">{!configured && <><Icon name="info" size={17} /><p>配置扣子访问令牌后，即可执行商品。</p></>}
      <button type="button" className="text-btn" disabled={saving} aria-expanded={open} aria-controls="coze-setup-form"
        onClick={() => { setOpen(!open); setError('') }}>{configured ? '扣子设置' : open ? '收起' : '配置令牌'}</button>
    </div>
    {open && (envManaged ? <div id="coze-setup-form" className="token-form environment-message">扣子令牌由服务端环境配置管理。</div> :
    <form id="coze-setup-form" className="token-form" onSubmit={save} autoComplete="off">
      <label>{configured ? '新的扣子访问令牌' : '扣子访问令牌'}<input ref={input} type="password" autoFocus autoComplete="off" autoCapitalize="none"
        spellCheck={false} required placeholder="输入 API Token" /></label>
      <button className="sync-btn" disabled={saving}>{saving ? '保存中' : configured ? '替换令牌' : '保存'}</button>
      {error && <span role="alert" className="token-error">{error}</span>}
    </form>)}
  </section>
}

function ProductRow({ p, pendingAction, error, onOpen, onOriginal, onPreview, onRun }) {
  const titleButton = useRef(null)
  const running = isRunning(p)
  const preview = p.has_generation
  const original = p.status === 'pending' && !running && !preview
  const opens = preview || running || ['review', 'details'].includes(p.action)
  const label = running ? '查看进度' : preview ? '预览结果' : actionLabels[p.action] || '执行'
  const rerunReplacesRun = p.can_rerun && (p.action === 'run' || (p.action === 'retry' && !p.has_result))
  const extraAction = preview && p.listed && !running && !rerunReplacesRun && ['retry', 'check', 'run'].includes(p.action)
  const openDetails = preview && !running ? onPreview : onOpen
  const actionText = p.action === 'retry' && preview && p.stage?.includes('写') ? '重试写回' : actionLabels[p.action]
  const productName = p.title || '无标题商品'
  const displayError = error || (p.action !== 'review' || !preview ? p.error : '')
  function openProduct() {
    if (preview) onPreview(p.id)
    else onOriginal(p, titleButton.current)
  }
  return <tr className={preview || original ? 'preview-row' : undefined} onClick={preview || original ? event => {
    if (!event.target.closest('button, a') && !window.getSelection()?.toString()) openProduct()
  } : undefined}>
    <td className="col-product"><div className="product-cell">
      <ProductImage url={p.image_url} /><div className="product-identity">
        {preview || original ? <button type="button" ref={titleButton} className="product-title-btn" onClick={openProduct}
          aria-haspopup={original ? 'dialog' : undefined} aria-label={(preview ? '预览商品 ' : '查看妙手原始详情，') + productName}><strong>{productName}</strong></button> : <strong>{productName}</strong>}
        <small>草稿 ID <span>{p.draft_id}</span></small></div>
    </div></td>
    <td className="col-shop"><span>{p.shop_name || p.shop_id || '—'}</span></td>
    <td className="col-status"><Status status={displayStatus(p)} queuePosition={p.queue_position} />
      {displayError && <small className="row-error" role="status">{displayError}</small>}
      {!displayError && p.stage && running && <small className="row-stage">{p.stage}</small>}
    </td>
    <td className="col-time" data-label="最近执行"><time dateTime={p.last_run_at || undefined}>{formatTime(p.last_run_at)}</time></td>
    <td className="col-action"><div className="actions">
      <RerunButton product={p} pendingAction={pendingAction} onSubmit={onRun} />
      {(opens || !rerunReplacesRun) && <button className={opens || p.can_rerun ? 'link-btn' : 'run-btn'} disabled={!opens && Boolean(pendingAction)} aria-label={label + '，' + productName}
        onClick={() => opens ? openDetails(p.id) : onRun(p)}>
        {!opens && <Icon name={p.action === 'retry' || p.action === 'check' ? 'sync' : 'play'} size={13} />}
        {!opens && pendingAction === 'run' ? '检查中' : label}{opens && <Icon name="next" size={13} />}
      </button>}
      {extraAction && <button className="text-btn secondary-action" disabled={Boolean(pendingAction)} onClick={() => onRun(p)}>{pendingAction === 'run' ? '检查中' : actionText}</button>}
      {!opens && (p.has_result || p.action === 'check') && <button className="text-btn" onClick={() => onOpen(p.id)}>{p.has_result ? '查看结果' : '处理异常'}</button>}
    </div></td>
  </tr>
}

export function App({ initialData = null }) {
  const [data, setData] = useState(initialData)
  const [loadError, setLoadError] = useState('')
  const [syncError, setSyncError] = useRequestError(data?.sync_error)
  const [busySync, setBusySync] = useState(false)
  const [stopping, setStopping] = useState(false)
  const [stopNotice, setStopNotice] = useState(null)
  const stopLock = useRef(false)
  const [{ filter, runFilter, productId }, setSelection] = useState(initialSelection)
  const [query, setQuery] = useState('')
  const [opened, setOpened] = useState(null)
  const [pendingActions, setPendingActions] = useState({})
  const [prompts, setPrompts] = useState([])
  const [rowErrors, setRowErrors] = useState({})
  const timer = useRef()
  const alive = useRef(true)
  const request = useRef(0)
  const locks = useRef(new Set())
  const refresh = useCallback(async () => {
    clearTimeout(timer.current)
    const key = ++request.current
    let delay = 12000
    try {
      const d = await api('/api/products')
      if (!alive.current || key !== request.current) return
      setData(d)
      setLoadError('')
      if (d.syncing || d.coze_active > 0 ||
        d.items.some(p => inCollection(p) && (isRunning(p) || p.preflight_status === 'running'))) delay = 1500
    } catch (e) {
      if (alive.current && key === request.current) setLoadError(e.message)
    } finally {
      if (alive.current && key === request.current) timer.current = setTimeout(refresh, delay)
    }
  }, [])
  useEffect(() => {
    alive.current = true
    refresh()
    return () => { alive.current = false; clearTimeout(timer.current) }
  }, [refresh])
  function selectFilter(value, nextRunFilter = 'all') {
    pagination.onChange(1)
    setSelection(current => ({ ...current, filter: value, runFilter: value === 'running' ? nextRunFilter : 'all' }))
  }
  function previewProduct(id) {
    if (filter !== 'completed') document.getElementById('tab-completed')?.focus()
    setSelection({ filter: 'completed', runFilter: 'all', productId: id == null ? null : String(id) })
  }
  function openExecution(id) { setOpened({ type: 'execution', id }) }
  function openOriginal(row, opener) { setOpened({ type: 'original', id: row.id, row, opener }) }
  async function sync() {
    if (isSyncing) return
    setBusySync(true)
    setSyncError(null)
    try { await api('/api/sync', 'POST'); await refresh() }
    catch (e) {
      setSyncError(e)
      if (e.status === 409) await refresh()
    }
    finally { setBusySync(false) }
  }
  async function stopAll() {
    if (stopLock.current || !cozeActive) return
    stopLock.current = true
    setStopping(true)
    setStopNotice(null)
    try {
      const { message, unconfirmed } = await stopAllCoze()
      setStopNotice({ message, warn: unconfirmed > 0 })
    } catch (error) {
      setStopNotice({ message: error.message, warn: true })
    } finally {
      // The POST may have succeeded even if the response was lost. Only re-read.
      await refresh()
      stopLock.current = false
      setStopping(false)
    }
  }
  // Checks for different products may complete together. Show their dialogs
  // one at a time and retain each product lock until the user responds.
  function askTemplate(prompt) {
    return new Promise(resolve => setPrompts(queue => [...queue, { ...prompt, resolve }]))
  }
  function closePrompt(choice) {
    const current = prompts[0]
    setPrompts(queue => queue.filter(item => item !== current))
    current.resolve(choice)
  }
  async function run(product, action = 'run') {
    const id = product.id
    if (locks.current.has(id)) return
    locks.current.add(id)
    setPendingActions(s => ({ ...s, [id]: action }))
    setRowErrors(s => ({ ...s, [id]: '' }))
    let submitted = false
    try {
      submitted = await submitGeneration(product, action, askTemplate)
      return submitted
    } catch (e) {
      if (action === 'regenerate') throw e
      setRowErrors(s => ({ ...s, [id]: e.message }))
      await refresh()
    } finally {
      if (submitted && action !== 'regenerate') await refresh()
      setPendingActions(s => ({ ...s, [id]: null }))
      locks.current.delete(id)
    }
  }

  // A running older backend may still include archived results until it restarts.
  const items = (data?.items || []).filter(inCollection)
  const term = query.trim().toLowerCase()
  const runningItems = items.filter(isRunning)
  const cozeActive = data?.coze_active ?? runningItems.length
  const generatingCount = runningItems.filter(isGenerating).length
  const queuedCount = runningItems.filter(isQueued).length
  const filteredItems = items.filter(p => {
    const matchesTab = filter === 'all'
      || (filter === 'running'
        ? isRunning(p) && (runFilter === 'all' || (runFilter === 'queued' ? isQueued(p) : isGenerating(p)))
        : p.status === filter)
    return matchesTab && (!term || [p.title, p.draft_id, p.shop_name, p.shop_id].some(s => String(s ?? '').toLowerCase().includes(term)))
  })
  const shown = filter === 'running' ? [...filteredItems].sort(compareRunning) : filteredItems
  const pagination = usePagination(shown)
  const completedItems = items.filter(p => p.has_generation)
    .sort((a, b) => (b.generated_at || b.last_run_at || '').localeCompare(a.generated_at || a.last_run_at || ''))
  // A rerun keeps its previous result available, so running and completed can overlap.
  const counts = { all: items.length,
    pending: items.filter(p => p.status === 'pending').length,
    running: runningItems.length, completed: completedItems.length }
  const isSyncing = busySync || data?.syncing
  const miaoshou = data?.mode === 'live' ? data?.miaoshou : null
  const showSidebar = Boolean(miaoshou)
  const activeAccount = miaoshou?.accounts?.find(a => a.active) || null
  const accountScope = miaoshou?.scope || 'default'
  const needsMiaoshou = Boolean(miaoshou && !miaoshou.configured)
  const error = loadError || syncError
  const empty = !shown.length
  const initialLoading = !data && !error || isSyncing && !items.length
  const isFiltered = filter !== 'all' || term
  const selected = items.find(p => p.id === opened?.id)
  const emptyHeading = initialLoading
    ? '正在读取商品'
    : needsMiaoshou
    ? '请先配置妙手账号'
    : error && !items.length
    ? '暂时无法读取商品'
    : !term && filter === 'running' && runFilter === 'queued'
    ? '当前没有排队中的商品'
    : !term && filter === 'running' && runFilter === 'generating'
    ? '当前没有正在生成的商品'
    : isFiltered
    ? '没有符合条件的商品'
    : '还没有商品'

  async function handleAccountSwitched(nextMiaoshou) {
    setOpened(null)
    setPrompts([])
    setRowErrors({})
    setStopNotice(null)
    setSyncError(null)
    setQuery('')
    pagination.onChange(1)
    setSelection(current => ({ ...current, productId: null }))
    setData(current => current ? { ...current, items: [], synced_at: null, sync_error: '', miaoshou: nextMiaoshou } : current)
    await refresh()
  }

  async function handleAccountUpdated(nextMiaoshou) {
    setData(current => current ? { ...current, miaoshou: nextMiaoshou } : current)
    await refresh()
  }

  const mainContent = <main>
      <div className="page-heading">
        <div>
          <div className="collection">
            <Icon name="box" size={15} />Temu 全托管采集箱
            {activeAccount && <span className="collection-account">{activeAccount.name}</span>}
          </div>
          <h1>商品生成工作台</h1>
        </div>
        <div className="sync-area">
          <div className="workbench-actions">
            <button type="button" className="sync-btn stop-all-btn" onClick={stopAll} disabled={stopping || !cozeActive}
              aria-busy={stopping} title={cozeActive
                ? '停止本工作台的扣子任务并清空排队。已提交的任务仍可能在扣子端运行。'
                : '当前没有可停止的扣子任务'}>
              <Icon name={stopping ? 'sync' : 'stop'} size={16} className={stopping ? 'spin' : ''} />
              {stopping ? '正在停止' : '全部停止'}
            </button>
            <button className="sync-btn" onClick={sync} disabled={isSyncing || needsMiaoshou}>
              <Icon name="sync" size={16} className={isSyncing ? 'spin' : ''} />{isSyncing ? '正在同步' : '刷新商品'}
            </button>
          </div>
          <small>上次同步　{formatTime(data?.synced_at)}</small></div>
      </div>
      {stopNotice && <div className={'notice stop-notice' + (stopNotice.warn ? ' warn' : '')}
        role={stopNotice.warn ? 'alert' : 'status'}>
        <Icon name={stopNotice.warn ? 'info' : 'circled'} size={17} />
        <span>{stopNotice.message}</span>
        <button type="button" className="text-btn" onClick={() => setStopNotice(null)} aria-label="关闭停止结果">
          <Icon name="close" size={16} />
        </button>
      </div>}
      {error && (filter !== 'completed' || !loadError) && <div className="notice warn" role="alert"><Icon name="info" size={17} /><span>{error}</span></div>}
      {data?.mode === 'live' && data.coze_ready === false && <CozeSetup envManaged={data.coze_env_managed} onSaved={refresh} />}
      <StatusTabs selected={filter} counts={data ? counts : {}}
        queueBreakdown={{ generating: generatingCount, queued: queuedCount }} onChange={selectFilter} />
      <div role="tabpanel" id="status-panel" aria-labelledby={'tab-' + filter}>
        {filter === 'completed'
          ? <ResultsPage key={accountScope} items={completedItems} loading={initialLoading} error={loadError}
              productId={productId} onSelectProduct={previewProduct} onOpenDetails={openExecution}
              pendingActions={pendingActions} rowErrors={rowErrors} onRun={run}
              onGoToProducts={() => selectFilter('all')} onChanged={refresh} />
          : <section className="ledger" aria-labelledby="list-title">
            <div className="ledger-head">
              <div className="ledger-title-area">
                <div className="list-title"><h2 id="list-title">商品列表</h2><span>{shown.length.toLocaleString('zh-CN')} 件</span></div>
                {filter === 'running' && counts.running > 0 && <div className="run-subfilters" role="group" aria-label="筛选生成与排队状态">
                  {[
                    { value: 'all', label: '全部', count: counts.running },
                    { value: 'generating', label: '生成中', count: generatingCount, tone: 'running' },
                    { value: 'queued', label: '排队中', count: queuedCount, tone: 'queued' },
                  ].map(option => <button type="button" key={option.value}
                    className={'subfilter-btn' + (option.tone ? ' ' + option.tone : '')}
                    aria-pressed={runFilter === option.value}
                    onClick={() => selectFilter('running', option.value)}>
                    {option.tone && <i aria-hidden="true" />}
                    {option.label}
                    <span>{option.count.toLocaleString('zh-CN')}</span>
                  </button>)}
                </div>}
                {filter === 'all' && counts.running > 0 && <div className="queue-shortcuts" aria-label="当前执行状态概览">
                  {generatingCount > 0 && <button type="button" className="shortcut-chip running"
                    onClick={() => selectFilter('running', 'generating')}>
                    <i aria-hidden="true" />生成中 <b>{generatingCount.toLocaleString('zh-CN')}</b>
                  </button>}
                  {queuedCount > 0 && <button type="button" className="shortcut-chip queued"
                    onClick={() => selectFilter('running', 'queued')}>
                    <i aria-hidden="true" />排队中 <b>{queuedCount.toLocaleString('zh-CN')}</b>
                  </button>}
                </div>}
              </div>
              <Pagination label="商品列表" {...pagination} />
              <label className="search"><Icon name="search" size={16} /><input value={query} onChange={e => { setQuery(e.target.value); pagination.onChange(1) }} type="search"
                placeholder="搜索商品名称或 ID" aria-label="搜索商品名称、店铺或草稿 ID" /></label>
            </div>
            {!empty && <table><colgroup><col className="width-product" /><col className="width-shop" /><col className="width-status" /><col className="width-time" /><col className="width-action" /></colgroup>
              <thead><tr><th scope="col">商品信息</th><th scope="col">店铺</th><th scope="col">AI 生成状态</th><th scope="col">最近执行</th><th scope="col" className="right">操作</th></tr></thead>
              <tbody>{pagination.rows.map(p => <ProductRow key={p.id} p={p} pendingAction={pendingActions[p.id]} error={rowErrors[p.id]} onPreview={previewProduct} onOpen={openExecution} onOriginal={openOriginal} onRun={run} />)}</tbody>
            </table>}
            {empty && <div className="empty" role="status"><div className="empty-symbol"><Icon name={initialLoading ? 'sync' : needsMiaoshou ? 'key' : isFiltered ? 'search' : 'box'} size={26} className={initialLoading ? 'spin' : ''} /></div>
              <h3>{emptyHeading}</h3>
              {!initialLoading && (needsMiaoshou
                ? <p>请在左侧填写妙手 AppKey 与 AppSecret 并保存，工作台将自动读取该账号的商品。</p>
                : isFiltered
                ? <button className="text-btn" onClick={() => {
                    if (term) { setQuery(''); return }
                    if (filter === 'running' && runFilter !== 'all' && counts.running > 0) { selectFilter('running', 'all'); return }
                    selectFilter('all')
                  }}>{term ? '清除搜索' : filter === 'running' && runFilter !== 'all' && counts.running > 0 ? '查看全部进行中' : '查看全部商品'}</button>
                : <p>点击「刷新商品」，读取采集箱中的店铺草稿。</p>)}
            </div>}
          </section>}
      </div>
    </main>

  return <GuideSettingsProvider key={accountScope} onSaved={refresh}><ImageSettingsProvider config={data?.image_settings} onSaved={image_settings => {
    setData(current => ({ ...current, image_settings }))
    refresh()
  }}>
    <header className={'app-bar' + (showSidebar ? ' with-sidebar' : '')}><div className="bar-inner">
      <div className="brand"><span className="brand-mark"><Icon name="layers" size={23} /></span>妙手商品工作流</div>
      <div className="header-tools">
        {data?.mode === 'live' && <GuideSettingsButton />}
        <ImageSettingsButton />
        {data?.mode === 'live' && data.coze_ready && <CozeSetup configured envManaged={data.coze_env_managed} onSaved={refresh} />}
        <div className="mode">{data && <><span className={'connection-dot ' + (data.mode === 'demo' ? 'demo' : '')} />{data.mode === 'demo' ? '演示数据' : activeAccount ? `妙手实盘 · ${activeAccount.name}` : '妙手实盘'}</>}</div>
      </div>
    </div></header>
    {showSidebar
      ? <div className="workspace-shell">
          <MiaoshouSidebar config={miaoshou} onSwitched={handleAccountSwitched} onUpdated={handleAccountUpdated} />
          {mainContent}
        </div>
      : mainContent}
    {opened?.type === 'execution' && <ProductDrawer key={opened.id} id={opened.id} row={selected} onChanged={refresh}
      pendingAction={pendingActions[opened.id]} onRun={run} onClose={() => setOpened(null)} />}
    {opened?.type === 'original' && <OriginalDrawer key={opened.id} row={selected || opened.row} opener={opened.opener} onClose={() => setOpened(null)} />}
    {prompts.length > 0 && <TemplatePrompt key={prompts[0].product.id} prompt={prompts[0]} onClose={closePrompt} onChanged={refresh} />}
  </ImageSettingsProvider></GuideSettingsProvider>
}

if (!import.meta.env.SSR) createRoot(document.getElementById('root')).render(<App />)
