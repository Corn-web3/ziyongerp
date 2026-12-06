const test = require('node:test')
const assert = require('node:assert/strict')

const passed = { status: 'passed', preflight_id: 'check-1', approved_attribute_pids: ['template:5', '14'] }
const approvals = ['14', 'template:5']

test('a receipt cannot unlock an older chart or a different preflight mode', async () => {
  const { preflightSnapshot } = await import('../frontend/src/preflight.js')
  const detail = { id: 'product', generation_id: 'g', preflight_available: true, preflight: passed }
  const latest = preflightSnapshot(detail)
  for (const change of [
    { preflight: { ...passed, status: 'running' } }, { preflight: { ...passed, preflight_id: 'check-2' } },
    { preflight: null }, { preflight_available: false }, { generation_id: 'new' }, { id: 'another' },
  ]) assert.notEqual(preflightSnapshot({ ...detail, ...change }), latest)
  assert.equal(preflightSnapshot({ ...detail, writeback: { status: 'failed' } }), latest)
  assert.equal(preflightSnapshot({ ...detail, preflight_available: false }),
    preflightSnapshot({ id: detail.id, generation_id: detail.generation_id }))
})

test('the same selected corrections go into preflight and writeback regardless of click order', async () => {
  const { writebackPlan, preflightRequest } = await import('../frontend/src/preflight.js')
  const selected = Object.freeze([...approvals].reverse())
  const preflight = preflightRequest('generation', selected)
  assert.deepEqual(preflight, { generation_id: 'generation', approved_attribute_pids: approvals })
  assert.deepEqual(writebackPlan('generation', approvals, true, passed, 'check-1').payload,
    { ...preflight, preflight_id: 'check-1' })
  assert.deepEqual(preflightRequest('generation', []).approved_attribute_pids, [])
})

test('changed corrections or an incomplete, running, or failed report cannot authorize submission', async () => {
  const { writebackPlan } = await import('../frontend/src/preflight.js')
  for (const report of [null, ...['review', 'failed', 'running'].map(status => ({ ...passed, status })),
    { ...passed, preflight_id: '' }, { ...passed, approved_attribute_pids: undefined }]) {
    assert.equal(writebackPlan('generation', approvals, true, report, 'check-1').payload, undefined)
  }
  for (const selected of [[], ['14'], ['other', '14'], [...approvals, '27']]) {
    const plan = writebackPlan('generation', selected, true, passed, 'check-1')
    assert.equal(plan.payload, undefined)
    assert.match(plan.stale, /重新检查/)
  }
})

test('a second passed check must be reviewed before it replaces the displayed version', async () => {
  const { writebackPlan } = await import('../frontend/src/preflight.js')
  const newer = { ...passed, preflight_id: 'check-2' }
  assert.deepEqual(writebackPlan('generation', approvals, true, newer, 'check-1'), { replaced: true })
  assert.equal(writebackPlan('generation', approvals, true, newer, 'check-2').payload.preflight_id, 'check-2')
})

test('disabled preflight preserves the manual submission format without attaching old patches', async () => {
  const { writebackPlan } = await import('../frontend/src/preflight.js')
  assert.deepEqual(writebackPlan('generation', [], false, passed).payload, { generation_id: 'generation' })
  assert.deepEqual(writebackPlan('generation', approvals, false, passed).payload,
    { generation_id: 'generation', approved_attribute_pids: approvals })
})
