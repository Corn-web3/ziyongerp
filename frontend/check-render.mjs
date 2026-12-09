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
  const list = render(App, { initialData: { items, mode: "live" } })
  const stopButton = markup => markup.match(/<button[^>]*class="sync-btn stop-all-btn"[^>]*>.*?<\/button>/s)?.[0]
  assert.match(stopButton(list), /停止本工作台的扣子任务并清空排队.*全部停止/s)
  assert.doesNotMatch(stopButton(list), /disabled/)
  assert.match(stopButton(render(App, { initialData: { items, coze_active: 0 } })), /disabled/)
  assert.doesNotMatch(stopButton(render(App, { initialData: { items: [], coze_active: 1 } })), /disabled/)
  const { stopAllCoze } = await vite.ssrLoadModule('/src/api.js')
  const originalFetch = globalThis.fetch
  try {
    const requests = []
    const receipt = { stopped: 3, queued: 2, unconfirmed: 1, message: '本地已停止 3 项。1 项扣子运行结果待确认。' }
    globalThis.fetch = async (url, opts) => {
      requests.push([url, opts.method, opts.body])
      return { ok: true, json: async () => receipt }
    }
    assert.deepEqual(await stopAllCoze(), receipt)
    assert.deepEqual(requests, [['/api/coze/stop-all', 'POST', '{}']])
    globalThis.fetch = async () => ({ ok: false, status: 404, json: async () => ({}) })
    await assert.rejects(stopAllCoze, /重启工作台/)
    globalThis.fetch = async () => ({ ok: true, json: async () => ({ stopped: 1 }) })
    await assert.rejects(stopAllCoze, /停止结果不完整/)
    globalThis.fetch = async () => { throw new TypeError('connection closed') }
    await assert.rejects(stopAllCoze, /未收到停止结果/)
  } finally {
    globalThis.fetch = originalFetch
  }
  assert.match(list, /生成中，2 件/)
  assert.match(list, /排队中，?1 件|排队中 1 件/)
  assert.match(list, /未生成，0 件/)
  assert.match(list, /AI 已完成，0 件/)
  assert.match(list, /全部商品，2 件/)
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
  const wbProducts = [
    { id: 'w1', draft_id: '1001', title: '已回传猫窝', status: 'completed', has_generation: true, writeback_status: 'success', preflight_status: 'passed' },
    { id: 'w2', draft_id: '1002', title: '未回传猫碗', status: 'completed', has_generation: true, writeback_status: '', preflight_status: 'passed' },
    { id: 'w3', draft_id: '1003', title: '失败待重传猫包', status: 'completed', has_generation: true, writeback_status: 'failed', preflight_status: 'passed' },
  ]
  const wbAll = render(ResultsPage, { items: wbProducts, pendingActions: {}, rowErrors: {} })
  assert.match(wbAll, /按回传妙手状态筛选.*全部<span>3<\/span>.*未回传<span>2<\/span>.*已回传妙手<span>1<\/span>/s)
  assert.match(wbAll, /已回传猫窝.*已回传妙手.*未回传猫碗.*预检通过.*失败待重传猫包.*回传失败/s)
  const wbPending = render(ResultsPage, { items: wbProducts, initialWritebackFilter: 'pending', pendingActions: {}, rowErrors: {} })
  assert.match(wbPending, /未回传商品<\/h2><span>2 件.*未回传猫碗.*失败待重传猫包/s)
  assert.doesNotMatch(wbPending, /已回传猫窝/)
  const wbDone = render(ResultsPage, { items: wbProducts, initialWritebackFilter: 'written', pendingActions: {}, rowErrors: {} })
  assert.match(wbDone, /已回传妙手<\/h2><span>1 件.*已回传猫窝/s)
  assert.doesNotMatch(wbDone, /未回传猫碗|失败待重传猫包/)
  const wbEmptyDone = render(ResultsPage, { items: [wbProducts[1]], initialWritebackFilter: 'written', pendingActions: {}, rowErrors: {} })
  assert.match(wbEmptyDone, /还没有已回传妙手的商品.*查看全部已完成商品/s)
  // Three of the 47 successful drafts are rerunning, including one still queued.
  const collection = Array.from({ length: 62 }, (_, i) => ({
    id: String(i), title: '草稿' + i, status: i < 15 ? 'pending' : 'completed', has_generation: i >= 15,
    ...(i >= 59 && { job_status: 'running', run_state: i === 61 ? 'queued' : 'generating' }),
  }))
  const renderCollection = search => {
    globalThis.location = { search }
    try { return render(App, { initialData: { items: collection } }) }
    finally { delete globalThis.location }
  }
  const all = renderCollection('?tab=missing')
  for (const search of ['', '?status=running', '?status=queued', '?status=pending', '?status=completed']) {
    assert.match(stopButton(renderCollection(search)), /全部停止/)
  }
  assert.equal(all.match(/role="tab"/g).length, 4)
  assert.doesNotMatch(all, /缺少模板|检查缺项|tab-missing/)
  assert.match(all, /aria-labelledby="tab-all".*商品列表<\/h2><span>62 件/s)
  for (const label of ['未生成，15 件', '生成中，3 件（生成中 2 件，排队中 1 件）', 'AI 已完成，47 件', '全部商品，62 件']) {
    assert.ok(all.includes(label), label)
  }
  assert.match(renderCollection('?status=pending'), /商品列表<\/h2><span>15 件/)
  assert.match(renderCollection('?status=running'), /商品列表<\/h2><span>3 件.*草稿59.*草稿60.*草稿61/s)
  assert.match(renderCollection('?status=queued'), /商品列表<\/h2><span>1 件.*草稿61/s)
  assert.match(renderCollection('?status=completed'), /已完成商品<\/h2><span>47 件/)

  const { default: TemplatePrompt, submitGeneration } = await vite.ssrLoadModule('/src/TemplatePrompt.jsx')
  const prompt = { product: collection[0], template: { cid: '3', category_name: '宠物窝' }, missing: true }
  assert.match(render(TemplatePrompt, { prompt }), /缺少必填尺码表模板.*宠物窝.*去妙手创建模板/s)
  const incompatiblePrompt = {
    product: collection[0],
    template: {
      cid: '1707', category_name: '狗普通胸背带、牵引带',
      category_path: '宠物用品 > 狗普通胸背带、牵引带',
      reason: '妙手模板与当前尺码表不兼容：该测量列单位尚无法换算：适合重量 lbs',
      recommended_columns: ['胸围全围(cm)', '颈围(cm)'],
      compatible_columns: ['长度(cm)', '胸围全围(cm)', '颈围(cm)'],
      incompatible_columns: ['适合重量(lbs)'],
      existing_templates: ['狗背带'],
    },
    missing: false, incompatible: true,
  }
  const incompatibleMarkup = render(TemplatePrompt, { prompt: incompatiblePrompt })
  assert.match(incompatibleMarkup,
    /当前没有兼容的尺码模板.*宠物用品 &gt; 狗普通胸背带、牵引带.*适合重量 lbs.*已有：狗背带.*推荐直接勾选.*胸围全围\(cm\)、颈围\(cm\).*请勿勾选.*适合重量\(lbs\).*只保留.*one-size.*href="https:\/\/erp\.91miaoshou\.com\/pddkj\/move_collect\/template_management\/sizeChart"[^>]*target="_blank"[^>]*>.*去妙手创建模板/s)
  const prevFetch = globalThis.fetch
  try {
    let asked = null
    globalThis.fetch = async () => ({
      ok: false, status: 409,
      json: async () => ({
        error: '当前没有兼容的尺码模板，尚未开始生成。',
        code: 'size_template_incompatible',
        template: incompatiblePrompt.template,
      }),
    })
    const submitted = await submitGeneration(collection[0], 'run', async req => { asked = req })
    assert.equal(submitted, false)
    assert.equal(asked?.incompatible, true)
    assert.equal(asked?.missing, false)
    assert.equal(asked?.template?.cid, '1707')

    const saleBlockedTemplate = {
      cid: '3500', category_name: '宠物项圈', category_path: '宠物用品 > 宠物项圈',
      axis_name: '尺码', kind: 'embedded_sizes',
      embedded_sizes: ['18cm', '23cm'],
      existing_variants: ['蓝色 18cm', '蓝色 23cm'],
      allowed_options: ['S', 'M', 'L'],
      can_configure: true, choose_max: 10, color_axis_name: '颜色', editable_color: true,
      allowed_size_options: [{ vid: 1, name: 'S' }, { vid: 2, name: 'M' }, { vid: 3, name: 'L' }],
      sku_rows: [
        { sku_key: ';a;', original_name: '蓝色 18cm', price: 12, suggested_color: '蓝色', suggested_size_vid: 1 },
        { sku_key: ';b;', original_name: '蓝色 23cm', price: 15, suggested_color: '蓝色', suggested_size_vid: 2 },
      ],
      reason: '无法全自动唯一拆分。请在弹窗中确认各 SKU 对应的尺码后直接生成。',
    }
    const saleMarkup = render(TemplatePrompt, {
      prompt: { product: { ...collection[0], draft_id: '3586732358' }, template: saleBlockedTemplate, saleSizeBlocked: true },
    })
    assert.match(saleMarkup,
      /确认必填规格【尺码】映射.*3586732358.*批量设为同一【尺码】.*蓝色 18cm.*按此规格生成/s)
    const fallbackMarkup = render(TemplatePrompt, {
      prompt: { product: { ...collection[0], draft_id: '3586732358' }, template: { ...saleBlockedTemplate, can_configure: false }, saleSizeBlocked: true },
    })
    assert.match(fallbackMarkup, /需先在妙手调整必填规格【尺码】.*去妙手修改草稿.*已修改，重新检查/s)
    let calls = 0
    let secondBody = null
    globalThis.fetch = async (url, init) => {
      calls += 1
      if (calls === 1) {
        return {
          ok: false, status: 409,
          json: async () => ({ error: saleBlockedTemplate.reason, code: 'sale_size_blocked', template: saleBlockedTemplate }),
        }
      }
      secondBody = JSON.parse(init?.body || '{}')
      return { ok: true, status: 202, json: async () => ({ job_status: 'running' }) }
    }
    let saleAsked = null
    const submittedChoice = {
      cid: '3500', axis_name: '尺码',
      rows: [{ sku_key: ';a;', size_vid: 1, color: '蓝色' }, { sku_key: ';b;', size_vid: 2, color: '蓝色' }],
    }
    const retried = await submitGeneration(collection[0], 'run', async req => {
      saleAsked = req
      return { sale_size_choice: submittedChoice }
    })
    assert.equal(retried, true)
    assert.equal(calls, 2)
    assert.equal(saleAsked?.saleSizeBlocked, true)
    assert.deepEqual(secondBody?.sale_size_choice, submittedChoice)
  } finally {
    globalThis.fetch = prevFetch
  }

  const { ImageSettingsProvider, SettingsForm } = await vite.ssrLoadModule('/src/ImageSettings.jsx')
  const { default: ImageManager } = await vite.ssrLoadModule('/src/ImageManager.jsx')
  const { ImageViewer } = await vite.ssrLoadModule('/src/ResultGallery.jsx')
  const { canAdopt, imageGroups, imageLock, importPayload, moveImage, hasReference, imageFeedback } = await vite.ssrLoadModule('/src/imagePlan.js')
  const smart = { ready: true, settings: {
    mode: 'smart', review_limit: 15, edit_limit: 8, scene_limit: 2, retries: 1, auto_edit: true,
    translate_dimensions: true, generate_scenes: true, filter_ads: true, deduplicate: true,
  } }
  const unready = { ready: false, settings: { ...smart.settings }, reason: '测试用未配置' }
  const settingView = render(SettingsForm, { config: smart })
  assert.match(settingView, /自动去中文与选图预算.*筛选原图上限.*AI 去中文上限.*AI 场景图上限.*自动去中文选图流程.*保存设置/s)
  assert.doesNotMatch(settingView, /工作流版本|稳定版|待复核|尺寸单位转英文|逐张确认|直接淘汰广告图/)
  assert.match(render(SettingsForm, { config: unready }), /测试用未配置.*disabled/s)
  const settingsBtn = render(App, { initialData: { items: [], image_settings: smart } })
  assert.match(settingsBtn, /图片设置/)
  assert.doesNotMatch(settingsBtn, /稳定版/)
  const photo = { id: '1', url: 'https://example.org/1.jpg', status: 'approved', verified: true,
    kind: '去字通过', original: 'https://example.org/base.jpg', category: 'product', score: 88 }
  const cards = [
    photo,
    { ...photo, id: '2', url: 'https://example.org/2.jpg', category: 'scene', generated: true, auto_verified: true, kind: 'AI 场景图' },
    { ...photo, id: '3', status: 'review', kind: '待人工复核', can_approve: true, reason: '文字边界不清，需人工复核。' },
    { ...photo, id: '4', status: 'rejected', kind: '已淘汰', reason: '工厂宣传图' },
    { ...photo, id: '5', status: 'pending', kind: '未审核' },
  ]
  const plan = { items: cards, selected: ['1'], stats: { reviewed: 3, edited: 1, generated: 1 } }
  const sample = { id: 'p1', generation_id: 'g1', has_generation: true }
  const gallery = (config, overrides = {}) => render(ImageSettingsProvider, { config,
    children: createElement(ImageManager, { plan, product: sample, ...overrides }, '旧版数据'),
  })
  assert.match(gallery(smart), /添加图片链接.*生成场景图.*还缺 4 张.*查看对比/s)
  assert.match(gallery(smart), /设为首图.*备用图片.*加入主图.*未采用.*直接加入主图.*文字边界不清.*工厂宣传图.*未处理.*直接加入主图/s)
  assert.doesNotMatch(gallery(smart), /人工复核|待复核|人工确认|对照审核场景图/)
  assert.match(gallery(smart), /AI 去中文/)
  assert.match(gallery(smart, { draft: ['2', '1'] }), /保存选图.*AI 场景图.*去字通过/s)
  assert.doesNotMatch(gallery(unready), /仅重新处理图片|添加图片链接|AI 去中文|替换主图|直接加入主图/)
  // Full 5/5 main selection hides direct-add buttons on rejected/pending cards.
  const fiveCards = [
    ...Array.from({ length: 5 }, (_, i) => ({ ...photo, id: String(i + 1), url: `https://example.org/m${i}.jpg` })),
    { ...photo, id: '6', status: 'rejected', kind: '已淘汰', reason: '残留水印' },
    { ...photo, id: '7', status: 'pending', kind: '未审核' },
  ]
  const fullPlan = { items: fiveCards, selected: ['1', '2', '3', '4', '5'], stats: { reviewed: 6 } }
  assert.doesNotMatch(gallery(smart, { plan: fullPlan }), /直接加入主图/)
  // Manually adopted card renders in main gallery without fake score and passes imageGroups.
  const adoptedCard = {
    id: '8', url: 'https://example.org/orig8.jpg', original: 'https://example.org/orig8.jpg',
    status: 'approved', verified: true, kind: '直接选用', category: 'detail',
    score: 0, automatic: false, manual_adopted: true, reason: '已手动直接加入主图。',
  }
  assert.equal(imageGroups({ items: [adoptedCard] }, ['8']).main.length, 1)
  assert.equal(imageGroups({ items: [{ ...adoptedCard, manual_adopted: false }] }, ['8']).main.length, 0)
  assert.equal(canAdopt({ id: 'r1', status: 'rejected', original: 'https://example.org/o.jpg', generated: false }), true)
  assert.equal(canAdopt({ id: 'r2', status: 'pending', original: 'https://example.org/o.jpg', generated: false }), true)
  assert.equal(canAdopt({ id: 'r3', status: 'rejected', original: 'https://example.org/o.jpg', generated: true, failed_candidate: 'https://example.org/s.jpg' }), true)
  assert.equal(canAdopt({ id: 'r4', status: 'rejected', original: 'https://example.org/o.jpg', generated: true }), false)
  assert.match(imageFeedback({ items: [photo, adoptedCard], selected: ['1', '8'] }, 'adopt', '8'), /直接选用，当前为第 2 张主图/)
  const adoptedMarkup = gallery(smart, { plan: { items: [adoptedCard], selected: ['8'] } })
  assert.match(adoptedMarkup, /直接选用/)
  assert.doesNotMatch(adoptedMarkup, /0 分/)
  assert.match(gallery(smart, { plan: null }), /仅重新处理图片.*旧版数据/s)
  assert.match(gallery(unready, { plan: null }), /历史原图结果.*测试用未配置.*旧版数据/s)
  assert.doesNotMatch(gallery(smart, { product: { ...sample, writeback: { status: 'success' } } }), /人工确认|替换主图/)
  assert.equal(imageLock(sample), '')
  assert.ok(imageLock({ ...sample, preflight: { status: 'running' } }))
  assert.ok(imageLock({ ...sample, writeback: { status: 'unknown' } }))
  assert.deepEqual(imageGroups(plan, ['5', '4', '3', '2', '2']).main.map(x => x.id), ['2'])
  assert.deepEqual(moveImage(['1', '2', '3'], 0, 2), ['2', '3', '1'])
  assert.deepEqual(moveImage(['1', '2', '3'], 1, -1), ['1', '2', '3'])
  assert.equal(hasReference(cards), true)
  assert.equal(hasReference([{ ...photo, verified: false }, { ...photo, category: 'detail' }, cards[1]]), false)
  assert.match(imageFeedback(plan, 'generate', '2'), /备用图片/)
  assert.match(imageFeedback(plan, 'review', '4'), /工厂宣传图/)
  const scene = { ...cards[1], auto_verified: false, can_approve: true, status: 'review', kind: '待人工复核' }
  const pendingScene = { items: [photo, scene], selected: ['1'] }
  const pendingView = gallery(smart, { plan: pendingScene })
  assert.match(pendingView, /还缺 4 张.*未通过检查的图片已自动跳过.*未采用.*旧场景图/s)
  assert.doesNotMatch(pendingView, /加入主图|替换主图|人工核对|人工复核|对照审核场景图|待确认/)
  assert.deepEqual(imageGroups(pendingScene, ['1', '2']).main.map(x => x.id), ['1'])
  assert.equal(imageGroups({ items: [cards[1]] }, ['2']).main.length, 1)
  for (const invalid of [{ verified: false }, { auto_verified: false }, { manual: true }, { category: 'product' }]) {
    assert.equal(imageGroups({ items: [{ ...cards[1], ...invalid }] }, ['2']).main.length, 0)
  }
  for (const legacy of [{ category: 'dimensions' }, { kind: '尺寸已处理' }, { manual: true }, { kind: '人工确认' }]) {
    const past = { ...photo, ...legacy }
    assert.equal(imageGroups({ items: [past] }, ['1']).main.length, 0)
    assert.equal(hasReference([past]), false)
  }
  assert.match(imageFeedback(pendingScene, 'generate'), /已跳过/)
  assert.match(imageFeedback({ ...plan, selected: ['1', '2'] }, 'generate', '2'), /第 2 张主图/)
  const shortView = render(ResultContent, { product: sample, result: { image_plan: pendingScene, main_images: [photo] } })
  assert.match(shortView, /还缺 4 张。/)
  assert.doesNotMatch(shortView, /待确认的 AI 场景图|逐张审核/)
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
  assert.match(running, /逐款重新识图.*包装尺寸和毛重.*修复后自动复检/)
  assert.doesNotMatch(running, /材积重|体积重/)
  const quantity = writeback({ status: 'passed', preflight_id: 'q', approved_attribute_pids: [], patches: [
    { kind: 'quantity', label: 'SKU 双只装 · 售卖件数', value: '2 件', reason: '图中两只与规格一致' },
  ] })
  assert.match(quantity, /SKU 双只装 · 售卖件数.*2 件.*AI 重新识图 · 图中两只与规格一致/s)
  assert.match(running, /aria-busy="true" disabled="">预检中…/)
  assert.doesNotMatch(running, /开始预检|重新检查/)
  const valid = { status: 'passed', preflight_id: 'id1', approved_attribute_pids: [] }
  const { GuideForm, guidePayload } = await vite.ssrLoadModule('/src/GuideSettings.jsx')
  const { preflightSnapshot } = await vite.ssrLoadModule('/src/preflight.js')
  const guide = { shop_id: '19148391', cid: '12407', category: '床头柜', enforced: true, required: true,
    marked: false, override: false, name: '', url: '', missing: true, source: 'missing' }
  const settings = { categories: [guide, { ...guide, shop_id: '2', category: '另一店铺的类目' }] }
  assert.match(list, /说明书设置/)
  const guideSettings = render(GuideForm, { settings })
  assert.match(guideSettings, /床头柜（12407） · 必填 · 未配置.*添加其他类目.*标记为必填.*妙手已确认.*PDF 链接.*说明书文件名.*保存设置/s)
  assert.doesNotMatch(guideSettings, /另一店铺的类目/)
  assert.match(render(GuideForm, { settings: { categories: [] } }), /手动填写店铺 ID.*末级类目 ID.*类目名称/s)
  const binding = { ...guide, name: '本店说明书.PDF', url: 'https://example.org/files/guide.pdf?key=123', override: true }
  assert.match(render(GuideForm, { settings: { categories: [binding] }, current: { ...guide,
    draft_name: '原说明书.pdf', draft_url: 'https://example.org/draft.pdf' } }), /本店说明书.PDF.*使用草稿说明书 · 原说明书.pdf.*清除设置/s)
  assert.deepEqual(guidePayload(binding), { shop_id: guide.shop_id, cid: guide.cid, category: guide.category,
    name: binding.name, url: binding.url, marked: false, override: true })
  assert.equal(guidePayload({ ...guide, marked: true, override: true }).override, false)
  for (const url of ['', 'https://example.org/a.exe', 'http://example.org/a.pdf', 'https://user:secret@example.org/a.pdf']) {
    assert.throws(() => guidePayload({ ...binding, url }))
  }
  assert.throws(() => guidePayload({ ...binding, name: '文档.txt' }))
  const guideMissing = writeback(valid, { guide })
  assert.match(guideMissing, /重新检查.*说明书 · 必填.*床头柜（12407）.*配置类目说明书.*缺少必填说明书/s)
  assert.doesNotMatch(guideMissing, /回传预检通过/)
  assert.match(writeback(null, { guide: { ...guide, required: null, missing: false } }), /是否必填待确认/)
  assert.match(writeback(valid, { guide: { ...guide, required: false, source: 'draft', file_name: '旧.pdf', missing: false } }),
    /说明书 · 非必填.*沿用妙手草稿的说明书 · 旧.pdf/s)
  const chosen = { ...binding, source: 'configured', file_name: binding.name, missing: false }
  assert.match(writeback(valid, { guide: chosen }), /覆盖草稿已有说明书 · 本店说明书.PDF/)
  assert.notEqual(preflightSnapshot({ guide }), preflightSnapshot({ guide: chosen }))
  assert.match(writeback({ status: 'passed' }), /上次预检缺少版本或属性记录/)
  const changed = writeback({ ...valid, approved_attribute_pids: ['template:5'] })
  assert.match(changed, /属性纠正项与上次预检不一致/)
  assert.doesNotMatch(changed, /回传预检通过/)
  assert.match(changed, /重新检查/)
  const conflictResult = { ...result, attribute_review: [
    { pid: '614', templatePid: '937168', name: '目标物种', status: 'conflict', selection_basis: 'evidence',
      current: [{ vid: 16765, name: '马' }], selected: [{ vid: 16776, name: '猫' }] },
  ] }
  const autoCorrected = render(ResultContent, {
    product: { ...product, generation_id: 'g1', preflight_available: true,
      preflight: { ...valid, approved_attribute_pids: ['template:937168'] }, result: conflictResult },
    result: conflictResult,
  })
  assert.match(autoCorrected, /回传预检通过.*随本次回传自动纠正的属性.*目标物种.*马 → 猫（货源文字）/s)
  assert.doesNotMatch(autoCorrected, /选择本次要纠正的属性|type="checkbox"/)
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
    { kind: 'packaging', label: 'SKU 定制尺寸 · 包装', value: '毛重 216000 → 99999 g', source: 'rule', reason: '包装毛重 216000 g 超出妙手允许范围 2–99999 g，已自动收敛至 99999 g' },
  ] })
  assert.match(packaging, /<details open="">.*SKU 卫衣 · 包装高度.*5 cm → 3 cm.*AI 重新估算 · 按折叠后厚度估算.*SKU 定制尺寸 · 包装.*毛重 216000 → 99999 g.*规则收敛 · 包装毛重 216000 g 超出妙手允许范围 2–99999 g，已自动收敛至 99999 g/s)
  assert.match(packaging, /包装重估记录（2 轮）.*参考 4 张原图.*包装估值仍超限.*参考 6 张原图.*通过包装校验 1\/1 款/s)
  const oldShortage = '图片预检未通过，当前选中 3 张合格主图，还缺 2 张。请逐张审核或补充图片。'
  const shortage = writeback({ status: 'review', message: oldShortage, issues: [oldShortage] })
  assert.match(shortage, /图片预检未通过.*还缺 2 张/s)
  assert.doesNotMatch(shortage, /逐张审核|预检发现待确认项/)
  const issue = 'SKU 生日帽包装毛重 1 g 超出妙手允许范围 2–99999 g，请核实。'
  const review = writeback({ status: 'review', issues: [issue] }, { result: { ...result, sku_submission: { error: issue } } })
  assert.match(review, /预检发现待确认项/)
  assert.equal(review.split(issue).length, 2)
  assert.match(writeback({ status: 'failed', message: '读取草稿失败' }), /读取草稿失败/)

  const miaoshouConfig = {
    active_id: 'a1', configured: true, scope: 'scope-1', can_switch: true, busy_reason: '',
    accounts: [
      { id: 'a1', name: '一号宠物店', app_key_masked: 'ms11••••9999', has_secret: true, sub_account_id: '',
        scope: 'scope-1', active: true, stats: { total: 61, completed: 61, running: 0, pending: 0, shops: ['店铺 19148391'], synced_at: '2026-12-07T03:41:00+00:00' } },
      { id: 'a2', name: '二号家居店', app_key_masked: 'ms22••••8888', has_secret: true, sub_account_id: '108',
        scope: 'scope-2', active: false, stats: { total: 12, completed: 3, running: 0, pending: 9, shops: ['店铺 22001'], synced_at: null } },
    ],
  }
  const withSidebar = render(App, { initialData: { items: [], mode: 'live', miaoshou: miaoshouConfig } })
  assert.match(withSidebar, /class="workspace-shell".*妙手账号.*2 个.*一号宠物店.*当前使用.*ms11••••9999.*店铺 19148391.*二号家居店.*切换.*子账号 108.*店铺 22001.*独立隔离存储/s)
  assert.match(withSidebar, /妙手实盘 · 一号宠物店/)
  const emptyAccounts = render(App, { initialData: { items: [], mode: 'live', miaoshou: { active_id: null, configured: false, scope: '', can_switch: true, busy_reason: '', accounts: [] } } })
  assert.match(emptyAccounts, /配置新的妙手账号.*妙手 AppKey（API）.*妙手 AppSecret（Token \/ 密钥）.*测试连接.*请先配置妙手账号/s)
  const demoView = render(App, { initialData: { items: [], mode: 'demo', miaoshou: miaoshouConfig } })
  assert.doesNotMatch(demoView, /class="account-sidebar"/)
} finally {
  await vite.close()
}
