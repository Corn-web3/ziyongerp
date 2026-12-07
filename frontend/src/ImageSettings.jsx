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
  ['review_limit', '筛选原图上限', 1, 50],
  ['edit_limit', 'AI 去中文上限', 0, 50],
  ['retries', '去字失败重试', 0, 1],
  ['scene_limit', 'AI 场景图上限', 0, 5],
]
const options = [
  ['auto_edit', '自动用 AI 去除中文（保留英文和数字）'],
  ['deduplicate', '筛选前排除重复画面'],
  ['generate_scenes', '不足 5 张时自动生成 AI 场景图'],
]

export function SettingsForm({ config, onClose, onSaved }) {
  const [values, setValues] = useState(config.settings)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const update = (name, value) => setValues(old => ({ ...old, [name]: value }))
  async function save(e) {
    e.preventDefault()
    if (saving || !config.ready) return
    setSaving(true)
    setError('')
    try {
      const reply = await api('/api/image-settings', 'POST', undefined, { ...values, mode: 'smart' })
      if (!reply.settings) throw new Error('未收到新设置，请刷新核对。')
      onSaved(reply)
    } catch (err) {
      setError(err.message)
      setSaving(false)
    }
  }
  return <ImageModal title="图片处理设置" onClose={onClose} busy={saving}>
    <form onSubmit={save}>
      {!config.ready && <p className="notice warn">{config.reason || '请先配置图像编辑工作流与视觉模型。'}</p>}
      <fieldset className="image-rules" disabled={saving || !config.ready}>
        <legend>每件商品的自动去中文与选图预算</legend>
        <div className="image-limits">{limits.map(([name, label, min, max]) =>
          <label key={name}>{label}<span><input type="number" required step="1" min={min} max={max}
            value={values[name]} onChange={e => update(name, e.target.value === '' ? '' : e.target.valueAsNumber)} />
            {name === 'retries' ? '次' : '张'}</span></label>)}</div>
        <div className="image-options">{options.map(([name, label]) =>
          <label key={name}><input type="checkbox" checked={values[name]} onChange={e => update(name, e.target.checked)} />{label}</label>)}</div>
        <p className="muted">所有账号统一走自动去中文选图流程：优先选无中文原图，缺额调用 AI 去除中文或补场景图，保留英文和数字，无需人工审核。</p>
      </fieldset>
      <p className="muted">修改设置仅影响后续执行，不改动已生成的结果，也不会回传妙手。</p>
      {error && <p role="alert" className="notice warn">{error}</p>}
      <footer><button type="button" className="text-btn" onClick={onClose} disabled={saving}>取消</button>
        <button className="sync-btn" disabled={saving || !config.ready}>{saving ? '保存中…' : '保存设置'}</button></footer>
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
    <Icon name="image" size={15} />图片设置
  </button>
}
