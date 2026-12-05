function parseSkuQuantityData(value) {
  if (value && typeof value === "object") return value;
  if (typeof value !== "string") return null;
  const text = value.trim();
  const fenced = text.match(/^```(?:json)?\s*([\s\S]*?)\s*```$/i);
  try { return JSON.parse(fenced ? fenced[1] : text); }
  catch { return null; }
}

function skuVisionResults(quantityTasks, quantityReports) {
  const images = new Map();
  for (const entry of quantityTasks ?? []) {
    const task = parseSkuQuantityData(entry);
    if (task?.sku_key && task.image_url) images.set(task.sku_key, task.image_url);
  }
  const answers = new Map();
  for (const entry of quantityReports ?? []) {
    const report = parseSkuQuantityData(entry);
    if (!report || !images.has(report.sku_key)) continue;
    if (answers.has(report.sku_key)) {
      answers.set(report.sku_key, { quantity: null, reason: "当前 SKU 有多份识别结果，请复核件数。" });
    } else {
      answers.set(report.sku_key, parseSkuQuantityData(report.answer));
    }
  }
  return { images, answers };
}

function mergeSkuQuantities(skuPricing, quantityTasks, quantityReports, results = skuVisionResults(quantityTasks, quantityReports)) {
  const { images, answers } = results;
  return { rows: skuPricing.rows.map(({ sku_key, name }) => {
    const image_url = images.get(sku_key) ?? null;
    const answer = answers.get(sku_key);
    const reason = typeof answer?.reason === "string" ? answer.reason.trim() : "";
    const quantity = answer?.quantity;
    if (reason && answer.status !== "needs_review" && Number.isSafeInteger(quantity) && quantity > 0) {
      return { sku_key, name, image_url, quantity, status: "identified", reason };
    }
    return { sku_key, name, image_url, quantity: null, status: "needs_review",
      reason: !image_url ? "缺少该 SKU 的预览图。" : reason || "该 SKU 图片未返回可确认的售卖件数。" };
  }) };
}
