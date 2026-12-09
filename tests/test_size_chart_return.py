from copy import deepcopy
import unittest
from unittest.mock import Mock, patch

from backend.miaoshou import (Miaoshou, MiaoshouError, MiaoshouMissingTemplate, MiaoshouWriteUncertain,
                              SAVE, SIZE_TEMPLATES, SIZE_TEMPLATE_DETAIL)
from backend.results import generation_preview


class SizeChartReturnTests(unittest.TestCase):
    def setUp(self):
        self.client = Miaoshou()
        self.client.category_rules = Mock(return_value={})
        self.before = {
            "shopId": "1", "detailId": "2", "cid": "3",
            "imgUrls": [f"https://img.example/{i}.jpg" for i in range(5)],
            "skuMap": {";red;s;": {}, ";red;m;": {}, ";blue;s;": {}},
            "saleAttributes": [{"name": "尺码", "values": [
                {"skuKey": "s", "name": "S"}, {"skuKey": "m", "name": "M"}]}],
        }
        self.current = deepcopy(self.before)
        self.report = {"size_chart": {"rows": [
            {"sku": sku, "scope": "商品", "cells": [{"field": "胸围", "mm": mm}]}
            for sku, mm in ((";red;s;", 350), (";red;m;", 375), (";blue;s;", 350))]}}
        self.catalog = {"sizeTemplateList": [{"sizeTemplateSource": "erp", "sizeTemplateId": "5"}],
                        "classType": 0, "minSizeChartNum": 1}
        self.definition = {
            "sizeTemplateId": "5", "groupId": 1,
            "sizeSpecMeta": {"elementList": [{"id": 9, "name": "胸围全围", "unit": "cm", "necessary": True}],
                             "groupList": [{"id": 1, "name": "尺码"}]},
            "sizeCharts": {"elementIds": [9], "elementIdAndIsRangeMap": {"9": False},
                           "sizeItems": [{"sizeName": "XXL", "elementValueList": [{"elementId": 9, "elementValue": "99"}]}]},
        }
        self.calls = []
        self.saved = None

    def save(self, prepare_only=False, *, receipt=None, save_error=None):
        def call(endpoint, body):
            self.calls.append(endpoint)
            if endpoint == SIZE_TEMPLATES:
                self.assertEqual(body, {"cid": 3, "isRsync": 0})
                return self.catalog
            if endpoint == SIZE_TEMPLATE_DETAIL:
                self.assertEqual(body, {"cid": 3, "sizeTemplateId": body["sizeTemplateId"], "sizeTemplateSource": "erp"})
                self.assertIn(str(body["sizeTemplateId"]), {t["sizeTemplateId"] for t in self.catalog["sizeTemplateList"]})
                definition = deepcopy(self.definition)
                definition["sizeTemplateId"] = str(body["sizeTemplateId"])
                if body["sizeTemplateId"] == 6:
                    # This second template's chest measurement uses a different platform column ID.
                    definition["sizeSpecMeta"]["elementList"][0]["id"] = 29
                    definition["sizeCharts"].update(elementIds=[29], elementIdAndIsRangeMap={"29": False})
                return definition
            self.assertEqual(endpoint, SAVE)
            if save_error:
                raise save_error
            self.saved = body["shopCollectItemInfo"]

        with patch.object(self.client, "unpublished"), patch.object(self.client, "detail", return_value=self.current), \
                patch.object(self.client, "_call", side_effect=call):
            if prepare_only:
                return self.client.prepare_return("1", "2", self.before, self.report)
            self.client.return_generated("1", "2", self.before, self.report, template_receipt=receipt)

    def test_receipt_only_records_server_verified_template_after_a_confirmed_save(self):
        self.catalog["sizeTemplateList"][0]["name"] = "胸围表"
        self.report["size_chart"]["name"] = "模型给出的名称"
        receipt = {}
        with self.assertRaises(MiaoshouWriteUncertain):
            self.save(receipt=receipt, save_error=MiaoshouWriteUncertain("回执未知"))
        self.assertEqual(receipt, {})
        self.save(receipt=receipt)
        self.assertEqual(receipt, {"cid": "3", "requiredSizeTemplate": None,
                                   "sizeChartTemplate": {"status": "selected", "sizeTemplateId": "5",
                                                         "sizeTemplateSource": "erp", "name": "胸围表"}})
        self.report = {"size_chart": {"rows": [], "sizeTemplateId": "99", "catalogEmpty": True}}
        receipt = {}
        self.calls.clear()
        self.save(receipt=receipt)
        self.assertEqual(self.calls, [SAVE])
        self.assertEqual(receipt, {})

    def test_malformed_catalog_cannot_skip_optional_templates_or_save(self):
        self.client.category_rules.return_value = {"requiredSizeChart": True, "requiredSizeTemplate": False}
        for self.catalog in (None, {}, {"sizeTemplateList": None}, {"sizeTemplateList": "[]"}):
            receipt = {}
            with self.subTest(catalog=self.catalog), self.assertRaisesRegex(MiaoshouError, "列表格式异常") as caught:
                self.save(receipt=receipt)
            self.assertNotIsInstance(caught.exception, MiaoshouMissingTemplate)
            self.assertEqual(receipt, {})
        self.assertNotIn(SAVE, self.calls)

    def test_prepare_returns_the_actual_post_body_without_saving(self):
        body = self.save(prepare_only=True)
        self.assertEqual((body["detailId"], body["shopId"]), (2, 1))
        self.assertEqual(body["shopCollectItemInfo"]["sizeCharts"][0]["elementIds"], [9])
        self.assertEqual(self.calls, [SIZE_TEMPLATES, SIZE_TEMPLATE_DETAIL])

    def test_verified_template_and_skus_supply_native_chart(self):
        self.save()
        chart, = self.saved["sizeCharts"]
        self.assertEqual(self.calls, [SIZE_TEMPLATES, SIZE_TEMPLATE_DETAIL, SAVE])
        self.assertEqual((chart["sizeTemplateId"], chart["sizeTemplateSource"], chart["elementIds"]), ("5", "erp", [9]))
        self.assertTrue(chart["sizeTemplateUniqueId"])
        self.assertEqual(chart["sizeItems"], [
            {"sizeName": name, "elementValueList": [{"elementId": 9, "elementValue": val}],
             "groupValueList": [{"groupId": 1}], "groupIdAndValueMap": {}}
            for name, val in (("S", "35"), ("M", "37.5"))])
        self.current["sizeCharts"] = self.saved["sizeCharts"]
        self.save()
        self.assertEqual(self.saved["sizeCharts"], [chart])

    def product_size_report(self):
        for draft in (self.before, self.current):
            draft["skuMap"] = {";black;": {}, ";pink;": {}}
            draft["saleAttributes"] = [{"name": "尺码", "values": []}]
        return {"status": "可生成尺码表", "ready_for_writeback": True, "rows": [],
                "sizeTemplateId": "5", "sizeTemplateSource": "erp",
                "size_rows": [
                    {"size": size, "scope": "商品", "cells": [
                        {"field": "胸围全围", "mm": mm, "basis": basis, "reason": reason}]}
                    for size, mm, basis, reason in (
                        ("S", 300, "reported", "货源尺码表"), ("M", 350, "estimated", "按相邻尺码补估"))]}

    def test_independent_product_size_chart_previews_and_serializes_by_name(self):
        chart = self.product_size_report()
        self.report = {"size_chart": chart}
        preview = generation_preview(self.report, self.before)["size_chart"]
        self.assertEqual(preview["size_rows"], chart["size_rows"])
        self.assertTrue(preview["ready_for_writeback"])
        body = self.save(prepare_only=True)["shopCollectItemInfo"]
        self.assertEqual(set(body["skuMap"]), {";black;", ";pink;"})
        self.assertEqual(body["saleAttributes"], self.current["saleAttributes"])
        items = body["sizeCharts"][0]["sizeItems"]
        self.assertEqual([(i["sizeName"], i["elementValueList"][0]["elementValue"]) for i in items],
                         [("S", "30"), ("M", "35")])
        self.assertNotIn(SAVE, self.calls)

    def test_partial_independent_chart_stays_in_preview(self):
        chart = self.product_size_report()
        chart["ready_for_writeback"] = False
        chart["status"] = "待核实"
        self.report = {"size_chart": chart}
        self.assertEqual(generation_preview(self.report, self.before)["size_chart"]["status"], "待核实")
        self.assertNotIn("sizeCharts", self.save(prepare_only=True)["shopCollectItemInfo"])
        self.assertEqual(self.calls, [])

    def test_completed_required_chart_remains_visible_until_native_mapping_is_available(self):
        chart = self.product_size_report()
        chart.update(required=True, generation_complete=True, ready_for_writeback=False, status="已生成尺码表",
                     writeback_issues=["尚未取得妙手的尺码列映射"])
        self.report = {"size_chart": chart}
        preview = generation_preview(self.report, self.before)["size_chart"]
        self.assertEqual(preview["size_rows"], chart["size_rows"])
        self.assertEqual(preview["size_rows"][1]["cells"][0]["basis"], "estimated")
        self.assertTrue(preview["generation_complete"])
        self.assertEqual(preview["writeback_issues"], chart["writeback_issues"])
        catalog = self.catalog
        self.catalog = {"classType": 0, "minSizeChartNum": 0, "sizeTemplateList": []}
        with self.assertRaisesRegex(MiaoshouError, "未提供.*尺码模板"):
            self.save()
        self.assertEqual(self.calls, [SIZE_TEMPLATES])
        self.catalog = catalog
        # A user can select or create a template after generation.
        self.assertEqual(len(self.save(prepare_only=True)["shopCollectItemInfo"]["sizeCharts"][0]["sizeItems"]), 2)
        self.assertNotIn(SAVE, self.calls)

    def test_required_chart_with_no_values_never_submits_an_empty_chart(self):
        for report in [
            {"required": True, "generation_complete": True, "size_rows": []},
            {"required": True, "generation_complete": False, "size_rows": [{"size": "M", "cells": []}]},
            {"required": True, "rows": [{"sku": ";red;s;", "cells": [{"field": "长", "mm": 0}]}]},
            {"required": True, "status": "沿用妙手已有尺码表", "rows": []},
        ]:
            with self.subTest(report=report), self.assertRaisesRegex(MiaoshouError, "尺码"):
                self.current["sizeCharts"] = [{"sizeItems": []}]
                self.report = {"size_chart": report}
                self.save()
        self.assertIn(SIZE_TEMPLATE_DETAIL, self.calls)
        self.assertNotIn(SAVE, self.calls)

    def test_native_empty_writeback_cannot_override_generated_required_rows(self):
        self.report = {"size_chart": {**self.product_size_report(), "required": True, "generation_complete": True},
                       "writeback": {"changes": [{"path": ["sizeCharts"], "value": [{"sizeItems": []}]}]}}
        with self.assertRaisesRegex(MiaoshouError, "拟回传.*缺少尺码行"):
            self.save()
        self.assertEqual(self.calls, [])

    def test_independent_chart_keeps_existing_evidence_and_rechecks_size_axis(self):
        self.report = {"size_chart": self.product_size_report()}
        existing = {"sizeTemplateId": "5", "sizeTemplateSource": "erp", "elementIds": [9],
                    "sizeItems": [{"sizeName": "S", "elementValueList": [{"elementId": 9, "elementValue": "30"}]}]}
        self.before["sizeCharts"] = self.current["sizeCharts"] = [existing]
        self.assertEqual(len(self.save(prepare_only=True)["shopCollectItemInfo"]["sizeCharts"][0]["sizeItems"]), 2)
        self.report["size_chart"]["size_rows"][0]["cells"][0]["mm"] = 310
        with self.assertRaisesRegex(MiaoshouError, "现有数值不同"):
            self.save(prepare_only=True)
        self.current["saleAttributes"][0]["values"] = [{"name": "XL", "skuKey": "black"},
                                                     {"name": "XXL", "skuKey": "pink"}]
        with self.assertRaisesRegex(MiaoshouError, "生成后已修改"):
            self.save(prepare_only=True)

    def test_ambiguous_and_incomplete_data_are_reported_before_saving(self):
        self.catalog["sizeTemplateList"].append({"sizeTemplateId": "6", "sizeTemplateSource": "erp"})
        with self.assertRaisesRegex(MiaoshouError, "唯一确定"):
            self.save()
        self.current["sizeTemplateId"] = "5"
        self.report["size_chart"]["rows"][-1]["cells"][0]["mm"] = 999
        with self.assertRaisesRegex(MiaoshouError, "同一尺码"):
            self.save()
        self.report["size_chart"]["rows"].pop()
        with self.assertRaisesRegex(MiaoshouError, "逐款覆盖"):
            self.save()
        self.assertNotIn(SAVE, self.calls)

    def test_empty_chart_keeps_existing_and_does_not_request_templates(self):
        self.report["size_chart"] = {"rows": [], "status": "待补齐"}
        self.before["sizeCharts"] = self.current["sizeCharts"] = [{"sizeTemplateId": "5", "sizeItems": []}]
        self.save()
        self.assertEqual(self.calls, [SAVE])
        self.assertEqual(self.saved["sizeCharts"], self.before["sizeCharts"])
        self.assertEqual(generation_preview(self.report, self.before)["size_chart"]["status"], "待补齐")

    def test_native_chart_with_platform_ids_is_shown_and_sent_as_returned(self):
        body = self.save(prepare_only=True)
        chart = body["shopCollectItemInfo"]["sizeCharts"]
        self.calls.clear()
        self.report = {"writeback": {"changes": [{"path": ["sizeCharts"], "value": chart}]}}
        self.save()
        self.assertEqual(self.calls, [SAVE])
        self.assertEqual(self.saved["sizeCharts"], chart)
        self.assertEqual(generation_preview(self.report, self.before)["size_chart"]["rows"], chart[0]["sizeItems"])

    def test_two_variant_axes_are_combined_and_rechecked_before_save(self):
        axes = [{"name": "尺码", "values": []},
                {"name": "款式", "values": [{"skuKey": "bib", "name": "围兜"}]},
                {"name": "颜色", "values": [{"skuKey": "red", "name": "红色"},
                                         {"skuKey": "blue", "name": "蓝色"}]}]
        self.before.update(saleAttributes=axes, skuMap={";red;bib;": {}, ";blue;bib;": {}})
        self.current = deepcopy(self.before)
        self.report = {"size_chart": {"rows": [
            {"sku": key, "scope": "商品", "cells": [{"field": "胸围", "mm": 300}]}
            for key in self.before["skuMap"]]}}
        body = self.save(prepare_only=True)["shopCollectItemInfo"]
        self.assertEqual([r["sizeName"] for r in body["sizeCharts"][0]["sizeItems"]], ["围兜 / 红色", "围兜 / 蓝色"])
        self.current["saleAttributes"][1]["values"][0]["name"] = "三角巾"
        with self.assertRaisesRegex(MiaoshouError, "生成后已修改"):
            self.save()
        self.assertNotIn(SAVE, self.calls)

    def test_rejects_range_cells_and_concurrent_changes(self):
        self.definition["sizeCharts"]["elementIdAndIsRangeMap"]["9"] = True
        with self.assertRaisesRegex(MiaoshouError, "范围"):
            self.save()
        self.definition["sizeCharts"]["elementIdAndIsRangeMap"]["9"] = False
        self.save()
        self.current["sizeCharts"] = deepcopy(self.saved["sizeCharts"])
        self.current["sizeCharts"][0]["sizeItems"][0]["elementValueList"][0]["elementValue"] = "42"
        with self.assertRaisesRegex(MiaoshouError, "已修改"):
            self.save()

    def test_body_measurements_require_matching_template_scope(self):
        for row in self.report["size_chart"]["rows"]:
            row["scope"] = "人体"
        with self.assertRaisesRegex(MiaoshouError, "人体和商品"):
            self.save()
        self.catalog["sizeTemplateList"][0]["name"] = "人体测量表"
        self.save()
        self.assertEqual(len(self.saved["sizeCharts"][0]["sizeItems"]), 2)


class NativePetChartMappingTests(unittest.TestCase):
    def setUp(self):
        from backend.size_chart_return import mapped_size_chart
        self.map = mapped_size_chart
        self.sizes = ("S", "M", "L", "XL")
        axes = [{"name": size + "：尺寸参考选项图", "skuKey": size} for size in self.sizes]
        self.draft = {"cid": "1495", "saleAttributes": [{"name": "尺码", "values": axes}],
                      "skuMap": {f";{color};{s};": {"weight": 4000} for s in self.sizes for color in ("red", "blue")}}
        self.template = {"sizeTemplateId": "5", "sizeTemplateSource": "erp", "name": "猫窝"}
        self.definition = {"sizeTemplateId": "5", "groupId": 1,
                           "sizeSpecMeta": {"groupList": [{"id": 101, "name": "自定义尺码"}, {"id": 201, "name": "无规格默认尺码"}],
                                            "elementList": [{"id": 1, "name": "长", "unit": "cm", "necessary": True},
                                                            {"id": 2, "name": "净重", "unit": "g", "necessary": True}]},
                           "sizeCharts": {"elementIdAndIsRangeMap": {"1": False, "2": False}, "elementIds": [2, 1],
                                          "sizeItems": [{"sizeName": "S", "elementValueList": [
                                              {"elementId": 2, "elementValue": "1234"}]}]}}
        self.rows = [{"size": s, "scope": "商品", "cells": [{"field": "长度", "mm": 300}]} for s in self.sizes]

    def mapped(self):
        return self.map(self.rows, self.draft, self.draft, self.template, self.definition, product_level=True)[0]

    def test_sales_label_group_ids_and_column_units(self):
        for row in self.rows:
            row["cells"].append({"field": "净重", "g": 800, "basis": "estimated", "reason": "按商品结构估算"})
        self.definition["sizeSpecMeta"]["elementList"][1]["unit"] = "kg"
        chart = self.mapped()
        self.assertEqual(chart["elementIds"], [2, 1])
        self.assertEqual(len(chart["sizeItems"]), 4)
        for size, item in zip(self.sizes, chart["sizeItems"]):
            self.assertEqual(item, {"sizeName": size + "：尺寸参考选项图", "groupIdAndValueMap": {},
                                    "groupValueList": [{"groupId": 101}, {"groupId": 201}],
                                    "elementValueList": [{"elementId": 2, "elementValue": "0.8"},
                                                         {"elementId": 1, "elementValue": "30"}]})

    def test_only_matching_real_sku_net_weights_complete_a_legacy_report(self):
        with self.assertRaisesRegex(ValueError, "必填值：净重"):
            self.mapped()
        for sku in self.draft["skuMap"].values():
            sku["netWeight"] = "799"
        chart = self.mapped()
        for item in chart["sizeItems"]:
            self.assertEqual(item["elementValueList"][0], {"elementId": 2, "elementValue": "799"})
        self.draft["skuMap"][";blue;S;"]["netWeight"] = 770
        with self.assertRaisesRegex(ValueError, "SKU 净重不同"):
            self.mapped()

    def test_weight_cell_with_length_units_or_exceeding_gross_is_rejected(self):
        for row in self.rows:
            row["cells"].append({"field": "净重", "mm": 600})
        with self.assertRaisesRegex(ValueError, "单位"):
            self.mapped()
        for row in self.rows:
            row["cells"][1] = {"field": "净重", "g": 6000}
        with self.assertRaisesRegex(ValueError, "大于.*毛重"):
            self.mapped()
        for row in self.rows:
            row["cells"][1] = {"field": "净重", "g": 4000, "basis": "estimated"}
        with self.assertRaisesRegex(ValueError, "推断净重须低于"):
            self.mapped()

    def test_ambiguous_short_size_and_nonordinary_groups_are_rejected(self):
        self.draft["saleAttributes"][0]["values"][1]["name"] = "S：参考尺寸"
        with self.assertRaisesRegex(ValueError, "唯一对应"):
            self.mapped()
        self.draft["saleAttributes"][0]["values"][1]["name"] = "M"
        self.definition["sizeSpecMeta"]["groupList"].append({"id": 301, "name": "US"})
        with self.assertRaisesRegex(ValueError, "地区"):
            self.mapped()

    def test_size_key_matches_bracket_and_space_annotated_sizes_without_false_matches(self):
        from backend.size_chart_return import _size_key
        for raw, expected in (
            ("S 码【45*35cm】建议8斤内", "S"),
            ("M码【60㎝*45㎝】15斤内", "M"),
            ("L 码（70*55cm）30斤内", "L"),
            ("XL 码[80*60cm]", "XL"),
            ("XS mini小号3斤内", "XS"),
            ("S 小小号4斤内", "S"),
            ("M 小号25斤内【60*50*23㎝】", "M"),
            ("L 中号35斤内【75*60*25㎝】", "L"),
            ("XL 大号55斤内【90*70*28㎝】", "XL"),
            ("S/M (5-10斤)", "S/M"),
            ("S - M", "S - M"),
            ("SMALL", "SMALL"),
            ("MINI", "MINI"),
            ("MINT GREEN", "MINT GREEN"),
            ("S1", "S1"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(_size_key(raw), expected)

        # End-to-end mapping with real bracketed & spaced pet-bed size labels.
        labels = [
            "S 码【45*35cm】建议8斤内",
            "M 码【55*40cm】建议15斤内",
            "L 码【65*50cm】建议30斤内",
            "XL 码【80*60cm】建议60斤内",
        ]
        self.draft["saleAttributes"][0]["values"] = [{"name": label, "skuKey": s} for label, s in zip(labels, self.sizes)]
        for row in self.rows:
            row["cells"].append({"field": "净重", "g": 800, "basis": "estimated", "reason": "按商品结构估算"})
        chart = self.mapped()
        self.assertEqual([item["sizeName"] for item in chart["sizeItems"]], labels)
