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
const original = {category: 'product', action: 'keep', score: 81, reason: '主体清晰', clean:true,complete:true,unlocated:false,erase_ids:[],print_ids:[]}
const dimensions = {numbers:['62','60','32']}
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
  assert.equal(report.protocol, 3)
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

test('remove every overlay language while protecting the printed text by its local ID', async () => {
  const ocr = ['CAT BUTLER','小字','01','40cm','本体印字'].map((text,i)=>({id:i+1,text}))
  const erase = {action:'erase', erase_ids:[1,2,3,4], print_ids:[5], clean:false}
  const result = await check(erase,{ocr})
  assert.equal(result.status,'local_edit')
  assert.equal(result.operation,'erase')
  assert.deepEqual(result.print_ids,[5])
  assert.deepEqual(result.erase_ids,[1,2,3,4])
  assert.equal((await check({print_ids:[1]},{ocr:[ocr[0]]})).status,'approved')
  assert.equal((await check({...erase,action:'keep',clean:true},{ocr})).status,'local_edit')
  for (const bad of [{erase_ids:[1,2,3]}, {print_ids:[4]}, {erase_ids:['1',2,3,4]}, {print_ids:[6]}])
    assert.equal((await check({...erase,...bad},{ocr})).status,'retry')
  for (const bad of [{allow_edit:false},{auto_edit:false},{mode:'audit'},{mode:'invalid'}])
    assert.equal((await check(erase,{ocr,...bad})).status,'rejected')
})

test('ads, unresolved areas and damaged images are discarded automatically', async () => {
  for (const bad of [{category:'ad'},{category:'other'},{action:'review'},{action:'reject'},{unlocated:true},{complete:false},{clean:false}])
    assert.equal((await check(bad)).status,'rejected')
  for (const k of Object.keys(original))
    assert.equal((await check({[k]:undefined})).status,'retry',k)
  assert.equal((await check({})).status,'approved')
})

test('candidate audit checks the hosted image and never delegates another edit', async () => {
  const options={mode:'candidate'}
  const result=await check({},options,{image_url:hosted})
  assert.equal(result.status,'approved')
  assert.equal(result.url,hosted)
  assert.equal(result.verified,true)
  for (const bad of [{clean:false},{complete:false},{action:'erase'},{unlocated:true},{clean:'true'},{erase_ids:[1]}])
    assert.equal((await check(bad,options)).verified,false)
  assert.equal((await check({},options,{url:'file:///local'})).status,'rejected')
  assert.equal((await check({},{mode:'upload'},{url:hosted})).status,'uploaded')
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

test('scenes require structural evidence and independent text approval', async () => {
  const report = {category: 'scene', kind: 'generated', url: hosted}
  const good = await inspect(report)
  assert.equal(good.status, 'approved')
  assert.equal(good.verified, true)
  assert.equal(good.auto_verified, true)
  assert.equal(good.requires_manual, undefined)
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
