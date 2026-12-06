import React, { useRef, useState } from 'react'
import { api, Icon } from './ui'
import { ImageViewer, Picture } from './ResultGallery'
import { ImageModal, useImageSettings } from './ImageSettings'
import { imageGroups, imageLock, imageFeedback, hasReference as hasSceneReference, importPayload, moveImage, needsSceneReview, target } from './imagePlan'

const categories = { product: '商品图', scene: '场景图', detail: '细节图', dimensions: '尺寸图', ad: '广告图' }
const groups = { main: '回传主图', spare: '备用图片', review: '待人工复核', rejected: '已淘汰', pending: '未审核' }
const commands = {
  process: '仅重新处理图片', generate: '生成场景图', review: '重新审核', edit: '重新去字',
  select: '保存选图', approve: '人工确认', reject: '淘汰场景图', upload: '上传并审核',
}
const http = url => typeof url === 'string' && /^https?:\/\//i.test(url)
const displayUrl = item => item.generated && http(item.failed_candidate) ? item.failed_candidate : item.url || item.original

export function SceneReviewDialog({ item, full, onCancel, onSubmit, busy }) {
  const [loaded, setLoaded] = useState({})
  const [checked, setChecked] = useState(false)
  const ready = loaded.original && loaded.url
  const failed = loaded.original === false || loaded.url === false
  const mark = (key, value) => setLoaded(old => ({ ...old, [key]: value }))
  if (!needsSceneReview(item)) return null
  return <ImageModal title="核对 AI 场景图" className="scene-review" onClose={onCancel} busy={busy}>
    <div className="scene-pair">
      {['original', 'url'].map(key => {
        const label = key === 'original' ? '参考图' : 'AI 场景图'
        return <figure key={key}>
          <figcaption>{label}</figcaption>
          <a className="picture-frame" href={item[key]} target="_blank" rel="noopener noreferrer">
            <img src={item[key]} alt={label} referrerPolicy="no-referrer"
              onLoad={() => mark(key, true)} onError={() => mark(key, false)} />
          </a>
        </figure>
      })}
    </div>
    {failed ? <p className="notice warn" role="alert">图片加载失败，暂时无法确认。请关闭后重新打开，或重新生成场景图。</p>
      : <p>点击图片可查看大图。请核对轮廓、底座、孔洞、配件数量和颜色。商品有改动或画面有残字时，请淘汰这张图。</p>}
    <label className="scene-confirm">
      <input type="checkbox" disabled={busy || !ready} checked={checked}
        onChange={event => setChecked(event.target.checked)} />
      <span>我已逐项核对，商品与参考图一致，画面无多余文字。</span>
    </label>
    <p className="muted">{full ? '确认后将放入备用图片。' : '确认后将加入回传主图。'}更新后需重新预检。</p>
    <footer>
      <button type="button" className="text-btn" disabled={busy} onClick={onCancel}>稍后核对</button>
      <button type="button" className="text-btn reject-scene" disabled={busy}
        onClick={() => onSubmit('reject', { id: item.id })}>淘汰此图</button>
      <button type="button" className="sync-btn" disabled={busy || !ready || !checked}
        onClick={() => onSubmit('approve', { id: item.id })}>确认使用</button>
    </footer>
  </ImageModal>
}

function ActionDialog({ action, item, onCancel, onSubmit, busy, error }) {
  const [file, setFile] = useState(null)
  const [issue, setIssue] = useState('')
  const [reading, setReading] = useState(false)
  const label = action === 'generate' && item ? '重新生成场景图' : commands[action]
  const locked = !!busy || reading
  async function submit(e) {
    e.preventDefault()
    if (locked) return
    if (action !== 'upload') return onSubmit(action, item ? { id: item.id } : {})
    setReading(true)
    setIssue('')
    try {
      const data = await importPayload(file, e.currentTarget.elements.address.value)
      await onSubmit(action, data)
    } catch (err) {
      setIssue(err.message)
    } finally {
      setReading(false)
    }
  }
  return <ImageModal title={label} onClose={onCancel} busy={locked}>
    <form onSubmit={submit}>
      {item && <div className="action-product"><span className="picture-frame"><Picture item={{
        url: item.generated || (action === 'review' && item.status === 'approved')
          ? displayUrl(item) : item.original || item.url, label: item.role || '原图',
      }} /></span><span>{item.reason || item.kind}</span></div>}
      {action === 'upload' && <div className="image-import">
        <label>本地图片（JPEG、PNG、WebP，最大 5 MB）
          <input type="file" accept="image/png,image/jpeg,image/webp" onChange={e => setFile(e.target.files[0])} disabled={locked} />
        </label>
        <label>或填写可公开访问的 HTTPS 图片地址
          <input type="url" pattern="https://.*" name="address" placeholder="https://" disabled={!!file || locked} required={!file} />
        </label>
        <p className="muted">图片会发送到扣子处理。审核通过后才能选用。</p>
      </div>}
      {action === 'approve' && <p>确认已核对原图，商品与规格一致，且没有待清理的促销字、广告或水印。主图不足时会自动选用这张图。</p>}
      {action === 'process' && <p>将从原始商品资料重新筛选图片。已上传的图片、手动选图及生成的场景图将被替换，标题、属性和 SKU 等资料保持不变。</p>}
      {action === 'generate' && <p>将用审核通过的实拍图作为参考，生成并检查一张场景图。{item?.manual && '已确认的场景图会保留。'}生成后仍需逐张核对，确认后才能选用。</p>}
      {action === 'review' && <p>将重新审核{item.status === 'approved' && item.url !== item.original ? '当前修图' : '原图'}，保留其他商品资料。</p>}
      {action === 'edit' && <p>将从原图局部处理文字并复检，保留其他商品资料。</p>}
      <p className="muted">{action !== 'approve' && '本次操作会消耗扣子额度。'}更新图片后需重新预检，不会直接回传妙手。</p>
      {(issue || error) && <p role="alert" className="notice warn">{issue || error}</p>}
      <footer><button type="button" className="text-btn" disabled={locked} onClick={onCancel}>取消</button>
        <button className="sync-btn" disabled={locked}>{locked ? '处理中…' : label}</button></footer>
    </form>
  </ImageModal>
}

function ImageCard({ item, index, group, count, disabled, busy, onAction, onSelect, onMove, onView, hasReference }) {
  const main = group === 'main'
  const spare = group === 'spare'
  const [hover, setHover] = useState(false)
  const compare = item.failed_candidate || item.url
  const label = categories[item.category] || item.role || '商品图'
  const sceneReview = group === 'review' && needsSceneReview(item)
  return <article className={'managed-card ' + group + (hover ? ' drop-target' : '')}
    draggable={main && !disabled}
    onDragStart={e => {
      if (!main || disabled) return e.preventDefault()
      e.dataTransfer.setData('application/x-image-order', String(index))
      e.dataTransfer.effectAllowed = 'move'
    }}
    onDragOver={e => {
      if (!main || disabled || !e.dataTransfer.types.includes('application/x-image-order')) return
      e.preventDefault()
      setHover(true)
    }}
    onDragLeave={() => setHover(false)}
    onDrop={e => {
      setHover(false)
      if (!main || disabled) return
      e.preventDefault()
      const from = e.dataTransfer.getData('application/x-image-order')
      if (/^\d+$/.test(from)) onMove(Number(from), index)
    }}>
    <button type="button" className="picture-tile" onClick={() => onView(index)} aria-label={'放大' + groups[group] + '第 ' + (index + 1) + ' 张图片'}>
      <span className="picture-frame"><Picture key={item.url} item={{ url: displayUrl(item), label }} /></span>
      {main && <span className="managed-order">{index + 1}</span>}
    </button>
    <div className="managed-label"><strong>{sceneReview ? 'AI 场景图 · 待确认' : item.kind}</strong>
      {item.generated && item.manual && item.status === 'approved' && <span>已人工核对</span>}
      {Number.isFinite(item.score) && item.status === 'approved' && !item.manual && !item.generated && <span>{item.score} 分</span>}</div>
    <div className="managed-actions">
      <span>{label}</span>
      {http(item.original) && http(compare) && item.original !== compare &&
        <button type="button" className="text-btn" onClick={() => onView(index, [
          { url: item.original, label: item.generated ? '参考图' : '原图' },
          { url: compare, label: item.generated ? 'AI 场景图' : item.failed_candidate ? '未通过的修图' : item.kind },
        ])}>查看对比</button>}
    </div>
    {main && !disabled && <div className="managed-actions order-actions">
      <button type="button" className="text-btn" disabled={!index} onClick={() => onMove(index, 0)}>设为首图</button>
      <button type="button" className="text-btn" disabled={!index} aria-label="前移一位" onClick={() => onMove(index, index - 1)}>前移</button>
      <button type="button" className="text-btn" disabled={index === count - 1} aria-label="后移一位" onClick={() => onMove(index, index + 1)}>后移</button>
      <button type="button" className="text-btn" onClick={() => onSelect(index)}>移出</button>
    </div>}
    {spare && !disabled && <div className="managed-actions">
      {count < target && <button type="button" className="text-btn" onClick={() => onSelect(count, item.id)}>加入主图</button>}
      {count > 0 && <select value="" aria-label="替换指定主图" onChange={e => onSelect(Number(e.target.value), item.id)}>
        <option disabled value="">替换主图</option>
        {Array.from({ length: count }, (_, i) => <option key={i} value={i}>替换第 {i + 1} 张</option>)}
      </select>}
    </div>}
    {!main && !spare && item.reason && <p className="managed-reason">{item.reason}</p>}
    {sceneReview && !disabled && <button className="run-btn review-scene" type="button" disabled={busy}
      onClick={() => onAction('sceneReview', item)}>对照审核场景图</button>}
    {((!disabled && (!item.generated || hasReference)) || ((main || spare) && item.reason)) && <details>
      <summary>{disabled ? '审核说明' : '单张处理'}</summary>
      {(main || spare) && item.reason && <p className="managed-reason">{item.reason}</p>}
      {!disabled && <div className="managed-actions">
        {item.generated ? hasReference && <button className="text-btn" disabled={busy} onClick={() => onAction('generate', item)}>重新生成场景图</button>
          : <>
            <button className="text-btn" disabled={busy} onClick={() => onAction('review', item)}>{group === 'pending' ? '审核原图' : '重新审核'}</button>
            <button className="text-btn" disabled={busy} onClick={() => onAction('edit', item)}>重新去字</button>
            {group === 'review' && item.can_approve && <button className="text-btn" disabled={busy} onClick={() => onAction('approve', item)}>人工确认</button>}
          </>}
      </div>}
    </details>}
  </article>
}

export default function ImageManager({ plan, product, onSaved, onReload, draft, setDraft, busy, setBusy, feedback, children }) {
  const config = useImageSettings()
  const [viewer, setViewer] = useState(null)
  const [prompt, setPrompt] = useState(null)
  const [error, setError] = useState('')
  const submitting = useRef(false)
  const smart = config?.settings.mode === 'smart' && config.ready
  const lock = imageLock(product)
  const disabled = !!lock || !smart || !!busy
  const malformed = plan && (!Array.isArray(plan.items) || !Array.isArray(plan.selected) ||
    plan.items.some(item => !item?.id || !http(item.url || item.original)))
  const buckets = plan && !malformed && imageGroups(plan, draft || plan.selected)
  const ids = buckets ? buckets.main.map(item => item.id) : []
  const waitingScenes = buckets ? buckets.review.filter(needsSceneReview).length : 0
  const hasReference = plan && !malformed && hasSceneReference(plan.items)
  const stats = plan?.stats || {}
  function request(action, item) {
    setError('')
    setPrompt({ action, item })
  }
  async function save(action, extra) {
    if (disabled || submitting.current) {
      setError(lock || '请检查图片工作流设置，稍后重试。')
      return
    }
    submitting.current = true
    setBusy(action)
    setPrompt(null)
    setError('')
    try {
      const detail = await api('/api/products/' + encodeURIComponent(product.id) + '/images', 'POST', undefined,
        { generation_id: product.generation_id, action, ...extra })
      if (detail?.id !== product.id || !detail.generation_id || !detail.result?.image_plan) {
        throw new Error('图片处理结果不完整，请刷新后核对。')
      }
      onSaved(detail, imageFeedback(detail.result.image_plan, action, extra.id))
    } catch (err) {
      setError(err.status ? err.message : '暂未收到处理结果，正在刷新商品状态。请先核对最新结果，避免重复提交。')
      onReload()
    } finally {
      submitting.current = false
      setBusy('')
    }
  }
  function change(next) {
    if (disabled) return
    setError('')
    const original = plan.selected
    setDraft(next.length === original.length && next.every((id, i) => id === original[i]) ? null : next)
  }
  function groupCards(group) {
    const items = buckets[group]
    return <div className="managed-grid">{items.map((item, index) =>
      <ImageCard key={item.id} {...{ item, index, group, disabled, hasReference }} busy={!!draft} count={ids.length}
        onAction={request}
        onMove={(from, to) => change(moveImage(ids, from, to))}
        onSelect={(i, id) => {
          const next = [...ids]
          if (id == null) next.splice(i, 1)
          else next[i] = id
          change(next)
        }}
        onView={(i, compare) => setViewer({
          entries: compare || items.map(entry => ({ ...entry, url: displayUrl(entry), label: entry.kind, status: entry.reason })),
          initialIndex: compare ? 0 : i, compare: !!compare,
        })} />)}</div>
  }
  return <div className="image-manager">
    {config && <div className="image-tools">
      <strong>{plan ? '新版选图' : '稳定版结果'}</strong>
      {smart && <div>
          {plan && !malformed && <button className="text-btn" disabled={disabled || !!draft} onClick={() => request('upload')}>上传并审核</button>}
          {plan && hasReference && <button className="text-btn" disabled={disabled || !!draft} onClick={() => request('generate')}>生成场景图</button>}
          <button className="run-btn" disabled={disabled || !!draft} onClick={() => request('process')}><Icon name="sync" size={13} />仅重新处理图片</button>
      </div>}
      <button type="button" className="text-btn" onClick={config.open}>图片设置</button>
    </div>}
    {config && !busy && <p className="image-helper">{lock || (!smart ? '在图片设置中启用新版后，可以单独处理图片。' : !plan
      ? '保留标题、属性和规格，仅用新版重新筛选这件商品的图片。' : '拖动主图可以排序。点击图片放大，展开单张处理可重审或修图。')}</p>}
    {busy && <p className="notice" role="status"><Icon name="sync" className="spin" size={15} />正在{busy === 'process' ? '重新处理图片' : commands[busy]}，完成后会更新预览。可先查看其他商品。</p>}
    {feedback && !busy && !draft && !error && <p role="status" className="notice">{feedback}</p>}
    {error && !prompt && <p className="notice warn" role="alert">{error}</p>}
    {!plan && children}
    {malformed && <p role="alert" className="notice warn">图片审核记录不完整，请重新处理图片。</p>}
    {plan && !malformed && <>
      <div className="image-counts"><span>本次审核 <b>{stats.reviewed ?? 0}</b></span>
        {stats.cached > 0 && <span>复用已审核图片 <b>{stats.cached}</b></span>}<span>修图 <b>{stats.edited ?? 0}</b></span>
        <span>AI 生成 <b>{stats.generated ?? 0}</b></span><span>待复核 <b>{buckets.review.length}</b></span>
        <span>已淘汰 <b>{buckets.rejected.length}</b></span></div>
      {(plan.error || plan.message) && !busy && product.job_status !== 'running' && <p className="notice warn">{plan.error || plan.message}</p>}
      {buckets.main.length < target && <p className="notice warn" role="status">还缺 {target - buckets.main.length} 张合格主图，暂停回传。
        {waitingScenes > 0 ? `有 ${waitingScenes} 张场景图待核对，请到「待人工复核」逐张查看。`
          : !hasReference && smart && '需要先有审核通过的商品主图或场景图才能生成场景图。'}</p>}
      {draft && <div className="image-save-bar"><strong>选图尚未保存</strong>
        <button className="text-btn" disabled={!!busy} onClick={() => { setDraft(null); setError('') }}>撤销调整</button>
        <button className="sync-btn" disabled={disabled} onClick={() => save('select', { ids })}>
          {busy ? '保存中…' : '保存选图'}</button>
      </div>}
      <section className="detail-section" aria-label="回传主图">
        <h3>回传主图 <small className="section-count">{buckets.main.length} / {target}</small></h3>
        {groupCards('main')}
      </section>
      {['spare', 'review', 'rejected', 'pending'].map(group => buckets[group].length > 0 &&
        <details key={group} className="image-bucket" open={['spare', 'review'].includes(group) || undefined}>
          <summary>{groups[group]} <small className="section-count">{buckets[group].length} 张</small></summary>
          {groupCards(group)}
        </details>)}
    </>}
    {viewer && <ImageViewer {...viewer} onClose={() => setViewer(null)} />}
    {prompt?.action === 'sceneReview'
      ? <SceneReviewDialog item={prompt.item} busy={!!busy} full={ids.length >= target} onSubmit={save} onCancel={() => setPrompt(null)} />
      : prompt && <ActionDialog {...prompt} busy={busy} error={error} onSubmit={save} onCancel={() => { setError(''); setPrompt(null) }} />}
  </div>
}
