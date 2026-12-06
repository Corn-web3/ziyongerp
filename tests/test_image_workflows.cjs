const assert = require('node:assert/strict')
const test = require('node:test')
const fs = require('node:fs')
const path = require('node:path')

const node = name => new Function(fs.readFileSync(path.join(__dirname, '../workflows/image_' + name + '.js'), 'utf8') + '\nreturn main')()
const decide = node('decide')
const scene = node('scene')
const extract = node('extract')
const verify = node('verify')
const source = 'https://example.org/original.jpg'
const hosted = 'https://example.org/hosted.png'
const task = {mode: 'auto', source_image: source, auto_edit: true, allow_edit: true, translate_dimensions: true}
const original = {category: 'product', action: 'keep', score: 81, reason: '主体清晰', text: '', regions: [], numbers: []}
const overlay = {category: 'detail', action: 'erase', reason: '顶部有广告', regions: [{text: '四大核心优势', location: '上方'}]}
const dimensions = {category: 'dimensions', action: 'translate', text: '62厘米 60厘米 32厘米', numbers: ['62', '60', '32']}
const clean = {clean: true, remaining: ''}
const inspection = {
  faithful: true, complete: true, differences: [], dimensions_ok: true, source_numbers: [],
  candidate_numbers: [], scene_ok: true, structure_ok: true, structure_check: '底座缺口、支脚和配件数量一致', reason: '已核对',
}

async function check(changes = {}, options = {}, image = hosted) {
  const out = await decide({params: {
    audit: JSON.stringify({...original, ...changes}), mode: JSON.stringify({...task, ...options}), source_image: image,
  }})
  // Ordinary image processing can request a local operation, never a generative editing branch.
  assert.deepEqual(Object.keys(out), ['report'])
  const report = JSON.parse(out.report)
  assert.equal(report.protocol, 2)
  assert.equal(report.edited, false)
  assert.equal(report.kind, 'original')
  return report
}

async function inspect(report, changes = {}, residual = {}) {
  const out = await verify({params: {
    report: JSON.stringify(report),
    inspection: typeof changes === 'string' ? changes : JSON.stringify({...inspection, ...changes}),
    clean_result: typeof residual === 'string' ? residual : JSON.stringify({...clean, ...residual}),
  }})
  return JSON.parse(out.report)
}

test('region-only OCR delegates erasure to the workbench and preserves the source and region', async () => {
  const result = await check(overlay)
  assert.equal(result.status, 'local_edit')
  assert.equal(result.operation, 'erase')
  assert.equal(result.verified, false)
  assert.deepEqual(result.regions, overlay.regions)
  assert.equal(result.url, source)
  const kept = await check()
  assert.equal(kept.status, 'approved')
  assert.equal(kept.verified, true)
  assert.equal(kept.url, source)
  assert.equal((await check({}, {mode: 'edit'})).status, 'review')
})

test('ads, unclear verdicts, audit mode and exhausted budgets cannot trigger editing', async () => {
  assert.equal((await check({...overlay, category: 'ad'})).status, 'rejected')
  assert.equal((await check({action: 'reject', category: 'other'})).status, 'rejected')
  assert.equal((await check({category: 'other'})).status, 'review')
  for (const options of [{mode: 'audit'}, {mode: 'invalid'}, {allow_edit: false}, {auto_edit: false}]) {
    const result = await check(overlay, options)
    assert.equal(result.status, 'review')
    assert.equal(result.operation, undefined)
  }
})

test('missing or malformed OCR and reviewer fields cannot become a verified keep', async () => {
  for (const field of ['category', 'action', 'score', 'reason', 'text', 'regions', 'numbers']) {
    const result = await check({[field]: undefined})
    assert.equal(result.status, 'retry', field)
    assert.equal(result.verified, false, field)
  }
  for (const bad of [{score: null}, {score: 101}, {reason: '  '}, {regions: {}}, {text: []}, {numbers: '62'}])
    assert.equal((await check(bad)).status, 'retry')
  const raw = await decide({params: {audit: '{', mode: JSON.stringify(task), source_image: source}})
  assert.equal(JSON.parse(raw.report).status, 'retry')
})

test('a keep verdict cannot bypass detected marketing in either OCR field', async () => {
  for (const text of ['FREE SHIPPING', 'HOT SALE', '¥19.99', '20% OFF', 'www.shop.example', '包邮']) {
    for (const input of [{text}, {regions: [{text}]}]) {
      const first = await check(input)
      assert.equal(first.status, 'local_edit', text)
      assert.equal(first.operation, 'erase')
      const second = await check({...input, clean: true, complete: true}, {mode: 'candidate'})
      assert.equal(second.status, 'review', text)
      assert.equal(second.verified, false)
    }
  }
})

test('Chinese dimensions request local translation only, while existing cm labels and capacity stay intact', async () => {
  const result = await check({...dimensions, regions: [{text: '62厘米'}, {text: '60厘米'}, {text: '32厘米'}]}, {auto_edit: false})
  assert.equal(result.status, 'local_edit')
  assert.equal(result.operation, 'translate')
  assert.deepEqual(result.numbers, dimensions.numbers)
  assert.equal(result.text, dimensions.text)
  assert.equal((await check(dimensions, {translate_dimensions: false})).status, 'review')
  assert.equal((await check({...dimensions, category: 'detail'})).status, 'review')
  for (const numbers of [[], ['62cm'], ['?'], ['62', null], ['-3']])
    assert.equal((await check({...dimensions, numbers})).status, 'review')
  for (const input of [{category: 'dimensions', numbers: [40, 48, 62]}, {category: 'product', numbers: ['1000', '700']}]) {
    const kept = await check(input)
    assert.equal(kept.status, 'approved')
    assert.deepEqual(kept.numbers, input.numbers.map(String))
    assert.equal(kept.operation, undefined)
  }
})

test('independent candidate audit uses the uploaded pixels and requires clean and complete booleans', async () => {
  const candidate = {clean: true, complete: true, category: 'dimensions', numbers: ['62', '60', '32']}
  const options = {mode: 'candidate', allow_edit: false}
  const result = await check(candidate, options, {image_url: hosted})
  assert.equal(result.url, hosted)
  assert.equal(result.verified, true)
  assert.equal(result.status, 'approved')
  assert.deepEqual(result.numbers, dimensions.numbers)
  for (const bad of [{clean: undefined}, {clean: 'true'}, {clean: false}, {complete: undefined},
    {complete: false}, {complete: 1}, {action: 'erase'}, {text: '62厘米'}, {numbers: []}]) {
    const failed = await check({...candidate, ...bad}, options)
    assert.equal(failed.verified, false)
    assert.equal(failed.status, 'review')
    assert.equal(failed.operation, undefined)
  }
  assert.equal((await check(candidate, options, {url: 'file:///not-a-hosted-image'})).status, 'review')
  const upload = await check({}, {mode: 'upload'}, {url: hosted})
  assert.equal(upload.status, 'uploaded')
  assert.equal(upload.url, hosted)
  assert.equal(upload.verified, false)
})

test('numeric mismatch fails even on a detail shot and a positive review cannot override residual text', async () => {
  const report = {kind: 'edited', category: 'dimensions', numbers: dimensions.numbers, url: hosted}
  const numbers = {source_numbers: dimensions.numbers, candidate_numbers: dimensions.numbers}
  assert.equal((await inspect(report, numbers)).status, 'approved')
  for (const bad of [{candidate_numbers: ['62', '60', '52']}, {source_numbers: ['60', '62', '32']},
    {source_numbers: undefined}, {candidate_numbers: ['62']}, {dimensions_ok: false}, {dimensions_ok: undefined}]) {
    const failed = await inspect(report, {...numbers, ...bad})
    assert.equal(failed.status, 'retry')
    assert.equal(failed.verified, false)
    assert.match(failed.reason, /尺寸/)
  }
  const detail = {...report, category: 'detail', numbers: []}
  const changed = {source_numbers: ['62'], candidate_numbers: ['22']}
  for (const fields of [changed, {...changed, dimensions_ok: false}, {dimensions_ok: false}])
    assert.equal((await inspect(detail, fields)).verified, false)
  for (const residual of [{clean: false}, {remaining: '顶部广告'}, {remaining: undefined}, 'invalid'])
    assert.equal((await inspect(report, numbers, residual)).verified, false)
})

test('only scene mode invokes generation and only a distinct successful plugin result goes to verification', async () => {
  await assert.rejects(scene({params: {mode: JSON.stringify(task), source_image: source}}), /参考图/)
  const request = await scene({params: {mode: JSON.stringify({mode: 'scene', scene_index: 1}), source_image: source}})
  assert.equal(request.route, 'edit')
  assert.match(request.edit_prompt, /只替换背景/)
  assert.match(request.edit_prompt, /缺口/)
  assert.match(request.edit_prompt, /透明容器/)
  const run = (urls, plugin_code = 0, code = 10000) => extract({params: {
    report: request.report, plugin_code, candidate: {code, data: {image_urls: urls}},
  }})
  for (const out of [await run([hosted], 1), await run([hosted], 0, 0), await run([source]),
    await run(['file://test']), await run(undefined)]) {
    assert.equal(out.state, 'empty')
    assert.equal(JSON.parse(out.report).verified, false)
  }
  const out = await run([source, hosted])
  assert.equal(out.state, 'verify')
  assert.equal(out.image, hosted)
  assert.equal(JSON.parse(out.report).url, hosted)
})

test('scenes require explicit structural evidence and manual confirmation even after model approval', async () => {
  const report = {category: 'scene', kind: 'generated', url: hosted}
  const good = await inspect(report)
  assert.equal(good.status, 'approved')
  assert.equal(good.verified, true)
  assert.equal(good.requires_manual, true)
  for (const bad of ['', '{', {scene_ok: false}, {structure_ok: undefined}, {structure_ok: 'true'},
    {structure_ok: false, structure_check: '底座两处缺口被填平'}, {structure_check: '  '},
    {structure_check: undefined}, {faithful: false}, {complete: undefined}, {differences: undefined},
    {differences: ['新增把手']}, {reason: ''}, {dimensions_ok: false}]) {
    const failed = await inspect(report, bad)
    assert.equal(failed.status, 'rejected', JSON.stringify(bad))
    assert.equal(failed.verified, false)
    assert.equal(failed.feedback, failed.reason)
  }
  const missing = await inspect(report, {structure_ok: false, structure_check: '透明水箱丢失'})
  assert.match(missing.reason, /透明水箱丢失/)
  assert.equal((await inspect(report, {}, {remaining: '宣传文字'})).status, 'rejected')
})
