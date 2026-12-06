"""Exercise targeted SKU re-identification through the workbench and a fresh mock save."""
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, call

from backend.miaoshou import SAVE, Miaoshou
from backend.storage import Store
from backend.workbench import RequestError, Workbench
from backend.writeback_repair import RepairAgentError


class QuantityWritebackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(Path(tmp.name) / "test.sqlite3")
        self.title = "猫咪玩具"
        self.image = "https://example.com/0.jpg"
        store.synchronize("shop", [dict(shop_id="1", draft_id="2", shop_name="测试", title=self.title)])
        self.uid = store.listing("shop")[0][0]["id"]
        # A shared image does not establish a shared quantity across different variants.
        self.before = dict(shopId="1", detailId="2", cid="3", title=self.title,
                           imgUrls=[f"https://example.com/{n}.jpg" for n in range(5)],
                           skuMap={key: dict(price=19, stock=9, imgUrl=self.image, skuClassification=1)
                                   for key in (";a;", ";b;", ";c;")})
        self.original = dict(source_meta=dict(shop_id="1", detail_id="2"), sku_quantities=dict(rows=[
            dict(sku_key=";a;", name="白色单只", status="identified", quantity=1, image_url=self.image),
            dict(sku_key=";b;", name="蓝色单只", status="needs_review", quantity=None, image_url=self.image),
            dict(sku_key=";c;", name="红色三件裸装", status="needs_review", quantity=None, image_url=self.image),
        ]))
        self.catalog = Miaoshou.__new__(Miaoshou)
        self.catalog.scope = lambda: "shop"
        self.catalog.unpublished = Mock()
        self.catalog.detail = Mock(return_value=deepcopy(self.before))
        self.catalog.category_rules = Mock(return_value={"productAttributeRules": []})
        self.catalog.workflow_input = Mock(return_value={"detail": self.before, "rules": {}})
        self.catalog._call = Mock()
        self.workflow = Mock(ready=True)
        self.workflow.generate.return_value = deepcopy(self.original)
        self.agent = Mock(enabled=True, ready=True)
        self.agent.identify_quantity.side_effect = lambda *, title, name, image_url: dict(
            quantity=3 if name == "红色三件裸装" else 1, reason="图片与该款规格的件数一致")
        self.agent.propose.return_value = []
        self.app = Workbench(store, self.catalog, self.workflow, "live", repair_agent=self.agent)
        self.addCleanup(self.app.repair_pool.shutdown)
        self.addCleanup(self.app.pool.shutdown)

    def generate(self):
        self.app.run(self.uid)
        self.app.pool.shutdown(wait=True)
        self.app.repair_pool.submit(lambda: None).result(timeout=4)
        detail = self.app.detail(self.uid)
        self.assertEqual(detail["raw_result"], self.original)
        self.catalog._call.assert_not_called()
        self.workflow.generate.assert_called_once()
        self.body = dict(generation_id=detail["generation_id"], preflight_id=detail["preflight"]["preflight_id"])
        return detail

    def test_only_unresolved_skus_rechecked_and_multipack_repaired_before_explicit_save(self):
        detail = self.generate()
        report = detail["preflight"]
        self.assertEqual(report["status"], "passed", report)
        self.assertGreater(report["rounds"], 1)
        self.agent.identify_quantity.assert_has_calls([
            call(title=self.title, name=name, image_url=self.image)
            for name in ("蓝色单只", "红色三件裸装")], any_order=True)
        self.assertEqual(self.agent.identify_quantity.call_count, 2)
        preview = detail["result"]["sku_submission"]
        self.assertEqual({r["key"]: (r["classification"], r["quantity"], r["total"]) for r in preview["rows"]},
                         {";a;": (1, 1, 1), ";b;": (1, 1, 1), ";c;": (2, 3, 3)})
        self.assertEqual(self.app.writeback(self.uid, self.body)["writeback"]["status"], "success")
        self.catalog._call.assert_called_once()
        endpoint, payload = self.catalog._call.call_args.args
        self.assertEqual(endpoint, SAVE)
        skus = payload["shopCollectItemInfo"]["skuMap"]
        self.assertEqual({key: sku["numberOfPieces"] for key, sku in skus.items()},
                         {";a;": 1, ";b;": 1, ";c;": 3})
        self.assertEqual(skus[";c;"]["numberOfPiecesNew"], 3)
        self.assertEqual(skus[";c;"]["individuallyPacked"], 0)
        self.assertEqual(self.app.detail(self.uid)["raw_result"], self.original)
        self.assertEqual(self.agent.identify_quantity.call_count, 2)
        self.workflow.generate.assert_called_once()

    def test_changed_variant_image_blocks_replay_of_recognized_quantity(self):
        report = self.generate()["preflight"]
        self.assertEqual(report["status"], "passed", report)
        self.catalog.detail.return_value["skuMap"][";b;"]["imgUrl"] = "https://example.com/new.jpg"
        with self.assertRaises(RequestError):
            self.app.writeback(self.uid, self.body)
        self.catalog._call.assert_not_called()

        self.assertEqual(self.agent.identify_quantity.call_count, 2)
        self.assertEqual(self.app.detail(self.uid)["preflight"]["status"], "review")

    def test_partial_vision_failure_never_defaults_to_one_or_unlocks_save(self):
        def identify(**task):
            if task["name"] == "红色三件裸装":
                raise RepairAgentError("sensitive failure detail")
            return dict(quantity=1, reason="单只")
        self.agent.identify_quantity.side_effect = identify
        detail = self.generate()
        report = detail["preflight"]
        self.assertEqual(report["status"], "review")
        self.assertEqual(len(report["issues"]), 1)
        self.assertIn("红色三件裸装", report["issues"][0])
        self.assertNotIn("sensitive", str(report))
        self.assertEqual(self.agent.identify_quantity.call_count, 2)
        self.assertEqual([p["value"] for p in report["patches"]], ["1 件"])
        self.assertNotIn("rows", detail["result"]["sku_submission"])
        with self.assertRaises(RequestError):
            self.app.writeback(self.uid, self.body)
        self.catalog._call.assert_not_called()

        self.agent.identify_quantity.reset_mock()
        self.agent.identify_quantity.side_effect = None
        self.agent.identify_quantity.return_value = dict(quantity=3, reason="图片显示三件")
        self.app.preflight(self.uid, dict(generation_id=detail["generation_id"]))
        self.app.repair_pool.submit(lambda: None).result(timeout=4)
        self.agent.identify_quantity.assert_called_once_with(
            title=self.title, name="红色三件裸装", image_url=self.image)
        self.assertEqual(self.app.detail(self.uid)["preflight"]["status"], "passed")
        self.catalog._call.assert_not_called()

    def test_missing_row_recovered_from_original_sku_but_stale_image_never_sent(self):
        rows = self.original["sku_quantities"]["rows"]
        rows.pop(1)
        rows[-1]["image_url"] = "https://other.example/changed.jpg"
        self.workflow.generate.return_value = deepcopy(self.original)
        report = self.generate()["preflight"]
        self.assertEqual(report["status"], "review")
        self.assertIn("规格图", report["issues"][0])
        self.agent.identify_quantity.assert_called_once_with(title=self.title, name="b", image_url=self.image)

    def test_duplicate_sku_blocks_before_vision(self):
        rows = self.original["sku_quantities"]["rows"]
        rows.append(dict(rows[-1]))
        self.workflow.generate.return_value = deepcopy(self.original)
        report = self.generate()["preflight"]
        self.assertIn("重复", report["message"])
        self.agent.identify_quantity.assert_not_called()
