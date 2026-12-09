const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const test = require("node:test");

const nodeSource = readFileSync(path.join(__dirname, "../workflows/sku_supply_prices.js"), "utf8");
const main = vm.runInNewContext(nodeSource + "\nmain");
async function run(input) {
  return JSON.parse((await main({ params: { input: JSON.stringify(input) } })).sku_pricing);
}

test("the eight observed shop SKUs use their own original supply prices", async () => {
  const cases = [
    ["85ceef32", "经典条纹款", 2.6, 10.4], ["3905bb39", "蜜蜂小熊款", 2.6, 10.4],
    ["e55d8b7e", "英伦风毛衣款", 2.6, 10.4], ["a26bcaa0", "开衫小熊款", 2.6, 10.4],
    ["ab22f914", "费尔岛三件套", 3, 12], ["34ec8612", "蓝白小熊毛绒背心", 2.6, 10.4],
    ["fc815fac", "四款各1", 9.5, 38], ["9d59a527", "六款各1", 13.5, 40.5],
  ];
  const detail = {
    currency: "CNY",
    saleAttributes: [{ name: "颜色", values: cases.map(([skuKey, name]) => ({ skuKey, name })) }],
    skuMap: Object.fromEntries(cases.map(([key, , price]) => [";" + key + ";", { price }])),
  };
  const { currency, rows } = await run({ detail, source: { skuMap: { other: { price: 250 } } } });
  assert.equal(currency, "CNY");
  assert.deepEqual(rows.map(r => [r.sku_key, r.name, r.original_price, r.adjusted_price]),
    cases.map(([key, ...rest]) => [";" + key + ";", ...rest]));
  assert.deepEqual((await run({ detail, sku_pricing: { rows } })).rows, rows);
});

test("tier boundaries precede half-up rounding to fen and invalid prices produce no suggestion", async () => {
  const cases = [
    [0, 4, 0], [7.5, 4, 30], ["9.99", 4, 39.96], [10, 3, 30], [29.99, 3, 89.97],
    [30, 3, 90], [30.01, 3, 90.03], ["10.005", 3, 30.02],
    [null, null, null], ["", null, null], [-1, null, null], ["NaN", null, null],
  ];
  const draft = { skuMap: Object.fromEntries(cases.map(([price], i) => [";key" + i + ";", { price }])) };
  const { rows } = await run({ result: "success", data: { shopCollectItemInfo: draft } });
  assert.deepEqual(rows.map(r => [r.original_price, r.multiplier, r.adjusted_price]), cases);
  assert.ok(rows.filter(r => r.multiplier === null).every(r => r.status === "needs_review" && r.reason));
  assert.deepEqual((await run(draft)).rows, rows);
  assert.deepEqual((await run({ draft: { shopCollectItemInfo: draft } })).rows, rows);
  assert.equal((await run({ detail: { ...draft, currency: "USD" } })).rows[0].adjusted_price, null);
  assert.deepEqual((await run({ source_title: "无店铺 SKU 的旧样本" })).rows, []);
});
