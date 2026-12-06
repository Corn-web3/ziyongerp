import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'

// Catch render-time errors before Vite replaces the working browser bundle.
const vite = await createServer({
  configFile: false,
  server: { middlewareMode: true, ws: false, watch: null },
})
try {
  const { App } = await vite.ssrLoadModule('/src/main.jsx')
  const { default: ResultContent } = await vite.ssrLoadModule('/src/ResultContent.jsx')
  const render = (component, props) => renderToStaticMarkup(createElement(component, props))
  assert.match(render(App), /商品生成工作台/)
  const items = ['generating', 'queued'].map(run_state => ({
    id: run_state, job_status: 'running', status: 'running', run_state,
  }))
  const list = render(App, { initialData: { items } })
  assert.match(list, /生成中，2 件/)
  assert.match(list, /排队中，?1 件|排队中 1 件/)
  const current = render(App, { initialData: { items: [
    { id: 'new', listed: true, status: 'pending' },
    { id: 'done', listed: true, status: 'completed', has_generation: true },
    { id: 'old', listed: false, title: '已移出的草稿', status: 'completed', has_generation: true, job_status: 'running' },
  ] } })
  for (const label of ['全部商品，2 件', '未生成，1 件', '生成中，0 件', 'AI 已完成，1 件']) {
    assert.ok(current.includes(label), label)
  }
  assert.doesNotMatch(current, /已移出的草稿|历史商品/)

  const { default: ResultsPage } = await vite.ssrLoadModule('/src/ResultsPage.jsx')
  const { default: MissingTemplates } = await vite.ssrLoadModule('/src/MissingTemplates.jsx')
  const products = Array.from({ length: 12 }, (_, i) => ({
    id: String(i + 1), title: '分页商品' + (i + 1), status: 'completed', has_generation: true,
  }))
  const firstPage = render(App, { initialData: { items: products } })
  assert.match(firstPage, /全部商品，12 件/)
  assert.match(firstPage, /<nav\b.*aria-label="上一页".*aria-label="第 2 页".*aria-label="下一页".*<\/nav>.*<table/s)
  assert.match(firstPage, /aria-current="page"[^>]*>1</)
  assert.match(firstPage, /分页商品10/)
  assert.doesNotMatch(firstPage, /分页商品11/)
  const results = render(ResultsPage, { items: products, productId: '12', pendingActions: {}, rowErrors: {} })
  assert.match(results, /aria-current="page"[^>]*>2</)
  assert.match(results, /分页商品11.*aria-pressed="true".*分页商品12/s)
  assert.doesNotMatch(results, /分页商品10/)
  const categories = products.map(p => ({ cid: p.id, category_name: '分页类目' + p.id, products: [p] }))
  const missing = render(MissingTemplates, { audit: { status: 'done', items: categories } })
  assert.match(missing, /12 个类目.*aria-label="第 2 页".*分页类目10/s)
  assert.doesNotMatch(missing, /分页类目11/)

  const result = { titles: [{ label: '中文标题', value: '示例商品' }] }
  const product = { id: 'example', has_generation: true, result }
  assert.match(render(ResultContent, { product, result }), /aria-label="回传妙手" aria-selected="true"/)
  const writeback = (preflight, extra = {}) => render(ResultContent, {
    product: { ...product, generation_id: 'g1', preflight_available: true, preflight, ...extra }, result,
  })
  assert.match(writeback(null), /开始预检/)
  assert.doesNotMatch(writeback(null, { preflight_available: false }), /开始预检/)
  assert.doesNotMatch(writeback(null, { writeback: { status: 'success' } }), /开始预检/)
  const running = writeback({ status: 'running' })
  assert.match(running, /正在预检并尝试修复/)
  assert.match(running, /材积重量.*只重估 AI 填写的数据，保留妙手原值/)
  assert.match(running, /aria-busy="true" disabled="">预检中…/)
  assert.doesNotMatch(running, /开始预检|重新检查/)
  const valid = { status: 'passed', preflight_id: 'id1', approved_attribute_pids: [] }
  assert.match(writeback({ status: 'passed' }), /上次预检缺少版本或属性记录/)
  const changed = writeback({ ...valid, approved_attribute_pids: ['template:5'] })
  assert.match(changed, /勾选的属性与上次预检不一致/)
  assert.doesNotMatch(changed, /回传预检通过/)
  assert.match(changed, /重新检查/)
  const passed = writeback({ ...valid, rounds: 2, patches: [
    { label: 'SKU 三件套 · 是否独立包装', value: '否', source: 'default', reason: '未说明分装' },
  ] })
  for (const label of ['回传预检通过', '2 轮检查', '查看修复记录（1 项）', 'SKU 三件套 · 是否独立包装', '默认值 · 未说明分装', '重新检查']) {
    assert.ok(passed.includes(label), label)
  }
  const packaging = writeback({ ...valid, patches: [
    { kind: 'packaging', label: 'SKU 卫衣 · 包装高度', value: '5 cm → 3 cm', source: 'ai', reason: '按折叠后厚度估算' },
  ] })
  assert.match(packaging, /<details open="">.*SKU 卫衣 · 包装高度.*5 cm → 3 cm.*AI 重新估算 · 按折叠后厚度估算/s)
  const issue = 'SKU 生日帽材积重量 108.33 g，须小于毛重 100 g，请核对妙手原值。'
  const review = writeback({ status: 'review', issues: [issue] }, { result: { ...result, sku_submission: { error: issue } } })
  assert.match(review, /预检发现待确认项/)
  assert.equal(review.split(issue).length, 2)
  assert.match(writeback({ status: 'failed', message: '读取草稿失败' }), /读取草稿失败/)
} finally {
  await vite.close()
}
