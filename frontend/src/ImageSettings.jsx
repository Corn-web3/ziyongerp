import React, { createContext, useContext, useEffect, useRef, useState } from 'react'
import { api, Icon } from './ui'
import './image-management.css'

const ImageContext = createContext(null)
export const useImageSettings = () => useContext(ImageContext)

export function ImageModal({ title, children, onClose, busy, className = '' }) {
  const dialog = useRef(null)
  useEffect(() => {
    const el = dialog.current
    el.showModal()
    return () => el.close()
  }, [])
  return <dialog className={`template-prompt image-modal ${className}`} ref={dialog} aria-label={title}
    onCancel={e => { e.preventDefault(); e.stopPropagation(); if (!busy) onClose() }}>
    <header><h2>{title}</h2>
      <button type="button" aria-label="关闭" className="icon-btn" disabled={busy} onClick={onClose}><Icon name="close" /></button>
    </header>
    {children}
  </dialog>
}

const limits = [
  ['review_limit', '审核原图上限', 1, 50],
  ['edit_limit', '修图上限', 0, 50],
  ['retries', '复检缺项补审', 0, 1],
  ['scene_limit', 'AI 场景图上限', 0, 5],
]
const options = [
  ['auto_edit', '局部去除营销文字'],
  ['translate_dimensions', '尺寸单位转英文'],
  ['filter_ads', '直接淘汰广告图'],
  ['deduplicate', '审核前排除重复画面'],
  ['generate_scenes', '主图不足时生成 AI 场景图，逐张确认后选用'],
]

export function SettingsForm({ config, onClose, onSaved }) {
  const [values, setValues] = useState(config.settings)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const smart = values.mode === 'smart'
  const update = (name, value) => setValues(old => ({ ...old, [name]: value }))
  async function save(e) {
    e.preventDefault()
    if (saving || (smart && !config.ready)) return
    setSaving(true)
    setError('')
    try {
      const reply = await api('/api/image-settings', 'POST', undefined, smart ? values : { mode: 'stable' })
      if (!reply.settings) throw new Error('未收到新设置，请刷新核对。')
      onSaved(reply)
    } catch (err) {
      setError(err.message)
      setSaving(false)
    }
  }
  return <ImageModal title="图片处理设置" onClose={onClose} busy={saving}>
    <form onSubmit={save}>
      <fieldset disabled={saving} className="image-versions">
        <legend>工作流版本</legend>
        <label><input type="radio" name="mode" checked={!smart} onChange={() => update('mode', 'stable')} />
          <span><strong>稳定版</strong>沿用商品工作流，候选图不足时用原图补齐，可能含未审核的图片。</span></label>
        <label><input type="radio" name="mode" checked={smart} disabled={!config.ready} onChange={() => update('mode', 'smart')} />
          <span><strong>新版 · 独立图片工作流</strong>优先选取合格实拍图。选不满 5 张时暂停回传，等待补图。</span></label>
      </fieldset>
      {!config.ready && <p className="notice warn">{config.reason || '请先配置独立图片工作流。'}</p>}
      {smart && <fieldset className="image-rules" disabled={saving}>
        <legend>每件商品的自动处理预算</legend>
        <div className="image-limits">{limits.map(([name, label, min, max]) =>
          <label key={name}>{label}<span><input type="number" required step="1" min={min} max={max}
            value={values[name]} onChange={e => update(name, e.target.value === '' ? '' : e.target.valueAsNumber)} />
            {name === 'retries' ? '次' : '张'}</span></label>)}</div>
        <div className="image-options">{options.map(([name, label]) =>
          <label key={name}><input type="checkbox" checked={values[name]} onChange={e => update(name, e.target.checked)} />{label}</label>)}</div>
        <p className="muted">尺寸图只替换可定位的中文单位，保留原始数字。未开启直接淘汰时，广告图转入待复核。</p>
        <p className="muted">补审只复查原候选图，不重复修图。图片审核和场景生成会消耗扣子额度。</p>
      </fieldset>}
      <p className="muted">切换版本仅影响后续执行，不改动已生成的结果，也不会回传妙手。</p>
      {error && <p role="alert" className="notice warn">{error}</p>}
      <footer><button type="button" className="text-btn" onClick={onClose} disabled={saving}>取消</button>
        <button className="sync-btn" disabled={saving || (smart && !config.ready)}>{saving ? '保存中…' : '保存设置'}</button></footer>
    </form>
  </ImageModal>
}

export function ImageSettingsProvider({ config, onSaved, children }) {
  const [open, setOpen] = useState(false)
  return <ImageContext.Provider value={config ? { ...config, open: () => setOpen(true) } : null}>
    {children}
    {open && config && <SettingsForm config={config} onClose={() => setOpen(false)}
      onSaved={next => { setOpen(false); onSaved(next) }} />}
  </ImageContext.Provider>
}

export default function ImageSettingsButton() {
  const config = useImageSettings()
  return config && <button type="button" className="text-btn image-settings-entry" aria-haspopup="dialog" onClick={config.open}>
    <Icon name="image" size={15} />图片设置<span>{config.settings.mode === 'smart' ? '新版' : '稳定版'}</span>
  </button>
}
