import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

from backend.miaoshou import SAVE, Miaoshou, MiaoshouError
from backend.storage import Store
from backend.workbench import RequestError, Workbench


class CategoryGuideTests(unittest.TestCase):
    config = dict(shop_id="1", cid="3", category="床头柜", name="安装说明.PDF",
                  url="https://files.example/guide.PDF?version=2", override=False, marked=False)
    rejection = "妙手拒绝回传：fail 该类目需要上传说明书，请上传后重试"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.sqlite3"
        store = Store(self.path)
        self.drafts = {}
        self.ids = {}
        for shop, draft, cid in (("1", "2", "3"), ("1", "4", "3"), ("5", "6", "3"), ("1", "7", "1497"), ("1", "8", "12503"), ("1", "9", "12407"), ("1", "10", "1735")):
            self.drafts[draft] = dict(shopId=shop, detailId=draft, cid=cid, title="商品",
                                      imgUrls=[f"https://example.com/{n}.jpg" for n in range(5)],
                                      skuMap={";a;": {"price": 19}}, attributes=[])
        store.synchronize("scope", [dict(shop_id=d["shopId"], shop_name="店" + d["shopId"],
                                         draft_id=k, title=d["title"]) for k, d in self.drafts.items()])
        for row in store.listing("scope")[0]:
            uid, draft = row["id"], row["draft_id"]
            self.ids[draft] = uid
            store.claim(uid, "scope", "g")
            store.received(uid, "g", {"titles": {"en_title": "Table"}}, self.drafts[draft], row["shop_id"], draft)
            store.update(uid, "g", job=None, status="pending", action="review")
        self.client = Miaoshou.__new__(Miaoshou)
        self.client.scope = lambda: "scope"
        self.client.unpublished = Mock()
        self.client.detail = Mock(side_effect=lambda shop, draft: deepcopy(self.drafts[draft]))
        self.client.category_tree = Mock(return_value={})
        self.client.category_rules = Mock(return_value={})
        self.client._call = Mock()
        self.app = self.open_app(store)

    def open_app(self, store):
        app = Workbench(store, self.client, Mock(ready=True), "live", repair_agent=Mock(enabled=True, ready=False))
        self.addCleanup(app.repair_pool.shutdown)
        self.addCleanup(app.pool.shutdown)
        return app

    def check(self, draft="2", status="passed"):
        uid = self.ids[draft]
        calls = self.client._call.call_count
        self.app.preflight(uid, {"generation_id": "g"})
        self.app.repair_pool.submit(lambda: None).result(timeout=4)
        self.assertEqual(self.client._call.call_count, calls)
        detail = self.app.detail(uid)
        self.assertEqual(detail["preflight"]["status"], status, detail["preflight"])
        return detail

    def submit(self, detail):
        return self.app.writeback(detail["id"], dict(generation_id="g", preflight_id=detail["preflight_id"]))

    def test_mark_missing_then_configure_recheck_and_save_same_generation(self):
        old = self.check()
        self.assertIsNone(old["guide"]["required"])
        self.app.configure_guide(dict(self.config, marked=True, name="", url=""))
        with self.assertRaises(RequestError):
            self.submit(old)
        blocked = self.check(status="review")
        self.assertTrue(blocked["guide"]["missing"])
        self.assertIn("说明书", str(blocked["preflight"]))
        self.app.configure_guide(dict(self.config, marked=True))
        self.app = self.open_app(Store(self.path))
        item = next(g for g in self.app.guide_settings()["categories"] if g["shop_id"] == "1" and g["cid"] == "3")
        self.assertEqual(item["url"], self.config["url"])
        self.assertTrue(item["marked"])
        self.assertEqual(self.check("4")["guide"]["source"], "configured")
        self.assertEqual(self.check("6")["guide"]["source"], "missing")
        ready = self.check()
        self.assertFalse(ready["guide"]["missing"])
        self.client._call.assert_not_called()
        self.submit(ready)
        self.client._call.assert_called_once()
        path, body = self.client._call.call_args.args
        self.assertEqual(path, SAVE)
        payload = body["shopCollectItemInfo"]
        self.assertEqual(payload["productGuideFileName"], self.config["name"])
        self.assertEqual(payload["productGuideFileUrl"], self.config["url"])

    def test_latest_draft_is_preserved_unless_override_selected(self):
        self.app.configure_guide(self.config)
        self.drafts["2"].update(productGuideFileName="draft.pdf", productGuideFileUrl="https://files.example/draft.pdf")
        self.drafts["4"].update(self.drafts["2"], detailId="4")
        first = self.check()
        self.assertEqual(first["guide"]["source"], "draft")
        self.submit(first)
        self.assertEqual(self.client._call.call_args.args[1]["shopCollectItemInfo"]["productGuideFileName"], "draft.pdf")
        self.app.configure_guide(dict(self.config, override=True))
        second = self.check("4")
        self.assertEqual(second["guide"]["source"], "configured")
        self.submit(second)
        payload = self.client._call.call_args.args[1]["shopCollectItemInfo"]
        self.assertEqual(payload["productGuideFileUrl"], self.config["url"])

    def test_new_remote_requirement_blocks_save_before_dispatch(self):
        ready = self.check()
        self.client.category_rules.return_value = {"requiredProductGuide": True}
        with self.assertRaisesRegex(RequestError, "说明书"):
            self.submit(ready)
        self.assertTrue(self.check(status="review")["guide"]["missing"])
        self.client._call.assert_not_called()

    def test_remote_rejection_remembered_for_same_shop_and_category_only(self):
        ready = self.check()
        self.client._call.side_effect = MiaoshouError(self.rejection)
        with self.assertRaisesRegex(RequestError, "说明书"):
            self.submit(ready)
        self.assertEqual(self.app.detail(ready["id"])["preflight_status"], "review")
        self.app = self.open_app(Store(self.path))
        self.assertTrue(self.check("4", "review")["guide"]["enforced"])
        self.assertIsNone(self.check("6")["guide"]["required"])
        self.assertEqual(self.client._call.call_count, 1)

    def test_upgrade_recognizes_only_explicit_historical_category_rejections(self):
        for draft, message in (("2", self.rejection), ("6", "妙手拒绝回传：说明书格式错误")):
            ready = self.check(draft)
            with self.app.store.transaction() as db:
                db.execute("""
                    INSERT INTO manual_writebacks(product_id,generation_id,attempt_id,status,message,updated_at)
                    VALUES(?,'g','old','failed',?,'2026-12-06')
                """, (ready["id"], message))
        with self.app.store.transaction() as db:
            db.execute("DROP TABLE category_guides")  # The previous version had no guide settings.
        self.app = self.open_app(Store(self.path))
        self.assertEqual(self.app.detail(self.ids["2"])["preflight_status"], "review")
        self.assertTrue(self.check("4", "review")["guide"]["enforced"])
        self.assertIsNone(self.check("6")["guide"]["required"])

    def test_removing_builtin_binding_survives_restart(self):
        self.assertEqual(self.check("7")["guide"]["file_name"], "猫爬架.PDF")
        self.app.configure_guide(dict(shop_id="1", cid="1497", remove=True))
        self.app = self.open_app(Store(self.path))
        self.assertFalse(self.app.detail(self.ids["7"])["guide"]["url"])

    def test_builtin_categories_default_to_cat_tree_guide_without_overriding_draft(self):
        for draft_id in ("8", "9", "10"):
            with self.subTest(draft_id=draft_id):
                self.drafts[draft_id].update(productGuideFileName="custom.pdf", productGuideFileUrl="https://files.example/custom.pdf")
                kept = self.check(draft_id)
                self.assertEqual(kept["guide"]["source"], "draft")
                self.assertEqual(kept["guide"]["file_name"], "custom.pdf")

                self.drafts[draft_id].update(productGuideFileName="", productGuideFileUrl="")
                ready = self.check(draft_id)
                self.assertEqual(ready["guide"]["source"], "configured")
                self.assertEqual(ready["guide"]["file_name"], "猫爬架.PDF")
                self.submit(ready)
                payload = self.client._call.call_args.args[1]["shopCollectItemInfo"]
                self.assertEqual(payload["productGuideFileName"], "猫爬架.PDF")
                self.assertTrue(payload["productGuideFileUrl"].endswith("391543b6-b261-44fa-a1bc-307c7677a708.pdf"))

    def test_config_change_cancels_stale_worker_and_does_not_cross_accounts(self):
        uid = self.ids["2"]
        store = self.app.store
        attempt, _ = store.claim_preflight(uid, "scope", "g")
        self.assertTrue(store.start_preflight(uid, "g", attempt))
        self.app.configure_guide(dict(self.config, marked=True, name="", url=""))
        self.assertFalse(store.finish_preflight(uid, "g", attempt, {"status": "passed"}))
        self.assertEqual(self.app.detail(uid)["preflight_status"], "review")
        self.assertFalse(store.guide_binding("other-scope", "1", "3")["marked"])

    def test_manual_draft_upload_clears_block_and_new_remote_deletion_stops_save(self):
        self.client.category_rules.return_value = {"requiredProductGuide": True}
        self.check(status="review")
        self.drafts["2"].update(productGuideFileName="real.pdf", productGuideFileUrl="https://files.example/real.pdf")
        ready = self.check()
        self.assertEqual(ready["guide"]["file_name"], "real.pdf")
        self.drafts["2"]["productGuideFileUrl"] = "  "
        with self.assertRaisesRegex(RequestError, "说明书"):
            self.submit(ready)
        self.client._call.assert_not_called()

    def test_explicit_optional_does_not_cancel_shop_mark(self):
        self.client.category_rules.return_value = {"requiredProductGuide": False}
        self.assertIs(self.check()["guide"]["required"], False)
        self.app.configure_guide(dict(self.config, marked=True, name="", url=""))
        self.assertTrue(self.check(status="review")["guide"]["missing"])

    def test_rejects_invalid_configuration_without_changing_existing_binding(self):
        self.app.configure_guide(self.config)
        for changes in (dict(url="javascript:alert(1)"), dict(url="https://files.example/guide.jpg"),
                        dict(name="x.txt"), dict(marked="false"), dict(override=1), dict(cid="../3")):
            with self.subTest(changes=changes), self.assertRaises(RequestError):
                self.app.configure_guide(dict(self.config, **changes))
        self.assertEqual(self.app.detail(self.ids["2"])["guide"]["url"], self.config["url"])
