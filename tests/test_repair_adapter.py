"""The repair loop and final save must assemble the same draft without sharing writes."""
from copy import deepcopy
import unittest
from unittest.mock import Mock

from backend.miaoshou import Miaoshou, MiaoshouError, SAVE
from backend.preflight import simulate
from backend.size_templates import NoSizeTemplateError
from backend.writeback_repair import validate_patch


class RepairAdapterTests(unittest.TestCase):
    def setUp(self):
        images = [f"https://shop.example/image-{i}.jpg" for i in range(5)]
        self.before = {
            "detailId": "45", "shopId": "23", "cid": "25", "imgUrls": images,
            "title": "猫玩具三件套", "attributes": [],
            "skuMap": {";a;": {"imgUrl": images[0], "price": 7, "skuClassification": 1,
                               "individuallyPacked": None}},
        }
        self.result = {
            "sku_quantities": {"rows": [{"sku_key": ";a;", "name": "玩具三件套", "status": "identified",
                                         "quantity": 3, "image_url": images[0]}]},
        }
        self.rules = {"productAttributeRules": [{
            "pid": 3, "templatePid": 23, "refPid": 14, "name": "图案", "valueType": "SELECT",
            "chooseMaxNum": 1, "required": True,
            "values": [{"vid": 5, "name": "动物印花"}, {"vid": 6, "name": "纯色"}],
        }]}
        self.pack = {"op": "set_sku_field", "sku_key": ";a;", "field": "individuallyPacked", "value": 0}
        self.pattern = validate_patch({"op": "set_attribute", "pid": "3", "template_pid": "23", "vids": [5]},
                                      self.before, rules=self.rules, result=self.result)
        self.client = Miaoshou.__new__(Miaoshou)
        self.client._call = Mock()
        self.client.unpublished = Mock()
        self.client.detail = Mock(return_value=deepcopy(self.before))
        self.client.category_rules = Mock(return_value=self.rules)
        self.args = ("23", "45", self.before, self.result)

    def test_repair_reuses_one_snapshot_and_matches_a_fresh_save(self):
        context = {}
        with self.assertRaisesRegex(MiaoshouError, "独立包装") as error:
            self.client.dry_run_return(*self.args, context=context)
        self.assertEqual(error.exception.repair_draft, self.before)
        self.assertEqual(error.exception.repair_rules, self.rules)
        self.assertIsNotNone(self.pattern)
        patches = [self.pack, self.pattern]
        body = self.client.dry_run_return(*self.args, context=context, repair_patches=patches)
        draft = body["shopCollectItemInfo"]
        self.assertEqual(draft["skuMap"][";a;"]["individuallyPacked"], 0)
        self.assertEqual(draft["attributes"][0]["values"], [{"vid": 5, "name": "动物印花"}])
        self.assertEqual(context["current"], self.before)
        self.assertEqual(context["rules"], self.rules)
        self.client.detail.assert_called_once()
        self.client.unpublished.assert_called_once()
        self.client.category_rules.assert_called_once()
        self.client._call.assert_not_called()
        self.client.return_generated(*self.args, repair_patches=patches)
        self.assertEqual(self.client.detail.call_count, 2)
        self.assertEqual(self.client.unpublished.call_count, 2)
        self.assertEqual(self.client.category_rules.call_count, 2)
        self.client._call.assert_called_once_with(SAVE, body)

    def test_untrusted_fields_and_stale_repairs_do_not_replace_shop_edits(self):
        patches = [self.pack, self.pattern, {**self.pack, "field": "price", "value": 300},
                   {"op": "set_draft_field", "field": "title", "value": "另一件商品"}]
        current = self.client.detail.return_value
        current["skuMap"][";a;"]["individuallyPacked"] = 1
        current["attributes"] = [{"pid": "3", "templatePid": "23", "values": [{"vid": 6, "name": "纯色"}]}]
        self.client.return_generated(*self.args, repair_patches=patches)
        draft = self.client._call.call_args.args[1]["shopCollectItemInfo"]
        self.assertEqual(draft["skuMap"][";a;"]["individuallyPacked"], 1)
        self.assertEqual(draft["attributes"], current["attributes"])
        self.assertEqual(draft["skuMap"][";a;"]["price"], 7)
        self.assertEqual(draft["title"], self.before["title"])

    def test_revalidate_normalized_attribute_against_current_options(self):
        self.rules["productAttributeRules"][0]["values"].pop(0)
        for submit in (self.client.prepare_return, self.client.return_generated):
            with self.assertRaisesRegex(MiaoshouError, "重新预检"):
                submit(*self.args, repair_patches=[self.pack, self.pattern])
        self.client._call.assert_not_called()

    def test_packaging_patch_only_for_multipacks_including_legacy_drafts(self):
        self.result["sku_quantities"]["rows"][0]["quantity"] = 1
        body = self.client.prepare_return(*self.args, repair_patches=[self.pack])
        self.assertIsNone(body["shopCollectItemInfo"]["skuMap"][";a;"]["individuallyPacked"])
        self.result.clear()
        self.result["source_meta"] = {"shop_id": "23", "detail_id": "45"}
        for classification in (2, 3):
            self.client.detail.return_value["skuMap"][";a;"]["skuClassification"] = classification
            body = self.client.prepare_return(*self.args, repair_patches=[self.pack])
            self.assertEqual(body["shopCollectItemInfo"]["skuMap"][";a;"]["individuallyPacked"], 0)
        self.client._call.assert_not_called()

    def test_one_missing_flag_discovers_every_multipack_in_the_group(self):
        self.rules["productAttributeRules"].clear()
        rows = self.result["sku_quantities"]["rows"]
        for key, qty in ((";b;", 3), (";c;", 2), (";d;", 1)):
            self.before["skuMap"][key] = deepcopy(self.before["skuMap"][";a;"])
            rows.append({**rows[0], "sku_key": key, "quantity": qty})
        self.client.detail.return_value = deepcopy(self.before)
        agent = Mock(ready=True)
        # A partial model response leaves two more eligible SKUs to the fallback.
        agent.propose.return_value = [self.pack, {**self.pack, "sku_key": ";d;"}]
        report = simulate(lambda **kw: self.client.dry_run_return(*self.args, **kw), agent, self.result)
        self.assertEqual((report["status"], report["rounds"]), ("passed", 2))
        self.assertEqual([p["sku_key"] for p in report["patches"]], [";a;", ";b;", ";c;"])
        agent.propose.assert_called_once()
        self.client.detail.assert_called_once()
        self.client._call.assert_not_called()

    def test_changed_category_or_conflicting_unit_blocks_save(self):
        current = self.client.detail.return_value
        current["cid"] = "26"
        with self.assertRaisesRegex(MiaoshouError, "类目已变化"):
            self.client.return_generated(*self.args, repair_patches=[self.pack])
        current["cid"] = "25"
        current["skuMap"][";a;"]["pieceUnitCode"] = 4
        with self.assertRaisesRegex(MiaoshouError, "其他计数单位"):
            self.client.return_generated(*self.args, repair_patches=[
                self.pack, {**self.pack, "field": "pieceUnitCode", "value": 1}])
        self.client._call.assert_not_called()

    def test_optional_template_absence_is_cached_only_during_one_preflight(self):
        self.rules.update(requiredSizeChart=True, requiredSizeTemplate=False)
        self.client._size_template = Mock(side_effect=NoSizeTemplateError("无尺码模板"))
        context = {}
        with self.assertRaisesRegex(MiaoshouError, "独立包装"):
            self.client.dry_run_return(*self.args, context=context)
        self.client.dry_run_return(*self.args, context=context, repair_patches=[self.pack, self.pattern])
        self.client._size_template.assert_called_once()
        self.client._call.assert_not_called()
        self.client.return_generated(*self.args, repair_patches=[self.pack, self.pattern])
        self.assertEqual(self.client._size_template.call_count, 2)
        self.client._call.assert_called_once()


if __name__ == "__main__":
    unittest.main()
