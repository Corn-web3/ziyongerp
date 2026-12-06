// A correction is identified by its template (or legacy pid), independent of click order.
export function preflightRequest(generation, approvals) {
  return { generation_id: generation, approved_attribute_pids: [...approvals].sort() }
}

// A running check and its final report share an ID, but only the final
// product detail includes the repaired size chart and SKU preview.
export function preflightSnapshot(product) {
  const enabled = !!product.preflight_available
  const report = enabled ? product.preflight : null
  return JSON.stringify([product.id, product.generation_id, enabled, report?.preflight_id, report?.status, product.guide])
}

// Build the request from the report being shown, never an ID from a list poll.
export function writebackPlan(generation, approvals, enabled, report, viewedId) {
  if (!enabled) {
    return { payload: approvals.length ? preflightRequest(generation, approvals) : { generation_id: generation } }
  }
  if (!report || report.status === 'running') return {}
  const checked = report.approved_attribute_pids
  if (Array.isArray(checked) && (checked.length !== approvals.length || !approvals.every(pid => checked.includes(pid)))) {
    return { stale: '勾选的属性与上次预检不一致，请按当前选择重新检查。' }
  }
  if (report.status !== 'passed') return {}
  if (!Array.isArray(checked) || typeof report.preflight_id !== 'string' || !report.preflight_id.trim()) {
    return { stale: '上次预检缺少版本或属性记录，请重新检查。' }
  }
  if (viewedId && viewedId !== report.preflight_id) return { replaced: true }
  return { payload: { ...preflightRequest(generation, approvals), preflight_id: report.preflight_id } }
}
