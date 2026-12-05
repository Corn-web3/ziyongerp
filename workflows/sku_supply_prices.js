// Coze node: SKU 供货价核算
function unwrapResponse(value) {
  if (value && Object.prototype.hasOwnProperty.call(value, "result")) {
    if (value.result !== "success" || !value.data) throw Error("妙手详情响应无效");
    return value.data;
  }
  return value;
}

function calculatePrice(value, currency) {
  const pending = (reason) => ({ multiplier: null, adjusted_price: null, status: "needs_review", reason });
  if (currency !== "CNY") return pending("仅支持人民币供货价");
  if (value == null || (typeof value === "string" && !value.trim())) return pending("缺少原供货价");
  const text = String(value).trim();
  if (!["number", "string"].includes(typeof value) || !/^\d+(?:\.\d+)?$/.test(text) || text.length > 48) {
    return pending("原供货价须为非负十进制金额");
  }
  // Choose the tier before rounding. Integer arithmetic rounds the final amount once, to fen.
  const [whole, fraction = ""] = text.split(".");
  const scale = BigInt("1" + "0".repeat(fraction.length));
  const units = BigInt(whole + fraction);
  const multiplier = units < BigInt(10) * scale ? 40 : units <= BigInt(30) * scale ? 3 : 2;
  const hundredths = units * BigInt(multiplier * 100);
  const cents = (hundredths * BigInt(2) + scale) / (BigInt(2) * scale);
  if (cents > BigInt(Number.MAX_SAFE_INTEGER)) return pending("核算金额超出可精确表示的范围");
  return { multiplier, adjusted_price: Number(cents) / 100, status: "priced" };
}

function skuImageUrl(value) {
  const raw = typeof value === "string" ? value : value?.imgUrl;
  if (typeof raw !== "string") return "";
  const url = raw.trim().replace(/^\/\//, "https://");
  return /^https?:\/\/[^/\s?#@\\]+(?:[/?#][^\s\\]*)?$/i.test(url) ? url : "";
}

async function main({ params }) {
  const input = unwrapResponse(typeof params.input === "string" ? JSON.parse(params.input) : params.input);
  const envelope = unwrapResponse(input?.detail ?? input?.draft ?? input);
  const draft = envelope?.shopCollectItemInfo ?? envelope ?? {};
  const currency = String(draft.currency ?? "CNY").trim().toUpperCase();
  const names = new Map();
  for (const attribute of draft.saleAttributes ?? []) {
    for (const option of attribute.values ?? []) {
      if (option.skuKey && option.name) names.set(String(option.skuKey), option.name);
    }
  }
  const quantity_tasks = [];
  const packaging_inputs = [];
  const title = typeof draft.title === "string" ? draft.title : "";
  const rows = Object.entries(draft.skuMap ?? {}).map(([sku_key, sku]) => {
    const name = sku_key.split(";").filter(Boolean).map(key => names.get(key) ?? key).join(" / ");
    const known_package = {};
    const required_package_fields = [];
    for (const field of ["length", "width", "height", "weight"]) {
      const value = sku?.[field];
      const number = typeof value === "number" || typeof value === "string" ? Number(value) : NaN;
      if (Number.isFinite(number) && number > 0) {
        known_package[field] = value;
      } else {
        known_package[field] = null;
        required_package_fields.push(field);
      }
    }
    packaging_inputs.push(JSON.stringify({ sku_key, name, known_package }));
    const image_url = skuImageUrl(sku?.imgUrl);
    if (image_url) {
      quantity_tasks.push(JSON.stringify({ sku_key, name, image_url, title, known_package, required_package_fields }));
    }
    const original_price = sku?.price ?? null;
    return { sku_key, name, original_price, ...calculatePrice(original_price, currency) };
  });
  // Empty Coze batches may not execute; the batch's empty branch consumes this sentinel.
  return { sku_pricing: JSON.stringify({ currency, rows }), packaging_inputs, quantity_tasks,
    quantity_batch: quantity_tasks.length ? quantity_tasks : ["{}"] };
}
