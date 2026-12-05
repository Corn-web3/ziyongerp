// Coze includes sku_quantities_merge.js before this node's main function.
function packageEstimate(field, value) {
  if (typeof value !== "number" || !Number.isFinite(value) || value <= 0) return null;
  if (field === "weight") return Math.max(1, Math.round(value));
  return value;
}

async function main({ params }) {
  const pricing = parseSkuQuantityData(params.sku_pricing);
  const reports = skuVisionResults(params.quantity_tasks, params.quantity_reports);
  const quantities = mergeSkuQuantities(pricing, params.quantity_tasks, params.quantity_reports, reports);
  const rows = [];
  for (const item of params.packaging_inputs ?? []) {
    const input = parseSkuQuantityData(item);
    if (!input?.sku_key) continue;
    const { sku_key, name, known_package } = input;
    const estimates = reports.answers.get(sku_key)?.packaging;
    const row = { sku_key, name, sources: {} };
    for (const field of ["length", "width", "height", "weight"]) {
      const original = known_package[field];
      if (original != null) {
        row[field] = original;
        row.sources[field] = "original";
      } else {
        row[field] = packageEstimate(field, estimates?.[field]);
        row.sources[field] = row[field] == null ? "missing" : "estimated";
      }
    }
    rows.push(row);
  }
  return { sku_quantities: JSON.stringify(quantities), sku_packaging: JSON.stringify({ rows }) };
}
