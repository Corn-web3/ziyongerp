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

  const { ImageSettingsProvider, SettingsForm } = await vite.ssrLoadModule('/src/ImageSettings.jsx')
  const { default: ImageManager, SceneReviewDialog } = await vite.ssrLoadModule('/src/ImageManager.jsx')
  const { ImageViewer } = await vite.ssrLoadModule('/src/ResultGallery.jsx')
  const { imageGroups, imageLock, importPayload, moveImage, hasReference, imageFeedback } = await vite.ssrLoadModule('/src/imagePlan.js')
  const smart = { ready: true, settings: {
    mode: 'smart', review_limit: 15, edit_limit: 8, scene_limit: 2, retries: 1, auto_edit: true,
    translate_dimensions: true, generate_scenes: true, filter_ads: true, deduplicate: true,
  } }
  const stable = { ready: false, settings: { ...smart.settings, mode: 'stable' }, reason: '测试用未配置' }
  const settingView = render(SettingsForm, { config: smart })
  assert.match(settingView, /独立图片工作流.*审核原图上限.*AI 场景图上限.*尺寸单位转英文.*保存设置/s)
  assert.match(render(SettingsForm, { config: stable }), /disabled.*测试用未配置/)
  assert.match(render(App, { initialData: { items: [], image_settings: smart } }), /图片设置.*新版/)
  const photo = { id: '1', url: 'https://example.org/1.jpg', status: 'approved', verified: true,
    kind: '去字通过', original: 'https://example.org/base.jpg', category: 'product', score: 88 }
  const cards = [
    photo,
    { ...photo, id: '2', url: 'https://example.org/2.jpg', category: 'scene', generated: true, manual: true, kind: 'AI 场景图' },
    { ...photo, id: '3', status: 'review', kind: '待人工复核', can_approve: true },
    { ...photo, id: '4', status: 'rejected', kind: '已淘汰', reason: '工厂宣传图' },
    { ...photo, id: '5', status: 'pending', kind: '未审核' },
  ]
  const plan = { items: cards, selected: ['1'], stats: { reviewed: 3, edited: 1, generated: 1 } }
  const sample = { id: 'p1', generation_id: 'g1', has_generation: true }
  const gallery = (config, overrides = {}) => render(ImageSettingsProvider, { config,
    children: createElement(ImageManager, { plan, product: sample, ...overrides }, '旧版数据'),
  })
  assert.match(gallery(smart), /上传并审核.*生成场景图.*还缺 4 张.*查看对比/s)
  assert.match(gallery(smart), /设为首图.*备用图片.*加入主图.*待人工复核.*人工确认.*工厂宣传图.*未审核/s)
  assert.match(gallery(smart, { draft: ['2', '1'] }), /保存选图.*AI 场景图.*去字通过/s)
  assert.doesNotMatch(gallery(stable), /仅重新处理图片|上传并审核|重新去字|替换主图/)
  assert.match(gallery(smart, { plan: null }), /仅重新处理图片.*旧版数据/s)
  assert.match(gallery(stable, { plan: null }), /稳定版结果.*旧版数据/s)
  assert.doesNotMatch(gallery(smart, { product: { ...sample, writeback: { status: 'success' } } }), /人工确认|替换主图/)
  assert.equal(imageLock(sample), '')
  assert.ok(imageLock({ ...sample, preflight: { status: 'running' } }))
  assert.ok(imageLock({ ...sample, writeback: { status: 'unknown' } }))
  assert.deepEqual(imageGroups(plan, ['5', '4', '3', '2', '2']).main.map(x => x.id), ['2'])
  assert.deepEqual(moveImage(['1', '2', '3'], 0, 2), ['2', '3', '1'])
  assert.deepEqual(moveImage(['1', '2', '3'], 1, -1), ['1', '2', '3'])
  assert.equal(hasReference(cards), true)
  assert.equal(hasReference([{ ...photo, verified: false }, { ...photo, category: 'detail' }, cards[1]]), false)
  assert.match(imageFeedback(plan, 'approve', '2'), /备用图片/)
  assert.match(imageFeedback(plan, 'review', '4'), /工厂宣传图/)
  const scene = { ...cards[1], manual: false, can_approve: true, status: 'review', kind: '待人工复核' }
  const pendingScene = { items: [photo, scene], selected: ['1'] }
  const pendingView = gallery(smart, { plan: pendingScene })
  assert.match(pendingView, /还缺 4 张.*1 张场景图待核对.*AI 场景图 · 待确认.*对照审核场景图/s)
  assert.doesNotMatch(pendingView, /加入主图|替换主图|已人工核对/)
  assert.match(gallery(smart), /AI 场景图.*已人工核对/s)
  assert.doesNotMatch(gallery(smart, { plan: pendingScene, product: { ...sample, preflight: { status: 'running' } } }), /对照审核场景图/)
  assert.doesNotMatch(gallery(smart, { plan: { ...pendingScene, items: [{ ...scene, verified: false }] } }), /对照审核场景图/)
  assert.deepEqual(imageGroups(pendingScene, ['1', '2']).main.map(x => x.id), ['1'])
  assert.equal(imageGroups({ items: [{ ...cards[1], manual: false }] }, ['2']).main.length, 0)
  assert.match(imageFeedback(pendingScene, 'generate'), /对照参考图/)
  assert.match(imageFeedback({ ...plan, items: [...cards, { ...scene, id: '6' }] }, 'generate', '2'), /对照参考图/)
  assert.match(imageFeedback({ items: [{ ...scene, status: 'rejected' }] }, 'reject', scene.id), /已淘汰这张场景图/)
  const decision = render(SceneReviewDialog, { item: scene })
  assert.match(decision, /参考图.*AI 场景图.*底座.*孔洞.*配件.*checkbox" disabled="".*加入回传主图.*淘汰此图.*disabled="">确认使用/s)
  assert.match(render(SceneReviewDialog, { item: scene, full: true }), /放入备用图片/)
  for (const invalid of [{ verified: false }, { can_approve: false }, { status: 'rejected' }, { url: scene.original },
    { category: 'product' }, { failed_candidate: scene.url }, { original: '' }]) {
    assert.equal(render(SceneReviewDialog, { item: { ...scene, ...invalid } }), '')
  }
  assert.match(render(ResultContent, { product: sample, result: { image_plan: pendingScene, main_images: [photo] } }),
    /还缺 4 张。请前往「图片」核对 1 张待确认的 AI 场景图。/)
  assert.deepEqual(importPayload(null, photo.url), { url: photo.url })
  assert.throws(() => importPayload(null, 'http://example.org/x'))
  assert.throws(() => importPayload(null, 'https://name:password@example.org/x'))
  assert.throws(() => importPayload({ size: 6 * 1024 * 1024, type: 'image/png' }))
  assert.throws(() => importPayload({ size: 123, type: 'image/svg+xml' }))
  const compareView = render(ImageViewer, { entries: [{ url: photo.original, label: '原图' },
    { url: photo.url, label: '去字通过' }], initialIndex: 0, compare: true })
  assert.match(compareView, /图片对比.*原图.*去字通过/s)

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
  assert.match(running, /逐款重新识图.*材积重量.*含妙手原值.*修复后自动复检/)
  const quantity = writeback({ status: 'passed', preflight_id: 'q', approved_attribute_pids: [], patches: [
    { kind: 'quantity', label: 'SKU 双只装 · 售卖件数', value: '2 件', reason: '图中两只与规格一致' },
  ] })
  assert.match(quantity, /SKU 双只装 · 售卖件数.*2 件.*AI 重新识图 · 图中两只与规格一致/s)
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
  const packaging = writeback({ ...valid, package_attempts: [
    { attempt: 1, image_count: 4, accepted: 0, requested: 1, reason: '包装估值仍超限' },
    { attempt: 2, image_count: 6, accepted: 1, requested: 1, reason: '' },
  ], patches: [
    { kind: 'packaging', label: 'SKU 卫衣 · 包装高度', value: '5 cm → 3 cm', source: 'ai', reason: '按折叠后厚度估算' },
  ] })
  assert.match(packaging, /<details open="">.*SKU 卫衣 · 包装高度.*5 cm → 3 cm.*AI 重新估算 · 按折叠后厚度估算/s)
  assert.match(packaging, /包装重估记录（2 轮）.*参考 4 张原图.*包装估值仍超限.*参考 6 张原图.*通过包装校验 1\/1 款/s)
  const issue = 'SKU 生日帽材积重量 108.33 g，须小于毛重 100 g，请核对妙手原值。'
  const review = writeback({ status: 'review', issues: [issue] }, { result: { ...result, sku_submission: { error: issue } } })
  assert.match(review, /预检发现待确认项/)
  assert.equal(review.split(issue).length, 2)
  assert.match(writeback({ status: 'failed', message: '读取草稿失败' }), /读取草稿失败/)
} finally {
  await vite.close()
}
