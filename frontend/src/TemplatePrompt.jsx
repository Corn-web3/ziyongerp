import React, { useEffect, useRef, useState } from 'react'
import { api } from './api'
import { Icon } from './ui'

const templatesUrl = 'https://erp.91miaoshou.com/pddkj/move_collect/template_management/sizeChart'
const miaoshouErpUrl = 'https://erp.91miaoshou.com/'

function validateSaleSizeRows(rows, { editableColor, colorAxisName, axisName, chooseMax }) {
  if (!rows.length) return `当前草稿缺少可配置的 SKU。`
  const seenPairs = new Set()
  const distinctSizes = new Set()
  for (const row of rows) {
    if (!row.size_vid) return `请为所有 SKU 选择【${axisName}】。`
    distinctSizes.add(row.size_vid)
    const color = editableColor ? String(row.color || '').trim() : ''
    if (editableColor) {
      if (!color) return `请填写每个 SKU 的【${colorAxisName || '颜色'}】名称。`
      if (color.length > 40) return `【${colorAxisName || '颜色'}】名称「${color}」不能超过 40 字。`
    }
    const pairKey = editableColor ? color.toLowerCase() + '\0' + row.size_vid : String(row.size_vid)
    if (seenPairs.has(pairKey)) {
      return editableColor
        ? `存在重复的「${colorAxisName || '颜色'} + ${axisName}」组合，请调整颜色名或尺码。`
        : `存在重复的【${axisName}】选项，请为不同 SKU 选择不同尺码。`
    }
    seenPairs.add(pairKey)
  }
  if (typeof chooseMax === 'number' && chooseMax > 0 && distinctSizes.size > chooseMax) {
    return `当前类目【${axisName}】最多只能选择 ${chooseMax} 个尺码（当前选了 ${distinctSizes.size} 个）。`
  }
  return ''
}

function SaleSizeMapper({ rows, setRows, allowedSizeOptions, editableColor, colorAxisName, axisName, chooseMax }) {
  const options = Array.isArray(allowedSizeOptions) ? allowedSizeOptions : []
  const [batchVid, setBatchVid] = useState('')
  function applyAll(vidValue) {
    setBatchVid(vidValue)
    const vid = Number(vidValue)
    if (!vid) return
    setRows(current => current.map(row => ({ ...row, size_vid: vid })))
  }
  function updateRow(skuKey, patch) {
    setRows(current => current.map(row => row.sku_key === skuKey ? { ...row, ...patch } : row))
  }
  return <div className="sale-size-mapper">
    <div className="sale-size-batch">
      <span>批量设为同一【{axisName}】</span>
      <select aria-label={`批量设置${axisName}`} value={batchVid} onChange={e => applyAll(e.target.value)}>
        <option value="">按行分别选择…</option>
        {options.map(opt => <option key={opt.vid} value={opt.vid}>{opt.name}</option>)}
      </select>
    </div>
    {typeof chooseMax === 'number' && chooseMax > 0 &&
      <p className="muted sale-size-hint">该类目【{axisName}】最多可选 {chooseMax} 个尺码；提交后将按以下映射生成并在回传妙手时自动拆分。</p>}
    <div className="sale-size-table-wrap">
      <table className="sale-size-table">
        <thead>
          <tr>
            <th>原 SKU 规格</th>
            {editableColor && <th>{colorAxisName || '颜色/款式'}</th>}
            <th>{axisName}</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(row => <tr key={row.sku_key}>
            <td className="sale-size-orig">
              <span>{row.original_name}</span>
              {row.price != null && <small>¥{row.price}</small>}
            </td>
            {editableColor && <td>
              <input type="text" maxLength={40} value={row.color}
                aria-label={`${row.original_name} 的${colorAxisName || '颜色'}`}
                onChange={e => updateRow(row.sku_key, { color: e.target.value })} />
            </td>}
            <td>
              <select value={row.size_vid || ''} aria-label={`${row.original_name} 的${axisName}`}
                onChange={e => updateRow(row.sku_key, { size_vid: e.target.value ? Number(e.target.value) : null })}>
                <option value="">请选择</option>
                {options.map(opt => <option key={opt.vid} value={opt.vid}>{opt.name}</option>)}
              </select>
            </td>
          </tr>)}
        </tbody>
      </table>
    </div>
  </div>
}

function SaleSizeGuide({ draftId, axisName, kind, embeddedSizes, existingVariants, allowedOptions }) {
  const embedded = Array.isArray(embeddedSizes) ? embeddedSizes : []
  const variants = Array.isArray(existingVariants) ? existingVariants : []
  const allowed = Array.isArray(allowedOptions) ? allowedOptions : []
  const isEmbedded = kind === 'embedded_sizes'
  return <div className="template-guide">
    <div className="template-guide-title">妙手草稿手动调整步骤</div>
    <ol>
      <li><strong>定位草稿</strong>：打开妙手 Temu 采集箱，按草稿 ID <code>{draftId}</code>（或商品标题）找到该商品并点击「编辑」。</li>
      <li><strong>调整必填销售规格【{axisName}】</strong>：
        {isEmbedded
          ? <>把混写在现有规格名称里的尺码拆出来——颜色/款式保留在原规格栏，把对应尺码选填到必填的 <strong>【{axisName}】</strong> 栏，并核对拆分后各 SKU 的价格与库存。</>
          : <>在必填的 <strong>【{axisName}】</strong> 销售规格中选填商品实际售卖的选项，并核对 SKU 价格与库存。</>}
        {embedded.length > 0 && <div className="template-guide-cols warn"><strong>检测到的混写尺码</strong>：{embedded.join('、')}</div>}
        {variants.length > 0 && <div className="template-guide-cols"><strong>当前草稿规格名</strong>：{variants.join('、')}</div>}
        {allowed.length > 0 && <div className="template-guide-cols ok"><strong>妙手可选【{axisName}】</strong>：{allowed.join('、')}</div>}
      </li>
      <li><strong>保存后重试</strong>：在妙手保存草稿，再点击下方「已修改，重新检查」即可继续生成。</li>
    </ol>
  </div>
}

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
      const saleSizeBlocked = code === 'sale_size_blocked'
      const needsCreate = missing || incompatible
      if (error.status !== 409 || !template?.cid || (!needsCreate && !saleSizeBlocked && (code !== 'size_template_choice'
        || !Array.isArray(template.choices) || !template.choices.length))) throw error
      const choice = await ask({ product, template, missing, incompatible, saleSizeBlocked })
      if (choice === 'retry') continue
      if (choice && typeof choice === 'object' && choice.sale_size_choice) {
        payload.sale_size_choice = choice.sale_size_choice
        continue
      }
      if (needsCreate || saleSizeBlocked || !choice) return false
      payload.template_choice = { cid: template.cid, sizeTemplateId: choice.sizeTemplateId, sizeTemplateSource: choice.sizeTemplateSource }
    }
  }
}

export default function TemplatePrompt({ prompt, onClose }) {
  const { product, template, missing, incompatible, saleSizeBlocked } = prompt
  const needsCreate = Boolean(missing || incompatible)
  const {
    cid, category_name: name, category_path: path, choices, reason,
    axis_name: axisName = '尺码', kind, embedded_sizes: embeddedSizes,
    existing_variants: existingVariants, allowed_options: allowedOptions,
    can_configure: canConfigure, choose_max: chooseMax,
    color_axis_name: colorAxisName = '颜色', editable_color: editableColor = false,
    allowed_size_options: allowedSizeOptions, sku_rows: skuRows,
    recommended_columns: recommendedColumns, compatible_columns: compatibleColumns,
    incompatible_columns: incompatibleColumns, existing_templates: existingTemplates,
  } = template
  const configurableSaleSize = Boolean(
    saleSizeBlocked && canConfigure && Array.isArray(skuRows) && skuRows.length > 0
    && Array.isArray(allowedSizeOptions) && allowedSizeOptions.length > 0
  )
  const label = path || name || '类目 ' + cid
  const dialog = useRef(null)
  const [index, setIndex] = useState('')
  const [opened, setOpened] = useState(false)
  const [mappedRows, setMappedRows] = useState(() => (Array.isArray(skuRows) ? skuRows.map(row => ({
    sku_key: row.sku_key,
    original_name: row.original_name,
    price: row.price,
    color: row.suggested_color || '',
    size_vid: row.suggested_size_vid ?? null,
  })) : []))
  useEffect(() => {
    const el = dialog.current
    el.showModal()
    return () => el.close()
  }, [])

  const mappingError = configurableSaleSize
    ? validateSaleSizeRows(mappedRows, { editableColor, colorAxisName, axisName, chooseMax })
    : ''

  function submitSaleSize() {
    if (mappingError) return
    onClose({
      sale_size_choice: {
        cid: String(cid),
        axis_name: axisName,
        rows: mappedRows.map(row => ({
          sku_key: row.sku_key,
          size_vid: row.size_vid,
          ...(editableColor ? { color: row.color.trim() } : {}),
        })),
      },
    })
  }

  const title = configurableSaleSize ? `确认必填规格【${axisName}】映射`
    : saleSizeBlocked ? `需先在妙手调整必填规格【${axisName}】`
      : incompatible ? '当前没有兼容的尺码模板'
        : missing ? '缺少必填尺码表模板' : '选择尺码表模板'
  const description = configurableSaleSize
    ? `本次生成尚未启动，无需打开妙手。请直接为下列 SKU 指定官方【${axisName}】，确认后即可生成并在回传妙手时自动拆分写入。`
    : saleSizeBlocked
      ? '本次生成尚未启动。当前草稿的必填销售规格无法自动补填，请先到妙手草稿手动调整并保存，再回来重新检查。'
      : incompatible
        ? '本次生成尚未启动。当前类目下的尺码模板与本商品不兼容，请先到妙手创建并保存兼容模板，再回来执行。'
        : missing
          ? '本次生成尚未启动。请先到妙手创建并保存模板，再回来执行。'
          : '这个类目有多个可用模板，请选择本次生成要使用的模板。'

  return <dialog className={'template-prompt' + (configurableSaleSize ? ' wide' : '')} ref={dialog} aria-labelledby="template-prompt-title"
    aria-describedby="template-prompt-description" onCancel={event => { event.preventDefault(); onClose() }}>
    <h2 id="template-prompt-title">{title}</h2>
    <p className="muted" id="template-prompt-description">{description}</p>
    <dl className="metadata">
      <div><dt>商品 · 草稿 ID {product.draft_id}</dt><dd>{product.title || '无标题商品'}</dd></div>
      <div><dt>类目 ID {cid}</dt><dd>{label}</dd></div>
      {(incompatible || saleSizeBlocked) && reason && <div><dt>{saleSizeBlocked ? '说明' : '不兼容原因'}</dt><dd>{reason}</dd></div>}
    </dl>
    {configurableSaleSize && <SaleSizeMapper rows={mappedRows} setRows={setMappedRows}
      allowedSizeOptions={allowedSizeOptions} editableColor={editableColor}
      colorAxisName={colorAxisName} axisName={axisName} chooseMax={chooseMax} />}
    {configurableSaleSize && mappingError && <p className="notice warn" role="alert">{mappingError}</p>}
    {saleSizeBlocked && !configurableSaleSize && <SaleSizeGuide draftId={product.draft_id} axisName={axisName} kind={kind}
      embeddedSizes={embeddedSizes} existingVariants={existingVariants} allowedOptions={allowedOptions} />}
    {needsCreate && <TemplateCreationGuide label={label} recommendedColumns={recommendedColumns}
      compatibleColumns={compatibleColumns} incompatibleColumns={incompatibleColumns} existingTemplates={existingTemplates} />}
    {!needsCreate && !saleSizeBlocked && <label>尺码表模板
      <select value={index} onChange={event => setIndex(event.target.value)}>
        <option value="" disabled>请选择模板</option>
        {choices.map((choice, i) => <option key={i} value={i}>
          {choice.name || '未命名模板'} · {choice.sizeTemplateSource === 'erp' ? '妙手' : '平台'} · ID {choice.sizeTemplateId}
        </option>)}
      </select>
    </label>}
    {opened && <div className="notice" role="status">
      <span>{saleSizeBlocked
        ? '已打开妙手后台，如已在妙手手动修改并保存草稿，可直接关闭弹窗或重新点击「执行」。'
        : '已打开妙手尺码表模板页，按上方说明创建并保存后，回到本页重新点击「执行」即可。'}</span>
    </div>}
    <footer>
      <button className="text-btn" onClick={() => onClose()}>{opened ? '关闭' : '取消'}</button>
      {configurableSaleSize
        ? <>
            <a className="text-btn template-link" href={miaoshouErpUrl} target="_blank" rel="noopener noreferrer" onClick={() => setOpened(true)}>
              <Icon name="external" size={14} />
              去妙手修改
            </a>
            <button className="sync-btn" disabled={Boolean(mappingError)} onClick={submitSaleSize}>按此规格生成</button>
          </>
        : saleSizeBlocked
          ? <>
              <a className="text-btn template-link" href={miaoshouErpUrl} target="_blank" rel="noopener noreferrer" onClick={() => setOpened(true)}>
                <Icon name="external" size={14} />
                去妙手修改草稿
              </a>
              <button className="sync-btn" onClick={() => onClose('retry')}>已修改，重新检查</button>
            </>
          : needsCreate
            ? <a className="sync-btn" href={templatesUrl} target="_blank" rel="noopener noreferrer" onClick={() => setOpened(true)}>
                <Icon name="external" size={14} />
                去妙手创建模板
              </a>
            : <button className="sync-btn" disabled={index === ''} onClick={() => onClose(choices[index])}>继续执行</button>}
    </footer>
  </dialog>
}
