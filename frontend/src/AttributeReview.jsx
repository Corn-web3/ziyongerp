import React from 'react'

const labels = {
  fill: '可自动补填',
  conflict: '建议纠正',
  keep: '保留原值',
  review: '待复核',
  inactive: '当前不适用',
}

const basisLabels = {
  evidence: '货源文字',
  image: '参数图原文',
  existing: '妙手原值',
  inferred: 'AI 推断',
  fallback: '默认补选',
}

function isEstimate(row) {
  return row.selection_basis === 'inferred' || row.selection_basis === 'fallback'
}

function approvalKey(row) {
  return row.templatePid ? 'template:' + row.templatePid : row.pid
}

function names(values, row) {
  return values.map(value => {
    if (row.valueType === 'TABLE' && value.numberValue != null) {
      return [value.name, value.numberValue + '%'].filter(Boolean).join(' ')
    }
    const text = value.name || String(value.numberValue ?? '')
    return [text, value.valueUnit].filter(Boolean).join(' ')
  }).join('、')
}

export function AttributeWriteback({ rows, approved, onToggle, disabled }) {
  const conflicts = rows.filter(row => row.status === 'conflict')
  const estimates = rows.filter(row => row.status === 'fill' && isEstimate(row))
  return <>
    {estimates.length > 0 && <div className="attribute-estimates">
      <strong>随本次回传补填的推断值和默认值</strong>
      <ul>{estimates.map(row => <li key={approvalKey(row)}>{row.name} · {names(row.selected, row)}（{basisLabels[row.selection_basis]}）</li>)}</ul>
    </div>}
    {conflicts.length > 0 && <fieldset className="attribute-corrections" disabled={disabled}>
      <legend>选择本次要纠正的属性</legend>
      {conflicts.map(row => <label key={approvalKey(row)}>
        <input type="checkbox" checked={approved.includes(approvalKey(row))} onChange={() => onToggle(approvalKey(row))} />
        <span><strong>{row.name}</strong>　{names(row.current, row)} → {names(row.selected, row)}
          {basisLabels[row.selection_basis] && <>（{basisLabels[row.selection_basis]}）</>}</span>
      </label>)}
    </fieldset>}
  </>
}

export default function AttributeReview({ rows, fromDraft = false }) {
  if (!rows) return <p className="result-type-empty">这次生成没有产品属性结果。</p>
  if (!rows.length) return <p className="result-type-empty">当前类目没有需要检查的必填属性。</p>
  const isDraft = row => row.review_origin === 'draft' || (fromDraft && row.review_origin !== 'coze_recheck')
  const rowLabel = row => isDraft(row)
    ? (row.reason ? '待复核' : row.current.length ? '妙手原值' : '待补填')
    : labels[row.status]
  const summary = [...Object.values(labels), '妙手原值', '待补填'].map(label => {
    const count = rows.filter(row => rowLabel(row) === label).length
    return count > 0 ? `${label} ${count} 项` : ''
  }).filter(Boolean).join(' · ')
  return <section className="detail-section attribute-review" aria-label="必填属性">
    <h3>必填属性</h3>
    <p className="attribute-summary">{fromDraft ? '这次生成未保存属性建议，以下展示生成时的妙手原值。' : summary}</p>
    {rows.map(row => <article className="comparison" key={approvalKey(row) + ':' + row.name}>
      <div className="comparison-heading">
        <strong>{row.name}</strong>
        <span className={'verification ' + (['fill', 'keep'].includes(row.status) && !isEstimate(row) ? 'matched' : '')}>
          {rowLabel(row)}
        </span>
      </div>
      {isDraft(row) ? <p>{names(row.current, row) || '未填写'}</p> : <div className="value-pair">
        <div><small>妙手原值</small><p>{names(row.current, row) || '未填写'}</p></div>
        <div><small>建议值{basisLabels[row.selection_basis] && <> · {basisLabels[row.selection_basis]}</>}</small><p>{names(row.selected, row) || '暂无建议'}</p></div>
      </div>}
      {row.review_origin === 'coze_recheck' && <p className="attribute-note">扣子重新识别{row.review_version && ' · ' + row.review_version}</p>}
      {row.evidence && !isEstimate(row) && <p className="attribute-note"><strong>{row.selection_basis === 'image' ? '图中原文' : '商品依据'}</strong>　{row.evidence}
        {row.selection_basis === 'image' && /^https?:\/\//i.test(row.source_url || '') &&
          <a href={row.source_url} target="_blank" rel="noopener noreferrer">查看参数图</a>}
      </p>}
      {row.reason && <p className="attribute-note">{row.reason}</p>}
    </article>)}
  </section>
}
