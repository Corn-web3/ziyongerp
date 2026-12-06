// Coze code node: retain measured cells and prepare only the gaps for estimation.
async function main({params}) {
  const decode = x => typeof x === "string" ? JSON.parse(x) : x;
  const input = decode(params.input) || {};
  const chart = decode(params.size_chart) || {};
  const unwrap = x => x?.result === "success" ? x.data : x;
  const product = unwrap(input) || {};
  const envelope = unwrap(product.detail || product.draft || product);
  const draft = envelope.shopCollectItemInfo || envelope;
  const sourceData = unwrap(product.source) || {};
  const source = sourceData.editCommonCollectBoxDetail || sourceData;
  const template = product.rules?.sizeChartTemplate || {};
  const list = a => Array.isArray(a) ? a : [];
  const required = (product.rules?.requiredSizeChart ?? chart.required) === true;
  const title = draft.title || source.title || product.source_title || "";
  const category = typeof product.category === "string" ? product.category : "";
  const clean = x => String(x ?? "").trim().normalize("NFKC");
  const factor = unit => ({mm:1, 毫米:1, cm:10, 厘米:10, 公分:10, m:1000, 米:1000,
    in:25.4, inch:25.4, inches:25.4, 英寸:25.4})[clean(unit).toLowerCase()];
  const gramsPerUnit = unit => ({g:1,克:1,kg:1000,千克:1000,公斤:1000})[clean(unit).toLowerCase()];
  function fieldKey(field) {
    const key = clean(field).toLowerCase();
    return ({胸围全围:"胸围",领围:"颈围",chest:"胸围",neck:"颈围","back length":"背长",
      length:"长度",长:"长度",width:"宽度",宽:"宽度",height:"高度",高:"高度",
      "net weight":"净重","netweight":"净重","产品净重":"净重","商品净重":"净重"})[key] || key;
  }
  // An OCR row can contain three product measurements and a separate recommended pet weight.
  // Split only labelled dimensions, in the order shown by the supplier.
  const dimension = "(?:长度?|宽度?|高度?|length|width|height)";
  const separator = "\\s*[×xX*乘]\\s*";
  const axesPattern = new RegExp("^" + dimension + "(?:" + separator + dimension + "){1,2}$","i");
  const unitPattern = "(mm|cm|inches|inch|in|m|毫米|厘米|公分|英寸|米)";
  const measurementPattern = new RegExp("^(\\d+(?:\\.\\d+)?)\\s*" + unitPattern + "?$","i");
  const observed = [], hints = [];
  for (const obs of list(chart.observations)) {
    const label = clean(obs.field), value = clean(obs.value), quote = clean(obs.quote);
    if (/包装(?:尺寸|长|宽|高)|运输尺寸|物流尺寸|外箱尺寸|shipping dimensions?|package dimensions?/i.test(quote + label)) continue;
    const productSpec = /产品(?:规格|尺寸)|商品(?:规格|尺寸)|成品尺寸/.test(quote) &&
      !/宠物(?:身体|体长|身高|三围)|人体(?:尺寸|三围)/.test(quote);
    const parts = value.split(new RegExp(separator));
    if (parts.length < 2 || parts.length > 3) {
      const productField = /^(?:长[度]?|宽[度]?|(?:垂直)?高[度]?|直径|口径|底座直径|内部直径|length|width|height)$/i.test(label);
      observed.push(productSpec && productField ? {...obs,scope:"商品"} : obs);
      continue;
    }
    if (/包装|运输|物流|外箱|shipping|package/i.test(quote + label)) continue;
    const axes = axesPattern.test(label) ? label.split(new RegExp(separator)).map(fieldKey) : [];
    const measured = parts.map(v => measurementPattern.exec(v));
    const scope = axes.length && productSpec ? "商品" : obs.scope;
    const trailingUnit = measured[measured.length-1]?.[2];
    if (axes.length === parts.length && new Set(axes).size === axes.length && measured.every(m => m && factor(m[2] || obs.unit || trailingUnit))) {
      for (const [i,field] of axes.entries()) {
        const [,value,unit] = measured[i];
        observed.push({...obs,scope,field,value,unit:unit || obs.unit || trailingUnit});
      }
      // Some tables print 长×宽 in one cell and 垂直高度 in the next cell of the same size row.
      if (axes.join("/") === "长度/宽度" && /长(?:度)?\s*[*×x]\s*宽(?:度)?\s*(?:垂直)?高度/i.test(quote)) {
        const at = quote.indexOf(value);
        if (at >= 0 && at === quote.lastIndexOf(value)) {
          const next = new RegExp("^\\s+(\\d+(?:\\.\\d+)?)\\s*" + unitPattern + "(?![a-z])","i")
            .exec(quote.slice(at + value.length));
          if (next) observed.push({...obs,scope,field:"高度",value:next[1],unit:next[2]});
        }
      }
    } else if (scope === "商品") {
      hints.push({size:obs.size,field:label,value,unit:obs.unit || "",quote,path:obs.path});
    }
  }
  function sizeName(raw) {
    const label = clean(raw).replace(/^(?:尺码|尺寸|size)\s*[:：]?\s*/i,"");
    const compact = label.replace(/^((?:\d+)?X+)\s*\/\s*([LS])\b/i,"$1$2");
    const combo = /^((?:\d+X[LS]|X*[LS]|M)(?:\s*\/\s*(?:\d+X[LS]|X*[LS]|M))+)(?![A-Za-z])/i.exec(compact);
    if (combo) return combo[1].toUpperCase().replace(/\s+/g,"");
    const match = /^(\d+X[LS]|X{0,8}[LS]|M|均码|通码|one\s*size)(?![A-Za-z])/i.exec(compact);
    if (!match) return label.split(/[|:：]|(?:胸围|颈围|背长|建议体重|参考图)/)[0].trim();
    const base = match[1].toUpperCase();
    if (/^X{2,}[LS]$/.test(base)) return (base.length - 1) + "X" + base.slice(-1);
    return base;
  }
  function rank(name) {
    if (name === "M") return 0;
    const m = /^(?:(\d*)X)?([LS])$/.exec(name);
    return m ? (m[2] === "L" ? 1 : -1) * (1 + (m[1] === undefined ? 0 : Number(m[1] || 1))) : null;
  }
  const validTemplate = template.status === "selected" && Boolean(template.sizeTemplateId && template.sizeTemplateSource);
  const templateColumns = validTemplate ? list(template.columns) : [];
  const requiredCols = templateColumns.filter(c => c.necessary);
  const multiplier = (field,unit) => fieldKey(field) === "净重" ? gramsPerUnit(unit) : factor(unit);
  const unsupported = requiredCols.filter(c => !multiplier(c.name,c.unit) || c.isRange !== false).map(c => c.name);
  const usable = templateColumns.filter(c => multiplier(c.name,c.unit) && c.isRange === false);
  const chosen = usable.filter(c => !requiredCols.length || c.necessary || c.selected || template.selectedColumnsOnly);
  const fields = chosen.map(c => c.name);
  const gramFields = fields.filter(f => fieldKey(f) === "净重");
  const axes = record => list(record.saleAttributes).filter(a => /^(尺码|尺寸|大小|size)$/i.test(clean(a?.name)));
  const draftAxes = axes(draft);
  const skuSizes = {};
  for (const sku of Object.keys(draft.skuMap || {})) {
    const keys = sku.split(";").filter(Boolean);
    const values = draftAxes.length === 1 ? list(draftAxes[0].values).filter(v => keys.includes(v.skuKey)) : [];
    skuSizes[sku] = values.length === 1 ? sizeName(values[0].name) : "";
  }
  if (!Object.keys(skuSizes).length) for (const sku of list(product.skus)) {
    if (!sku?.id) continue;
    const variants = list(sku.variants).filter(v => /^(尺码|尺寸|大小|size)$/i.test(clean(v.name)));
    skuSizes[sku.id] = sizeName(sku.size || (variants.length === 1 ? variants[0].value : ""));
  }
  const selectedSizes = Object.values(skuSizes).filter(Boolean);
  const axisLabels = draftAxes.length === 1 ? list(draftAxes[0].values).map(v => sizeName(v.name)).filter(Boolean) : [];
  const draftLabels = [...new Set(selectedSizes.length ? selectedSizes : axisLabels)];
  const supplierLabels = new Set();
  for (const [key,v] of Object.entries(source.sizeMap || {})) supplierLabels.add(sizeName(v?.name || key));
  for (const axis of axes(source)) for (const v of list(axis.values)) supplierLabels.add(sizeName(v.name));
  supplierLabels.delete("");
  const oldCharts = list(draft.sizeCharts).filter(c => (!c.sizeTemplateId || !validTemplate ||
    String(c.sizeTemplateId) === String(template.sizeTemplateId)) && (!c.sizeTemplateSource || !validTemplate ||
    c.sizeTemplateSource === template.sizeTemplateSource));
  const oldLabels = oldCharts.flatMap(c => list(c.sizeItems).map(row => sizeName(row.sizeName))).filter(Boolean);
  const bogusSize = /^(?:\d+(?:[.,]\d+)?\s*(?:cm|mm|厘米|毫米)?\s*[*×x]|(?:约|建议(?:体重)?|适合|小于|大于|≤|≥|<|>)?\s*\d+(?:[.,]\d+)?(?:\s*[-–—~至～]\s*\d+(?:[.,]\d+)?)?\s*(?:cm|mm|in(?:ch(?:es)?)?|m|厘米|毫米|公分|英寸|米|kg|g|lbs?|斤|公斤|千克|克|磅)(?:以?[内外上下])?$)/i;
  const paperLabels = observed.map(o => sizeName(o.size)).filter(name => name && !bogusSize.test(name));
  const hasVariants = Object.keys(skuSizes).length > 1;
  const photoLabels = required && hasVariants ? paperLabels.filter(s => !/^(?:均码|通码|one\s*size)$/i.test(s)) : paperLabels;
  let sizes = draftLabels.length ? draftLabels : [...new Set([...supplierLabels, ...oldLabels, ...(supplierLabels.size ? [] : photoLabels)])];
  const bySaleVariant = required && !sizes.length;
  if (bySaleVariant) {
    // A non-sized item still has sale variants, each of which may have different dimensions.
    const variants = list(draft.saleAttributes).filter(axis => !draftAxes.includes(axis));
    const skuKeys = Object.keys(skuSizes);
    for (const key of skuKeys) {
      const tokens = key.split(";").filter(Boolean);
      const names = variants.flatMap(axis => list(axis.values).filter(v => tokens.includes(v.skuKey)).map(v => clean(v.name)));
      const normalized = list(product.skus).find(s => s?.id === key);
      const fallback = list(normalized?.variants).map(v => clean(v.value)).filter(Boolean);
      skuSizes[key] = (names.length ? names : fallback).filter(Boolean).join(" / ") ||
        (skuKeys.length === 1 ? "均码" : key);
    }
    sizes = [...new Set(Object.values(skuSizes))];
    if (!sizes.length) sizes = ["均码"];
  }
  // Supplier records often contain a dedicated "尺寸：55*40*56" line even if OCR found no table.
  // Only labelled whole-product entries qualify. Unspecified units or axis order are hints for estimation.
  if (required) {
    const axisList = dimension + "(?:" + separator + dimension + "){2}";
    const axisLabel = new RegExp(axisList,"i");
    const productSize = /^(?:产品|商品|成品|实物)?(?:整体|外部)?尺寸$/;
    const tuple = new RegExp("^\\d+(?:\\.\\d+)?\\s*" + unitPattern + "?(?:" + separator +
      "\\d+(?:\\.\\d+)?\\s*" + unitPattern + "?){2}$","i");
    const singleSku = Object.keys(skuSizes).length <= 1 && sizes.length === 1;
    for (const [prefix,record] of [["detail",draft],["source",source]]) {
      for (const field of ["notesText","descriptionText"]) {
        if (typeof record[field] !== "string") continue;
        let inOtherSection = false;
        for (const raw of record[field].split(/\r\n?|\n/)) {
          const quote = clean(raw);
          if (/^(?:包装|物流|运输|内腔|内部|内胆|配件|包装箱|外箱)(?:信息|规格|参数|尺寸|说明)?[:：]?$/.test(quote)) inOtherSection = true;
          if (/^(?:商品|产品|成品|实物)(?:信息|规格|参数|尺寸|说明)?[:：]?$/.test(quote)) inOtherSection = false;
          const colon = quote.indexOf(":");
          if (colon < 0) continue;
          const label = quote.slice(0,colon).trim(), value = quote.slice(colon+1).trim();
          if (!tuple.test(value) || (inOtherSection && !/^(?:商品|产品|成品|实物)/.test(label))) continue;
          const axis = label.match(axisLabel)?.[0] || "";
          const unitInLabel = label.match(new RegExp("\\(\\s*"+unitPattern+"\\s*\\)","i"));
          // Removing only understood qualifiers leaves the label available for strict scope validation.
          const subject = label.replace(axis,"").replace(unitInLabel?.[0] || "", "").replace(/[()\s]/g,"");
          if (!(productSize.test(subject) || (!subject && axis))) continue;
          const parts = value.split(new RegExp(separator)).map(v => measurementPattern.exec(v));
          if (parts.some(v => !v)) continue;
          const unit = unitInLabel?.[1] || parts[parts.length-1][2] || "";
          const row = singleSku ? sizes[0] : "";
          const path = prefix + "." + field;
          if (row && axis && parts.every(v => factor(v[2] || unit))) {
            const axes = axis.split(new RegExp(separator)).map(fieldKey);
            if (new Set(axes).size !== 3) continue;
            parts.forEach((v,i) => observed.push({size:row,field:axes[i],value:v[1],unit:v[2] || unit,
              quote,path,scope:"商品",source:"text"}));
          } else {
            hints.push({size:row,field:axis || "商品尺寸",value,unit,quote,path,
              numeric_values:parts.map(v => Number(v[1])),axis_order:axis ? axis.split(new RegExp(separator)).map(fieldKey) : []});
          }
        }
      }
    }
  }
  const garmentPattern = /礼服|婚纱|燕尾服|犬衣|猫衣|狗衣|狗狗?衣服|猫咪?衣服|宠物衣服?|狗狗?服装|猫咪?服装|宠物服装?|宠物服(?!务)|狗服饰|猫服饰|宠物服饰|变装|狗西装|猫西装|宠物西装|(?:春|夏|秋|冬|秋冬|春夏|新年|圣诞|唐|亲子)装(?![饰扮备配箱包袋])|棉衣|冲锋衣|卫衣|毛衣|雨衣|雨披|救生衣|游泳衣|睡衣|防晒衣|外套|夹克|马甲|四脚衣|两脚衣|连衣裙|连体裙|胸背|背心/i;
  if (!validTemplate || (required && !fields.length)) {
    const garment = garmentPattern.test(category + title);
    const tableware = /猫碗|狗碗|食盆|食具|陶瓷碗/.test(category + title);
    const home = /窝|猫爬架|笼|宠物垫/.test(category + title);
    const defaults = garment ? ["胸围","颈围","背长"] : tableware ? ["碗口直径","高度"] : ["长度","宽度","高度"];
    const names = [];
    if (garment || (required && (tableware || home))) names.push(...defaults);
    for (const r of observed) if (factor(r.unit) && r.scope === "商品" &&
      (!required || sizes.includes(sizeName(r.size))) && !/(体重|重量|包装|建议|[×*])/.test(r.field)) {
      names.push(fieldKey(r.field));
    }
    if (!names.length && (garment || required)) names.push(...defaults);
    for (const name of names) if (!fields.some(f => fieldKey(f) === fieldKey(name))) fields.push(name);
  }
  if (sizes.every(s => rank(s) !== null)) sizes.sort((a,b) => rank(a) - rank(b));
  const ctx = {title,category,fields,sizes,skuSizes,scope:/人体|净体|身体|body measurement/i.test(template.name || "") ? "人体" : "商品",
    ...(validTemplate ? {sizeTemplateId:template.sizeTemplateId,sizeTemplateSource:template.sizeTemplateSource} : {}),
    required, template_required:product.rules?.requiredSizeTemplate ?? null,
    unsupported, provisional_template:!validTemplate, anchors:[], observations:[], missing:[],
    measurement_hints:hints, gramFields, allowEstimatedNetWeight:product.rules?.allowEstimatedNetWeight === true};
  function output(route, images = []) {
    ctx.route = route;
    ctx.missing.forEach((item,i) => { item.id = String(i+1); });
    return {context:JSON.stringify(ctx),route,images};
  }
  const nativeRows = oldCharts.flatMap(c => list(c.sizeItems));
  if (template.status === "unsupported" && product.rules?.requiredSizeTemplate === false
      && !list(draft.sizeCharts).length && !draft.sizeTemplateId) {
    ctx.template_unsupported = true;
    ctx.template_reason = String(template.reason || "").trim();
    return output("complete");
  }
  const nativeComplete = nativeRows.length && sizes.every(s => nativeRows.some(r => sizeName(r.sizeName) === s)) &&
    nativeRows.every(r => requiredCols.every(col => list(r.elementValueList).some(c =>
      String(c.elementId) === String(col.id) && clean(c.elementValue) !== "")));
  if ((nativeComplete && chart.status === "沿用妙手已有尺码表") ||
      (list(chart.rows).length && chart.status === "可生成尺码表" &&
       chart.rows.every(r => fields.every(f => list(r.cells).some(c => fieldKey(c.field) === fieldKey(f) &&
         Number(c[gramFields.includes(f) ? "g" : "mm"]) > 0))))) {
    ctx.existing = true;
    return output("complete");
  }
  if (chart.required === false && !sizes.length && !garmentPattern.test(category + title)) {
    ctx.notApplicable = true;
    return output("complete");
  }
  const observedByCell = new Map();
  function add(size, field, value, unit, path, scope, priority, inferredUnit = false) {
    const key = fieldKey(field);
    if (!sizes.includes(size) || scope !== ctx.scope || !fields.some(f => fieldKey(f) === key)) return;
    const obs = {size,field,value,unit,path};
    ctx.observations.push(obs);
    const match = /^(\d+(?:\.\d+)?)(?:\s*[-–—~至～]\s*(\d+(?:\.\d+)?))?$/.exec(clean(value));
    const mult = multiplier(field,unit);
    if (!match || !mult) return;
    const low = Number(match[1])*mult, high = Number(match[2] || match[1])*mult;
    if (!Number.isFinite(low) || !Number.isFinite(high) || low <= 0 || high < low) return;
    const cellKey = JSON.stringify([size,key]);
    if (!observedByCell.has(cellKey)) observedByCell.set(cellKey,[]);
    observedByCell.get(cellKey).push({low,high,path,priority,inferredUnit});
  }
  for (const c of oldCharts) for (const row of list(c.sizeItems)) for (const cell of list(row.elementValueList)) {
    const col = templateColumns.find(col => String(col.id) === String(cell.elementId));
    if (col) add(sizeName(row.sizeName),col.name,cell.elementValue,col.unit,"detail.sizeCharts",ctx.scope,0);
  }
  if (gramFields.length) {
    // Miaoshou SKU netWeight and weight are grams. Only netWeight can supply a reported value.
    ctx.grossWeightBounds = {};
    const soleSize = draftAxes.length === 1 && axisLabels.length === 1 && !selectedSizes.length ? axisLabels[0] : "";
    for (const [sku, rawSize] of Object.entries(skuSizes)) {
      const size = rawSize || soleSize;
      const record = draft.skuMap?.[sku];
      if (!record || !size) continue;
      if (Number(record.netWeight) > 0)
        add(size,"净重",record.netWeight,"g","detail.skuMap."+sku+".netWeight","商品",0);
      const gross = Number(record.weight);
      if (Number.isFinite(gross) && gross > 0)
        ctx.grossWeightBounds[size] = Math.min(ctx.grossWeightBounds[size] || gross,gross);
    }
  }
  function inferredTextUnit(o) {
    if (o.source !== "text") return false;
    const parts = clean(o.quote).split(/[;,，；\n]/);
    const part = parts.find(s => sizeName(s.trim().replace(/^尺码\s*[:：]?\s*/, "")) === sizeName(o.size)) || (parts.length === 1 ? parts[0] : "");
    return !/厘米|毫米|公分|英寸|(?:^|[^a-z])(?:cm|mm|in(?:ch(?:es)?)?|m)(?![a-z])/i.test(part);
  }
  for (const o of observed) {
    const priority = o.path?.startsWith("detail.sizeCharts.") ? 0 : o.source === "text" ? 1 : 2;
    if (fieldKey(o.field) === "净重") {
      // Require a quoted net label and matching number/unit together. A nearby pet or
      // shipping weight in the same table cannot establish the product's net mass.
      const quoted = /(?:净重|net\s*weight)\s*[:：=]?\s*(\d+(?:\.\d+)?)\s*(kg|g|千克|公斤|克)(?![a-z])/i;
      const match = quoted.exec(clean(o.quote));
      if (match && Number(match[1]) * gramsPerUnit(match[2]) === Number(o.value) * gramsPerUnit(o.unit))
        add(sizeName(o.size),o.field,o.value,o.unit,o.path,o.scope,priority);
      continue;
    }
    if (required && o.scope === "商品" && !sizes.includes(sizeName(o.size)) && factor(o.unit)) {
      // E.g. 小号/大号 printed on photos must not be silently bound to sale sizes M/L.
      hints.push({size:o.size,field:o.field,value:o.value,unit:o.unit,quote:o.quote,path:o.path});
    }
    add(sizeName(o.size),o.field,o.value,o.unit,o.path,o.scope,priority,inferredTextUnit(o));
  }
  for (const size of sizes) for (const field of fields) {
    const values = observedByCell.get(JSON.stringify([size,fieldKey(field)])) || [];
    // A single scalar in the supplier's SKU specification takes priority over a range in a gallery image.
    values.sort((a,b) => a.priority - b.priority || Number(a.low !== a.high) - Number(b.low !== b.high) || Number(a.inferredUnit) - Number(b.inferredUnit));
    const first = values[0];
    if (!first || values.some(v => v.priority === first.priority && (v.low === v.high) === (first.low === first.high) &&
        v.inferredUnit === first.inferredUnit && (v.low !== first.low || v.high !== first.high))) {
      const unit = gramFields.includes(field) ? "g" : "mm";
      if (unit === "g" && (!ctx.allowEstimatedNetWeight || values.length)) {
        (ctx.blocked || (ctx.blocked=[])).push({size,field,
          reason:values.length ? "同尺码净重资料冲突" : "缺少净重实据且未启用净重估算"});
      } else ctx.missing.push({size,field,unit});
      continue;
    }
    const midpoint = first.low !== first.high;
    const conflict = values.some(v => v.low !== first.low || v.high !== first.high);
    const reason = [midpoint ? "原资料给出范围，取中值以符合模板单值列" : "采用来源中的单值",
      first.inferredUnit ? "该尺码未单列单位，沿用同一来源的单位" : "",
      conflict ? "其他来源另有数值，保留在原始观测中" : ""].filter(Boolean).join("；");
    const unit = gramFields.includes(field) ? "g" : "mm";
    if (unit === "g" && ((midpoint && !ctx.allowEstimatedNetWeight) ||
        ctx.grossWeightBounds?.[size] && first.high > ctx.grossWeightBounds[size])) {
      (ctx.blocked || (ctx.blocked=[])).push({size,field,reason:"净重范围或数值与已知毛重不符，需要核实"});
      continue;
    }
    ctx.anchors.push({size,field,[unit]:Number(((first.low+first.high)/2).toFixed(4)),
      basis:midpoint || first.inferredUnit ? "estimated" : "reported",reason,paths:[first.path]});
  }
  if (sizes.length && fields.length && !ctx.missing.length) return output("complete");
  if (validTemplate && !fields.length) return output("complete");
  if (ctx.anchors.length || ctx.observations.length) return output("text");

  const pictures = new Set(), pictureSizes = new Map();
  const failedPaths = new Set(list(chart.image_search?.failed_paths));
  const failedUrls = new Set();
  function picture(item, path, size) {
    const u = clean(typeof item === "string" ? item : item?.url || item?.imgUrl).replace(/^\/\//,"https://");
    if (failedPaths.has(path)) failedUrls.add(u);
    if (!/^https?:\/\/[^\s/@?#\\]+(?:[/?#][^\s\\]*)?$/i.test(u)) return;
    pictures.add(u);
    if (size) {
      if (!pictureSizes.has(u)) pictureSizes.set(u,new Set());
      pictureSizes.get(u).add(size);
    }
  }
  if (!bySaleVariant) picture(list(draft.imgUrls)[0], "detail.imgUrls.0");
  for (const [key,row] of Object.entries(draft.skuMap || {})) picture(row?.imgUrl,"detail.skuMap."+key+".imgUrl",skuSizes[key]);
  if (bySaleVariant) picture(list(draft.imgUrls)[0], "detail.imgUrls.0");
  for (const [key,row] of Object.entries(source.colorMap || {})) {
    picture(row?.imgUrl,"source.colorMap."+key+".imgUrl");
    list(row?.imgUrls).forEach((v,i) => picture(v,"source.colorMap."+key+".imgUrls."+i));
  }
  for (const [prefix,record] of [["source",source],["detail",draft]]) {
    list(record.imgUrls).forEach((v,i) => picture(v,prefix+".imgUrls."+i));
  }
  list(product.images).forEach((v,i) => {
    if (!v?.role || /sku|main|gallery|variant|主图|款式/i.test(v.role)) picture(v,"images."+i);
  });
  for (const [prefix,record] of [["detail",draft],["source",source]]) {
    list(record.goodsLayerDecorationReqs).forEach((v,i) => picture(v?.content?.imgUrl,prefix+".goodsLayerDecorationReqs."+i+".content.imgUrl"));
    for (const field of ["notes","description"]) {
      const tags = String(record[field] || "").match(/<img\b[^>]*>/gi) || [];
      tags.forEach((tag,i) => {
        const match = /\s(?:data-original|data-src|src)\s*=\s*["']([^"']+)["']/i.exec(tag);
        if (match) picture(match[1].replace(/&amp;/g,"&"),prefix+"."+field+".img."+i);
      });
    }
  }
  const picked = [...pictures].filter(url => !failedUrls.has(url)).slice(0,3);
  ctx.image_rows = picked.map((url,index) => ({image:index+1,sizes:[...(pictureSizes.get(url) || [])]}));
  if (!picked.length && sizes.length && fields.length && (clean(title) || clean(category))) {
    ctx.text_only = true;
    return output("text");
  }
  if (!picked.length) ctx.noPictures = true;
  return output(picked.length ? "vision" : "complete",picked);
}
