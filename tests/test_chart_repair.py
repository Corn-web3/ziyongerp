from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock

from backend.chart_repair import repair_required_chart
from backend.results import required_chart_error
from backend.size_chart_return import mapped_size_items


class RequiredChartRepairTests(TestCase):
    def setUp(self):
        self.sizes = ["S:45*35CM(建议体重5斤内)", "M:55*40CM(建议体重12斤内)",
                      "L:65*50CM(建议体重20斤内)", "XL:80*60CM(建议体重40斤内)"]
        self.draft = {"title": "宠物狗沙发床", "skuMap": {}, "saleAttributes": [{"name": "尺码", "values": []}]}
        for i, size in enumerate(self.sizes):
            code = size.split(":")[0]
            self.draft["saleAttributes"][0]["values"].append({"skuKey": code, "name": size})
            for colour in ("red", "blue", "red-soft", "blue-soft"):
                self.draft["skuMap"][f";{colour};{code};"] = {"weight": 1000 if i < 2 else 2000}
        self.columns = [{"id": 1, "name": "长", "necessary": True, "isRange": False, "unit": "cm"},
                        {"id": 2, "name": "净重", "necessary": True, "isRange": False, "unit": "kg"},
                        {"id": 3, "name": "高", "necessary": False, "isRange": False, "unit": "cm"}]
        self.template = {"status": "selected", "sizeTemplateId": "55", "sizeTemplateSource": "erp",
                         "name": "狗沙发", "columns": self.columns}
        self.rules = {"requiredSizeChart": True, "sizeChartTemplate": self.template, "allowEstimatedNetWeight": True}
        self.result = {"images": ["some prior work"], "size_chart": {
            "generation_complete": True, "ready_for_writeback": False, "rows": [],
            "size_rows": [{"size": name.split(":")[0], "scope": "商品",
                           "cells": [{"field": "长度", "mm": 450 + i * 100, "basis": "reported", "reason": "货源"}]}
                          for i, name in enumerate(self.sizes)]}}

    def repair(self, estimate=None):
        return repair_required_chart(self.result, self.draft, self.rules, estimate)

    def test_bib_binds_rows_by_sale_option_when_native_size_axis_is_empty(self):
        colour = {"name": "颜色", "values": [{"skuKey": "a", "name": "男宝5-55斤"},
                                             {"skuKey": "b", "name": "三角巾3-25斤"}]}
        draft = {"skuMap": {";a;": {}, ";b;": {}}, "saleAttributes": [colour, {"name": "尺码", "values": []}]}
        columns = [{"id": 10022, "name": "带子长", "unit": "cm", "isRange": False, "necessary": False}]
        template = {**self.template, "name": "狗围巾", "columns": columns}
        rules = {"requiredSizeChart": True, "sizeChartTemplate": template}
        rows = [{"sku": key, "scope": "商品", "cells": [{"field": "带子长", "mm": length, "basis": "estimated"}]}
                for key, length in ((";a;", 350), (";b;", 280))]
        sizes = [{"size": choice["name"], "scope": row["scope"], "cells": row["cells"]}
                 for choice, row in zip(colour["values"], rows)]
        good = {"size_chart": {"rows": rows, "size_rows": sizes, "generation_complete": True}}
        self.assertEqual(required_chart_error(good, draft, rules), "")
        miss = Mock(side_effect=AssertionError("all measurements already came from Coze"))
        fixed = repair_required_chart({"size_chart": {**good["size_chart"], "generation_complete": False}},
                                      draft, rules, miss)
        self.assertEqual(required_chart_error(fixed, draft, rules), "")
        self.assertEqual(fixed["size_chart"]["size_rows"], sizes)
        for product_level, data in [(False, rows), (True, sizes)]:
            items = mapped_size_items(data, draft, template, columns, product_level=product_level)
            self.assertEqual([(item["sizeName"], item["elementValueList"][0]["elementValue"]) for item in items],
                             [("男宝5-55斤", "35"), ("三角巾3-25斤", "28")])
        miss.assert_not_called()
        def fill_empty(ctx):
            self.assertEqual([(m["size"], m["field"]) for m in ctx["missing"]],
                             [("男宝5-55斤", "带子长"), ("三角巾3-25斤", "带子长")])
            return {"cells": [{"id": item["id"], "mm": 300, "reason": "按围兜结构估算"} for item in ctx["missing"]]}
        filled = repair_required_chart({"size_chart": {}}, draft, rules, fill_empty)
        self.assertEqual(required_chart_error(filled, draft, rules), "")
        colour["values"][1]["name"] = colour["values"][0]["name"]
        self.assertIn("无法", required_chart_error(good, draft, rules))

    def test_dog_bed_repair_only_remaining_net_weights_and_retry_partial(self):
        original = deepcopy(self.result)
        calls = []

        def estimate(context):
            calls.append(context)
            subset = context["missing"][:-1] if len(calls) == 1 else context["missing"]
            self.assertTrue(all(c["field"] == "净重" and c["unit"] == "g" for c in subset))
            return {"cells": [{"id": c["id"], "g": int(c["gross_upper_g"]) - 200,
                               "reason": "按同尺码商品结构估算"} for c in subset]}

        fixed = self.repair(estimate)
        self.assertEqual(self.result, original)
        self.assertIs(fixed["images"], self.result["images"])
        self.assertEqual([[c["size"] for c in call["missing"]] for call in calls], [self.sizes, self.sizes[-1:]])
        chart = fixed["size_chart"]
        self.assertTrue(chart["ready_for_writeback"])
        self.assertEqual("", required_chart_error(fixed, self.draft, self.rules))
        rows = chart["size_rows"]
        self.assertEqual([r["cells"][0] for r in rows], [r["cells"][0] for r in original["size_chart"]["size_rows"]])
        self.assertEqual([r["cells"][1]["basis"] for r in rows], ["estimated"] * 4)
        items = mapped_size_items(rows, self.draft, self.template, self.columns, product_level=True)
        self.assertEqual([r["elementValueList"][1]["elementValue"] for r in items], ["0.8", "0.8", "1.8", "1.8"])
        never_again = Mock(side_effect=AssertionError("all four rows already valid"))
        another = repair_required_chart(fixed, self.draft, self.rules, never_again)
        self.assertEqual(another, fixed)

    def test_actual_net_weight_and_native_cells_do_not_spend_any_model_calls(self):
        for s in self.sizes:
            self.draft["skuMap"][f';blue;{s.split(":")[0]};']["netWeight"] = 400
        self.draft["sizeCharts"] = [{"sizeTemplateId": "55", "elementIds": [1, 3],
                                     "sizeItems": [{"sizeName": self.sizes[0], "elementValueList": [
                                          {"elementId": 3, "elementValue": "16"}]}]}]
        estimate = Mock(side_effect=AssertionError("known values suffice"))
        result = self.repair(estimate)
        self.assertEqual("", required_chart_error(result, self.draft, self.rules))
        for row in result["size_chart"]["size_rows"]:
            net = next(c for c in row["cells"] if c["field"] == "净重")
            self.assertEqual((net["g"], net["basis"]), ("400", "reported"))
        high = next(c for c in result["size_chart"]["size_rows"][0]["cells"] if c["field"] == "高")
        self.assertEqual((high["mm"], high["basis"]), ("160", "reported"))

    def test_invalid_or_ambiguous_answers_never_become_ready(self):
        # Some old results had grams mislabeled as mm, and some copied a recommended pet weight.
        self.result["size_chart"]["size_rows"][0]["cells"].append({"field": "净重", "mm": 450})
        self.result["size_chart"]["size_rows"][1]["cells"].append({"field": "净重", "g": 6000})
        def estimate(ctx):
            ids = [c["id"] for c in ctx["missing"]]
            return {"cells": [{"id": ids[0], "g": 2500, "reason": "宠物体重"},
                              {"id": ids[1], "mm": 700, "reason": "单位错误"},
                              {"id": ids[2], "g": 2000, "reason": "含包装的毛重"},
                              {"id": ids[3], "g": 1300, "reason": "估算"},
                              {"id": ids[3], "g": 1400, "reason": "重复"}]}
        mock = Mock(side_effect=estimate)
        result = self.repair(mock)
        self.assertEqual(2, mock.call_count)
        errors = mock.call_args_list[1].args[0]["previous_errors"]
        self.assertEqual(len(errors), 4)
        self.assertIn("同尺码已知毛重", errors["c1"])
        self.assertIn("按 g", errors["c2"])
        self.assertIn("重复", errors["c4"])
        self.assertFalse(result["size_chart"]["ready_for_writeback"])
        self.assertTrue(required_chart_error(result, self.draft, self.rules))
        self.assertTrue(all(size in result["size_chart"]["issues"][0] for size in self.sizes))

    def test_missing_sku_and_missing_whole_size_use_common_size_identity(self):
        self.result["size_chart"]["size_rows"] = []
        self.result["size_chart"]["rows"] = [
            {"sku": ";blue;S;", "scope": "商品", "cells": [{"field": "长度", "mm": 450}]}]
        def estimate(ctx):
            return {"cells": [{"id": c["id"], c["unit"]: 400, "reason": "按商品款式和尺码推断"}
                              for c in ctx["missing"]]}
        fixed = self.repair(estimate)
        self.assertEqual("", required_chart_error(fixed, self.draft, self.rules))
        self.assertEqual(list(self.draft["skuMap"]), [r["sku"] for r in fixed["size_chart"]["rows"]])
        self.assertTrue(all(cell["mm"] == 450 for row in fixed["size_chart"]["rows"] if row["sku"].endswith(";S;")
                            for cell in row["cells"] if cell["field"] == "长度"))

    def test_conflicting_source_weight_or_scope_do_not_trigger_automatic_estimate(self):
        self.draft["skuMap"][";red;S;"]["netWeight"] = 700
        self.draft["skuMap"][";blue;S;"]["netWeight"] = 740
        estimate = Mock(side_effect=AssertionError("conflicting SKU data requires review"))
        self.assertIn("资料冲突", self.repair(estimate)["size_chart"]["issues"][0])
        self.draft["skuMap"][";blue;S;"]["netWeight"] = 700
        self.result["size_chart"]["size_rows"][2]["scope"] = "包装"
        self.assertIn("测量部位", self.repair(estimate)["size_chart"]["issues"][0])

    def test_all_wrong_then_valid_preserves_measured_provenance(self):
        def estimate(ctx):
            retry = "previous_errors" in ctx
            return {"cells": [{"id": task["id"], "g": 650 if retry else 5000, "reason": "参照同尺码毛重推断"}
                              for task in ctx["missing"]]}
        model = Mock(side_effect=estimate)
        result = self.repair(model)
        self.assertEqual(model.call_count, 2)
        from backend.results import generation_preview
        preview = generation_preview(result, self.draft)["size_chart"]
        self.assertTrue(preview["ready_for_writeback"])
        for row in preview["size_rows"]:
            self.assertEqual(row["cells"][0]["basis"], "reported")
            self.assertEqual(row["cells"][1]["basis"], "estimated")
            self.assertEqual(row["cells"][1]["reason"], "参照同尺码毛重推断")

    def test_partial_existing_native_chart_only_fills_missing_cells_and_sizes(self):
        self.result["size_chart"] = {"status": "沿用妙手已有尺码表", "rows": []}
        self.draft["sizeCharts"] = [{"sizeTemplateId": "55", "sizeTemplateSource": "erp",
                                     "sizeItems": [{"sizeName": size, "elementValueList": [
                                         {"elementId": 1, "elementValue": "45"},
                                         {"elementId": 2, "elementValue": "0.5" if i == 0 else ""}]}
                                       for i, size in enumerate(self.sizes[:3])]}]
        def estimate(ctx):
            self.assertEqual([(m["size"], m["field"]) for m in ctx["missing"]],
                             [(self.sizes[1], "净重"), (self.sizes[2], "净重"),
                              (self.sizes[3], "长"), (self.sizes[3], "净重")])
            return {"cells": [{"id": m["id"], m["unit"]: 550, "reason": "参考形状与毛重"} for m in ctx["missing"]]}
        result = self.repair(estimate)
        chart = result["size_chart"]
        self.assertNotEqual(chart["status"], "沿用妙手已有尺码表")
        self.assertEqual("", required_chart_error(result, self.draft, self.rules))
        self.assertEqual([c["basis"] for c in chart["size_rows"][0]["cells"]], ["reported", "reported"])
        self.assertEqual([c["basis"] for c in chart["size_rows"][-1]["cells"]], ["estimated", "estimated"])

    def test_reported_conflicts_block_model_substitution(self):
        model = Mock(side_effect=AssertionError("do not substitute reported values"))
        first = self.result["size_chart"]["size_rows"][0]
        for measurement in ({"g": 1500}, {"mm": 500}):
            first["cells"].append({"field": "净重", "basis": "reported", **measurement})
            fixed = self.repair(model)
            self.assertFalse(fixed["size_chart"]["ready_for_writeback"])
            self.assertIn("实测", fixed["size_chart"]["issues"][0])
            first["cells"].pop()
        self.draft["skuMap"][";red;S;"]["netWeight"] = 650
        first["cells"].append({"field": "净重", "basis": "reported", "g": 400})
        fixed = self.repair(model)
        self.assertFalse(fixed["size_chart"]["ready_for_writeback"])
        self.assertIn("相互矛盾", fixed["size_chart"]["issues"][0])

    def test_existing_complete_chart_reused_only_if_compatible_with_known_weights(self):
        self.result["size_chart"] = {"status": "沿用妙手已有尺码表"}
        self.draft["sizeCharts"] = [{"sizeTemplateId": "55", "sizeItems": [
            {"sizeName": size, "elementValueList": [{"elementId": 1, "elementValue": 55},
                                                   {"elementId": 2, "elementValue": "0.8"}]} for size in self.sizes]}]
        model = Mock(side_effect=AssertionError())
        self.assertIs(self.repair(model), self.result)
        self.draft["skuMap"][";red;S;"]["netWeight"] = 600
        self.assertFalse(self.repair(model)["size_chart"]["ready_for_writeback"])

    def test_net_estimate_requires_permission(self):
        self.rules["allowEstimatedNetWeight"] = False
        result = self.repair(Mock(side_effect=AssertionError("net estimate disabled")))
        self.assertFalse(result["size_chart"]["ready_for_writeback"])
        self.assertIn("未启用净重估算", result["size_chart"]["issues"][0])

    def test_reports_native_or_bound_to_another_template_untouched(self):
        self.result["size_chart"]["sizeTemplateId"] = "other"
        never = Mock(side_effect=AssertionError())
        self.assertIs(self.result, self.repair(never))
        self.result["size_chart"].pop("sizeTemplateId")
        self.result["writeback"] = {"changes": [{"path": ["sizeCharts"], "value": [{"sizeItems": []}]}]}
        self.assertIs(self.result, self.repair(never))

    def test_completed_repair_clears_stale_chart_review_question(self):
        self.result["size_chart"]["issues"] = ["仍缺尺码数据：S 净重、M 长"]
        self.result["review_questions"] = ["保留提醒", "尺码表：仍缺尺码数据：S 净重、M 长"]
        fixed = self.repair(lambda ctx: {"cells": [
            {"id": m["id"], m["unit"]: 520, "reason": "按猫窝估算"} for m in ctx["missing"]
        ]})
        self.assertTrue(fixed["size_chart"]["ready_for_writeback"])
        self.assertEqual(fixed["review_questions"], ["保留提醒"])
        self.assertIn("仍缺尺码数据：S 净重、M 长", fixed["size_chart"]["discovery_issues"])
