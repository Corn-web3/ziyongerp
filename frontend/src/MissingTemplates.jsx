import React, { useState } from 'react'
import Pagination, { usePagination } from './Pagination'
import { api, formatTime, Icon, ProductImage, useRequestError } from './ui'
import './missing-templates.css'

const templatesUrl = 'https://erp.91miaoshou.com/pddkj/move_collect/template_management/sizeChart'

export async function openTemplateEditor(cid) {
  const result = await api('/api/template-audit/open', 'POST', undefined, { cid: String(cid) })
  if (!result.opened) throw new Error('未能打开创建窗口。')
  return { selected: result.selected }
}

export function TemplateEditorFeedback({ feedback, label }) {
  const { error, selected } = feedback
  if (!error) return selected ? '已选中类目，请在妙手填写并保存。' : '请在妙手手动选择' + label + '，填写并保存。'
  const manual = error.status === 502 && error.responseBody?.code === 'template_editor_unavailable'
  return <>{error.message}{manual && <> <a href={templatesUrl} target="_blank" rel="noopener noreferrer">打开妙手尺码表模板</a>，点击「创建尺码表模板」并选择{label}。</>}</>
}

function AffectedProducts({ products }) {
  const [expanded, setExpanded] = useState(false)
  const pagination = usePagination(products)
  return <>
    {expanded && pagination.pages > 1 && <Pagination label="相关商品" {...pagination} />}
    {(expanded ? pagination.rows : products.slice(0, 1)).map(p =>
      <div className="product-cell" key={p.shop_id + '-' + p.draft_id}>
        <ProductImage url={p.image_url} />
        <div className="product-identity">
          <strong title={p.title}>{p.title || '无标题商品'}</strong>
          <small>{p.shop_name || p.shop_id} · 草稿 ID <span>{p.draft_id}</span></small>
        </div>
      </div>)}
    {products.length > 1 && <button className="text-btn" aria-expanded={expanded} onClick={() => { setExpanded(!expanded); pagination.onChange(1) }}>
      {expanded ? '收起商品' : '查看全部 ' + products.length + ' 件商品'}
    </button>}
  </>
}

function CategoryRow({ item, live, disabled, opening, onOpen, feedback }) {
  const { cid, category_name: name, category_path: path, products } = item
  const label = name || '类目 ' + cid
  return <tr>
    <td className="audit-category">
      <strong>{label}</strong>
      {path && path !== name && <small>{path}</small>}
      {name && <small>类目 ID {cid}</small>}
    </td>
    <td className="audit-products"><AffectedProducts products={products} /></td>
    <td className="right audit-action">
      {live ? <button className="run-btn" disabled={disabled || opening != null} aria-label={'去妙手创建模板，' + label} onClick={() => onOpen(cid)}>
        <Icon name={opening === cid ? 'sync' : 'external'} className={opening === cid ? 'spin' : ''} size={14} />
        {opening === cid ? '正在打开' : '去妙手创建模板'}
      </button> : <span className="muted">仅实盘可创建</span>}
      {live && feedback && <small role="status" className={feedback.error ? 'row-error' : 'row-stage'}>
        <TemplateEditorFeedback feedback={feedback} label={label} />
      </small>}
    </td>
  </tr>
}

export function missingCount(audit) {
  if (audit?.items?.length) return audit.items.length
  if (audit?.status !== 'done' || audit.pending_count || audit.issues?.length) return null
  return 0
}

function emptyMessage(audit) {
  if (audit?.status === 'error') return '本次检查未完成'
  if (audit?.product_count === 0) return '采集箱暂无商品'
  if (audit?.status === 'idle' || !audit) return '暂无模板检查记录'
  if (audit.pending_count || audit.issues?.length) return '部分商品待核实，暂未发现缺少模板的类目'
  return '没有缺少必填尺码表模板的类目'
}

export default function MissingTemplates({ audit, live, syncing, onChanged, checking, setChecking }) {
  const [reloadCategories, setReloadCategories] = useState(false)
  const [opening, setOpening] = useState(null)
  const [feedback, setFeedback] = useState(null)
  const busy = checking || syncing || audit?.status === 'running'
  const [checkError, setError] = useRequestError(!busy && audit?.error)
  const { items = [], issues = [], pending_count: pending = 0 } = audit || {}
  const categories = usePagination(items)
  const issuePages = usePagination(issues)
  const count = missingCount(audit)
  const hasTargets = pending > 0 || issues.length > 0 || items.length > 0
  const disabled = busy || opening != null || !audit || audit.product_count === 0

  async function check(refreshAll) {
    if (disabled || (!refreshAll && !hasTargets)) return
    setChecking(true)
    setError(null)
    setFeedback(null)
    try {
      const options = refreshAll ? { refresh_all: true } : {}
      if (refreshAll && reloadCategories) options.refresh_categories = true
      await api('/api/template-audit', 'POST', undefined, options)
      if (refreshAll) setReloadCategories(false)
      await onChanged()
    } catch (e) {
      setError(e)
      if (e.status === 409) await onChanged()
    } finally { setChecking(false) }
  }

  async function open(cid) {
    setOpening(cid)
    setError(null)
    setFeedback(null)
    try {
      const result = await openTemplateEditor(cid)
      setFeedback({ cid, ...result })
    } catch (e) {
      if (e.status === 409) {
        // A refresh can remove this row. Keep the conflict visible above the table.
        setError(e)
        await onChanged()
      } else {
        setFeedback({ cid, error: e })
      }
    } finally { setOpening(null) }
  }

  const progress = !audit ? '正在读取本地记录' : syncing ? '正在同步商品' : checking ? '正在提交检查' : audit.total_categories
    ? '正在核对类目模板 ' + audit.checked_categories + ' / ' + audit.total_categories
    : audit?.total_products ? '正在读取商品类目 ' + audit.checked_products + ' / ' + audit.total_products : '正在检查模板'

  return <section className="ledger template-audit" aria-labelledby="audit-title">
    <div className="ledger-head">
      <div>
        <div className="list-title"><h2 id="audit-title">缺少尺码表模板</h2>
          {count != null && <span>{count} 个类目</span>}
          {pending > 0 && <span className="audit-pending">{pending} 件待检查</span>}
        </div>
        {audit?.product_count != null && <p className="audit-meta">采集箱内 {audit.product_count} 件商品
          {audit.category_count > 0 && <> · 已识别 {audit.category_count} 个类目</>}
          {audit.checked_at && <> · 上次检查 {formatTime(audit.checked_at)}</>}</p>}
      </div>
      <div className="audit-controls">
        <label title="在妙手修改过商品类目时，勾选后点击「刷新全部模板」">
          <input type="checkbox" checked={reloadCategories} disabled={disabled}
            onChange={event => setReloadCategories(event.target.checked)} />同时重读商品类目
        </label>
        <button className="run-btn" disabled={disabled} onClick={() => check(true)}>
          <Icon name="sync" size={14} />刷新全部模板
        </button>
        <button className="sync-btn" disabled={disabled || !hasTargets}
          title={!busy && !hasTargets ? '当前没有待检查的项目' : undefined} onClick={() => check(false)}>检查缺项</button>
      </div>
    </div>
    <p className="audit-hint">刷新商品只比对本地模板记录。「检查缺项」仅查询待检查、缺少模板或检查异常的项目。
      {live && items.length > 0 && '在妙手保存后，请再次检查缺项。'}
      {reloadCategories && <strong> 点击「刷新全部模板」将重新读取每件商品的类目。</strong>}</p>
    {checkError && <div role="alert" className="notice warn">{checkError}</div>}
    {busy && items.length > 0 && <p className="audit-progress" role="status"><Icon name="sync" size={14} className="spin" />{progress}，当前显示上次结果。</p>}
    <Pagination label="缺少模板类目" {...categories} />
    {items.length > 0 ? <table>
        <colgroup><col className="audit-category-width" /><col /><col className="audit-action-width" /></colgroup>
        <thead><tr><th scope="col">商品类目</th><th scope="col">相关商品</th><th scope="col" className="right">操作</th></tr></thead>
        <tbody>{categories.rows.map(item => <CategoryRow key={item.cid} item={item} live={live} opening={opening}
          disabled={busy} onOpen={open} feedback={feedback?.cid === item.cid ? feedback : null} />)}</tbody>
      </table> : <div className="empty" role="status">
      <div className="empty-symbol"><Icon size={26} name={busy ? 'sync' : count == null ? 'info' : 'circled'} className={busy ? 'spin' : ''} /></div>
      <h3>{busy ? progress : emptyMessage(audit)}</h3>
      {!busy && audit?.product_count > 0 && <p>{hasTargets ? '点击「检查缺项」从妙手查询模板。'
        : audit.status === 'error' ? '没有可单独重试的缺项，请点击「刷新全部模板」重试。'
          : '当前没有待检查的项目。如需核对已有模板，请点击「刷新全部模板」。'}</p>}
    </div>}
    {issues.length > 0 && <details className="audit-issues">
      <summary>{issues.length} 项未能确认，未计入缺少模板的类目</summary>
      {issuePages.pages > 1 && <Pagination label="待核实项目" {...issuePages} />}
      {issuePages.rows.map((issue, index) => <div key={issuePages.page + '-' + index}>
        <p>{issue.category_name || (issue.cid ? '类目 ' + issue.cid : '未识别类目')} · {issue.message}</p>
        <AffectedProducts products={issue.products} />
      </div>)}
    </details>}
  </section>
}
