// Coze code node: gather product evidence, keeping image URLs out of the text model's prompt.
async function main({ params }) {
  const input = typeof params.input === "string" ? JSON.parse(params.input) : params.input;
  const unwrap = x => x?.result === "success" ? x.data : x;
  const product = unwrap(input) || {};
  const envelope = unwrap(product.detail || product.draft || product);
  const draft = envelope.shopCollectItemInfo || envelope;
  const sourceEnvelope = unwrap(product.source) || {};
  const source = sourceEnvelope.editCommonCollectBoxDetail || sourceEnvelope;
  const list = x => Array.isArray(x) ? x : [];
  const texts = [];
  const template = product.rules?.sizeChartTemplate || {};
  const columns = list(template.columns);
  const found = new Map();
  const sizeTerms = /净重|net\s*weight|尺码|尺寸|胸围|颈围|领围|腰围|背长|衣长|肩宽|长度|宽度|高度|适合体重|size|bust|chest|neck|back\s*length|measurement|[\d.]\s*(?:cm|mm|厘米|毫米)/i;
  const sizeWord = /尺码表|尺寸表|尺码参考|尺寸参考|size[_ -]*(?:chart|guide|table)|measurement[_ -]*chart/i;

  function text(path, value, sku) {
    if (typeof value !== "string" || !value.trim()) return;
    const content = value.trim().replace(/[ \t]+/g, " ");
    if (sizeTerms.test(content)) texts.push({path, text: content, ...(sku ? {sku} : {})});
  }
  function url(value) {
    if (typeof value !== "string") return "";
    const s = value.trim().replace(/^\/\//, "https://").replace(/&amp;/gi, "&");
    return /^https?:\/\/[^\s/@?#\\]+(?:[/?#][^\s\\]*)?$/i.test(s) ? s : "";
  }
  function image(path, value, priority, label = "") {
    const address = url(typeof value === "string" ? value : value?.imgUrl || value?.url);
    if (!address) return;
    const rank = sizeWord.test(label + " " + address.split("?")[0]) ? Math.min(priority, 1) : priority;
    const old = found.get(address);
    if (!old || rank < old.rank) found.set(address, {path, url: address, rank});
  }
  function description(path, raw) {
    if (typeof raw !== "string" || !raw.trim()) return;
    const html = raw.replace(/<!--[\s\S]*?-->|<(script|style)\b[^>]*>[\s\S]*?<\/\1>/gi, "");
    const tags = html.match(/<img\b[^>]*>/gi) || [];
    for (const [i, tag] of tags.entries()) {
      if (/\s(?:width|height)\s*=\s*["']?[01](?:px)?(?:["'\s>])/i.test(tag)) continue;
      const attr = name => new RegExp("\\s" + name + "\\s*=\\s*(?:\"([^\"]+)\"|'([^']+)'|([^\"'\\s>]+))", "i").exec(tag)?.slice(1).find(Boolean);
      const imageUrl = [attr("data-original"), attr("data-src"), attr("src")].find(value => url(value));
      image(path + ".img." + i, imageUrl, 2, [attr("alt"), attr("title")].join(" "));
    }
    const content = html.replace(/<\/(?:p|div|tr|li)>|<br\s*\/?>/gi, "\n")
      .replace(/<\/(td|th)>/gi, " | ").replace(/<[^>]+>/g, " ")
      .replace(/&nbsp;|&#160;/gi, " ").replace(/&amp;/gi, "&").replace(/\n\s*\n/g, "\n");
    text(path, content);
  }

  const sizeAxes = list(draft.saleAttributes).filter(a => /^(?:尺码|尺寸|大小|size)$/i.test(String(a?.name || "").trim()));
  const sizes = {};
  for (const key of Object.keys(draft.skuMap || {})) {
    const tokens = key.split(";").filter(Boolean);
    const matches = sizeAxes.length === 1 ? list(sizeAxes[0].values).filter(v => tokens.includes(v.skuKey)) : [];
    sizes[key] = matches.length === 1 && typeof matches[0].name === "string" ? matches[0].name.trim() : "";
  }
  if (!Object.keys(sizes).length) for (const sku of list(product.skus)) {
    if (!sku?.id) continue;
    const variant = list(sku.variants).filter(v => /^(尺码|尺寸|大小|size)$/i.test(v?.name || ""));
    sizes[sku.id] = String(sku.size || (variant.length === 1 ? variant[0].value : "") || "");
  }
  function chartEvidence(path, raw) {
    if (!raw) return;
    if (typeof raw === "string") {
      if (url(raw)) return image(path, raw, 0);
      if (/^[\[{]/.test(raw.trim())) {
        try { return chartEvidence(path, JSON.parse(raw)); } catch { /* Read malformed JSON as source text. */ }
      }
      return description(path, raw);
    }
    const charts = Array.isArray(raw) ? raw : [raw];
    for (const [i,chart] of charts.entries()) {
      if (!chart || typeof chart !== "object") { chartEvidence(path + "." + i, chart); continue; }
      for (const k of ["url", "imgUrl", "image_url", "image"]) image(path + "." + i + "." + k, chart[k], 0);
      if (Array.isArray(chart.sizeItems)) {
        for (const [j,row] of chart.sizeItems.entries()) for (const [n,cell] of list(row?.elementValueList).entries()) {
          const col = columns.find(c => String(c.id) === String(cell?.elementId));
          const sameTemplate = !chart.sizeTemplateId || String(chart.sizeTemplateId) === String(template.sizeTemplateId);
          const data = [row?.sizeName, sameTemplate && col ? col.name : "元素 " + cell?.elementId,
            cell?.elementValue, sameTemplate && col ? col.unit : ""].join(" ");
          texts.push({path:path+"."+i+".sizeItems."+j+".elementValueList."+n,text:data});
        }
      } else {
        // Keep header, unit and rows together for structured supplier tables of different shapes.
        const content = JSON.stringify(chart, (k,v) =>
          /^(?:template|examples?|sample|url|image_url|imgUrl|image)$/i.test(k) ? undefined : v);
        if (content !== "{}" && /\d/.test(content)) texts.push({path:path+"."+i, text:content});
      }
    }
  }
  const links = new Map(Object.entries(product.sku_mapping || {}).map(([k, v]) => [v, k]));
  for (const [prefix, record] of [["detail", draft], ["source", source]]) {
    description(prefix + ".notes", record.notes);
    description(prefix + ".notesText", record.notesText);
    description(prefix + ".description", record.description);
    text(prefix + ".title", record.title);
    list(record.imgUrls).forEach((v,i) => image(prefix + ".imgUrls." + i, v, 4));
    list(record.goodsLayerDecorationReqs).forEach((row,i) => {
      const path = prefix + ".goodsLayerDecorationReqs." + i + ".content";
      image(path + ".imgUrl", row?.content?.imgUrl, 2, row?.content?.alt);
      description(path + ".text", typeof row?.content === "string" ? row.content : row?.content?.text);
    });
    for (const field of ["sourceAttrs", "attributes"]) {
      const attributes = record[field];
      for (const [key, attr] of Object.entries(attributes || {})) {
        if (typeof attr === "string") text(prefix + "." + field + "." + key, key + " " + attr);
        else if (attr && typeof attr === "object") {
          const value = attr.value ?? attr.values ?? attr.valueName;
          if (value != null) text(prefix + "." + field + "." + key, (attr.name || key) + " " + (typeof value === "string" ? value : JSON.stringify(value)));
        }
      }
    }
    for (const [key, sku] of Object.entries(record.skuMap || {})) {
      const path = prefix + ".skuMap." + key;
      const knownSku = prefix === "detail" ? key : links.get(key);
      text(path, [prefix === "source" ? key : "", sku?.name, sku?.notes].filter(Boolean).join(" "), knownSku);
      image(path + ".imgUrl", sku?.imgUrl, 3, sku?.name);
    }
    for (const field of ["sizeMap", "colorMap"]) {
      for (const [key, option] of Object.entries(record[field] || {})) {
        const path = prefix + "." + field + "." + key;
        text(path, [key, option?.name, option?.notes].filter(Boolean).join(" "));
        image(path + ".imgUrl", option?.imgUrl, 3, option?.name);
        list(option?.imgUrls).forEach((v,i) => image(path + ".imgUrls." + i, v, 3, option?.name));
      }
    }
    list(record.saleAttributes).forEach((axis,i) => list(axis?.values).forEach((v,j) => {
      const path = prefix + ".saleAttributes." + i + ".values." + j;
      text(path, String(axis.name || "") + " " + String(v?.name || ""));
      list(v?.imgUrls).forEach((img,k) => image(path + ".imgUrls." + k, img, 3, v?.name));
    }));
    chartEvidence(prefix + ".sizeChart", record.sizeChart);
    chartEvidence(prefix + ".sizeCharts", record.sizeCharts);
  }
  chartEvidence("size_chart", product.size_chart);
  for (const [i,item] of list(product.images).entries()) {
    const priority = ({size_chart:0, description:2, sku:3, variant:3, gallery:4})[item?.role] ?? 4;
    image("images." + i, item?.url || item, priority, item?.reference || "");
  }
  const charts = list(draft.sizeCharts);
  function sizeLabel(value) {
    if (typeof value !== "string" && typeof value !== "number") return "";
    const name = String(value).normalize("NFKC").trim().toUpperCase()
      .replace(/^(?:尺码|尺寸|SIZE)\s*[:：]?\s*/, "")
      .replace(/[\s|:;,/（(【-]*(?:胸围|颈围|领围|背长|腰围|衣长|建议体重|尺寸参考|参考图|CHEST|NECK|BACK\s+LENGTH).*$/, "")
      .trim();
    const letters = /^(X*)[\s/-]?([LS])(?:码|号)?$/.exec(name);
    if (letters) return (letters[1].length > 1 ? letters[1].length + "X" : letters[1]) + letters[2];
    const numbered = /^(\d+)X([LS])(?:码|号)?$/.exec(name);
    if (numbered) return (Number(numbered[1]) === 1 ? "" : Number(numbered[1])) + "X" + numbered[2];
    return /^(?:M码|M号)$/.test(name) ? "M" : name;
  }
  const expectedSizes = new Set(Object.values(sizes).map(sizeLabel).filter(Boolean));
  if (!expectedSizes.size) {
    const draftOptions = sizeAxes.flatMap(axis => list(axis.values).map(v => v?.name));
    const sourceOptions = Object.entries(source.sizeMap || {}).map(([key,v]) =>
      typeof v === "string" ? v : v?.name || key);
    for (const axis of list(source.saleAttributes)) {
      if (/^(?:尺码|尺寸|大小|size)$/i.test(String(axis?.name || "").trim()))
        sourceOptions.push(...list(axis.values).map(v => v?.name ?? v?.value));
    }
    const canonical = list(product.skus).flatMap(sku => [
      sku?.size, ...list(sku?.variants).filter(v => /^(尺码|尺寸|大小|size)$/i.test(v?.name || "")).map(v => v.value),
    ]);
    const namedDraftOptions = draftOptions.map(sizeLabel).filter(Boolean);
    for (const name of namedDraftOptions.length ? namedDraftOptions : [...canonical, ...sourceOptions].map(sizeLabel))
      if (name) expectedSizes.add(name);
  }
  const requiredColumns = columns.filter(col => col.necessary);
  const existing = charts.length > 0 && charts.every(chart => {
    const rows = list(chart?.sizeItems);
    if (template.status === "selected" && chart?.sizeTemplateId &&
        String(chart.sizeTemplateId) !== String(template.sizeTemplateId)) return false;
    const rowSizes = new Set(rows.map(row => sizeLabel(row?.sizeName)));
    return rows.length && [...expectedSizes].every(size => rowSizes.has(size)) &&
      rows.every(row => {
        const cells = list(row?.elementValueList);
        return typeof row?.sizeName === "string" && row.sizeName.trim() && cells.length &&
          cells.every(cell => cell?.elementValue != null && String(cell.elementValue).trim() !== "") &&
          requiredColumns.every(col => cells.some(cell => String(cell?.elementId) === String(col.id)));
      });
  });
  const rule = product.rules?.requiredSizeChart ?? product.size_chart_required;
  const unsupportedTemplate = (template.status === "unsupported" && product.rules?.requiredSizeTemplate === false
    && !charts.length && !draft.sizeTemplateId);
  const required = (typeof rule === "boolean") ? rule : null;
  const images = [...found.values()].sort((a,b) => a.rank - b.rank);
  const context = {title: draft.title || source.title || product.source_title || "", sizes, template, required,
    existing, unsupported_template: unsupportedTemplate, texts, image_paths: images.map(item => item.path)};
  const skipSearch = existing || unsupportedTemplate;
  const textRoute = !skipSearch && texts.some(item => /\d/.test(item.text)) ? "read" : "skip";
  return {context: JSON.stringify(context), text_route: textRoute,
    image_tasks: skipSearch ? [] : images.map(({url,path}) => JSON.stringify({url,path}))};
}
