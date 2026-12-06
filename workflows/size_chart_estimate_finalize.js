// Coze code node: join validated source measurements with model-only estimates.
async function main({params}) {
  function read(value) {
    if (typeof value !== "string") return value;
    try { return JSON.parse(value.trim().replace(/^```(?:json)?\s*|\s*```$/gi,"")); }
    catch { return null; }
  }
  const ctx = read(params.context), chart = read(params.size_chart);
  if (!ctx || !chart) throw Error("尺码表补估缺少原始输入");
  if (ctx.required) chart.required = true;
  if (ctx.existing || ctx.notApplicable) {
    if (ctx.required && ctx.existing) chart.generation_complete = true;
    return {size_chart:JSON.stringify(chart)};
  }
  if (ctx.template_unsupported) {
    chart.required = ctx.required;
    chart.template_required = false;
    chart.generation_complete = true;
    chart.ready_for_writeback = false;
    chart.rows = [];
    chart.size_rows = [];
    chart.status = "类目不支持尺码模板";
    chart.issues = [];
    chart.writeback_issues = [ctx.template_reason || "该类目在妙手不支持尺码表模板，回传将跳过尺码表；发布前请确认轮播图包含尺寸图。"];
    chart.estimation = {mode:"skipped",estimated_cells:0,reported_cells:0};
    return {size_chart:JSON.stringify(chart)};
  }
  const list = a => Array.isArray(a) ? a : [];
  const clean = x => typeof x === "string" ? x.trim() : "";
  const report = read(params.estimate);
  const visual = clean(report?.visual_evidence).slice(0,400);
  const finalAttempt = Object.hasOwn(params,"retry");
  const usedVision = ctx.route === "vision" && !(finalAttempt && !visual);
  const estimates = usedVision && !visual ? [] : list(report?.size_rows);
  const sizes = ctx.sizes.length ? ctx.sizes : [...new Set(estimates.map(r => clean(r?.size)).filter(s => s && s.length <= 30))];
  const fields = ctx.fields.length ? ctx.fields : [...new Set(estimates.flatMap(r => list(r?.cells).map(c => clean(c?.field)))
    .filter(f => f && f.length <= 30 && !/重量|体重|毛重|包装|^sku$/i.test(f)))].slice(0,4);
  const anchors = new Map(ctx.anchors.map(a => [JSON.stringify([a.size,a.field]),a]));
  const suggested = new Map(), duplicate = new Set();
  const grams = new Set(list(ctx.gramFields));
  const blocked = new Set(list(ctx.blocked).map(c => JSON.stringify([c.size,c.field])));
  const unitOf = field => grams.has(field) ? "g" : "mm";
  function put(size,field,val,reason) {
    if (!fields.includes(field) || !sizes.includes(size) || !reason || !["number","string"].includes(typeof val) ||
        (typeof val === "string" && !/^\d+(?:\.\d+)?$/.test(val.trim()))) return;
    const value = Number(val), unit = unitOf(field);
    if (!Number.isFinite(value) || value <= 0) return;
    const key = JSON.stringify([size,field]);
    if (blocked.has(key) || (unit === "g" && (!ctx.allowEstimatedNetWeight ||
        (ctx.grossWeightBounds?.[size] && value >= ctx.grossWeightBounds[size])))) return;
    if (suggested.has(key) && suggested.get(key)[unit] !== value) duplicate.add(key);
    suggested.set(key,{field,[unit]:value,basis:"estimated",reason:reason.slice(0,400)});
  }
  for (const unit of ["mm","g"]) {
    const ids = list(ctx.missing).filter(c => unitOf(c.field) === unit);
    const numbered = report?.["values_"+unit];
    if ((usedVision && !visual) || !numbered || typeof numbered !== "object" || Array.isArray(numbered) ||
        !ids.length || ids.length !== Object.keys(numbered).length || !ids.every(x => Object.hasOwn(numbered,x.id))) continue;
    for (const task of ids) {
      put(task.size,task.field,numbered[task.id],clean(report.reasons?.[task.id]) || clean(report.reason) || visual);
    }
  }
  for (const r of estimates) {
    const size = clean(r?.size);
    if (!sizes.includes(size)) continue;
    const rowReason = clean(r.reason) || clean(list(r.cells).find(c => !c?.field && c?.mm == null && clean(c?.reason))?.reason);
    for (const c of list(r.cells)) {
      const field = clean(c?.field), unit = unitOf(field);
      if (c?.[unit === "g" ? "mm" : "g"] != null) continue;
      put(size,field,c?.[unit],clean(c?.reason) || rowReason || clean(report?.reason) || visual);
    }
  }
  function sizeRank(size) {
    if (size === "M") return 0;
    const m = /^(?:(\d*)X)?([LS])$/.exec(size);
    return m ? (m[2] === "L" ? 1 : -1)*(1+(m[1] === undefined ? 0 : Number(m[1] || 1))) : null;
  }
  const garmentPattern = /礼服|婚纱|燕尾服|犬衣|猫衣|狗衣|狗狗?衣服|猫咪?衣服|宠物衣服?|狗狗?服装|猫咪?服装|宠物服装?|宠物服(?!务)|狗服饰|猫服饰|宠物服饰|变装|狗西装|猫西装|宠物西装|(?:春|夏|秋|冬|秋冬|春夏|新年|圣诞|唐|亲子)装(?![饰扮备配箱包袋])|棉衣|冲锋衣|卫衣|毛衣|雨衣|雨披|救生衣|游泳衣|睡衣|防晒衣|外套|夹克|马甲|四脚衣|两脚衣|连衣裙|连体裙|胸背|背心/i;
  // Only grade a recognized garment from complete, same-product rows. Never infer a SKU or use packaging data.
  if (usedVision && visual && ctx.scope === "商品" && garmentPattern.test(ctx.title + ctx.category)) {
    const seeds = sizes.filter(s => sizeRank(s) !== null && fields.length && fields.every(f => {
      const k = JSON.stringify([s,f]);
      return anchors.has(k) || (!duplicate.has(k) && suggested.has(k));
    }));
    for (const size of sizes) {
      const rank = sizeRank(size);
      if (rank === null) continue;
      const sorted = seeds.slice().sort((a,b) => Math.abs(sizeRank(a)-rank) - Math.abs(sizeRank(b)-rank));
      const seed = sorted[0], steps = seed ? rank-sizeRank(seed) : 0;
      if (!steps || Math.abs(steps) > 4) continue;
      for (const field of fields) {
        if (!/胸围|领围|颈围|腰围|背长|衣长|肩宽|腹围/.test(field)) continue;
        const k = JSON.stringify([size,field]), ref = JSON.stringify([seed,field]);
        if (anchors.has(k) || suggested.has(k) || duplicate.has(k)) continue;
        const mm = (anchors.get(ref) || suggested.get(ref)).mm;
        const next = Math.round(mm*Math.pow(1.12,steps));
        if (next > 0) put(size,field,next,"从识图后的 "+ seed+" 码"+field+" "+mm+" mm 按每档约 12% 放缩推断");
      }
    }
  }
  const rows = [], gaps = [], issues = [];
  let inferred = 0;
  for (const size of sizes) {
    const cells = [];
    for (const field of fields) {
      const key = JSON.stringify([size,field]);
      const a = anchors.get(key);
      const unit = unitOf(field);
      const cell = a ? {field,[unit]:a[unit],basis:a.basis,reason:a.reason,paths:a.paths} :
        !duplicate.has(key) && suggested.get(key);
      if (cell) {
        cells.push(cell);
        if (cell.basis === "estimated") inferred++;
      } else gaps.push(size + " " + field);
    }
    if (cells.length) rows.push({size,scope:ctx.scope,cells});
  }
  const bindingIssues = [];
  if (ctx.provisional_template) bindingIssues.push(ctx.template_required === false ?
    "该类目不强制模板；当前未取得可核验的妙手回填格式" : "未选定唯一的妙手尺码模板");
  if (ctx.unsupported.length) bindingIssues.push("模板含范围或其他单位，需要映射对应列：" + ctx.unsupported.join("、"));
  if (ctx.noPictures) issues.push("缺少可读取的商品图片，无法识图估算");
  if (usedVision && !visual) issues.push("本次识图未返回商品外观依据，请核对图片后重试");
  if (!sizes.length) issues.push("未取得可用于建表的尺码");
  else if (!ctx.sizes.length) issues.push("草稿和货源均未提供可核对的尺码标签，本表暂供预览");
  if (gaps.length) issues.push("仍缺尺码数据：" + gaps.join("、"));
  for (const reason of new Set(list(ctx.blocked).map(c => c.reason))) issues.push(reason);
  if (!fields.length && !ctx.unsupported.length) issues.push("未取得适用于该商品的测量列");
  const complete = rows.length > 0 && rows.length === sizes.length && !issues.length;
  const ready = complete && !bindingIssues.length;
  const bySize = new Map(rows.map(r => [r.size,r]));
  const skuEntries = Object.entries(ctx.skuSizes);
  chart.rows = ready && skuEntries.length && skuEntries.every(([,size]) => bySize.has(size))
    ? skuEntries.map(([sku,size]) => ({sku,scope:ctx.scope,cells:bySize.get(size).cells})) : [];
  chart.size_rows = rows;
  if (!ctx.provisional_template) {
    chart.sizeTemplateId = ctx.sizeTemplateId;
    chart.sizeTemplateSource = ctx.sizeTemplateSource;
  }
  chart.ready_for_writeback = ready;
  chart.generation_complete = complete;
  chart.template_required = ctx.template_required;
  chart.writeback_issues = bindingIssues;
  chart.status = ready ? "可生成尺码表" : complete && ctx.required ? "已生成尺码表" : "待核实";
  chart.discovery_issues = chart.discovery_issues || chart.issues || [];
  chart.issues = ctx.required ? issues : [...issues,...bindingIssues];
  // Do not throw on incomplete required charts: preserve titles/images/attributes/SKUs so the
  // workbench can repair only the missing size cells via Temu_Size_Chart_Repair instead of 5000.
  chart.estimation = {mode:usedVision ? "vision" : ctx.route === "text" || finalAttempt ? "text" : "sources",
    estimated_cells:inferred,reported_cells:rows.reduce((sum,r) => sum+r.cells.length,0)-inferred,
    ...(visual && usedVision ? {visual_evidence:visual} : {}),
    ...(ctx.text_only || (finalAttempt && ctx.route === "vision" && !visual) ? {without_photos:true} : {})};
  return {size_chart:JSON.stringify(chart)};
}
