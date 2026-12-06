const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
function code(name) {
  return new Function(fs.readFileSync(path.join(__dirname, "../workflows/size_chart_estimate_"+name+".js"), "utf8")+"\nreturn main;")();
}
const prepare = code("prepare"), finish = code("finalize");
const template = {status:"selected",name:"狗变装",sizeTemplateId:"477405",sizeTemplateSource:"erp",
  columns:["胸围全围","颈围","背长"].map((name,i) => ({id:i+1,name,unit:"cm",necessary:true,isRange:false}))};
const base = () => ({detail:{title:"宠物礼服",imgUrls:["https://img.example/suit.jpg"],skuMap:{";red;":{}},
  saleAttributes:[{name:"颜色",values:[{name:"红",skuKey:"red"}]}]},
  source:{sizeMap:{S:{name:"S"},M:{name:"M"}}},rules:{sizeChartTemplate:template}});
const load = async (p,ch={}) => {
  const d = await prepare({params:{input:JSON.stringify(p),size_chart:JSON.stringify(ch)}});
  return {route:d.route,images:d.images,ctx:JSON.parse(d.context),final:async (rep) => JSON.parse((await finish({params:{
    context:d.context,size_chart:JSON.stringify(ch),estimate:JSON.stringify(rep)}})).size_chart)};
};
function result(ctx,mm=230) {
  return {visual_evidence:"实际看到领结和礼服背片",size_rows:ctx.sizes.map((size,i)=>({size,
    cells:ctx.fields.map(field=>({field,mm:mm+i*20,reason:"参考同尺码胸围和领口结构估算"}))}))};
}
test("preserves SKU-text anchors, records photo disagreement and flags the unit omitted for 3XL", async () => {
  const p=base();
  p.source.sizeMap={"3XL胸围68背长48":{name:"3XL胸围68背长48"},S:{name:"S"}};
  const q="尺码：S胸围30背长22cm,3XL胸围68 背长48";
  const obs=(size,field,value,path="source.notesText",source="text",quote=q)=>({size,field,value,unit:"cm",scope:"商品",source,path,quote});
  const c={issues:["S 的胸围有不同来源数值","必填颈围暂无数据"], observations:[obs("S","胸围","30"),obs("S","背长","22"),
    obs("3XL","胸围","68"),obs("3XL","背长","48"),obs("S","胸围","25-30","detail.photo","image","S 25-30")]};
  const r=await load(p,c);assert.equal(r.route,"text"); assert.deepEqual(r.images,[]);assert.deepEqual(r.ctx.sizes,["S","3XL"]);
  const ch=await r.final(result(r.ctx,99));assert.equal(ch.ready_for_writeback,true);
  assert.deepEqual(ch.rows,[]);assert.equal(ch.size_rows.length,2);
  let cells=ch.size_rows[0].cells;assert.equal(cells[0].mm,300);assert.equal(cells[0].basis,"reported");
  assert.match(cells[0].reason,/其他来源/);assert.equal(cells[1].basis,"estimated");assert.equal(cells[2].mm,220);
  assert.equal(ch.size_rows[1].cells[0].mm,680);assert.equal(ch.size_rows[1].cells[0].basis,"estimated");
  assert.deepEqual(ch.issues,[]);assert.equal(ch.discovery_issues.length,2);assert.equal(ch.observations.length,5);
});
test("only actual photos reach vision, failed URLs are removed even across duplicate paths, returns inferred values", async () => {
  const p=base();p.detail.imgUrls=["https://img.example/broken","https://img.example/suit.jpg","https://img.example/back.jpg"];
  p.detail.goodsLayerDecorationReqs=[{content:{imgUrl:"https://img.example/broken"}}];
  p.detail.skuMap[";red;"].imgUrl="https://img.example/real.jpg";
  const c={image_search:{failed_paths:["detail.goodsLayerDecorationReqs.0.content.imgUrl"]}};
  const r=await load(p,c);assert.equal(r.route,"vision"); assert.ok(!r.images.includes("https://img.example/broken"));
  assert.equal(r.images.length,3);const ch=await r.final(result(r.ctx));
  assert.equal(ch.estimation.estimated_cells,6);assert.equal(ch.estimation.reported_cells,0);
  assert.equal(ch.ready_for_writeback,true);assert.deepEqual(ch.rows,[]);
  assert.equal((await r.final({size_rows:result(r.ctx).size_rows})).ready_for_writeback,false);
});
test("with size labels and apparel type but no images, text can estimate; no photo claim or invented SKUs",async()=>{
  const p=base();delete p.detail.imgUrls;const r=await load(p);
  assert.equal(r.route,"text");assert.equal(r.ctx.text_only,true);const ch=await r.final(result(r.ctx));
  assert.equal(ch.estimation.without_photos,true);assert.equal(ch.estimation.visual_evidence,undefined);
  p.detail.title="";const empty=await load(p);assert.equal(empty.route,"complete");assert.equal((await empty.final()).ready_for_writeback,false);
});
test("complete native chart bypasses inference while a template row missing for a supplier size is filled",async()=>{
  const p=base();const row=sizeName=>({sizeName, elementValueList:[1,2,3].map(i=>({elementId:i,elementValue:String(i*10)}))});
  p.detail.sizeCharts=[{sizeTemplateId:"477405",sizeItems:[row("S")]}];const old={status:"沿用妙手已有尺码表"};
  const partial=await load(p,old);assert.equal(partial.route,"text");const ch=await partial.final(result(partial.ctx));
  assert.equal(ch.size_rows[0].cells[0].mm,100);assert.equal(ch.sizeTemplateId,"477405");assert.equal(ch.size_rows.length,2);
  p.detail.sizeCharts[0].sizeItems.push(row("M"));const full=await load(p,old);
  assert.equal(full.route,"complete");assert.deepEqual(await full.final(),old);
});
test("template-safe range midpoint, duplicate or invalid estimates stay unresolved; verified SKU map is retained",async()=>{
  const p=base();p.detail.skuMap={";red;s;":{},";blue;s;":{}};p.detail.saleAttributes.push({name:"尺码",values:[{name:"S",skuKey:"s"}]});
  const c={observations:[{size:"S",field:"胸围",value:"24-30",unit:"cm",scope:"商品",path:"a",source:"image",quote:"S 24-30"}]};
  const r=await load(p,c);const good=result(r.ctx);const ch=await r.final(good);
  assert.equal(ch.size_rows[0].cells[0].mm,270);assert.equal(ch.size_rows[0].cells[0].basis,"estimated");assert.equal(ch.rows.length,2);
  good.size_rows[0].cells.push({field:"颈围",mm:1,reason:"另一数值"});good.size_rows[0].cells[2].mm=-2;
  const bad=await r.final(good);assert.equal(bad.ready_for_writeback,false);assert.equal(bad.size_rows[0].cells.length,1);assert.deepEqual(bad.rows,[]);
});
test("no known size or unselected template gives image estimate for preview, without inventing template or variants",async()=>{
  const p=base();p.source={};p.rules={};const r=await load(p,{});assert.equal(r.route,"vision");
  const estimated=result({...r.ctx,sizes:["均码"]});const ch=await r.final(estimated);
  assert.equal(ch.size_rows[0].size,"均码");assert.equal(ch.ready_for_writeback,false);
  assert.equal(ch.sizeTemplateId,undefined);assert.deepEqual(ch.rows,[]);
});
test("actual Coze shape with measurements in three S cells and the reason in a fourth still fills named garment sizes",async()=>{
  const p=base(); p.source.sizeMap.L={name:"L"};
  const r=await load(p);const fromCoze={size_rows:[{cells:[{field:"胸围全围",mm:300},{field:"颈围",mm:200},{field:"背长",mm:180},
    {reason:"根据图中适配的小型宠物体型和宠物西装礼服类 S 码常规版型估算"}],size:"S"}],visual_evidence:"看到了白色婚纱和黑色西装的领口及背片"};
  const ch=await r.final(fromCoze);assert.equal(ch.ready_for_writeback,true);
  assert.deepEqual(ch.size_rows.map(r=>r.size),["S","M","L"]);
  assert.deepEqual(ch.size_rows[0].cells.map(c=>c.mm),[300,200,180]);
  assert.deepEqual(ch.size_rows[1].cells.map(c=>c.mm),[336,224,202]);
  assert.equal(ch.estimation.estimated_cells,9);assert.match(ch.size_rows[2].cells[1].reason,/S 码颈围.*放缩/);
});
test("numbered estimates require the exact supplied keys. An unordered object maps by id while missing or unknown keys never shift",async()=>{
  const p=base(), r=await load(p), numbered={visual_evidence:"看见宠物衣服的领子",reason:"按礼服版型推断",
    values_mm:{"6":240,"5":235,"4":350,"3":195,"2":210,"1":300}};
  assert.equal((await r.final(numbered)).size_rows[1].cells[2].mm,240);
  delete numbered.values_mm["3"];numbered.values_mm["7"]=195;
  assert.deepEqual((await r.final(numbered)).size_rows,[]);
});
test("partial vision can be completed by a single text repair, and named retry results cannot overwrite its accepted measurements",async()=>{
  const p=base(), r=await load(p);
  const first={visual_evidence:"婚纱有裙摆与领口",size_rows:[{size:"S",cells:[{field:"颈围",mm:201,reason:"从领口估算"}]}]};
  const ch=await r.final(first);assert.equal(ch.ready_for_writeback,false);
  const fix=await code("retry")({params:{context:JSON.stringify(r.ctx),size_chart:JSON.stringify(ch)}});
  assert.equal(fix.route,"retry");const rc=JSON.parse(fix.retry_context);assert.equal(rc.missing.length,5);
  assert.equal(rc.visual_evidence,first.visual_evidence);
  const raw=await code("retry_merge")({params:{context:r.ctx,size_chart:ch,retry:{reason:"依照同商品结构和尺码估算",
    values_mm:{"5":270,"1":300,"2":220,"3":350,"4":230},size_rows:[{size:"S",cells:[{field:"颈围",mm:999,reason:"冲突"}]}]}}});
  const complete=await r.final(JSON.parse(raw.estimate));assert.equal(complete.ready_for_writeback,true);
  assert.deepEqual(complete.size_rows[0].cells.map(c=>c.mm),[300,201,220]);
  assert.deepEqual(complete.size_rows[1].cells.map(c=>c.mm),[350,230,270]);
  assert.equal((await code("retry")({params:{context:r.ctx,size_chart:complete}})).route,"done");
});

test('required freestanding cat beds split supplier dimensions in their printed order and only estimate the missing size', async () => {
  const p = base(); p.rules = {requiredSizeChart:true,requiredSizeTemplate:true};
  p.detail.title = '蘑菇窝'; p.source = {sizeMap:{S:{name:'S'},XL:{name:'XL'}}};
  const label = {size:'S',field:'宽*高*长',value:'30*25*40',unit:'cm',scope:'宠物身体',
    path:'detail.image.8',source:'image',quote:'产品规格：尺码 S 宽*高*长 30*25*40cm 建议体重7斤内'};
  const r = await load(p,{observations:[label]});
  assert.equal(r.route,'text'); assert.deepEqual(r.ctx.missing.map(c=>c.size),['XL','XL','XL']);
  const chart = await r.final({values_mm:{'1':550,'2':430,'3':360},reason:'参考已注明的 S 码成品三个方向尺寸，按大码推算'});
  assert.equal(chart.status,'已生成尺码表'); assert.equal(chart.generation_complete,true); assert.equal(chart.ready_for_writeback,false);
  assert.deepEqual(chart.issues,[]); assert.match(chart.writeback_issues[0],/模板/);
  assert.deepEqual(chart.size_rows[0].cells.map(c=>[c.field,c.mm,c.basis]),[['长度',400,'reported'],['宽度',300,'reported'],['高度',250,'reported']]);
  assert.ok(chart.size_rows[1].cells.every(c=>c.basis==='estimated'));
});

test('required chart uses actual variant names, associates their images and retries failed vision using text only', async () => {
  const p = {detail:{title:'陶瓷猫碗',imgUrls:['https://img.example/main'],
    skuMap:{';f;':{imgUrl:'https://img.example/fries'},';b;':{imgUrl:'https://img.example/burger'}},
    saleAttributes:[{name:'颜色',values:[{skuKey:'f',name:'薯条碗'},{skuKey:'b',name:'汉堡碗'}]}]},
    rules:{requiredSizeChart:true,requiredSizeTemplate:false}};
  const r = await load(p); assert.equal(r.route,'vision'); assert.deepEqual(r.ctx.sizes,['薯条碗','汉堡碗']);
  assert.deepEqual(r.ctx.fields,['碗口直径','高度']); assert.equal(r.images[0],'https://img.example/fries');
  assert.deepEqual(r.ctx.image_rows[0],{image:1,sizes:['薯条碗']});
  const first = await r.final({}); assert.equal(first.generation_complete,false);
  const retry = await code('retry')({params:{context:r.ctx,size_chart:first}});
  assert.equal(retry.route,'retry'); const context=JSON.parse(retry.retry_context); assert.equal(context.text_only,true);
  const response = {reason:'按陶瓷碗款式与口径估算',values_mm:{'1':110,'2':40,'3':130,'4':60}};
  const params={context:r.ctx,size_chart:first,retry:response};
  const merged=await code('retry_merge')({params});
  const final=JSON.parse((await finish({params:{...params,estimate:merged.estimate}})).size_chart);
  assert.equal(final.generation_complete,true); assert.equal(final.status,'已生成尺码表'); assert.equal(final.ready_for_writeback,false);
  assert.equal(final.template_required,false); assert.deepEqual(final.issues,[]); assert.equal(final.estimation.mode,'text');
  assert.equal(final.estimation.without_photos,true); assert.equal(final.estimation.visual_evidence,undefined);
  assert.equal(final.size_rows[1].cells[1].mm,60);
  const degraded = JSON.parse((await finish({params:{context:r.ctx,size_chart:first,retry:{},estimate:'{}'}})).size_chart);
  assert.equal(degraded.generation_complete,false);
  assert.equal(degraded.ready_for_writeback,false);
  assert.equal(degraded.status,'待核实');
  assert.match(degraded.issues.join(' '),/仍缺尺码数据/);
});

test('ambiguous triplets are provided to the model as hints; verified height next to a size-specific footprint retains its source',async()=>{
  const p=base();p.detail.title='猫爬架';p.source={};p.rules={requiredSizeChart:true,requiredSizeTemplate:false};
  const o={size:'55*40*56',field:'尺寸',value:'55*40*56',unit:'',scope:'商品',quote:'尺寸：55*40*56',path:'source.notesText',source:'text'};
  let r=await load(p,{observations:[o]});assert.deepEqual(r.ctx.sizes,['红']);assert.deepEqual(r.ctx.anchors,[]);
  assert.equal(r.ctx.measurement_hints[0].value,'55*40*56');
  p.detail.title='咖啡杯猫窝';p.source={sizeMap:{M:{name:'M'}}};
  const row={size:'M',field:'长*宽',value:'45*45cm',unit:'cm',scope:'宠物身体',quote:'产品规格: 尺码 长*宽 垂直高度(不含提手) 建议体重 M 45*45cm 38cm 10斤内',path:'photo.1',source:'image'};
  const other={size:'小号',field:'高',value:'27',unit:'cm',scope:'商品',quote:'小号高27cm',path:'photo.2',source:'image'};
  r=await load(p,{observations:[row,other]});const ready=await r.final();assert.equal(ready.generation_complete,true);
  assert.deepEqual(ready.size_rows[0].cells.map(c=>c.mm),[450,450,380]);assert.deepEqual(ready.size_rows[0].cells[2].paths,['photo.1']);
});

test('supplier dimension lines survive an empty extractor result and only bind to the matching product scope', async () => {
  const p={detail:{title:'仙人掌猫爬架+楼梯二合一玩具',imgUrls:['https://img.example/cat-tree'],skuMap:{';tree;':{}},
    saleAttributes:[{name:'颜色',values:[{skuKey:'tree',name:'仙人掌猫爬架+楼梯二合一玩具'}]}]},
    rules:{requiredSizeChart:true,requiredSizeTemplate:false},source:{notesText:[
      '适用品种：折耳猫,英短,布偶猫,伯曼猫','推荐体型：通用','尺寸：55*40*56',
      '包装尺寸：80*50*14cm','内腔尺寸：28*20*22cm','外箱信息：','尺寸：200*150*100cm',
      '产品信息：','配件尺寸：2*2*2cm'].join('\r\n')}};
  const r=await load(p,{observations:[]});assert.equal(r.route,'vision');assert.deepEqual(r.ctx.anchors,[]);
  assert.deepEqual(r.ctx.measurement_hints,[{size:'仙人掌猫爬架+楼梯二合一玩具',field:'商品尺寸',value:'55*40*56',unit:'',
    quote:'尺寸:55*40*56',path:'source.notesText',numeric_values:[55,40,56],axis_order:[]}]);
  p.source.notesText='产品尺寸（宽×高×长）（cm）：40×56×55';
  const explicit=await load(p,{observations:[]});assert.equal(explicit.route,'complete');
  assert.deepEqual((await explicit.final()).size_rows[0].cells.map(c=>[c.field,c.mm,c.basis,c.paths[0]]),
    [['长度',550,'reported','source.notesText'],['宽度',400,'reported','source.notesText'],['高度',560,'reported','source.notesText']]);
  p.detail.skuMap[';other;']={};p.detail.saleAttributes[0].values.push({skuKey:'other',name:'另一个款式'});
  const ambiguous=await load(p);assert.deepEqual(ambiguous.ctx.anchors,[]);assert.equal(ambiguous.ctx.measurement_hints[0].size,'');
});

test('net weight uses grams and active dimensions use mm; gross weight and recommended pet weight never become reported net weights', async () => {
  const p = {detail:{title:'蘑菇猫窝',saleAttributes:[{name:'尺码',values:[
    {skuKey:'s',name:'S：尺寸参考选项图'}, {skuKey:'m',name:'M：尺寸参考选项图'}]}],
    skuMap:{';s;':{netWeight:'750',weight:'4000'},';m;':{weight:'3900'}}},
    rules:{requiredSizeChart:true,allowEstimatedNetWeight:true,sizeChartTemplate:{...template,name:'猫窝',selectedColumnsOnly:true,
      columns:[{id:1,name:'长',unit:'cm',necessary:true,isRange:false},{id:2,name:'高',unit:'cm',necessary:false,isRange:false},
        {id:3,name:'净重',unit:'g',necessary:true,isRange:false}]}}};
  const o={size:'M',field:'净重',value:'3.9',unit:'kg',scope:'商品',source:'image',path:'image',quote:'建议宠物体重3.9kg'};
  const r=await load(p,{observations:[o]});
  assert.deepEqual(r.ctx.fields,['长','高','净重']);
  assert.equal(r.ctx.anchors.length,1);assert.equal(r.ctx.anchors[0].g,750);
  assert.deepEqual(r.ctx.grossWeightBounds,{S:4000,M:3900});
  const mm=Object.fromEntries(r.ctx.missing.filter(c=>c.unit==='mm').map(c=>[c.id,300]));
  const weightId=r.ctx.missing.find(c=>c.unit==='g').id;
  const result=await r.final({values_mm:mm,values_g:{[weightId]:980},reason:'按猫窝尺寸、软垫与填充量进行推断'});
  assert.equal(result.ready_for_writeback,true);const [s,m]=result.size_rows;
  assert.deepEqual([s.cells[0].mm,s.cells[2].g,s.cells[2].mm,s.cells[2].basis],[300,750,undefined,'reported']);
  assert.deepEqual([m.cells[2].mm,m.cells[2].g,m.cells[2].basis],[undefined,980,'estimated']);
  const invalid=await r.final({values_mm:mm,values_g:{[weightId]:3900},reason:'重试'});assert.equal(invalid.ready_for_writeback,false);
  const retry=await code("retry")({params:{context:r.ctx,size_chart:invalid}});
  assert.deepEqual(JSON.parse(retry.retry_context).missing,[{id:'1',size:'M',field:'净重',unit:'g'}]);
  const merged=await code("retry_merge")({params:{context:r.ctx,size_chart:invalid,retry:{values_g:{'1':980},reason:'按尺寸和填充量估算'}}});
  assert.deepEqual((await r.final(JSON.parse(merged.estimate))).size_rows.map(row=>row.cells.at(-1).g),[750,980]);
  p.rules.allowEstimatedNetWeight=false;
  const blocked=await load(p,{observations:[o]});assert.equal(blocked.ctx.missing.some(c=>c.unit==='g'),false);
  assert.equal((await blocked.final({values_mm:mm,size_rows:[{size:'M',cells:[{field:'净重',g:500,reason:'猜测'}]}],reason:'猫窝长度'})).ready_for_writeback,false);
  const proven=await load(p,{observations:[{...o,value:'1.5',quote:'M 商品净重 1.5 kg'}]});
  assert.equal(proven.ctx.anchors.find(c=>c.size==='M').g,1500);
});

test('pet carrier bags and accessories are never misclassified as garments and standalone OCR measurements are excluded from sizes', async () => {
  const obs = (size, field, value, unit='cm') => ({size, field, value, unit, scope:'商品', source:'image', path:'detail.img.2', quote:`${size} ${field} ${value}${unit}`});
  const p = {
    category: '狗狗包、箱',
    detail: {
      title: 'PetBag创意动物款宠物手提袋带猫咪外出装小狗单肩包小型犬斜挎包',
      skuMap: {';g1;':{},';g2;':{}},
      saleAttributes: [{name:'颜色',values:[{skuKey:'g1',name:'浅灰色小号'},{skuKey:'g2',name:'浅灰色大号'}]}],
    },
    rules: {requiredSizeChart:true,requiredSizeTemplate:false},
  };
  const observations = [
    obs('小号','长度','35'), obs('小号','宽度','12'), obs('小号','高度','24'),
    obs('大号','长度','45'), obs('大号','宽度','12.5'), obs('大号','高度','29'),
    obs('8cm','肩带宽度','8'), obs('10斤','建议体重','10','斤'),
  ];
  const r = await load(p, {observations});
  assert.equal(r.route, 'complete');
  assert.deepEqual(r.ctx.sizes, ['小号','大号']);
  assert.deepEqual(r.ctx.fields, ['长度','宽度','高度']);
  assert.deepEqual(r.ctx.missing, []);
  const chart = await r.final();
  assert.equal(chart.generation_complete, true);
  assert.deepEqual(chart.size_rows.map(row => row.size), ['小号','大号']);
  assert.deepEqual(chart.size_rows[0].cells.map(c => [c.field, c.mm, c.basis]),
    [['长度',350,'reported'],['宽度',120,'reported'],['高度',240,'reported']]);
  assert.equal(chart.estimation.estimated_cells, 0);

  for (const [category, title] of [
    ['宠物项圈', '宠物珍珠项链新年项圈猫咪狗狗红色蝴蝶结婚礼装饰品'],
    ['', '圣诞复古格纹宠物围兜猫咪小狗节日拍照装扮口水巾'],
    ['', '宠物跨境殡葬用品猫狗去世寒衣头七烧纸衣服祭奠'],
  ]) {
    const item = {category, detail:{title, imgUrls:['https://img.example/a.jpg'], skuMap:{';a;':{}},
      saleAttributes:[{name:'颜色',values:[{skuKey:'a',name:'默认'}]}]}, rules:{requiredSizeChart:true,requiredSizeTemplate:false}};
    const res = await load(item, {observations:[]});
    assert.deepEqual(res.ctx.fields, ['长度','宽度','高度']);
  }
});

test('unsupported size-template categories short-circuit estimation without calling LLM or throwing', async () => {
  const p = {
    category: '狗狗食具',
    detail: {
      title: '304不锈钢狗碗狗盆卡通猫狗食具喂食器防打翻',
      imgUrls: ['https://img.example/bowl.jpg'],
      skuMap: {';a;':{},';b;':{}},
      saleAttributes: [{name:'颜色',values:[{skuKey:'a',name:'22cm银'},{skuKey:'b',name:'18cm银'}]}],
    },
    rules: {
      requiredSizeChart: true,
      requiredSizeTemplate: false,
      sizeChartTemplate: {status: 'unsupported', reason: '该类目在妙手不支持尺码表模板，回传将跳过尺码表；发布前请确认轮播图包含尺寸图。'},
    },
  };
  const r = await load(p, {observations: [], issues: ['已读取的资料中没有可确认的尺码数值']});
  assert.equal(r.route, 'complete');
  assert.equal(r.ctx.template_unsupported, true);
  const ch = await r.final({});
  assert.equal(ch.status, '类目不支持尺码模板');
  assert.equal(ch.generation_complete, true);
  assert.equal(ch.ready_for_writeback, false);
  assert.equal(ch.template_required, false);
  assert.deepEqual(ch.rows, []);
  assert.deepEqual(ch.size_rows, []);
  assert.deepEqual(ch.issues, []);
  assert.match(ch.writeback_issues[0], /不支持尺码表模板/);
  const retry = await code('retry')({params:{context:JSON.stringify(r.ctx),size_chart:JSON.stringify(ch)}});
  assert.equal(retry.route, 'done');
});

test('autofilled single-size axis without migrated skuMap keys builds one size row and reads gross weight bounds', async () => {
  const p = {
    category: '猫项链',
    detail: {
      title: '宠物珍珠项链新年项圈猫咪狗狗金色项链红色蝴蝶结',
      imgUrls: ['https://img.example/collar.jpg'],
      skuMap: {';1db64b40;': {weight: 45}, ';b88deeae;': {weight: 38}},
      saleAttributes: [
        {name: '颜色', values: [{skuKey: '1db64b40', name: '金线蝴蝶结'}, {skuKey: 'b88deeae', name: '爱心蝴蝶结'}]},
        {name: '尺码', values: [{vid: 29161, skuKey: 'a61c64d5', name: 'one-size'}]},
      ],
    },
    rules: {
      requiredSizeChart: true,
      requiredSizeTemplate: true,
      allowEstimatedNetWeight: true,
      sizeChartTemplate: {
        status: 'selected', name: '猫项链', sizeTemplateId: '999', sizeTemplateSource: 'erp',
        columns: [
          {id: 1, name: '颈围', unit: 'cm', necessary: true, isRange: false},
          {id: 2, name: '净重', unit: 'g', necessary: true, isRange: false},
        ],
      },
    },
  };
  const r = await load(p, {observations: [], issues: []});
  assert.deepEqual(r.ctx.sizes, ['one-size']);
  assert.equal(r.ctx.grossWeightBounds['one-size'], 38);
  const ch = await r.final({
    visual_evidence: '珍珠项链配蝴蝶结',
    size_rows: [{size: 'one-size', cells: [{field: '颈围', mm: 220, reason: '估算'}, {field: '净重', g: 25, reason: '低于毛重38g'}]}],
  });
  assert.equal(ch.generation_complete, true);
  assert.equal(ch.ready_for_writeback, true);
  assert.deepEqual(ch.rows, []);
  assert.equal(ch.size_rows.length, 1);
  assert.equal(ch.size_rows[0].size, 'one-size');
});
