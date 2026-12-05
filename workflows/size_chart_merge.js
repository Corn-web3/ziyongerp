// Coze code node. Also used after text extraction to decide whether vision is still needed.
async function main({params}) {
  function parse(value) {
    if (typeof value !== "string") return value;
    try { return JSON.parse(value.trim().replace(/^\x60\x60\x60(?:json)?\s*|\s*\x60\x60\x60$/gi, "")); }
    catch { return null; }
  }
  const ctx = parse(params.context);
  if (!ctx || !Array.isArray(ctx.texts) || !Array.isArray(ctx.image_paths)) throw Error("缺少尺码表来源信息");
  const tasks = Array.isArray(params.image_tasks) ? params.image_tasks : [];
  const textSources = new Map(ctx.texts.map(s => [s.path, s]));
  const imagePaths = new Set(ctx.image_paths);
  const urls = new Map(tasks.map(parse).filter(Boolean).map(item => [item.path, item.url]));
  const template = ctx.template || {};
  const report = {status: "未找到尺码数据", required: ctx.required ?? null, rows: [], observations: [], issues: []};
  const issues = new Set();
  if (ctx.existing) {
    report.status = "沿用妙手已有尺码表";
    return {size_chart: JSON.stringify(report), image_tasks: []};
  }
  const compact = x => String(x ?? "").normalize("NFKC").replace(/\s+/g,"").toLowerCase();
  const mmPerUnit = {mm:1, 毫米:1, cm:10, 厘米:10, 公分:10, m:1000, 米:1000, in:25.4, inch:25.4, inches:25.4, 英寸:25.4};
  function sizeKey(label) {
    return compact(label).replace(/[:：]?[(（【]?(?:尺码|尺寸)?参考(?:选项)?图[)）】]?$/, "");
  }
  function columnKey(name) {
    const key = compact(name);
    return ({胸围全围:"胸围", 长:"长度", length:"长度", 宽:"宽度", width:"宽度", 高:"高度", height:"高度"})[key] ?? key;
  }
  function sourceHasUnit(value, text) {
    const unit = compact(value);
    const matchers = {1:/毫米|millimet(?:er|re)s?|(?:^|[^a-z])mm(?![a-z])/i,
      10:/厘米|公分|centimet(?:er|re)s?|(?:^|[^a-z])cm(?![a-z])/i,
      1000:/(?<!厘|毫)米|(?:^|[^a-z])m(?:et(?:er|re)s?)?(?![a-z])/i,
      25.4:/英寸|(?:^|[^a-z])(?:in|inch|inches)(?![a-z])/i};
    return matchers[mmPerUnit[unit]]?.test(String(text).normalize("NFKC")) || false;
  }
  function measure(row) {
    const val = compact(row.value);
    const factor = mmPerUnit[compact(row.unit)];
    if (!factor || !/^\d+(?:\.\d+)?$/.test(val) || Number(val) <= 0) return null;
    const mm = Number((Number(val) * factor).toFixed(6));
    return Number.isFinite(mm) && mm > 0 ? mm : null;
  }

  const seen = new Set();
  function ingest(raw, kind) {
    const read = parse(raw);
    if (!read || !Array.isArray(read.observations)) {
      issues.add(kind === "image" ? "有图片识别结果无法读取" : "文字提取结果无法读取");
      return;
    }
    const allowed = kind === "image" && Array.isArray(read.checked_paths) ? new Set(read.checked_paths) : null;
    if (Array.isArray(read.failed_paths) && read.failed_paths.length) issues.add("有图片未能识别");
    for (const item of read.observations) {
      if (!item || typeof item !== "object") continue;
      const row = {};
      for (const k of ["path","size","field","value","unit","scope","quote"]) {
        row[k] = typeof item[k] === "string" || (k === "value" && typeof item[k] === "number") ? String(item[k]).trim() : "";
      }
      if (!row.size || !row.field || !row.quote || !/\d/.test(compact(row.value))) continue;
      const source = textSources.get(row.path);
      if (kind === "text" && (!source || !compact(source.text).includes(compact(row.quote)))) {
        issues.add("有文字提取结果未能对照来源原文");
        continue;
      }
      if (kind === "image" && (!imagePaths.has(row.path) || (allowed && !allowed.has(row.path)))) {
        issues.add("有图片提取结果未能对应输入图片");
        continue;
      }
      const values = compact(row.value).match(/\d+(?:\.\d+)?/g) || [];
      const quoted = new Set((compact(row.quote).match(/\d+(?:\.\d+)?/g) || []).map(Number));
      if (values.some(v => !quoted.has(Number(v)))) {
        issues.add("有提取数值与引用原文不符");
        continue;
      }
      if (/包装(?:后的?)?(?:尺寸|长度|宽度|高度|长宽高)|外[包装箱]+尺寸|毛重|shipping dimensions?|package dimensions?/i.test(row.quote)) {
        issues.add("发现包装测量值，已从商品尺码中排除");
        continue;
      }
      if (kind === "text" && mmPerUnit[compact(row.unit)] && !sourceHasUnit(row.unit, source.text)) {
        row.unit = "";
        issues.add("有文字来源未注明可核对的尺码单位");
      }
      if (!["商品","人体","宠物身体","未知"].includes(row.scope)) row.scope = "未知";
      if (kind === "text" && source.sku) row.sku = source.sku;
      if (kind === "image" && urls.has(row.path)) row.url = urls.get(row.path);
      row.source = kind;
      const key = JSON.stringify(row);
      if (!seen.has(key)) { seen.add(key); report.observations.push(row); }
    }
  }
  if (params.text_report) ingest(params.text_report, "text");
  for (const raw of params.image_reports || []) ingest(raw, "image");

  const skus = Object.entries(ctx.sizes || {});
  const columns = Array.isArray(template.columns) ? template.columns : [];
  const required = columns.filter(col => col.necessary);
  const selected = template.status === "selected" && template.sizeTemplateId && template.sizeTemplateSource && columns.length;
  const usable = skus.length && skus.every(([key,label]) => Boolean(key && sizeKey(label)));
  if (report.observations.length && !selected) issues.add("尚无可唯一对应的妙手尺码模板");
  if (report.observations.length && !usable) issues.add("无法逐款对应草稿销售规格中的尺码");
  if (selected && !usable && report.observations.length) {
    for (const col of required) {
      if (!report.observations.some(obs => columnKey(obs.field) === columnKey(col.name)))
        issues.add("已找到的尺码资料缺少必填列：" + col.name);
    }
  }
  if (selected) {
    report.sizeTemplateId = template.sizeTemplateId;
    report.sizeTemplateSource = template.sizeTemplateSource;
  }

  // Keep uncertain and range measurements visible even where no safe writeback row exists.
  const sourceValues = new Map();
  for (const obs of report.observations) {
    const key = JSON.stringify([sizeKey(obs.size), columnKey(obs.field), obs.scope, obs.sku || ""]);
    const values = sourceValues.get(key) || new Set();
    const mm = measure(obs);
    values.add(mm !== null ? mm : compact(obs.value + obs.unit));
    if (values.size > 1) issues.add(obs.size + " 的" + obs.field + "有不同来源数值");
    sourceValues.set(key, values);
  }
  if (selected && usable && report.observations.length) {
    const bySku = new Map(skus.map(([key]) => [key, []]));
    // Optional columns can only be included when every SKU has data for that column.
    for (const col of columns) {
      const byColumn = new Map();
      const scope = /人体|净体|身体|body measurement/i.test(String(template.name || "") + " " + col.name) ? "人体" : "商品";
      for (const [sku, size] of skus) {
        const rows = report.observations.filter(r => (!r.sku || r.sku === sku) && sizeKey(r.size) === sizeKey(size) && columnKey(r.field) === columnKey(col.name));
        if (!rows.length) {
          if (col.necessary) issues.add(size + " 缺少" + col.name);
          continue;
        }
        const first = measure(rows[0]);
        if (col.isRange !== false || !mmPerUnit[compact(col.unit)] || first === null ||
            rows.some(r => r.scope !== scope || measure(r) !== first)) {
          if (col.necessary) issues.add(size + " 的" + col.name + "需核对数值、单位、范围或测量对象");
          continue;
        }
        byColumn.set(sku, {field: col.name, mm: first, scope, paths: [...new Set(rows.map(r => r.path))]});
      }
      if (byColumn.size === skus.length) for (const [sku,cell] of byColumn) bySku.get(sku).push(cell);
    }
    const rows = [];
    const bySize = new Map();
    for (const [sku, size] of skus) {
      const cells = bySku.get(sku);
      const signature = JSON.stringify(cells.map(c => [c.field,c.mm,c.scope]));
      if (bySize.has(sizeKey(size)) && bySize.get(sizeKey(size)) !== signature) issues.add(size + " 的不同款式测量值不一致");
      bySize.set(sizeKey(size), signature);
      const rowScopes = new Set(cells.map(c => c.scope));
      if (cells.length && rowScopes.size !== 1) issues.add("同一尺码表混有不同测量对象");
      if (cells.length && required.every(c => cells.some(cell => cell.field === c.name))) {
        rows.push({sku, scope: cells[0].scope, cells: cells.map(({field,mm,paths}) => ({field,mm,paths}))});
      }
    }
    if (!issues.size && rows.length === skus.length) report.rows = rows;
  }
  if (report.rows.length) report.status = "可生成尺码表";
  else if (report.observations.length || issues.size) report.status = "待核实";
  if (!report.observations.length && !issues.size) issues.add("已读取的资料中没有可确认的尺码数值");
  report.issues = [...issues];
  return {size_chart: JSON.stringify(report), image_tasks: report.rows.length ? [] : tasks};
}
