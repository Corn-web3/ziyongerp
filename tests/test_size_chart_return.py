from copy import deepcopy
import unittest
from unittest.mock import patch

from backend.miaoshou import Miaoshou, MiaoshouError, SAVE, SIZE_TEMPLATES, SIZE_TEMPLATE_DETAIL
from backend.results import generation_preview


class SizeChartReturnTests(unittest.TestCase):
    def setUp(self):
        self.client = Miaoshou()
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

    def save(self, prepare_only=False):
        def call(endpoint, body):
            self.calls.append(endpoint)
            if endpoint == SIZE_TEMPLATES:
                self.assertEqual(body, {"cid": 3, "isRsync": 0})
                return self.catalog
            if endpoint == SIZE_TEMPLATE_DETAIL:
                self.assertEqual(body, {"cid": 3, "sizeTemplateId": 5, "sizeTemplateSource": "erp"})
                return self.definition
            self.assertEqual(endpoint, SAVE)
            self.saved = body["shopCollectItemInfo"]

        with patch.object(self.client, "unpublished"), patch.object(self.client, "detail", return_value=self.current), \
                patch.object(self.client, "_call", side_effect=call):
            if prepare_only:
                return self.client.prepare_return("1", "2", self.before, self.report)
            self.client.return_generated("1", "2", self.before, self.report)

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
        self.assertEqual(generation_preview(self.report, self.before)["size_chart"]["status"], "沿用妙手已有尺码表")

    def test_native_chart_with_platform_ids_is_shown_and_sent_as_returned(self):
        body = self.save(prepare_only=True)
        chart = body["shopCollectItemInfo"]["sizeCharts"]
        self.calls.clear()
        self.report = {"writeback": {"changes": [{"path": ["sizeCharts"], "value": chart}]}}
        self.save()
        self.assertEqual(self.calls, [SAVE])
        self.assertEqual(self.saved["sizeCharts"], chart)
        self.assertEqual(generation_preview(self.report, self.before)["size_chart"]["rows"], chart[0]["sizeItems"])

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
