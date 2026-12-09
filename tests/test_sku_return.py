import json
import os
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

from backend.miaoshou import Miaoshou, MiaoshouError, MiaoshouWriteUncertain, SAVE
from backend.sku_return import applied_price_record, normalize_sku_pricing, pricing_input, reusable_price_bases
from backend.storage import Store
from backend.workbench import RequestError, Workbench


class SkuReturnTests(unittest.TestCase):
    def setUp(self):
        with patch.dict(os.environ, {"MIAOSHOU_APP_KEY": "test", "MIAOSHOU_APP_SECRET": "test"}):
            self.catalog = Miaoshou()
        self.catalog.category_rules = Mock(return_value={})
        images = [f"https://supplier.example/{i}.jpg" for i in range(5)]
        self.before = {
            "shopId": "23", "detailId": "45", "currency": "CNY", "imgUrls": images,
            "skuMap": {
                ";a;": {"price": "18.335", "imgUrl": images[0], "suggestedPrice": "80.50",
                        "skuClassification": 1, "numberOfPieces": None, "numberOfPiecesNew": None,
                        "pieceUnitCode": 1, "pieceNewUnitCode": 1},
                ";b;": {"price": 2.6, "imgUrl": images[1], "suggestedPrice": None,
                        "skuClassification": 2, "individuallyPacked": 0, "pieceUnitCode": 1,
                        "pieceNewUnitCode": 1, "numberOfPieces": None, "numberOfPiecesNew": None},
            },
        }
        self.current = deepcopy(self.before)
        self.catalog.unpublished = Mock()
        self.catalog.detail = Mock(return_value=self.current)
        self.catalog._call = Mock()
        # The reports need not have the same order as each other or as skuMap.
        self.result = {
            "source_meta": {"shop_id": "23", "detail_id": "45"},
            "sku_pricing": {"currency": "CNY", "rows": [
                {"sku_key": ";b;", "name": "三件", "status": "priced", "multiplier": 4,
                 "original_price": 2.6, "adjusted_price": 10.4},
                {"sku_key": ";a;", "name": "单件", "status": "priced", "multiplier": 3,
                 "original_price": "18.335", "adjusted_price": 55.01},
            ]},
            "sku_quantities": {"rows": [
                {"sku_key": ";a;", "name": "单件", "status": "identified", "quantity": 1,
                 "image_url": images[0], "reason": "一件"},
                {"sku_key": ";b;", "name": "三件", "status": "identified", "quantity": 3,
                 "image_url": images[1], "reason": "同款三件"},
            ]},
        }

    def save(self, result):
        self.catalog._call.reset_mock()
        self.catalog.return_generated("23", "45", self.before, result)
        self.catalog._call.assert_called_once()
        endpoint, body = self.catalog._call.call_args.args
        self.assertEqual((endpoint, body["shopId"], body["detailId"]), (SAVE, 23, 45))
        return body["shopCollectItemInfo"]

    def assert_rejected(self, result):
        self.catalog._call.reset_mock()
        with self.assertRaises(MiaoshouError):
            self.catalog.return_generated("23", "45", self.before, result)
        self.catalog._call.assert_not_called()

    def test_sends_numeric_prices_and_matching_single_and_multipack_counts(self):
        draft = self.save(self.result)
        for key, price, quantity, classification in ((";a;", 55.01, 1, 1), (";b;", 10.4, 3, 2)):
            sku = draft["skuMap"][key]
            self.assertIn(type(sku["price"]), (int, float))
            self.assertEqual(sku["price"], price)
            self.assertEqual(sku["suggestedPrice"], self.before["skuMap"][key]["suggestedPrice"])
            for field, n in (("skuClassification", classification), ("numberOfPieces", quantity),
                             ("pieceUnitCode", 1), ("numberOfPiecesNew", quantity), ("pieceNewUnitCode", 1)):
                self.assertIs(type(sku[field]), int)
                self.assertEqual(sku[field], n)
        self.assertEqual(draft["skuMap"][";b;"]["individuallyPacked"], 0)
        self.assertEqual(self.current, self.before)
        self.catalog.detail.return_value = draft
        self.assertEqual(self.save(self.result), draft)

    def test_legacy_fortyfold_price_cannot_reach_save(self):
        self.before["skuMap"][";b;"]["price"] = self.current["skuMap"][";b;"]["price"] = 7.5
        self.result["sku_pricing"]["rows"][0].update(original_price=7.5, multiplier=40, adjusted_price=300)
        self.assert_rejected(self.result)

    def test_regeneration_after_legacy_save_uses_original_price(self):
        self.before["skuMap"][";b;"]["price"] = self.current["skuMap"][";b;"]["price"] = 300
        applied = {"currency": "CNY", "rows": {
            ";b;": {"original_price": 7.5, "saved_price": 300, "itemNum": ""},
        }}
        bases = reusable_price_bases(self.before, applied)
        self.assertEqual(pricing_input(self.before, bases)["skuMap"][";b;"]["price"], 7.5)
        self.result["sku_pricing"]["rows"][0].update(original_price=7.5, adjusted_price=30)
        self.catalog.return_generated("23", "45", self.before, self.result, price_bases=bases)
        self.catalog._call.assert_called_once()
        endpoint, body = self.catalog._call.call_args.args
        self.assertEqual(endpoint, SAVE)
        self.assertEqual(body["shopCollectItemInfo"]["skuMap"][";b;"]["price"], 30)

    def test_legacy_classification_without_quantity_blocks_save(self):
        self.assert_rejected({"source_meta": self.result["source_meta"]})

    def test_missing_historical_reports_do_not_create_or_erase_sku_values(self):
        # No classification means an old draft can legitimately have no quantities.
        for draft in (self.before, self.current):
            for sku in draft["skuMap"].values():
                sku.pop("skuClassification")
        for omit in ({"sku_pricing"}, {"sku_quantities"}, {"sku_pricing", "sku_quantities"}):
            with self.subTest(omit=omit):
                result = {k: v for k, v in self.result.items() if k not in omit}
                saved = self.save(result)["skuMap"][";a;"]
                if "sku_pricing" in omit:
                    self.assertEqual(saved["price"], "18.335")
                else:
                    self.assertEqual(saved["price"], 55.01)
                if "sku_quantities" in omit:
                    self.assertIsNone(saved["numberOfPieces"])
                    self.assertIsNone(saved["numberOfPiecesNew"])
                else:
                    self.assertEqual(saved["numberOfPieces"], 1)

    def test_final_save_clears_every_platform_sku_only_in_outgoing_rows(self):
        for draft in (self.before, self.current):
            draft["skuMap"][";a;"]["numberOfPieces"] = 1
            draft["skuMap"][";b;"]["numberOfPieces"] = 3
            draft["itemNum"] = "商品货号"
            draft["skuMap"][";a;"]["itemNum"] = "1033217735845_猫咪拳套玩具"
        draft = self.save({"source_meta": self.result["source_meta"]})
        self.assertEqual(draft["itemNum"], "商品货号")
        self.assertEqual(draft["skuMap"], {k: {**v, "itemNum": ""} for k, v in self.before["skuMap"].items()})
        self.assertEqual(self.current, self.before)
        self.assertEqual(self.before["skuMap"][";a;"]["itemNum"], "1033217735845_猫咪拳套玩具")
        self.assertNotIn("itemNum", self.before["skuMap"][";b;"])

    def test_default_single_class_can_be_updated_to_confirmed_multipack(self):
        self.before["skuMap"][";b;"]["skuClassification"] = 1
        self.current["skuMap"][";b;"]["skuClassification"] = 1
        saved = self.save(self.result)["skuMap"][";b;"]
        self.assertEqual((saved["skuClassification"], saved["numberOfPieces"], saved["numberOfPiecesNew"]),
                         (2, 3, 3))

    def test_duplicate_or_unrelated_sku_rows_do_not_reach_save(self):
        for report in ("sku_pricing", "sku_quantities"):
            for corruption in ("duplicate", "unknown"):
                with self.subTest(report=report, corruption=corruption):
                    result = deepcopy(self.result)
                    rows = result[report]["rows"]
                    if corruption == "duplicate":
                        rows.append(deepcopy(rows[0]))
                    else:
                        rows[0]["sku_key"] = ";other;"
                    self.assert_rejected(result)

    def test_stale_amount_or_image_or_changed_store_count_blocks_full_save(self):
        for values in ({"price": 77}, {"numberOfPieces": 6}):
            with self.subTest(values=values):
                self.catalog.detail.return_value = deepcopy(self.current)
                self.catalog.detail.return_value["skuMap"][";a;"].update(values)
                self.assert_rejected(self.result)
        self.catalog.detail.return_value = self.current
        wrong_original = deepcopy(self.result)
        wrong_original["sku_pricing"]["rows"][0]["original_price"] = 2
        self.assert_rejected(wrong_original)
        wrong_image = deepcopy(self.result)
        wrong_image["sku_quantities"]["rows"][0]["image_url"] = self.before["imgUrls"][1]
        self.assert_rejected(wrong_image)

    def test_unsupported_currency_unresolved_quantity_or_missing_pack_details_do_not_reach_save(self):
        currency = deepcopy(self.result)
        currency["sku_pricing"]["currency"] = "USD"
        self.assert_rejected(currency)
        unresolved = deepcopy(self.result)
        unresolved["sku_quantities"]["rows"][1].update(quantity=None, status="needs_review")
        self.assert_rejected(unresolved)
        self.before["skuMap"][";b;"]["individuallyPacked"] = None
        self.current["skuMap"][";b;"]["individuallyPacked"] = None
        self.assert_rejected(self.result)

    def test_malformed_prices_and_counts_do_not_replace_valid_values(self):
        for report, values in (("sku_pricing", {"adjusted_price": 10.401}),
                               ("sku_pricing", {"adjusted_price": 10.3}),
                               ("sku_quantities", {"quantity": True}),
                               ("sku_quantities", {"quantity": 1.5})):
            with self.subTest(report=report, values=values):
                result = deepcopy(self.result)
                result[report]["rows"][0].update(values)
                self.assert_rejected(result)

    def pricing_workbench(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = Store(Path(directory.name) / "test.sqlite3")
        self.current["cid"] = "3"
        self.current["skuMap"] = {k: {"price": 17, "itemNum": k} for k in ("keep", "manual", "replace")}
        self.catalog.detail.side_effect = lambda shop, draft: deepcopy(self.current)
        self.catalog.unpublished.return_value = {}

        def save_remote(endpoint, body):
            self.assertEqual(endpoint, SAVE)
            self.current = deepcopy(body["shopCollectItemInfo"])

        def generate(payload, **kwargs):
            rows = []
            for key, sku in payload["detail"]["skuMap"].items():
                base = sku["price"]
                multiplier = 4 if base < 10 else 3
                rows.append({"sku_key": key, "original_price": base, "adjusted_price": base * multiplier,
                             "multiplier": multiplier, "status": "priced"})
            return {"sku_pricing": {"currency": "CNY", "rows": rows}}

        self.catalog._call.side_effect = save_remote
        flow = Mock(ready=True)
        flow.generate.side_effect = generate
        app = Workbench(store, self.catalog, flow, "live")
        self.addCleanup(app.pool.shutdown)
        app.pool.submit = lambda fn, *args: fn(*args)
        store.synchronize(app.scope, [{"shop_id": "23", "draft_id": "45", "shop_name": "样例店", "title": "样例"}])
        return app, store.listing(app.scope)[0][0]["id"]

    def test_regeneration_uses_confirmed_cost_only_for_matching_untouched_skus(self):
        app, uid = self.pricing_workbench()
        first = app.run(uid)
        self.assertEqual(app.writeback(uid, {"generation_id": first["generation_id"]})["writeback"]["status"], "success")
        self.assertEqual(self.current["skuMap"]["keep"]["price"], 51)
        self.assertEqual(self.current["skuMap"]["keep"]["itemNum"], "")
        # A read after saving can represent the empty platform code as null.
        self.current["skuMap"]["keep"]["itemNum"] = None
        self.current["skuMap"]["manual"]["price"] = 22
        self.current["skuMap"]["replace"]["itemNum"] = "other-product"
        self.current["skuMap"]["new"] = {"itemNum": "new-product", "price": 7}

        second = app.resolve(uid, {"resolution": "regenerate"})
        self.assertNotEqual(second["generation_id"], first["generation_id"])
        bases = {r["sku_key"]: r["original_price"] for r in second["raw_result"]["sku_pricing"]["rows"]}
        self.assertEqual(bases, {"keep": 17, "manual": 22, "replace": 51, "new": 7})
        snapshot = json.loads(app.store.get(uid, app.scope)["generated_before"])
        self.assertEqual(snapshot["skuMap"]["keep"]["price"], 51)
        self.assertEqual(app.writeback(uid, {"generation_id": second["generation_id"]})["writeback"]["status"], "success")
        self.assertEqual({k: v["price"] for k, v in self.current["skuMap"].items()},
                         {"keep": 51, "manual": 66, "replace": 153, "new": 28})

    def test_failed_and_unknown_save_never_establish_a_price_baseline(self):
        app, uid = self.pricing_workbench()
        first = app.run(uid)
        for error in (MiaoshouError("拒绝"), MiaoshouWriteUncertain("回执未知")):
            self.catalog._call.side_effect = error
            with self.assertRaises(RequestError):
                app.writeback(uid, {"generation_id": first["generation_id"]})
            row = app.store.get(uid, app.scope)
            self.assertFalse(json.loads(row.get("applied_prices_json") or "{}"))
        self.current["skuMap"]["keep"]["price"] = 51
        second = app.resolve(uid, {"resolution": "regenerate"})
        updated = next(r for r in second["raw_result"]["sku_pricing"]["rows"] if r["sku_key"] == "keep")
        self.assertEqual((updated["original_price"], updated["adjusted_price"]), (51, 153))

    def test_above_thirty_uses_threefold_and_upgrades_exact_legacy_twofold_coze_rows(self):
        self.before["skuMap"][";a;"]["price"] = self.current["skuMap"][";a;"]["price"] = "30.01"
        self.result["sku_pricing"]["rows"][1].update(original_price="30.01", multiplier=3, adjusted_price=90.03)
        saved = self.save(self.result)
        self.assertEqual(saved["skuMap"][";a;"]["price"], 90.03)

        # Un-republished Coze workflow returning exact legacy 2x (>30 CNY) upgrades cleanly to 3x.
        legacy = deepcopy(self.result)
        legacy["sku_pricing"]["rows"][1].update(original_price="30.01", multiplier=2, adjusted_price=60.02)
        normalized = normalize_sku_pricing(legacy)
        self.assertEqual((normalized["sku_pricing"]["rows"][1]["multiplier"],
                          normalized["sku_pricing"]["rows"][1]["adjusted_price"]), (3, 90.03))
        saved_legacy = self.save(legacy)
        self.assertEqual(saved_legacy["skuMap"][";a;"]["price"], 90.03)
        applied = applied_price_record(self.before, legacy)
        self.assertEqual(applied["rows"][";a;"]["saved_price"], 90.03)

        # Malformed 2x price (>30 with wrong math) or 2x at <=30 is still rejected.
        bad_math = deepcopy(legacy)
        bad_math["sku_pricing"]["rows"][1]["adjusted_price"] = 60.01
        self.assert_rejected(bad_math)
        self.before["skuMap"][";a;"]["price"] = self.current["skuMap"][";a;"]["price"] = 30
        bad_tier = deepcopy(self.result)
        bad_tier["sku_pricing"]["rows"][1].update(original_price=30, multiplier=2, adjusted_price=60)
        self.assert_rejected(bad_tier)
