"""Tests for required sale-attribute detection, safe one-size autofill, and writeback migration."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend.miaoshou import (CATEGORY_TREE, DETAIL, LIST, RULES, SAVE, SIZE_TEMPLATES, SIZE_TEMPLATE_DETAIL,
                              SOURCE, Miaoshou, MiaoshouError, SizeChartRepairNeeded)
from backend.sale_attributes import (apply_autofilled_size_to_draft, detect_multi_size_warning,
                                     inject_autofilled_size_axis, inject_sale_size_notes,
                                     plan_required_sale_size, public_autofill_notice)
from backend.storage import Store
from backend.workbench import RequestError, Workbench


def _necklace_draft():
    return {
        "detailId": "3548059480",
        "shopId": "19148391",
        "cid": "40284",
        "currency": "CNY",
        "editModel": "shop",
        "title": "宠物珍珠项链新年项圈猫咪狗狗金色项链红色蝴蝶结",
        "imgUrls": [f"https://img.example/{i}.jpg" for i in range(1, 6)],
        "attributes": [],
        "saleAttributes": [
            {
                "templatePid": None, "pid": None, "refPid": None, "parentSpecId": 1001, "name": "颜色",
                "values": [
                    {"vid": 0, "skuKey": "1db64b40", "name": "金线蝴蝶结", "imgUrls": None, "itemNum": None},
                    {"vid": 0, "skuKey": "b88deeae", "name": "爱心蝴蝶结", "imgUrls": None, "itemNum": None},
                ],
            },
            {
                "templatePid": 1377268, "pid": 14, "refPid": 65, "parentSpecId": 3001, "name": "尺码",
                "values": [],
            },
        ],
        "skuMap": {
            ";1db64b40;": {"price": 5.8, "weight": 40, "length": "10", "width": "8", "height": "3", "stock": 100,
                          "imgUrl": "https://img.example/1.jpg", "skuClassification": 1, "numberOfPieces": 1,
                          "numberOfPiecesNew": 1},
            ";b88deeae;": {"price": 5.8, "weight": 38, "length": "10", "width": "8", "height": "3", "stock": 100,
                          "imgUrl": "https://img.example/2.jpg", "skuClassification": 1, "numberOfPieces": 1,
                          "numberOfPiecesNew": 1},
        },
        "basePlateSkuKey": ";1db64b40;",
    }


def _necklace_rules(*, include_one_size=True, required=True, one_size_name="one-size", one_size_vid=29161):
    values = [{"vid": 313, "name": "XS"}, {"vid": 315, "name": "S"}, {"vid": 317, "name": "M"}]
    if include_one_size:
        values = [{"vid": one_size_vid, "name": one_size_name}] + values
    return {
        "requiredSizeChart": True,
        "requiredSizeTemplate": True,
        "productAttributeRules": [],
        "saleAttributeRules": [
            {
                "pid": 14, "templatePid": 1377268, "refPid": 65, "parentSpecId": 3001,
                "name": "尺码", "required": required, "mainSale": False,
                "valueType": "SELECT", "chooseMaxNum": 1, "values": values,
            },
        ],
    }


class SaleAttributesUnitTest(unittest.TestCase):
    def test_ok_when_size_not_required_or_already_populated(self):
        draft = _necklace_draft()
        self.assertEqual(plan_required_sale_size(draft, _necklace_rules(required=False)), {"status": "ok"})
        draft["saleAttributes"][1]["values"] = [{"vid": 29161, "skuKey": "a61c64d5", "name": "one-size"}]
        self.assertEqual(plan_required_sale_size(draft, _necklace_rules()), {"status": "ok"})

    def test_autofill_selects_exact_official_one_size_and_md5_skukey(self):
        draft = _necklace_draft()
        plan = plan_required_sale_size(draft, _necklace_rules())
        self.assertEqual(plan["status"], "autofill")
        self.assertEqual(plan["option"]["vid"], 29161)
        self.assertEqual(plan["option"]["name"], "one-size")
        expected_key = hashlib.md5("one-size".encode("utf-8")).hexdigest()[:8]
        self.assertEqual(plan["option"]["skuKey"], expected_key)
        self.assertEqual(plan["sku_count"], 2)

        # Inject keeps original skuMap keys for Coze input.
        coze_draft = inject_autofilled_size_axis(draft, plan)
        self.assertEqual(list(coze_draft["skuMap"].keys()), [";1db64b40;", ";b88deeae;"])
        self.assertEqual(coze_draft["saleAttributes"][1]["values"][0]["name"], "one-size")
        self.assertEqual(draft["saleAttributes"][1]["values"], [])  # original untouched

        # Apply migrates skuMap keys and basePlateSkuKey in exact axis order.
        migrated = apply_autofilled_size_to_draft(draft, plan)
        self.assertEqual(
            list(migrated["skuMap"].keys()),
            [f";1db64b40;{expected_key};", f";b88deeae;{expected_key};"],
        )
        self.assertEqual(migrated["basePlateSkuKey"], f";1db64b40;{expected_key};")
        self.assertEqual(migrated["skuMap"][f";1db64b40;{expected_key};"]["price"], 5.8)

    def test_autofill_inserts_skukey_first_when_size_axis_is_index_zero(self):
        draft = _necklace_draft()
        draft["saleAttributes"].reverse()  # [尺码(empty), 颜色(2 vals)]
        plan = plan_required_sale_size(draft, _necklace_rules(one_size_name="均码", one_size_vid=26018))
        self.assertEqual(plan["status"], "autofill")
        self.assertEqual(plan["axis_index"], 0)
        migrated = apply_autofilled_size_to_draft(draft, plan)
        key = plan["option"]["skuKey"]
        self.assertEqual(list(migrated["skuMap"].keys()), [f";{key};1db64b40;", f";{key};b88deeae;"])

    def test_blocks_when_category_disallows_one_size(self):
        plan = plan_required_sale_size(_necklace_draft(), _necklace_rules(include_one_size=False))
        self.assertEqual(plan["status"], "blocked")
        self.assertIn("不支持均码/one-size", plan["reason"])
        self.assertIn("XS", plan["reason"])
        self.assertIn("S", plan["reason"])

    def test_blocks_when_other_axis_embeds_multiple_sizes(self):
        for names in (["黑色S", "黑色M", "黑色L"], ["浅灰小号", "浅灰大号"], ["30cm款", "45cm款"]):
            draft = _necklace_draft()
            draft["saleAttributes"][0]["values"] = [
                {"vid": 0, "skuKey": f"k{i}", "name": name} for i, name in enumerate(names)
            ]
            draft["skuMap"] = {f";k{i};": {"price": 10} for i in range(len(names))}
            plan = plan_required_sale_size(draft, _necklace_rules())
            self.assertEqual(plan["status"], "blocked", f"Expected block for {names}")
            self.assertIn("多个尺码字样", plan["reason"])

    def test_blocks_when_unknown_required_sale_attribute_is_empty(self):
        rules = _necklace_rules(required=False)
        rules["saleAttributeRules"].append({
            "pid": 99, "templatePid": 9999, "parentSpecId": 9001, "name": "规格类型",
            "required": True, "valueType": "SELECT", "values": [{"vid": 1, "name": "A"}],
        })
        plan = plan_required_sale_size(_necklace_draft(), rules)
        self.assertEqual(plan["status"], "blocked")
        self.assertIn("规格类型", plan["reason"])

    def test_skukey_collision_is_resolved_uniquely(self):
        draft = _necklace_draft()
        colliding = hashlib.md5("one-size".encode("utf-8")).hexdigest()[:8]
        draft["saleAttributes"][0]["values"][0]["skuKey"] = colliding
        draft["skuMap"] = {f";{colliding};": {"price": 5.8}}
        plan = plan_required_sale_size(draft, _necklace_rules())
        self.assertEqual(plan["status"], "autofill")
        self.assertNotEqual(plan["option"]["skuKey"], colliding)

    def test_multi_size_warning_for_observations_and_garment_titles(self):
        draft = _necklace_draft()
        plan = plan_required_sale_size(draft, _necklace_rules())
        # Necklace with no multi-size observations -> clean (no warning).
        self.assertEqual(detect_multi_size_warning({"size_chart": {"observations": []}}, draft, plan), "")
        # Observations containing XS & M -> warns reviewer!
        warn = detect_multi_size_warning(
            {"size_chart": {"observations": [{"size": "XS"}, {"size": "M"}]}}, draft, plan,
        )
        self.assertIn("XS", warn)
        self.assertIn("one-size", warn)
        # Garment title without multi-size observations -> gentle clothing reminder.
        tuxedo = {**draft, "title": "清仓宠物狗狗西装新郎礼服结婚婚纱"}
        notice = public_autofill_notice(plan, {}, tuxedo)
        self.assertIn("服饰", notice["warning"])


class MiaoshouAndWorkbenchAutofillTest(unittest.TestCase):
    def setUp(self):
        self.client = Miaoshou()
        self.client._key, self.client._secret = "k", "s"
        self.draft = _necklace_draft()
        self.rules = _necklace_rules()
        self.catalog = {
            "classType": 0, "minSizeChartNum": 1,
            "sizeTemplateList": [{"sizeTemplateId": "777", "sizeTemplateSource": "erp", "name": "猫项链"}],
        }
        self.definition = {
            "sizeTemplateId": "777", "groupId": 1,
            "sizeSpecMeta": {
                "groupList": [{"id": 1, "name": "尺码"}],
                "elementList": [{"id": 11, "name": "颈围", "unit": "cm", "necessary": True}],
            },
            "sizeCharts": {"sizeTemplateId": "777", "sizeTemplateSource": "erp",
                           "elementIds": [11], "elementIdAndIsRangeMap": {"11": False}},
        }

    def _call_stub(self, endpoint, body):
        if endpoint == LIST:
            return {"total": 1, "detailList": [{"collectBoxDetailId": self.draft["detailId"], "title": self.draft["title"],
                                                "collectBoxDetailShopList": [{"shopId": "19148391", "shopName": "Cornpet"}]}]}
        if endpoint == DETAIL:
            return {"shopCollectItemInfo": self.draft, "claimToShopIds": [19148391], "editModel": "shop"}
        if endpoint == SOURCE:
            return {"editCommonCollectBoxDetail": {}}
        if endpoint == RULES:
            return self.rules
        if endpoint == CATEGORY_TREE:
            return {"cateTree": {}}
        if endpoint == SIZE_TEMPLATES:
            return self.catalog
        if endpoint == SIZE_TEMPLATE_DETAIL:
            return self.definition
        if endpoint == SAVE:
            self.saved_body = body
            return None
        raise AssertionError(f"Unexpected endpoint {endpoint}")

    def test_workflow_input_injects_axis_and_prepare_return_migrates_skumap_and_chart(self):
        with patch.object(self.client, "_call", side_effect=self._call_stub):
            wf_input = self.client.workflow_input("19148391", "3548059480", self.draft)
        self.assertEqual(wf_input["rules"]["saleSizeAutofill"]["status"], "autofill")
        self.assertEqual(wf_input["detail"]["saleAttributes"][1]["values"][0]["name"], "one-size")
        self.assertEqual(list(wf_input["detail"]["skuMap"].keys()), [";1db64b40;", ";b88deeae;"])

        generated = {
            "source_meta": {"shop_id": "19148391", "detail_id": "3548059480"},
            "titles": {"zh_title": "宠物珍珠项链", "en_title": "Pet Pearl Necklace"},
            "sku_pricing": {"currency": "CNY", "rows": [
                {"sku_key": ";1db64b40;", "status": "priced", "original_price": 5.8, "multiplier": 4, "adjusted_price": 23.2},
                {"sku_key": ";b88deeae;", "status": "priced", "original_price": 5.8, "multiplier": 4, "adjusted_price": 23.2},
            ]},
            "size_chart": {
                "required": True, "generation_complete": True, "ready_for_writeback": True,
                "sizeTemplateId": "777", "sizeTemplateSource": "erp", "status": "可生成尺码表",
                "rows": [],
                "size_rows": [{"size": "one-size", "scope": "商品", "cells": [
                    {"field": "颈围", "mm": 220, "basis": "estimated", "reason": "估算"}
                ]}],
            },
        }
        from backend.preflight import simulate
        from backend.writeback_repair import WritebackRepairAgent
        receipt = {}
        with patch.object(self.client, "_call", side_effect=self._call_stub):
            def dry(**kwargs):
                return self.client.dry_run_return("19148391", "3548059480", self.draft, generated, **kwargs)
            # Check both variant labels after the one-size key migration.
            for sku in self.draft["skuMap"].values():
                sku["height"] = "300"
            blocked = simulate(dry, WritebackRepairAgent(), generated)
            self.assertEqual(blocked["status"], "review")
            self.assertEqual(len(blocked["issues"]), 2)
            for name in ("金线蝴蝶结", "爱心蝴蝶结"):
                self.assertTrue(any(name in issue and "超出妙手允许范围" in issue for issue in blocked["issues"]))
            for sku in self.draft["skuMap"].values():
                sku["height"] = "3"
            report = simulate(dry, WritebackRepairAgent(), generated)
            self.assertEqual(report["status"], "passed", report)
            self.assertEqual(len(report["patches"]), 4)
            self.assertEqual({p["sku_key"] for p in report["patches"]}, set(self.draft["skuMap"]))
            msg = self.client.return_generated(
                "19148391", "3548059480", self.draft, generated,
                template_receipt=receipt, repair_patches=report["patches"],
            )
        self.assertIn("已自动补填尺码：one-size", msg)
        info = self.saved_body["shopCollectItemInfo"]
        size_key = hashlib.md5("one-size".encode("utf-8")).hexdigest()[:8]
        self.assertEqual(info["saleAttributes"][1]["values"][0]["vid"], 29161)
        self.assertEqual(info["saleAttributes"][1]["values"][0]["name"], "one-size")
        self.assertEqual(set(info["skuMap"]), {f";1db64b40;{size_key};", f";b88deeae;{size_key};"})
        self.assertEqual(info["skuMap"][f";1db64b40;{size_key};"]["price"], 23.2)
        self.assertEqual(info["basePlateSkuKey"], f";1db64b40;{size_key};")
        for sku in info["skuMap"].values():
            self.assertEqual((sku["pieceUnitCode"], sku["pieceNewUnitCode"]), (1, 1))
        self.assertEqual(info["sizeCharts"][0]["sizeItems"][0]["sizeName"], "one-size")
        self.assertEqual(info["sizeCharts"][0]["sizeItems"][0]["elementValueList"][0]["elementValue"], "22")

        # A rerun must reuse 5.8 under the migrated SKU key instead of marking up 23.2 again.
        from backend.sku_return import applied_price_record, reusable_price_bases
        applied = applied_price_record(self.draft, generated, sku_key_map=receipt.get("skuKeyMap"))
        self.assertEqual(set(applied["rows"]), {f";1db64b40;{size_key};", f";b88deeae;{size_key};"})
        self.assertEqual(
            reusable_price_bases(info, applied),
            {f";1db64b40;{size_key};": 5.8, f";b88deeae;{size_key};": 5.8},
        )

    def test_all_optional_template_columns_require_all_selected_cells_for_miaoshou_save(self):
        from backend.chart_repair import repair_required_chart
        from backend.results import populated_native_chart, required_chart_error
        template = {
            "status": "selected", "name": "猫项链",
            "sizeTemplateId": "493456", "sizeTemplateSource": "erp",
            "columns": [
                {"id": 10019, "name": "颈围", "unit": "cm", "necessary": False, "isRange": False},
                {"id": 10002, "name": "胸围全围", "unit": "cm", "necessary": False, "isRange": False},
            ],
        }
        partial_native = [{"sizeTemplateId": "493456", "sizeTemplateSource": "erp", "sizeItems": [
            {"sizeName": "one-size", "elementValueList": [
                {"elementId": 10019, "elementValue": "30"}, {"elementId": 10002, "elementValue": ""},
            ]}
        ]}]
        self.assertFalse(populated_native_chart(partial_native, template=template))
        full_native = [{"sizeTemplateId": "493456", "sizeTemplateSource": "erp", "sizeItems": [
            {"sizeName": "one-size", "elementValueList": [
                {"elementId": 10019, "elementValue": "30"}, {"elementId": 10002, "elementValue": "34"},
            ]}
        ]}]
        self.assertTrue(populated_native_chart(full_native, template=template))

        # Repair fills every selected column when no column is marked necessary=True.
        plan = plan_required_sale_size(self.draft, self.rules)
        effective = apply_autofilled_size_to_draft(self.draft, plan)
        rules = {**self.rules, "sizeChartTemplate": template, "saleSizeAutofill": plan}
        partial_res = {"size_chart": {"required": True, "sizeTemplateId": "493456", "sizeTemplateSource": "erp",
                                      "size_rows": [{"size": "one-size", "scope": "商品", "cells": [
                                          {"field": "颈围", "mm": 300, "basis": "estimated", "reason": "估算"}
                                      ]}]}}
        self.assertIn("胸围全围", required_chart_error(partial_res, effective, rules))
        repaired = repair_required_chart(
            partial_res, effective, rules,
            lambda ctx: {"cells": [{"id": m["id"], m["unit"]: 340, "reason": "补齐"} for m in ctx["missing"]]},
        )
        self.assertEqual(required_chart_error(repaired, effective, rules), "")
        fields = {c["field"] for c in repaired["size_chart"]["size_rows"][0]["cells"]}
        self.assertEqual(fields, {"颈围", "胸围全围"})

    def test_legacy_estimated_multi_size_result_repairs_to_one_size_on_writeback(self):
        # Simulate an existing generation from before autofill (5 estimated XS~XL rows).
        legacy_result = {
            "source_meta": {"shop_id": "19148391", "detail_id": "3548059480"},
            "titles": {"zh_title": "宠物珍珠项链", "en_title": "Pet Pearl Necklace"},
            "size_chart": {
                "required": True, "generation_complete": True, "ready_for_writeback": True,
                "sizeTemplateId": "777", "sizeTemplateSource": "erp", "status": "可生成尺码表",
                "rows": [],
                "size_rows": [
                    {"size": s, "scope": "商品", "cells": [
                        {"field": "颈围", "mm": 200, "basis": "estimated", "reason": "旧估算"}
                    ]} for s in ("XS", "S", "M")
                ],
            },
        }
        with patch.object(self.client, "_call", side_effect=self._call_stub):
            with self.assertRaises(SizeChartRepairNeeded) as raised:
                self.client.prepare_return(
                    "19148391", "3548059480", self.draft, legacy_result,
                )
        gap = raised.exception
        self.assertEqual(gap.rules["saleSizeAutofill"]["status"], "autofill")

        with tempfile.TemporaryDirectory() as tmp:
            class FakeFlow:
                ready = True
                def estimate_size_cells(self, ctx):
                    self.seen = ctx
                    return {"cells": [{"id": m["id"], m["unit"]: 210, "reason": "按均码估算"} for m in ctx["missing"]]}

            flow = FakeFlow()
            wb = Workbench(Store(Path(tmp) / "db.sqlite3"), self.client, flow, "live")
            self.addCleanup(wb.pool.shutdown)
            repaired, problem = wb._complete_chart(legacy_result, gap.draft, gap.rules)
            self.assertEqual(problem, "")
            self.assertEqual([r["size"] for r in repaired["size_chart"]["size_rows"]], ["one-size"])
            self.assertEqual(flow.seen["missing"][0]["size"], "one-size")

    def test_auto_splits_pure_size_and_mixed_color_size_variants_losslessly(self):
        rules = _necklace_rules()
        rules["saleAttributeRules"][0]["templatePid"] = 1305044
        rules["saleAttributeRules"][0]["chooseMaxNum"] = 10
        rules["saleAttributeRules"][0]["values"] = [
            {"vid": 26018, "name": "均码"}, {"vid": 315, "name": "S"},
            {"vid": 317, "name": "M"}, {"vid": 319, "name": "L"},
        ]
        # Exact 3586732358 shape: size axis at index 0 (empty), color axis holds pure size variants.
        pure_draft = {
            "detailId": "3586732358", "shopId": "19148391", "cid": "1516", "currency": "CNY",
            "title": "宠物卡通伊丽莎白项圈", "imgUrls": [f"https://img.example/{i}.jpg" for i in range(1, 6)],
            "saleAttributes": [
                {"templatePid": 1305044, "pid": 14, "refPid": 65, "parentSpecId": 3001, "name": "尺码", "values": []},
                {"templatePid": None, "pid": None, "refPid": None, "parentSpecId": 1001, "name": "颜色", "values": [
                    {"vid": 0, "skuKey": "e2e8ed53", "name": "S【脖围6-18cm】"},
                    {"vid": 0, "skuKey": "36765007", "name": "M【脖围9-23cm】"},
                    {"vid": 0, "skuKey": "4703cc8b", "name": "L【脖围14-30cm】"},
                ]},
            ],
            "skuMap": {
                ";e2e8ed53;": {"price": 12, "weight": 55, "itemNum": "1103777902295_礼服_S【脖围6-18cm】"},
                ";36765007;": {"price": 14, "weight": 65, "itemNum": "1103777902295_礼服_M【脖围9-23cm】"},
                ";4703cc8b;": {"price": 16, "weight": 85, "itemNum": "1103777902295_礼服_L【脖围14-30cm】"},
            },
        }
        plan = plan_required_sale_size(pure_draft, rules)
        self.assertEqual((plan["status"], plan["source"]), ("split", "auto"))
        self.assertEqual([o["name"] for o in plan["size_options"]], ["S", "M", "L"])
        self.assertEqual([o["name"] for o in plan["color_options"]], ["礼服"])
        migrated = apply_autofilled_size_to_draft(pure_draft, plan)
        self.assertEqual([v["name"] for v in migrated["saleAttributes"][0]["values"]], ["S", "M", "L"])
        self.assertEqual([v["name"] for v in migrated["saleAttributes"][1]["values"]], ["礼服"])
        self.assertEqual(len(migrated["skuMap"]), 3)
        self.assertEqual(migrated["skuMap"][plan["sku_key_map"][";e2e8ed53;"]]["price"], 12)
        self.assertEqual(migrated["skuMap"][plan["sku_key_map"][";4703cc8b;"]]["weight"], 85)
        noted = inject_sale_size_notes({"notesText": "已有说明"}, plan)
        self.assertIn("S【脖围6-18cm】", noted["notesText"])
        self.assertIn("L【脖围14-30cm】", noted["notesText"])

        # Mixed color + size variants in one axis.
        mixed = _necklace_draft()
        mixed_rules = _necklace_rules()
        mixed_rules["saleAttributeRules"][0]["chooseMaxNum"] = 10
        mixed_rules["saleAttributeRules"][0]["values"] = rules["saleAttributeRules"][0]["values"]
        mixed["saleAttributes"][0]["values"] = [
            {"vid": 0, "skuKey": "k1", "name": "粉色 S【脖围6-18cm】"},
            {"vid": 0, "skuKey": "k2", "name": "粉色 M【脖围9-23cm】"},
            {"vid": 0, "skuKey": "k3", "name": "蓝色 S【脖围6-18cm】"},
            {"vid": 0, "skuKey": "k4", "name": "蓝色 M【脖围9-23cm】"},
        ]
        mixed["skuMap"] = {f";k{i};": {"price": 10 + i} for i in range(1, 5)}
        mplan = plan_required_sale_size(mixed, mixed_rules)
        self.assertEqual((mplan["status"], mplan["source"]), ("split", "auto"))
        self.assertEqual([o["name"] for o in mplan["color_options"]], ["粉色", "蓝色"])
        self.assertEqual([o["name"] for o in mplan["size_options"]], ["S", "M"])
        mmigrated = apply_autofilled_size_to_draft(mixed, mplan)
        self.assertEqual(len(mmigrated["skuMap"]), 4)
        self.assertEqual(mmigrated["skuMap"][mplan["sku_key_map"][";k4;"]]["price"], 14)

    def test_manual_sale_size_choice_resolves_ambiguous_sizes_and_rejects_collisions(self):
        rules = _necklace_rules(include_one_size=False)
        rules["saleAttributeRules"][0]["chooseMaxNum"] = 10
        draft = _necklace_draft()
        draft["saleAttributes"][0]["values"] = [
            {"vid": 0, "skuKey": "k1", "name": "粉色 18cm"},
            {"vid": 0, "skuKey": "k2", "name": "粉色 23cm"},
        ]
        draft["skuMap"] = {";k1;": {"price": 12}, ";k2;": {"price": 15}}
        blocked = plan_required_sale_size(draft, rules)
        self.assertEqual(blocked["status"], "blocked")
        self.assertTrue(blocked["can_configure"])
        self.assertEqual([r["suggested_color"] for r in blocked["sku_rows"]], ["粉色", "粉色"])

        # Duplicate (color, size) pair is rejected cleanly.
        with self.assertRaisesRegex(ValueError, "重复"):
            plan_required_sale_size(draft, rules, sale_size_choice={
                "cid": "40284", "axis_name": "尺码",
                "rows": [
                    {"sku_key": ";k1;", "size_vid": 313, "color": "粉色"},
                    {"sku_key": ";k2;", "size_vid": 313, "color": "粉色"},
                ],
            })

        # Valid user mapping succeeds and migrates losslessly.
        manual = plan_required_sale_size(draft, rules, sale_size_choice={
            "cid": "40284", "axis_name": "尺码",
            "rows": [
                {"sku_key": ";k1;", "size_vid": 313, "color": "粉色"},
                {"sku_key": ";k2;", "size_vid": 315, "color": "粉色"},
            ],
        })
        self.assertEqual((manual["status"], manual["source"]), ("split", "manual"))
        migrated = apply_autofilled_size_to_draft(draft, manual)
        self.assertEqual([v["name"] for v in migrated["saleAttributes"][1]["values"]], ["XS", "S"])
        self.assertEqual(migrated["skuMap"][manual["sku_key_map"][";k2;"]]["price"], 15)

    def test_workbench_blocks_before_coze_when_required_size_cannot_autofill(self):
        self.rules = _necklace_rules(include_one_size=False)
        with tempfile.TemporaryDirectory() as tmp:
            class NeverCoze:
                ready = True
                def generate(self, *args, **kwargs):
                    raise AssertionError("Coze must not be called when required sale size is blocked")

            store = Store(Path(tmp) / "db.sqlite3")
            with patch.object(self.client, "_call", side_effect=self._call_stub):
                store.synchronize(self.client.scope(), self.client.list_products())
                uid = store.listing(self.client.scope())[0][0]["id"]
                wb = Workbench(store, self.client, NeverCoze(), "live")
                self.addCleanup(wb.pool.shutdown)
                wb.pool.submit = lambda fn, *args: fn(*args)
                with self.assertRaises(RequestError) as caught:
                    wb.run(uid)
                detail = wb.detail(uid)
            err = caught.exception
            self.assertEqual((err.status, err.code), (409, "sale_size_blocked"))
            self.assertEqual(err.template["cid"], "40284")
            self.assertEqual(err.template["kind"], "no_one_size")
            self.assertTrue(err.template["can_configure"])
            self.assertIn("S", err.template["allowed_options"])
            self.assertEqual(len(err.template["sku_rows"]), 2)
            self.assertIn("不支持均码/one-size", err.template["reason"])
            self.assertEqual(detail["status"], "pending")
            self.assertEqual(detail["error"], "")

    def test_split_end_to_end_generation_preflight_and_writeback(self):
        self.rules = _necklace_rules(include_one_size=False)
        self.rules["saleAttributeRules"][0]["chooseMaxNum"] = 10
        self.draft["saleAttributes"][0]["values"] = [
            {"vid": 0, "skuKey": "k1", "name": "粉色 XS【脖围15cm】"},
            {"vid": 0, "skuKey": "k2", "name": "粉色 S【脖围20cm】"},
        ]
        self.draft["skuMap"] = {
            ";k1;": {"price": 5.8, "stock": 50, "weight": 50, "length": "10", "width": "8", "height": "3",
                     "imgUrl": "https://img.example/1.jpg", "individuallyPacked": 0},
            ";k2;": {"price": 6.0, "stock": 50, "weight": 60, "length": "12", "width": "9", "height": "3",
                     "imgUrl": "https://img.example/2.jpg", "individuallyPacked": 0},
        }
        self.draft["basePlateSkuKey"] = ";k1;"
        plan = plan_required_sale_size(self.draft, self.rules)
        self.assertEqual((plan["status"], plan["source"]), ("split", "auto"))
        k1_new = plan["sku_key_map"][";k1;"]
        k2_new = plan["sku_key_map"][";k2;"]

        with patch.object(self.client, "_call", side_effect=self._call_stub):
            wf_input = self.client.workflow_input("19148391", "3548059480", self.draft)
        self.assertEqual(set(wf_input["detail"]["skuMap"]), {k1_new, k2_new})
        self.assertIn("粉色 XS【脖围15cm】", wf_input["source"]["notesText"])

        generated = {
            "source_meta": {"shop_id": "19148391", "detail_id": "3548059480"},
            "titles": {"zh_title": "宠物项圈", "en_title": "Pet Collar"},
            "sku_pricing": {"currency": "CNY", "rows": [
                {"sku_key": k1_new, "status": "priced", "original_price": 5.8, "multiplier": 4, "adjusted_price": 23.2},
                {"sku_key": k2_new, "status": "priced", "original_price": 6.0, "multiplier": 4, "adjusted_price": 24.0},
            ]},
            "size_chart": {
                "required": True, "generation_complete": True, "ready_for_writeback": True,
                "sizeTemplateId": "777", "sizeTemplateSource": "erp", "status": "可生成尺码表",
                "rows": [],
                "size_rows": [
                    {"size": "XS", "scope": "商品", "cells": [{"field": "颈围", "mm": 150, "basis": "reported", "reason": "货源"}]},
                    {"size": "S", "scope": "商品", "cells": [{"field": "颈围", "mm": 200, "basis": "reported", "reason": "货源"}]},
                ],
            },
        }
        from backend.preflight import simulate
        from backend.writeback_repair import WritebackRepairAgent
        with patch.object(self.client, "_call", side_effect=self._call_stub):
            report = simulate(
                lambda **kw: self.client.dry_run_return("19148391", "3548059480", self.draft, generated,
                                                        saved_sale_plan=plan, **kw),
                WritebackRepairAgent(), generated,
            )
            self.assertEqual(report["status"], "passed", report)
            msg = self.client.return_generated("19148391", "3548059480", self.draft, generated,
                                               repair_patches=report["patches"], saved_sale_plan=plan)
        self.assertIn("已自动拆分尺码：XS / S", msg)
        info = self.saved_body["shopCollectItemInfo"]
        self.assertEqual([v["name"] for v in info["saleAttributes"][0]["values"]], ["粉色"])
        self.assertEqual([v["name"] for v in info["saleAttributes"][1]["values"]], ["XS", "S"])
        self.assertEqual(set(info["skuMap"]), {k1_new, k2_new})
        self.assertEqual(info["skuMap"][k1_new]["price"], 23.2)
        self.assertEqual(info["skuMap"][k2_new]["price"], 24.0)
        self.assertEqual(info["basePlateSkuKey"], k1_new)
        self.assertEqual([r["sizeName"] for r in info["sizeCharts"][0]["sizeItems"]], ["XS", "S"])

    def test_empty_sale_attributes_single_sku_autofills_default_color_and_migrates_writeback(self):
        single = {
            "detailId": "3590079062",
            "shopId": "19148391",
            "cid": "1502",
            "currency": "CNY",
            "editModel": "shop",
            "title": "椭圆形猫抓板带木质圆球猫猫益智玩具",
            "imgUrls": [f"https://img.example/{i}.jpg" for i in range(1, 6)],
            "attributes": [],
            "saleAttributes": [],
            "skuMap": {
                ";;": {"price": 20, "weight": 1000, "length": "4", "width": "30", "height": "45", "stock": 500,
                       "imgUrl": "https://img.example/1.jpg", "skuClassification": 1, "numberOfPieces": None,
                       "pieceUnitCode": 1, "numberOfPiecesNew": None, "pieceNewUnitCode": 1},
            },
            "basePlateSkuKey": None,
        }
        cat_rules = {
            "requiredSizeChart": False,
            "requiredSizeTemplate": False,
            "productAttributeRules": [],
            "saleAttributeRules": [
                {"pid": None, "templatePid": None, "refPid": None, "parentSpecId": 1001,
                 "name": "颜色", "required": False, "valueType": "STRING", "chooseMaxNum": 20, "values": []},
                {"pid": None, "templatePid": None, "refPid": None, "parentSpecId": 3001,
                 "name": "尺码", "required": False, "valueType": "STRING", "chooseMaxNum": 20, "values": []},
            ],
        }
        plan = plan_required_sale_size(single, cat_rules)
        self.assertEqual(plan["status"], "autofill")
        self.assertEqual(plan["axis_name"], "颜色")
        self.assertEqual(plan["axis_meta"]["parentSpecId"], 1001)
        self.assertEqual(plan["option"]["vid"], 0)
        self.assertEqual(plan["option"]["name"], "主图款")
        expected_key = hashlib.md5("主图款".encode("utf-8")).hexdigest()[:8]
        self.assertEqual(plan["option"]["skuKey"], expected_key)
        self.assertEqual(detect_multi_size_warning({}, {**single, "title": "宠物礼服衣服"}, plan), "")

        # Fallback when saleAttributeRules is empty, and SELECT-only handling.
        fallback_plan = plan_required_sale_size(single, {"productAttributeRules": [], "saleAttributeRules": []})
        self.assertEqual((fallback_plan["status"], fallback_plan["axis_name"], fallback_plan["option"]["name"]),
                         ("autofill", "颜色", "主图款"))
        select_only_rules = {
            "productAttributeRules": [],
            "saleAttributeRules": [{"pid": 13, "templatePid": 1, "parentSpecId": 1001, "name": "颜色",
                                    "required": False, "valueType": "SELECT", "values": [{"vid": 1, "name": "黑"}]}],
        }
        self.assertEqual(plan_required_sale_size(single, select_only_rules)["status"], "blocked")
        # Non-empty token skuKey is never treated as an empty single-SKU draft.
        non_empty = {**single, "skuMap": {";a;": single["skuMap"][";;"]}}
        self.assertEqual(plan_required_sale_size(non_empty, cat_rules), {"status": "ok"})

        self.draft = single
        self.rules = cat_rules
        self.catalog = {"sizeTemplateList": []}
        generated = {
            "source_meta": {"shop_id": "19148391", "detail_id": "3590079062"},
            "titles": {"zh_title": "椭圆形猫抓板", "en_title": "Oval Cat Scratcher"},
            "sku_pricing": {"currency": "CNY", "rows": [
                {"sku_key": ";;", "status": "priced", "original_price": 20, "multiplier": 3, "adjusted_price": 60},
            ]},
            "sku_quantities": {"rows": [
                {"sku_key": ";;", "status": "identified", "quantity": 1,
                 "image_url": "https://img.example/1.jpg", "reason": "单件"},
            ]},
            "sku_packaging": {"rows": [
                {"sku_key": ";;", "length": "4", "width": "30", "height": "45", "weight": 1000,
                 "sources": {"length": "original", "width": "original", "height": "original", "weight": "original"}},
            ]},
        }
        from backend.preflight import simulate
        from backend.writeback_repair import WritebackRepairAgent
        receipt = {}
        with patch.object(self.client, "_call", side_effect=self._call_stub):
            report = simulate(
                lambda **kw: self.client.dry_run_return("19148391", "3590079062", self.draft, generated, **kw),
                WritebackRepairAgent(), generated,
            )
            self.assertEqual(report["status"], "passed", report)
            msg = self.client.return_generated(
                "19148391", "3590079062", self.draft, generated,
                template_receipt=receipt, repair_patches=report["patches"],
            )
        self.assertIn("已自动补填颜色：主图款", msg)
        info = self.saved_body["shopCollectItemInfo"]
        self.assertEqual(len(info["saleAttributes"]), 1)
        self.assertEqual(info["saleAttributes"][0]["name"], "颜色")
        self.assertEqual(info["saleAttributes"][0]["parentSpecId"], 1001)
        self.assertEqual(info["saleAttributes"][0]["values"], [
            {"vid": 0, "skuKey": expected_key, "name": "主图款", "imgUrls": None, "itemNum": None}
        ])
        new_sku_key = f";{expected_key};"
        self.assertEqual(list(info["skuMap"].keys()), [new_sku_key])
        self.assertEqual(info["skuMap"][new_sku_key]["price"], 60)
        self.assertEqual(info["skuMap"][new_sku_key]["numberOfPieces"], 1)
        self.assertEqual(receipt.get("skuKeyMap"), {";;": new_sku_key})


if __name__ == "__main__":
    unittest.main()
