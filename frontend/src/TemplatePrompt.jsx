import React, { useEffect, useRef, useState } from 'react'
import { api } from './api'
import { Icon } from './ui'

const templatesUrl = 'https://erp.91miaoshou.com/pddkj/move_collect/template_management/sizeChart'

function TemplateCreationGuide({ label, recommendedColumns, compatibleColumns, incompatibleColumns, existingTemplates }) {
  const recommended = Array.isArray(recommendedColumns) ? recommendedColumns : []
  const compatible = Array.isArray(compatibleColumns) ? compatibleColumns : []
  const otherCompatible = recommended.length ? compatible.filter(c => !recommended.includes(c)) : compatible
  const incompatible = Array.isArray(incompatibleColumns) ? incompatibleColumns : []
  const existing = Array.isArray(existingTemplates) && existingTemplates.length ? existingTemplates : []
  return <div className="template-guide">
    <div className="template-guide-title">妙手「创建尺码表模板」直接照下面填</div>
    <ol>
      <li><strong>模板名称</strong>：按品类起名即可（如避开「包装尺寸」「人体」或无关宠物名）{existing.length > 0 && <>；注意不要与现有模板重名（已有：{existing.join('、')}），或直接去列表「编辑」该旧模板并取消不兼容列</>}。</li>
      <li><strong>类目与分类</strong>：类目选「{label}」，「尺码表分类」保持妙手自动带出的默认项即可。</li>
      <li><strong>尺码参数</strong>：不要添加自定义输入列，按下面勾选：
        {recommended.length > 0 && <div className="template-guide-cols ok"><strong>推荐直接勾选</strong>：{recommended.join('、')}</div>}
        {incompatible.length > 0 && <div className="template-guide-cols warn"><strong>请勿勾选</strong>：{incompatible.join('、')}（单位或类型暂不支持换算）</div>}
        {otherCompatible.length > 0 && <div className="template-guide-cols"><strong>{recommended.length > 0 ? '其他可选兼容列（按需）' : '可选兼容列（只勾商品实际有的 1～3 项）'}</strong>：{otherCompatible.join('、')}</div>}
        {!recommended.length && !compatible.length && !incompatible.length && <div className="template-guide-cols">只勾商品实际有的 1～3 个核心尺寸（长度类 <code>cm / mm / m / in</code> 或净重 <code>g / kg</code>）；请勿勾选 <code>lbs</code> 等重量/推荐体重列。</div>}
      </li>
      <li><strong>下方尺码行与保存</strong>：点表格左上角全选框取消全选，<strong>只保留 <code>one-size</code>（或任意 1 行）勾选</strong>即可，不用全部勾着；每列保持<strong>单值</strong>（不要勾「范围」），在勾的那 1 行里随便填正数占位（如 <code>10</code>）点保存——回传时系统<strong>不会</strong>照搬这里的尺码行和示例数值，会自动按商品实际 SKU 和 AI 尺寸覆盖。</li>
    </ol>
  </div>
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
      const incompatible = code === 'size_template_incompatible'
      const needsCreate = missing || incompatible
      if (error.status !== 409 || !template?.cid || (!needsCreate && (code !== 'size_template_choice'
        || !Array.isArray(template.choices) || !template.choices.length))) throw error
      const choice = await ask({ product, template, missing, incompatible })
      if (needsCreate || !choice) return false
      payload.template_choice = { cid: template.cid, sizeTemplateId: choice.sizeTemplateId, sizeTemplateSource: choice.sizeTemplateSource }
    }
  }
}

export default function TemplatePrompt({ prompt, onClose }) {
  const { product, template, missing, incompatible } = prompt
  const needsCreate = Boolean(missing || incompatible)
  const {
    cid, category_name: name, category_path: path, choices, reason,
    recommended_columns: recommendedColumns, compatible_columns: compatibleColumns,
    incompatible_columns: incompatibleColumns, existing_templates: existingTemplates,
  } = template
  const label = path || name || '类目 ' + cid
  const dialog = useRef(null)
  const [index, setIndex] = useState('')
  const [opened, setOpened] = useState(false)
  useEffect(() => {
    const el = dialog.current
    el.showModal()
    return () => el.close()
  }, [])

  return <dialog className="template-prompt" ref={dialog} aria-labelledby="template-prompt-title"
    aria-describedby="template-prompt-description" onCancel={event => { event.preventDefault(); onClose() }}>
    <h2 id="template-prompt-title">{incompatible ? '当前没有兼容的尺码模板' : missing ? '缺少必填尺码表模板' : '选择尺码表模板'}</h2>
    <p className="muted" id="template-prompt-description">{incompatible
      ? '本次生成尚未启动。当前类目下的尺码模板与本商品不兼容，请先到妙手创建并保存兼容模板，再回来执行。'
      : missing
      ? '本次生成尚未启动。请先到妙手创建并保存模板，再回来执行。'
      : '这个类目有多个可用模板，请选择本次生成要使用的模板。'}</p>
    <dl className="metadata">
      <div><dt>商品 · 草稿 ID {product.draft_id}</dt><dd>{product.title || '无标题商品'}</dd></div>
      <div><dt>类目 ID {cid}</dt><dd>{label}</dd></div>
      {incompatible && reason && <div><dt>不兼容原因</dt><dd>{reason}</dd></div>}
    </dl>
    {needsCreate && <TemplateCreationGuide label={label} recommendedColumns={recommendedColumns}
      compatibleColumns={compatibleColumns} incompatibleColumns={incompatibleColumns} existingTemplates={existingTemplates} />}
    {!needsCreate && <label>尺码表模板
      <select value={index} onChange={event => setIndex(event.target.value)}>
        <option value="" disabled>请选择模板</option>
        {choices.map((choice, i) => <option key={i} value={i}>
          {choice.name || '未命名模板'} · {choice.sizeTemplateSource === 'erp' ? '妙手' : '平台'} · ID {choice.sizeTemplateId}
        </option>)}
      </select>
    </label>}
    {opened && <div className="notice" role="status">
      <span>已打开妙手尺码表模板页，按上方说明创建并保存后，回到本页重新点击「执行」即可。</span>
    </div>}
    <footer>
      <button className="text-btn" onClick={() => onClose()}>{opened ? '关闭' : '取消'}</button>
      {needsCreate
        ? <a className="sync-btn" href={templatesUrl} target="_blank" rel="noopener noreferrer" onClick={() => setOpened(true)}>
          <Icon name="external" size={14} />
          去妙手创建模板
        </a>
        : <button className="sync-btn" disabled={index === ''} onClick={() => onClose(choices[index])}>继续执行</button>}
    </footer>
  </dialog>
}
