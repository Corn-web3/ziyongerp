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
  const result = { titles: [{ label: '中文标题', value: '示例商品' }] }
  const product = { id: 'example', has_generation: true, result }
  assert.match(render(ResultContent, { product, result }), /aria-label="回传妙手" aria-selected="true"/)
} finally {
  await vite.close()
}
