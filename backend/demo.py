"""An explicitly selected local catalog using the same execution/verification pipeline."""
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .draft_return import return_main_images
from .miaoshou import MiaoshouError
from .storage import encode

SHOP = "demo-shop"
SAMPLE = Path(__file__).resolve().parents[1] / "Coze搜索标题实测-陶瓷宠物碗-3577935324.json"
CASES = {
    "10001": ("陶瓷宠物碗 · 薯条碗", "Ceramic French Fries Pet Bowl"),
    "10002": ("陶瓷宠物碗 · 汉堡碗", None),
    "10003": ("陶瓷宠物碗 · 双碗组合", "Ceramic Pet Bowl Set of Two"),
}


class DemoCatalog:
    def __init__(self, path):
        self.path = path
        self.sample = json.loads(SAMPLE.read_text())
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS demo_titles (draft_id TEXT PRIMARY KEY, english TEXT)")
            db.executemany("INSERT OR IGNORE INTO demo_titles VALUES(?, '')", ((d,) for d in CASES))
            db.execute("CREATE TABLE IF NOT EXISTS demo_images (draft_id TEXT PRIMARY KEY, urls TEXT NOT NULL)")
            originals = [t["source_url"] for t in self.sample["image_tasks"] if t["role"] == "主图"]
            for product in self.list_products():
                urls = list(dict.fromkeys([product["image_url"], *originals]))
                db.execute("INSERT OR IGNORE INTO demo_images VALUES(?,?)", (product["draft_id"], encode(urls)))

    def scope(self):
        return "local-demo"

    def list_products(self):
        images = [sku.get("imgUrl", "") for sku in self.sample["skus"]]
        return [dict(shop_id=SHOP, draft_id=key, shop_name="演示店铺", title=title, cid="1", category_name="宠物碗",
                     image_url=images[index % len(images)] if images else "")
                for index, (key, (title, _)) in enumerate(CASES.items())]

    def detail(self, shop_id, draft_id):
        if shop_id != SHOP or draft_id not in CASES:
            raise KeyError(draft_id)
        with closing(sqlite3.connect(self.path)) as db:
            english = db.execute("SELECT english FROM demo_titles WHERE draft_id=?", (draft_id,)).fetchone()[0]
            images = db.execute("SELECT urls FROM demo_images WHERE draft_id=?", (draft_id,)).fetchone()[0]
        product = next(row for row in self.list_products() if row["draft_id"] == draft_id)
        return {"shopId": shop_id, "detailId": draft_id, "title": product["title"], "cid": "1", "categoryName": "宠物碗",
                "thumbnail": product["image_url"], "imgUrls": json.loads(images),
                "multiLanguageTitleMap": {"en": english}}

    def workflow_input(self, shop_id, draft_id, detail):
        return {"detail": detail}

    def category_rules(self, shop_id, cid):
        return {"productAttributeRules": [], "requiredSizeTemplate": True}

    def size_templates(self, cid):
        return {"sizeTemplateList": []}

    def unpublished(self, shop_id, draft_id):
        return self.detail(shop_id, draft_id)

    def write(self, draft, expected, new_value):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE demo_titles SET english=? WHERE draft_id=? AND english=?",
                       (new_value, draft, expected))

    def return_generated(self, shop_id, draft_id, before, result, *, approved_attribute_pids=()):
        self.unpublished(shop_id, draft_id)
        value = (result.get("titles") or {}).get("en_title")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            images = db.execute("SELECT urls FROM demo_images WHERE draft_id=?", (draft_id,)).fetchone()[0]
            try:
                urls = return_main_images(before, {"imgUrls": json.loads(images)}, result)
            except ValueError as exc:
                raise MiaoshouError(str(exc)) from exc
            if value:
                expected = before.get("multiLanguageTitleMap", {}).get("en", "")
                saved = db.execute("""UPDATE demo_titles SET english=?
                                      WHERE draft_id=? AND english IN (?,?)""",
                                   (value, draft_id, expected, value))
                if saved.rowcount != 1:
                    raise MiaoshouError("演示草稿的英文标题已更改，请核对后再回传。")
            db.execute("UPDATE demo_images SET urls=? WHERE draft_id=?", (encode(urls), draft_id))
        return "本地演示草稿已保存。"


class DemoWorkflow:
    ready = True

    def __init__(self, catalog):
        self.catalog = catalog

    def generate(self, product_input, on_started=None):
        time.sleep(0.9)
        detail = product_input["detail"]
        draft = detail["detailId"]
        title, english = CASES[draft]
        result = {"source_meta": {"shop_id": SHOP, "detail_id": draft},
                  "titles": {"zh_title": title, "en_title": english or ""},
                  "image_tasks": [{"role": "主图", "source_url": detail["thumbnail"]}],
                  "review_questions": ["尺码模板资料不足，需核对后填写。"],
                  "size_chart": {"status": "待补齐", "rows": []}}
        if english:
            applied = draft == "10001"
            if applied:
                self.catalog.write(draft, detail["multiLanguageTitleMap"]["en"], english)
            result["writeback"] = {
                "shop_id": SHOP, "draft_id": draft, "status": "applied" if applied else "failed",
                "changes": [{"path": ["multiLanguageTitleMap", "en"], "value": english}],
            }
        return result

    def retry_write(self, product_input, result, pending_changes):
        for change in pending_changes:
            self.catalog.write(product_input["detail"]["detailId"], change["current"], change["after"])
        return {**result, "writeback": {**result["writeback"], "status": "applied"}}
