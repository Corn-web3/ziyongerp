import React, { createContext, useContext, useEffect, useState } from 'react'
import { ImageModal } from './ImageSettings'
import { api, Icon } from './ui'
import './guide-settings.css'

const endpoint = '/api/guide-settings'
const GuideContext = createContext({ revision: 0 })
export const useGuideSettings = () => useContext(GuideContext)
const requirement = rule => rule.required === true ? '必填' : rule.required === false ? '非必填' : '是否必填待确认'
const categoryLabel = rule => (rule.category || '类目') + '（' + rule.cid + '）'
const shopLabel = (id, name) => !name || name === id ? '店铺 ' + id : name.includes(id) ? name : name + ' · ' + id
const sameRule = (a, b) => String(a.shop_id) === String(b.shop_id) && String(a.cid) === String(b.cid)

export function GuideNotice({ guide, disabled }) {
  const { open } = useGuideSettings()
  const configured = guide.source === 'configured'
  const label = guide.file_name || '原说明书'
  return <section className={'notice preflight' + (guide.missing ? ' warn' : guide.required == null ? ' neutral' : '')}
    aria-label="商品说明书">
    <Icon name={guide.missing ? 'info' : 'guide'} size={17} />
    <div className="preflight-body">
      <div className="preflight-head">
        <strong>说明书 · {requirement(guide)}　{categoryLabel(guide)}</strong>
        <button type="button" className="text-btn" disabled={disabled} aria-haspopup="dialog"
          onClick={() => open(guide)}>配置类目说明书</button>
      </div>
      <p role={guide.missing ? 'alert' : undefined}>{guide.missing
        ? '缺少必填说明书。请配置适用的 PDF，或在妙手草稿上传后重新检查。'
        : guide.source === 'draft' ? '沿用妙手草稿的说明书 · ' + label
          : configured ? (guide.override ? '回传时使用类目配置，覆盖草稿已有说明书' : '回传时自动关联类目说明书') + ' · ' + label
            : '草稿和类目均未提供说明书。'}</p>
      {guide.reason && <small>{guide.reason}</small>}
    </div>
  </section>
}

export function guidePayload(values) {
  const { shop_id, cid, category, marked, override } = values
  const url = values.url.trim()
  const name = values.name.trim()
  if (!url && !name && !marked) throw new Error('请填写说明书链接和文件名，或仅标记为必填。')
  if (url || name) {
    let parsed
    try { parsed = new URL(url) } catch { /* invalid URL */ }
    if (!parsed || parsed.protocol !== 'https:' || parsed.username || parsed.password ||
        !/\.pdf$/i.test(parsed.pathname) || /[\s\\]/.test(url) || url.length > 2048) {
      throw new Error('请填写已上传的 HTTPS 说明书链接，文件路径须以 .pdf 结尾。')
    }
    if (!/^[^/\\]+\.pdf$/i.test(name) || name.length > 200) throw new Error('请填写以 .pdf 结尾的说明书文件名，最多 200 字。')
  }
  return { shop_id, cid, category: category.trim(), marked, name, url, override: !!url && override }
}

function blank(shop_id = '') {
  return { shop_id, cid: '', category: '', name: '', url: '', marked: false, override: false }
}

function editValues(row) {
  return { ...blank(), ...row, shop_id: String(row.shop_id), cid: String(row.cid),
    category: row.category || '', name: row.name || '', url: row.url || '', marked: !!row.marked, override: !!row.override }
}

export function GuideForm({ settings, current, onClose, onSaved, busy, setBusy }) {
  const { categories } = settings
  const shops = new Map([...categories, ...(settings.shops || [])].map(row => [String(row.shop_id), row.shop_name]))
  const first = current ? categories.find(row => sameRule(row, current)) || current :
    categories.find(row => row.required && !row.url) || categories[0] || blank(shops.keys().next().value)
  const [choice, setChoice] = useState(() => editValues(first))
  const [values, setValues] = useState(choice)
  const [error, setError] = useState('')
  const [removing, setRemoving] = useState(false)
  const enforced = choice.enforced ?? (choice.required && !choice.marked)
  const available = categories.filter(row => String(row.shop_id) === choice.shop_id)
  function choose(row) {
    const next = editValues(row)
    setChoice(next)
    setValues(next)
    setError('')
    setRemoving(false)
  }
  function change(fields) {
    setValues({ ...values, ...fields })
    setError('')
    setRemoving(false)
  }
  async function save(remove) {
    if (busy || (removing && !remove)) return
    setError('')
    try {
      if (!choice.cid && categories.some(row => sameRule(row, values))) {
        throw new Error('此店铺和类目已在列表中，请选中对应类目再编辑。')
      }
      const body = remove ? { shop_id: choice.shop_id, cid: choice.cid, remove: true } : guidePayload(values)
      setBusy(true)
      const reply = await api(endpoint, 'POST', undefined, body)
      if (!Array.isArray(reply.categories)) throw new Error('未收到新设置，请重新打开核对。')
      onSaved(remove ? '已清除类目说明书设置' : '已保存类目说明书设置')
    } catch (err) {
      setError(err.message)
      setBusy(false)
    }
  }
  return <form onSubmit={e => { e.preventDefault(); save(false) }}>
    <fieldset disabled={busy} className="guide-fields">
      {current ? <p><strong>{categoryLabel(choice)}</strong> · {shopLabel(current.shop_id, current.shop_name)}</p> : <>
        <label>店铺<select value={choice.shop_id} onChange={e => choose(categories.find(row =>
          String(row.shop_id) === e.target.value) || blank(e.target.value))}>
          {[...shops].map(([id, name]) => <option key={id} value={id}>{shopLabel(id, name)}</option>)}
          <option value="">手动填写店铺 ID</option>
        </select></label>
        {!choice.shop_id && <label>店铺 ID<input required inputMode="numeric" pattern="[1-9][0-9]*" maxLength={100} value={values.shop_id}
          onChange={e => change({ shop_id: e.target.value.trim() })} /></label>}
        {available.length > 0 && <label>末级类目<select value={choice.cid}
          onChange={e => choose(available.find(row => String(row.cid) === e.target.value) || blank(choice.shop_id))}>
          {available.map(row => <option key={row.cid} value={row.cid}>
            {categoryLabel(row)} · {requirement(row)} · {row.url ? '已配置' : '未配置'}</option>)}
          <option value="">添加其他类目</option>
        </select></label>}
        {!choice.cid && <div className="guide-identity">
          <label>末级类目 ID<input required inputMode="numeric" pattern="[1-9][0-9]*" maxLength={100} value={values.cid}
            onChange={e => change({ cid: e.target.value.trim() })} /></label>
          <label>类目名称（选填）<input maxLength={200} value={values.category} onChange={e => change({ category: e.target.value })} /></label>
        </div>}
      </>}
      <div>
        <label className="guide-check"><input type="checkbox" checked={!!enforced || values.marked} disabled={!!enforced}
          onChange={e => change({ marked: e.target.checked })} />标记为必填</label>
        <p className="muted">{enforced ? '妙手已确认该类目必填，无法取消。' : '可以只标记必填，预检发现缺少说明书时会提示补充。'}</p>
      </div>
      <label>已上传的 PDF 链接<input type="url" value={values.url} maxLength={2048} placeholder="https://…/manual.pdf"
        onChange={e => change({ url: e.target.value })} /></label>
      <label>说明书文件名<input value={values.name} maxLength={200} placeholder="商品说明书.pdf"
        onChange={e => change({ name: e.target.value })} /></label>
      {current?.draft_url && <button type="button" className="text-btn guide-reuse" onClick={() =>
        change({ name: current.draft_name || '', url: current.draft_url })}>使用草稿说明书 · {current.draft_name || 'PDF'}</button>}
      <label className="guide-check"><input type="checkbox" checked={!!values.url && values.override} disabled={!values.url}
        onChange={e => change({ override: e.target.checked })} />回传时覆盖草稿已有的说明书</label>
      <p className="muted">此设置适用于该店铺下整个末级类目。请核对 PDF 是否适用于各款商品。保存设置后请重新预检，不会自动回传。</p>
    </fieldset>
    {error && <p role="alert" className="notice warn">{error}</p>}
    {removing && <p role="alert" className="notice warn">清除本店此类目的说明书和手动必填标记？妙手草稿中的文件会保留。</p>}
    <footer>
      {(choice.url || choice.marked) && <button type="button" className="text-btn guide-remove" disabled={busy}
        onClick={() => removing ? save(true) : setRemoving(true)}>{removing ? '确认清除' : '清除设置'}</button>}
      <button type="button" className="text-btn" disabled={busy} onClick={() => removing ? setRemoving(false) : onClose()}>取消</button>
      {!removing && <button type="submit" className="sync-btn" disabled={busy}>{busy ? '保存中…' : '保存设置'}</button>}
    </footer>
  </form>
}

function GuideDialog({ current, onClose, onSaved }) {
  const [settings, setSettings] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    api(endpoint, 'GET', controller.signal).then(data => {
      if (!Array.isArray(data.categories)) throw new Error('类目列表不完整，请重新打开设置。')
      if (!controller.signal.aborted) setSettings(data)
    }).catch(err => {
      if (!controller.signal.aborted) setError(err.status === 404
        ? '当前服务尚未加载说明书设置。请等待生成和回传任务结束后，重启工作台并刷新页面。' : err.message)
    })
    return () => controller.abort()
  }, [])
  return <ImageModal className="guide-dialog" title="说明书设置" onClose={onClose} busy={busy}>
    {error ? <p role="alert" className="notice warn">{error}</p> : settings
      ? <GuideForm {...{ settings, current, onClose, onSaved, busy, setBusy }} />
      : <p role="status">正在读取类目设置…</p>}
  </ImageModal>
}

export function GuideSettingsProvider({ onSaved, children }) {
  const [current, setCurrent] = useState(null)
  const [revision, setRevision] = useState(0)
  const [saved, setSaved] = useState('')
  useEffect(() => {
    if (!saved) return
    const timer = setTimeout(() => setSaved(''), 4000)
    return () => clearTimeout(timer)
  }, [saved, revision])
  return <GuideContext.Provider value={{ open: guide => setCurrent(guide || {}), revision }}>
    {children}
    {saved && !current && <div className="guide-feedback" role="status"><Icon name="circled" size={16} />{saved}，请重新预检。</div>}
    {current && <GuideDialog current={current.cid ? current : null} onClose={() => setCurrent(null)} onSaved={message => {
      setSaved(message)
      setCurrent(null)
      setRevision(n => n + 1)
      onSaved()
    }} />}
  </GuideContext.Provider>
}

export default function GuideSettingsButton() {
  const { open } = useGuideSettings()
  return <button type="button" className="text-btn guide-settings-entry" aria-haspopup="dialog" onClick={() => open()}>
    <Icon name="guide" size={15} />说明书设置
  </button>
}
