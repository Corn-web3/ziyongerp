const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

function nodeMain(file) {
  const body = fs.readFileSync(path.join(__dirname, '../workflows/' + file + '.js'), 'utf8');
  return new Function(body + '\nreturn main;')();
}
const gather = nodeMain('size_chart_sources');
const merge = nodeMain('size_chart_merge');

function input(notes = '') {
  return {detail: {title: '宠物衣', skuMap: {';red;s;': {length: 20, width: 10, height: 8}, ';blue;s;': {}},
      saleAttributes: [{name: '尺码', values: [{skuKey: 's', name: 'S'}]}]},
    source: {notes}, rules: {sizeChartTemplate: {status: 'selected', name: '犬衣', sizeTemplateId: '5', sizeTemplateSource: 'erp',
      columns: [{id:123, name: '胸围全围', unit: 'cm', necessary: true, isRange: false}]}}};
}
const read = (p) => gather({params: {input: JSON.stringify(p)}});
const result = async (o) => {
  const r = await merge({params: o});
  return {report: JSON.parse(r.size_chart), tasks: r.image_tasks};
};
const observation = (v = {}) => ({path:'source.notes', size:'S',field:'胸围',value:'30',unit:'cm',scope:'商品',quote:'S 胸围 30 cm', ...v});

test('deduplicates and ranks explicit, hinted and late detail images across all source channels', async () => {
  const p = input('<p>介绍</p>');
  p.source.notes += Array.from({length:22}, (_,i) => '<img src="https://img.example/' + i + '.jpg">').join('');
  p.source.notes += '<img data-src="//img.example/guide.jpg?k=1&amp;b=2" alt="尺码表">';
  p.source.sizeChart = 'https://img.example/official.png';
  p.detail.goodsLayerDecorationReqs = [{type:'image',content:{imgUrl:'https://img.example/21.jpg'}}];
  p.detail.skuMap[';red;s;'].imgUrl = 'https://img.example/sku.png';
  const output = await read(p);
  const tasks = output.image_tasks.map(JSON.parse);
  assert.equal(tasks.length, 25);
  assert.equal(tasks[0].path, 'source.sizeChart');
  assert.equal(tasks[1].url, 'https://img.example/guide.jpg?k=1&b=2');
  assert.ok(tasks.some(t => t.url.endsWith('/21.jpg')));
  assert.ok(tasks.some(t => t.url.endsWith('/sku.png')));
  assert.equal(output.text_route, 'skip');
  assert.ok(!output.context.includes('"length":20'));
});
test('complete measured text covers same size in two colours, omitting expensive image reads', async () => {
  const p = input('<p>成衣 S 胸围 30 cm</p><img src="https://i.example/detail.jpg">');
  const sources = await read(p);
  assert.equal(sources.text_route, 'read');
  const {report,tasks} = await result({...sources, text_report: JSON.stringify({observations:[observation()]})});
  assert.equal(report.status, '可生成尺码表');
  assert.equal(report.rows.length, 2);
  assert.equal(report.rows[1].cells[0].mm,300);
  assert.deepEqual(tasks,[]);
});
test('keeps conflicting text and later image as traceable evidence rather than writing an invented number', async () => {
  const p = input('<p>成衣 S 胸围 30 cm</p><img src="https://i.example/detail.jpg">');
  const sources = await read(p);
  const path = JSON.parse(sources.image_tasks[0]).path;
  const {report} = await result({...sources, text_report:{observations:[observation()]},
    image_reports:[JSON.stringify({checked_paths:[path],observations:[observation({path,value:'25–30',quote:'S 25–30 cm'})]})]});
  assert.equal(report.status, '待核实');
  assert.equal(report.rows.length, 0);
  assert.equal(report.observations[1].url, 'https://i.example/detail.jpg');
  assert.match(report.issues.join(' '), /不同来源数值/);
});
test('partial evidence survives missing SKU mapping, missing units, unrelated path or partial template', async () => {
  const p = input('<img src="https://i.example/detail.jpg">');
  p.detail.saleAttributes = [];
  const sources = await read(p);
  const path = JSON.parse(sources.image_tasks[0]).path;
  const {report} = await result({...sources, image_reports:[{checked_paths:[path],observations:[
    observation({path, unit:''}), observation({path:'source.sizeChart'})]}]});
  assert.equal(report.observations.length, 1);
  assert.equal(report.rows.length, 0);
  assert.match(report.issues.join(' '), /无法逐款对应/);
  assert.match(report.issues.join(' '), /未能对应输入图片/);
});
test('template examples, shipping fields and ungrounded snippets never provide a size measurement', async () => {
  const p = input('尺码 S');
  p.rules.sizeChartTemplate.sizeItems = [{sizeName:'S', example:'999 cm'}];
  const sources = await read(p);
  const {report} = await result({...sources,text_report:{observations:[observation({value:'999',quote:'S 胸围 999 cm'})]}});
  assert.equal(report.observations.length,0);
  assert.equal(report.rows.length,0);
  assert.match(report.issues.join(' '), /未能对照来源原文/);
});
test('fully populated existing chart is retained, and empty existing chart is still searched', async () => {
  const p = input('<img src="https://i.example/detail.jpg">');
  p.detail.sizeCharts = [{sizeItems:[{sizeName:'S', elementValueList:[{elementId:123,elementValue:'33'}]}]}];
  assert.equal((await read(p)).image_tasks.length,0);
  p.detail.sizeCharts[0].sizeItems = [];
  assert.equal((await read(p)).image_tasks.length,1);
});
test('colour-only draft still searches when an otherwise complete old chart omits supplier sizes', async () => {
  const p = input('<img src="https://i.example/detail.jpg">');
  p.detail.skuMap = {';red;':{}, ';blue;':{}};
  p.detail.saleAttributes = [{name:'尺码',values:[]}];
  p.source.sizeMap = {'S胸围30背长22cm':{name:'S 胸围30背长22cm'}, M:{name:'Ｍ码'}, l:{name:'L|胸围40'}};
  p.source.saleAttributes = [{name:'尺码',values:[{name:'XX/L：胸围55cm'}]}, {name:'颜色',values:[{name:'蓝'}]}];
  const row = sizeName => ({sizeName,elementValueList:[{elementId:123,elementValue:'30'}]});
  p.detail.sizeCharts = [{sizeItems:[row('S')]}];
  const partial = await read(p);
  assert.equal(JSON.parse(partial.context).existing,false);
  assert.equal(partial.image_tasks.length,1);
  assert.ok(JSON.parse(partial.context).texts.some(t => t.path.startsWith('detail.sizeCharts') && t.text.includes('30')));
  p.detail.sizeCharts[0].sizeItems.push(row('M'),row('L'),row('2XL'),row('特大定制'));
  const full = await read(p);
  assert.equal(JSON.parse(full.context).existing,true);
  assert.deepEqual(full.image_tasks,[]);
  delete p.source.sizeMap;
  delete p.source.saleAttributes;
  p.skus = [{id:'imported',variants:[{name:'尺码',value:'3XL'}]}];
  assert.equal(JSON.parse((await read(p)).context).existing,false);
});
test('partial old and structured supplier charts supply evidence and keep search open', async () => {
  const p = input('<img src="https://i.example/detail.jpg">');
  p.rules.requiredSizeChart = true;
  p.rules.sizeChartTemplate.columns.push({id:124,name:'颈围',unit:'cm',necessary:true,isRange:false});
  p.detail.sizeCharts = [{sizeTemplateId:'5',sizeItems:[{sizeName:'S', elementValueList:[{elementId:123,elementValue:'30'}]}]}];
  p.source.sizeChart = JSON.stringify({headers:['尺码','胸围(cm)'],rows:[['S',30]]});
  const out = await read(p);
  assert.ok(out.image_tasks.length);
  const ctx = JSON.parse(out.context);
  assert.equal(ctx.required,true);
  assert.ok(ctx.texts.some(t => t.text.includes('S 胸围全围 30 cm')));
  assert.ok(ctx.texts.some(t => t.path.startsWith('source.sizeChart') && t.text.includes('胸围(cm)')));
  p.detail.saleAttributes = [];
  const partial = await read(p);
  const path = JSON.parse(partial.image_tasks[0]).path;
  const {report} = await result({...partial,image_reports:[{observations:[observation({path})]}]});
  assert.equal(report.required,true);
  assert.match(report.issues.join(' '),/必填列：颈围/);
  assert.deepEqual(report.rows,[]);
});
test('canonical JSON, bilingual image roles and optional chart rule remain usable', async () => {
  const p = {source_title:'犬衣',size_chart_required:false,
    size_chart:{rows:[{sku:'red-s',size:'S',field:'胸围',mm:300}]},
    skus:[{id:'red-s',variants:[{name:'尺码',value:'S'}]}],
    images:[{role:'size_chart',url:'https://i.example/chart.png'}]};
  const out = await read(p);
  const c = JSON.parse(out.context);
  assert.deepEqual(c.sizes,{'red-s':'S'});
  assert.ok(c.texts.some(t => t.path === 'size_chart.0'));
  assert.equal((await result(out)).report.required,false);
});
test('contradicts a model that guesses units or relabels explicitly packaged dimensions', async () => {
  for (const [quote, expected] of [['S 胸围 30','单位'],['S 包装尺寸 30 cm','包装']]) {
    const out = await read(input(quote));
    const {report} = await result({...out,text_report:{observations:[observation({quote})]}});
    assert.equal(report.rows.length,0);
    assert.match(report.issues.join(' '),new RegExp(expected));
  }
});
test('skips text and image search when Miaoshou marks category unsupported for size templates', async () => {
  const p = input('<p>尺寸 22cm</p><img src="https://i.example/detail.jpg">');
  p.rules = {requiredSizeChart: true, requiredSizeTemplate: false,
    sizeChartTemplate: {status: 'unsupported', reason: '该类目在妙手不支持尺码表模板'}};
  const out = await read(p);
  assert.equal(out.text_route, 'skip');
  assert.deepEqual(out.image_tasks, []);
  assert.equal(JSON.parse(out.context).unsupported_template, true);
  // Existing draft chart or requiredSizeTemplate=true must not skip.
  p.rules.requiredSizeTemplate = true;
  const requiredOut = await read(p);
  assert.equal(requiredOut.text_route, 'read');
  assert.ok(requiredOut.image_tasks.length > 0);
});
