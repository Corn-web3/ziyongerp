const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const test = require("node:test");

function loadNodeFunction(file, name) {
  return vm.runInNewContext(readFileSync(path.join(__dirname, "../workflows", file), "utf8") + "\n" + name);
}
const prepare = loadNodeFunction("sku_supply_prices.js", "main");
const merge = loadNodeFunction("sku_quantities_merge.js", "mergeSkuQuantities");
const report = (sku_key, quantity, reason) => JSON.stringify({ sku_key, answer: JSON.stringify({ quantity, reason }) });
const image = "https://example.test/sku.jpg";

test("per-SKU photos and joined variant names survive an out-of-order batch", async () => {
  const detail = {
    imgUrls: ["https://example.test/unrelated-main.jpg"],
    saleAttributes: [{ values: [{ skuKey: "red", name: "红色蘑菇" }] },
      { values: [{ skuKey: "S", name: "S码" }, { skuKey: "12", name: "12件装" }] }],
    skuMap: { ";red;S;": { price: 39.8, imgUrl: { imgUrl: "//example.test/sku.jpg" } },
      ";red;12;": { price: 49, imgUrl: image }, ";none;": { price: 2 } },
  };
  const { sku_pricing, quantity_tasks, quantity_batch } = await prepare({ params: { input: JSON.stringify({ detail }) } });
  const tasks = JSON.parse(JSON.stringify(quantity_tasks.map(s => JSON.parse(s))));
  assert.deepEqual(tasks.map(t => [t.sku_key, t.name, t.image_url]), [
    [";red;S;", "红色蘑菇 / S码", image], [";red;12;", "红色蘑菇 / 12件装", image],
  ]);
  assert.equal(quantity_tasks, quantity_batch);
  const prices = JSON.parse(sku_pricing);
  assert.deepEqual(prices.rows.map(r => r.adjusted_price), [119.4, 147, 8]);
  const reports = [report(";red;12;", 12, "款式标为12件装，图中为同款。"), report(";red;S;", 1, "图中仅有一座窝。")];
  const { rows } = merge(prices, quantity_tasks, reports);
  assert.deepEqual(rows.map(r => [r.sku_key, r.quantity, r.status]), [
    [";red;S;", 1, "identified"], [";red;12;", 12, "identified"], [";none;", null, "needs_review"],
  ]);
});

test("empty SKU list or missing photos produce no vision tasks or guessed counts", async () => {
  for (const skuMap of [{}, { "A": { imgUrl: "" }, "B": { imgUrl: "data:image/png;base64,x" } }]) {
    const { sku_pricing, quantity_tasks, quantity_batch } = await prepare({ params: { input: { skuMap } } });
    assert.equal(quantity_tasks.length, 0);
    assert.equal(quantity_batch[0], "{}");
    const { rows } = merge(JSON.parse(sku_pricing), quantity_tasks, ["{}"]);
    assert.equal(rows.length, Object.keys(skuMap).length);
    assert.ok(rows.every(r => !r.image_url && r.quantity === null && r.status === "needs_review"));
  }
});

test("unknown SKU, conflicting reviews, bad model output, and duplicate records do not create a count", () => {
  const prices = { rows: ["A", "B", "C", "D", "E", "F", "G"].map(sku_key => ({ sku_key, name: sku_key })) };
  const tasks = prices.rows.map(r => JSON.stringify({ ...r, image_url: image }));
  const reports = [report("unknown", 1, "无关"), report("A", null, "包装和规格数冲突"), report("B", 2.5, "不确定"),
    report("C", 0, "拍摄不清"), { sku_key: "D", answer: "{broken" },
    report("E", 2, "双件装"), report("E", 3, "三件装"), report("F", 100, "")];
  const { rows } = merge(prices, tasks, reports);
  assert.equal(rows.length, prices.rows.length);
  assert.ok(rows.every(r => r.quantity === null && r.status === "needs_review" && r.reason));
});

const applyPackaging = vm.runInNewContext(["sku_quantities_merge.js", "sku_packaging.js"]
  .map(file => readFileSync(path.join(__dirname, "../workflows", file), "utf8")).join("\n") + "\nmain");

test("one report per SKU supplies quantity and only the missing packaged cm/g fields", async () => {
  const detail = { title: "蘑菇宠物窝", skuMap: {
    complete: { imgUrl: image, length: "42.00", width: 30, height: "6", weight: 4000, netWeight: 500 },
    partial: { imgUrl: image, length: "42.5", width: "", height: 0, weight: 4000.5 },
    blank: { imgUrl: image, length: null, width: -1, height: null, weight: "" },
    noImage: { length: 32, weight: "2000" },
  }};
  const params = await prepare({ params: { input: JSON.stringify({ detail }) } });
  const tasks = JSON.parse(JSON.stringify(params.quantity_tasks)).map(JSON.parse);
  assert.deepEqual(tasks.map(t => t.required_package_fields), [[], ["width", "height"], ["length", "width", "height", "weight"]]);
  assert.equal(tasks[1].title, detail.title);
  assert.equal(tasks[1].known_package.length, "42.5");
  const answer = (key, quantity, packaging) => JSON.stringify({
    sku_key: key, answer: JSON.stringify({ quantity, reason: "已核对当前款式。", packaging }),
  });
  const reports = [answer("blank", 4, { length: 44, width: 32.5, height: 8, weight: 4099.8 }),
    answer("partial", 1, { length: 7, width: 27, height: 6.5, weight: 5000 }),
    answer("complete", 1, { length: 7, width: 7, height: 7, weight: 7 }),
    answer("noImage", 1, { width: 90, height: 90 })];
  const result = await applyPackaging({ params: { ...params, quantity_reports: reports } });
  const { rows } = JSON.parse(result.sku_packaging);
  assert.deepEqual(rows.map(r => [r.sku_key, r.length, r.width, r.height, r.weight]), [
    ["complete", "42.00", 30, "6", 4000], ["partial", "42.5", 27, 6.5, 4000.5],
    ["blank", 44, 32.5, 8, 4100], ["noImage", 32, null, null, "2000"],
  ]);
  assert.deepEqual(rows.map(r => Object.values(r.sources)), [
    ["original", "original", "original", "original"], ["original", "estimated", "estimated", "original"],
    ["estimated", "estimated", "estimated", "estimated"], ["original", "missing", "missing", "original"],
  ]);
  assert.ok(rows.every(r => !Object.hasOwn(r, "netWeight")));
  assert.deepEqual(JSON.parse(result.sku_quantities).rows.map(row => row.quantity), [1, 1, 4, null]);
});

test("missing or conflicting SKU image responses preserve all existing measurements", async () => {
  const params = await prepare({ params: { input: { skuMap: {
    A: { height: "6.0", imgUrl: image }, B: { weight: 4000, imgUrl: image }, C: { imgUrl: image, width: 30 },
  } } } });
  const response = { sku_key: "A", answer: { quantity: 2, reason: "两件装", packaging: { length: 15, weight: 92 } } };
  const { sku_packaging } = await applyPackaging({ params: { ...params, quantity_reports: [
    response, response, { sku_key: "B", answer: "wrong" }, { sku_key: "C", answer: { packaging: { weight: -20, length: 0 } } },
  ] } });
  const { rows } = JSON.parse(sku_packaging);
  assert.deepEqual(rows.map(r => [r.length, r.width, r.height, r.weight]), [
    [null, null, "6.0", null], [null, null, null, 4000], [null, 30, null, null],
  ]);
});
