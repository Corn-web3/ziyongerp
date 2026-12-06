import React, { useEffect, useRef, useState } from 'react'
import { api } from './api'
import { Icon } from './ui'

const templatesUrl = 'https://erp.91miaoshou.com/pddkj/move_collect/template_management/sizeChart'

async function openTemplateEditor(cid) {
  const result = await api('/api/template-audit/open', 'POST', undefined, { cid: String(cid) })
  if (!result.opened) throw new Error('未能打开创建窗口。')
  return { selected: result.selected }
}

function TemplateEditorFeedback({ feedback, label }) {
  const { error, selected } = feedback
  if (!error) return selected ? '已选中类目，请在妙手填写并保存。' : '请在妙手手动选择' + label + '，填写并保存。'
  const manual = error.status === 502 && error.responseBody?.code === 'template_editor_unavailable'
  return <>{error.message}{manual && <> <a href={templatesUrl} target="_blank" rel="noopener noreferrer">打开妙手尺码表模板</a>，点击「创建尺码表模板」并选择{label}。</>}</>
}

// Only an explicit choice may resubmit a generation. Keep the original
// last_run_at guard even if the product list changes while the dialog is open.
export async function submitGeneration(product, action, ask) {
  const path = '/api/products/' + encodeURIComponent(product.id) + '/' + (action === 'regenerate' ? 'resolve' : action)
  const payload = action === 'regenerate' ? { resolution: 'regenerate' }
    : action === 'rerun' ? { last_run_at: product.last_run_at ?? null } : {}
  for (;;) {
    try {
      await api(path, 'POST', undefined, payload)
      return true
    } catch (error) {
      const { code, template } = error.responseBody || {}
      const missing = code === 'size_template_missing'
      if (error.status !== 409 || !template?.cid || (!missing && (code !== 'size_template_choice'
        || !Array.isArray(template.choices) || !template.choices.length))) throw error
      const choice = await ask({ product, template, missing })
      if (missing || !choice) return false
      payload.template_choice = { cid: template.cid, sizeTemplateId: choice.sizeTemplateId, sizeTemplateSource: choice.sizeTemplateSource }
    }
  }
}

export default function TemplatePrompt({ prompt, onClose, onChanged }) {
  const { product, template, missing } = prompt
  const { cid, category_name: name, category_path: path, choices } = template
  const label = path || name || '类目 ' + cid
  const dialog = useRef(null)
  const [index, setIndex] = useState('')
  const [opening, setOpening] = useState(false)
  const [feedback, setFeedback] = useState(null)
  const finished = feedback && (!feedback.error || feedback.error.status === 409)
  useEffect(() => {
    const el = dialog.current
    el.showModal()
    return () => el.close()
  }, [])

  async function open() {
    if (opening) return
    setOpening(true)
    setFeedback(null)
    try { setFeedback(await openTemplateEditor(cid)) }
    catch (error) {
      setFeedback({ error })
      if (error.status === 409) await onChanged()
    } finally { setOpening(false) }
  }

  return <dialog className="template-prompt" ref={dialog} aria-labelledby="template-prompt-title"
    aria-describedby="template-prompt-description" onCancel={event => { event.preventDefault(); if (!opening) onClose() }}>
    <h2 id="template-prompt-title">{missing ? '缺少必填尺码表模板' : '选择尺码表模板'}</h2>
    <p className="muted" id="template-prompt-description">{missing
      ? '本次生成尚未启动。请先到妙手创建并保存模板，再回来执行。'
      : '这个类目有多个可用模板，请选择本次生成要使用的模板。'}</p>
    <dl className="metadata">
      <div><dt>商品 · 草稿 ID {product.draft_id}</dt><dd>{product.title || '无标题商品'}</dd></div>
      <div><dt>类目 ID {cid}</dt><dd>{label}</dd></div>
    </dl>
    {!missing && <label>尺码表模板
      <select value={index} onChange={event => setIndex(event.target.value)}>
        <option value="" disabled>请选择模板</option>
        {choices.map((choice, i) => <option key={i} value={i}>
          {choice.name || '未命名模板'} · {choice.sizeTemplateSource === 'erp' ? '妙手' : '平台'} · ID {choice.sizeTemplateId}
        </option>)}
      </select>
    </label>}
    {feedback && <div className={feedback.error ? 'notice warn' : 'notice'} role={feedback.error ? 'alert' : 'status'}>
      <span><TemplateEditorFeedback feedback={feedback} label={label} /></span>
    </div>}
    <footer>
      <button className="text-btn" disabled={opening} onClick={() => onClose()}>{finished ? '关闭' : '取消'}</button>
      {!finished && (missing
        ? <button className="sync-btn" disabled={opening} onClick={open}>
          <Icon name={opening ? 'sync' : 'external'} className={opening ? 'spin' : ''} size={14} />
          {opening ? '正在打开' : '去妙手创建模板'}
        </button>
        : <button className="sync-btn" disabled={index === ''} onClick={() => onClose(choices[index])}>继续执行</button>)}
    </footer>
  </dialog>
}
