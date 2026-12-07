import unittest
from copy import deepcopy
from unittest.mock import Mock, patch

from backend.miaoshou import SAVE, Miaoshou, MiaoshouError, MiaoshouMissingTemplate, allow_estimated_net_weight
from backend.size_templates import (AmbiguousSizeTemplateError, IncompatibleSizeTemplateError,
                                    NoSizeTemplateError, resolve_size_template)


class TemplateSelectionTests(unittest.TestCase):
    def setUp(self):
        self.draft = {"title": "可拆卸蘑菇猫窝", "detailId": "2", "shopId": "5", "cid": "1495",
                      "imgUrls": [f"https://shop.example/{i}.png" for i in range(5)]}
        self.catalog = {"classType": 0, "minSizeChartNum": 1, "sizeTemplateList": [
            {"sizeTemplateId": str(i), "name": name, "sizeTemplateSource": "erp"}
            for i, name in enumerate(("咖啡杯专用", "猫窝", "宠物盆", "服饰"), start=1)]}
        all_columns = [{"id": i, "name": name, "unit": unit, "necessary": required}
                       for i, (name, unit, required) in enumerate([
                           ("直径", "cm", False), ("高", "cm", False), ("宽", "cm", True),
                           ("净重", "g", True), ("长", "cm", True)], start=1)]
        self.defs = {}
        for template in self.catalog["sizeTemplateList"]:
            tid = template["sizeTemplateId"]
            self.defs[tid] = {"sizeTemplateId": tid, "groupId": 1,
                              "sizeSpecMeta": {"elementList": deepcopy(all_columns),
                                               "groupList": [{"id": 101, "name": "自定义尺码"},
                                                             {"id": 201, "name": "无规格默认尺码"}]},
                              "sizeCharts": {"elementIds": [3, 4, 5, 2], "sizeItems": [],
                                             "elementIdAndIsRangeMap": {str(k): False for k in (2, 3, 4, 5)}}}
        self.load = Mock(side_effect=lambda t: self.defs[t["sizeTemplateId"]])

    def resolve(self, report=None, preferred=None, choice=None):
        return resolve_size_template(self.catalog, self.draft, report or {}, self.load, preferred_template=preferred,
                                     template_choice=choice)

    def test_ambiguity_only_offers_valid_tied_matches_and_choice_overrides_soft_preference(self):
        self.draft["title"] = "可拆卸猫窝内部尺寸和猫窝外部尺寸"
        for entry, name in zip(self.catalog["sizeTemplateList"], ["猫窝内部尺寸", "猫窝外部尺寸", "可拆卸", "其他"]):
            entry["name"] = name
            entry["sample"] = "not public"
        self.defs["3"]["sizeCharts"]["elementIdAndIsRangeMap"]["2"] = True
        with self.assertRaises(AmbiguousSizeTemplateError) as caught:
            self.resolve()
        self.assertEqual(caught.exception.choices, [
            {"sizeTemplateId": "1", "sizeTemplateSource": "erp", "name": "猫窝内部尺寸"},
            {"sizeTemplateId": "2", "sizeTemplateSource": "erp", "name": "猫窝外部尺寸"}])
        self.load.reset_mock()
        chosen = {"cid": "1495", "sizeTemplateId": "2", "sizeTemplateSource": "erp"}
        template, _, _ = self.resolve(preferred=caught.exception.choices[0], choice=chosen)
        self.assertEqual(template["sizeTemplateId"], "2")
        self.load.assert_called_once_with(template)

    def test_manual_choice_cannot_change_binding_category_species_or_fall_back(self):
        choice = {"cid": "1495", "sizeTemplateId": "1", "sizeTemplateSource": "erp"}
        for change in ({"cid": "900"}, {"sizeTemplateId": "999"}, {"sizeTemplateSource": "api"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.resolve(choice={**choice, **change})
        self.draft["sizeCharts"] = [{"sizeTemplateId": "2", "sizeTemplateSource": "erp"}]
        with self.assertRaisesRegex(ValueError, "绑定"):
            self.resolve(choice=choice)
        del self.draft["sizeCharts"]
        self.catalog["sizeTemplateList"][0]["name"] = "狗窝"
        with self.assertRaisesRegex(ValueError, "物种"):
            self.resolve(choice=choice)
        self.load.assert_not_called()
        self.catalog["sizeTemplateList"][0]["name"] = "宠物用品"
        self.defs["1"]["sizeCharts"]["elementIdAndIsRangeMap"]["2"] = True
        with self.assertRaisesRegex(ValueError, "范围"):
            self.resolve(choice=choice)
        self.assertEqual(self.load.call_count, 1)

    def test_old_four_rows_and_new_input_select_same_template(self):
        for report in ({}, {"size_rows": [{"scope": "商品", "cells": [{"field": f, "mm": 30}
                                                              for f in ("长度", "宽度", "高度")]}]}):
            with self.subTest(report=bool(report)):
                self.load.reset_mock()
                t, _, cols = self.resolve(report)
                self.assertEqual(t["name"], "猫窝")
                self.assertEqual([c["name"] for c in cols], ["宽", "净重", "长", "高"])
                self.assertEqual([c["unit"] for c in cols], ["cm", "g", "cm", "cm"])
                self.assertEqual(self.load.call_count, 1)
        self.catalog["sizeTemplateList"].reverse()
        self.assertEqual(self.resolve()[0]["name"], "猫窝")

    def test_dog_bed_gets_binding_and_required_net_weight_before_generation(self):
        self.draft["title"] = "狗窝四季通用可拆洗小型犬比熊泰迪狗狗床宠物沙发睡窝专用狗睡垫"
        for entry, name in zip(self.catalog["sizeTemplateList"], ["狗沙发。", "猫咪沙发", "猫咪床。", "猫沙发"]):
            entry["name"] = name
        for tid in ("2", "3"):
            self.defs[tid]["sizeCharts"]["elementIds"].remove(2)
        report = {"size_rows": [{"size": "S", "scope": "商品", "cells": [
            {"field": field, "mm": 100} for field in ("长度", "宽度", "高度")]}]}
        for data in ({}, report):
            template, _, cols = self.resolve(data)
            self.assertEqual(template["name"], "狗沙发。")
            self.assertEqual([(c["name"], c["unit"]) for c in cols if c["necessary"]],
                             [("宽", "cm"), ("净重", "g"), ("长", "cm")])
        self.assertEqual(self.resolve(preferred={"sizeTemplateId": "2", "sizeTemplateSource": "erp"})[0]["name"],
                         "狗沙发。")
        self.draft["title"] = "猫狗通用宠物沙发"
        with self.assertRaisesRegex(ValueError, "无法唯一确定"):
            self.resolve()

    def test_preference_is_revalidated_and_draft_binding_wins(self):
        old = {"sizeTemplateId": "1", "sizeTemplateSource": "erp"}
        self.assertEqual(self.resolve(preferred=old)[0]["sizeTemplateId"], "1")
        self.defs["1"]["sizeCharts"]["elementIdAndIsRangeMap"]["2"] = True
        self.assertEqual(self.resolve(preferred=old)[0]["sizeTemplateId"], "2")
        self.draft["sizeTemplateId"] = "3"
        self.assertEqual(self.resolve(preferred=old)[0]["sizeTemplateId"], "3")
        with self.assertRaisesRegex(ValueError, "不一致"):
            self.resolve({"sizeTemplateId": "2"})

    def test_schema_equivalence_is_deterministic_and_semantic_conflicts_stay_unresolved(self):
        self.draft["title"] = "普通宠物用品"
        self.catalog["sizeTemplateList"].reverse()
        self.assertEqual(self.resolve()[0]["sizeTemplateId"], "1")
        self.catalog["sizeTemplateList"].reverse()
        self.assertEqual(self.resolve()[0]["sizeTemplateId"], "1")
        self.catalog["sizeTemplateList"][0]["name"] = "宠物窝内部尺寸"
        with self.assertRaisesRegex(ValueError, "无法唯一确定"):
            self.resolve()

    def test_optional_column_variants_select_a_stable_form_and_keep_existing_columns(self):
        self.draft["title"] = "便携外出提篮"
        for template, label in zip(self.catalog["sizeTemplateList"], ["春款", "夏款", "秋款", "冬款"]):
            template["name"] = label
        for tid in ("2", "4"):
            self.defs[tid]["sizeCharts"]["elementIds"].remove(2)
        measured = {"size_rows": [{"scope": "商品", "cells": [{"field": name} for name in ("长", "宽", "净重")]}]}
        for report in ({}, measured):
            for _ in range(2):
                self.catalog["sizeTemplateList"].reverse()
                template, _, cols = self.resolve(report)
                self.assertEqual(template["sizeTemplateId"], "2")
                self.assertEqual([c["name"] for c in cols], ["宽", "净重", "长"])
        self.draft["sizeCharts"] = [{"elementIds": [2]}]
        for report in ({}, measured):
            self.assertEqual(self.resolve(report)[0]["sizeTemplateId"], "1")

    def test_different_required_columns_do_not_default_to_the_shortest_form(self):
        self.draft["title"] = "便携外出提篮"
        self.defs["2"]["sizeSpecMeta"]["elementList"][3]["necessary"] = False
        self.defs["2"]["sizeCharts"]["elementIds"].remove(4)
        with self.assertRaisesRegex(ValueError, "无法唯一确定"):
            self.resolve()

    def test_no_compatible_template_never_reaches_miaoshou_save(self):
        for definition in self.defs.values():
            definition["sizeSpecMeta"]["elementList"][3]["unit"] = "cm"
        with self.assertRaisesRegex(IncompatibleSizeTemplateError, "净重") as bad:
            self.resolve()
        self.assertIn("长(cm)（必选）", bad.exception.compatible_columns)
        self.assertIn("净重(cm)（必选）", bad.exception.incompatible_columns)
        # A malformed definition response must stay a plain ValueError, not prompt template creation.
        self.defs["1"]["sizeTemplateId"] = "wrong"
        with self.assertRaises(ValueError) as caught:
            self.resolve()
        self.assertNotIsInstance(caught.exception, IncompatibleSizeTemplateError)
        self.catalog["sizeTemplateList"] = []
        with self.assertRaisesRegex(NoSizeTemplateError, "未提供.*尺码模板"):
            self.resolve()

    def test_only_an_explicit_empty_list_means_missing(self):
        for response in (None, {}, [], {"sizeTemplateList": None}, {"sizeTemplateList": {}},
                         {"sizeTemplateList": ""}, {**self.catalog, "sizeTemplateList": [None]}):
            with self.subTest(response=response), self.assertRaises(ValueError) as caught:
                resolve_size_template(response, self.draft, {}, self.load)
            self.assertNotIsInstance(caught.exception, NoSizeTemplateError)
        self.load.assert_not_called()

    def test_required_chart_is_checked_even_when_no_attribute_review(self):
        client = Miaoshou.__new__(Miaoshou)
        with (patch.object(client, "unpublished"), patch.object(client, "detail", return_value=self.draft),
              patch.object(client, "category_rules", return_value={"requiredSizeChart": True}) as rules,
              patch.object(client, "_call") as submit):
            with self.assertRaisesRegex(MiaoshouError, "要求填写尺码表"):
                client.return_generated("5", "2", self.draft, {})
            rules.assert_called_once_with("5", "1495")
            submit.assert_not_called()

    def test_last_payload_check_rejects_an_omitted_required_chart(self):
        native = {"sizeItems": [{"sizeName": "M", "elementValueList": [{"elementId": 5, "elementValue": "30"}]}]}
        self.draft["sizeCharts"] = [native]
        report = {"size_chart": {"status": "沿用妙手已有尺码表"}}
        client = Miaoshou.__new__(Miaoshou)
        # Even if upstream validation succeeds, an omission in serialization must fail closed.
        with (patch.object(client, "unpublished"), patch.object(client, "detail", return_value=self.draft),
              patch.object(client, "category_rules", return_value={"requiredSizeChart": True}),
              patch("backend.miaoshou.build_return_draft", return_value={"sizeCharts": []}),
              patch.object(client, "_call") as submit):
            with self.assertRaisesRegex(MiaoshouError, "待发送的草稿缺少完整尺码表"):
                client.return_generated("5", "2", self.draft, report)
            submit.assert_not_called()

    def test_prepare_return_accepts_blank_optional_height(self):
        result = {"size_chart": {"required": True, "size_rows": [{"size": "M", "scope": "商品", "cells": [
            {"field": "长", "mm": 550}, {"field": "宽", "mm": 400}, {"field": "净重", "g": 330}]}]}}
        client = Miaoshou.__new__(Miaoshou)
        with (patch.object(client, "unpublished"), patch.object(client, "detail", return_value=self.draft),
              patch.object(client, "category_rules", return_value={"requiredSizeChart": True}),
              patch("backend.miaoshou.build_return_draft", return_value={}),
              patch.object(client, "_size_template", return_value=self.resolve(result["size_chart"])) as select):
            prepared = client.prepare_return("5", "2", self.draft, result)
        select.assert_called_once()
        chart = prepared["shopCollectItemInfo"]["sizeCharts"][0]
        cells = chart["sizeItems"][0]["elementValueList"]
        self.assertEqual({c["elementId"]: c["elementValue"] for c in cells}, {2: "", 3: "40", 4: "330", 5: "55"})

    def test_estimated_weight_policy_applies_again_at_submission(self):
        with patch.dict("os.environ", clear=True):
            self.assertTrue(allow_estimated_net_weight())
        result = {"size_chart": {"required": True, "size_rows": [{"size": "M", "scope": "商品", "cells": [
            {"field": "净重", "g": 300, "basis": "estimated", "reason": "按款式推断"}]}]}}
        client = Miaoshou.__new__(Miaoshou)
        with (patch.dict("os.environ", {"MIAOSHOU_ESTIMATE_NET_WEIGHT": "0"}),
              patch.object(client, "unpublished"), patch.object(client, "detail", return_value=self.draft),
              patch.object(client, "category_rules", return_value={}), patch.object(client, "_call") as submit):
            self.assertFalse(allow_estimated_net_weight())
            with self.assertRaisesRegex(MiaoshouError, "关闭净重推断"):
                client.return_generated("5", "2", self.draft, result)
            submit.assert_not_called()

    def test_template_unsupported_category_skips_size_chart_and_saves_other_fields(self):
        client = Miaoshou.__new__(Miaoshou)
        empty_catalog = {"classType": 0, "minSizeChartNum": 1, "sizeTemplateList": []}
        cat_rules = {"requiredSizeChart": True, "requiredSizeTemplate": False}
        draft = {**self.draft, "cid": "1682"}
        for proposal in (
            {"size_chart": {"required": True, "generation_complete": True, "ready_for_writeback": False,
                            "template_required": False, "size_rows": [{"size": "小号", "scope": "商品",
                            "cells": [{"field": "长度", "mm": 350}]}]}},
            {"size_chart": {"status": "待补齐", "rows": []}},
            {},
        ):
            calls = []
            def fake_call(path, payload):
                calls.append((path, payload))
                if path.endswith("get_size_template_list"):
                    return empty_catalog
                return {}
            with (patch.object(client, "unpublished"), patch.object(client, "detail", return_value=draft),
                  patch.object(client, "category_rules", return_value=cat_rules),
                  patch("backend.miaoshou.build_return_draft", return_value={"title": "PetBag"}),
                  patch.object(client, "_call", side_effect=fake_call)):
                receipt = {}
                msg = client.return_generated("5", "2", draft, proposal, template_receipt=receipt)
            self.assertEqual(receipt, {"cid": "1682", "requiredSizeTemplate": False,
                                       "sizeChartTemplate": {"status": "unsupported", "catalogEmpty": True}})
            self.assertIn("不支持尺码表模板", msg)
            self.assertIn("尺寸图", msg)
            self.assertEqual([p.rsplit("/", 1)[-1] for p, _ in calls],
                             ["get_size_template_list", "save_shop_collect_item_info"])
            self.assertNotIn("sizeCharts", calls[-1][1]["shopCollectItemInfo"])

    def test_manual_choice_bound_to_generation_is_rechecked_even_without_echo_or_required_chart(self):
        client = Miaoshou.__new__(Miaoshou)
        choice = {"cid": "1495", "sizeTemplateId": "3", "sizeTemplateSource": "erp"}
        preferred = {"sizeTemplateId": "2", "sizeTemplateSource": "erp"}
        with (patch.object(client, "unpublished"), patch.object(client, "detail", return_value=self.draft),
              patch.object(client, "category_rules", return_value={"requiredSizeTemplate": False}),
              patch("backend.miaoshou.build_return_draft", return_value={"title": "猫窝"}),
              patch.object(client, "_call", side_effect=[self.catalog, self.defs["3"], None]) as request):
            receipt = {}
            client.return_generated("5", "2", self.draft, {}, template_choice=choice, preferred_template=preferred,
                                    template_receipt=receipt)
            self.assertEqual(receipt["sizeChartTemplate"]["sizeTemplateId"], "3")
            self.assertEqual(request.call_args_list[1].args[1]["sizeTemplateId"], 3)
            self.assertEqual(request.call_args.args[0], SAVE)

    def test_deleted_or_conflicting_manual_choice_never_reaches_save(self):
        client = Miaoshou.__new__(Miaoshou)
        choice = {"cid": "1495", "sizeTemplateId": "3", "sizeTemplateSource": "erp"}
        with (patch.object(client, "unpublished"), patch.object(client, "detail", return_value=self.draft) as detail,
              patch.object(client, "category_rules", return_value={"requiredSizeTemplate": False}),
              patch.object(client, "_call", return_value={"sizeTemplateList": []}) as request):
            with self.assertRaises(MiaoshouMissingTemplate):
                client.return_generated("5", "2", self.draft, {}, template_choice=choice)
            self.assertEqual(request.call_count, 1)
            request.reset_mock()
            for report in ({"size_chart": {"sizeTemplateId": "2"}},
                           {"writeback": {"changes": [{"path": ["sizeCharts"], "value": [
                               {"sizeTemplateId": "3", "sizeTemplateSource": "api"}]}]}}):
                with self.subTest(report=report), self.assertRaisesRegex(MiaoshouError, "手选模板不一致"):
                    client.return_generated("5", "2", self.draft, report, template_choice=choice)
            detail.return_value = {**self.draft, "cid": "1665"}
            with self.assertRaisesRegex(MiaoshouError, "草稿类目"):
                client.prepare_return("5", "2", self.draft, {}, template_choice=choice)
            request.assert_not_called()

    def test_required_size_template_true_or_incompatible_templates_still_block_save(self):
        client = Miaoshou.__new__(Miaoshou)
        proposal = {"size_chart": {"required": True, "generation_complete": True, "size_rows": [
            {"size": "M", "scope": "商品", "cells": [{"field": "胸围", "mm": 350}]}]}}
        # Case 1: requiredSizeTemplate=True with empty list must still fail closed.
        with (patch.object(client, "unpublished"), patch.object(client, "detail", return_value=self.draft),
              patch.object(client, "category_rules",
                           return_value={"requiredSizeChart": True, "requiredSizeTemplate": True}),
              patch.object(client, "_call", return_value={"sizeTemplateList": []}) as call):
            with self.assertRaisesRegex(MiaoshouMissingTemplate, "未提供.*尺码模板") as caught:
                client.return_generated("5", "2", self.draft, proposal)
            self.assertEqual(caught.exception.cid, "1495")
            self.assertIs(caught.exception.required_template, True)
            self.assertTrue(all(not c.args[0].endswith("save_shop_collect_item_info") for c in call.call_args_list))

        # Case 2: requiredSizeTemplate=False but non-empty incompatible template list must NOT be silently skipped.
        with (patch.object(client, "unpublished"), patch.object(client, "detail", return_value=self.draft),
              patch.object(client, "category_rules",
                           return_value={"requiredSizeChart": True, "requiredSizeTemplate": False}),
              patch.object(client, "_size_template", side_effect=ValueError("妙手模板与当前尺码表不兼容：模板未启用胸围")),
              patch.object(client, "_call") as submit):
            with self.assertRaisesRegex(MiaoshouError, "不兼容"):
                client.return_generated("5", "2", self.draft, proposal)
            submit.assert_not_called()

        # Case 3: requiredSizeTemplate=False but draft already has sizeTemplateId must NOT skip.
        bound_draft = {**self.draft, "sizeTemplateId": "99"}
        with (patch.object(client, "unpublished"), patch.object(client, "detail", return_value=bound_draft),
              patch.object(client, "category_rules",
                           return_value={"requiredSizeChart": True, "requiredSizeTemplate": False}),
              patch.object(client, "_call", return_value={"sizeTemplateList": []}) as call):
            with self.assertRaisesRegex(MiaoshouError, "未提供.*尺码模板"):
                client.return_generated("5", "2", bound_draft, proposal)
            self.assertTrue(all(not c.args[0].endswith("save_shop_collect_item_info") for c in call.call_args_list))
