"""Exercise packaging estimates through real draft assembly, with both external calls stubbed."""
from copy import deepcopy
import unittest
from unittest.mock import Mock, patch

from backend.miaoshou import Miaoshou, ReturnValidationError, SAVE
from backend.package_volume import package_problem
from backend.preflight import public_preflight, simulate
from backend.writeback_repair import RepairAgentError, WritebackRepairAgent


def estimate(key=";a;", **values):
    return dict(op="reestimate_package", sku_key=key, values=values, reason="按该款折叠后的包装重新估算")


class PackagePreflightTests(unittest.TestCase):
    def setUp(self):
        self.before = dict(shopId="1", detailId="2", cid="3", title="折叠收纳袋",
                           imgUrls=[f"https://shop.example/{i}.jpg" for i in range(5)],
                           skuMap={";a;": dict(length="10", width="10", height=None, weight=100, price=12)})
        self.row = dict(sku_key=";a;", name="蓝色", length="10", width="10", height=0.1, weight=100,
                        sources=dict(length="original", width="original", height="estimated", weight="original"))
        self.result = {"sku_packaging": {"rows": [self.row]}}
        self.args = ("1", "2", self.before, self.result)
        self.client = Miaoshou.__new__(Miaoshou)
        self.client.unpublished = Mock()
        self.client.category_rules = Mock(return_value={"productAttributeRules": []})
        self.client._call = Mock()
        self.agent = WritebackRepairAgent(api_key="test", base_url="https://model.example/v1", model="test")
        self.agent._call_llm = Mock(return_value={"patches": [estimate(height=5.5)]})

    def check(self, current=None, *, package_evidence=None):
        self.client.detail = Mock(return_value=deepcopy(self.before if current is None else current))
        original = deepcopy(self.args)
        report = simulate(lambda **kw: self.client.dry_run_return(*self.args, **kw), self.agent, self.result,
                          package_evidence=package_evidence)
        self.assertEqual(self.args, original)
        self.client._call.assert_not_called()
        return report

    def save(self, report):
        self.assertEqual(report["status"], "passed", report)
        self.client.return_generated(*self.args, repair_patches=report["patches"])
        self.client._call.assert_called_once()
        endpoint, body = self.client._call.call_args.args
        self.assertEqual(endpoint, SAVE)
        return body["shopCollectItemInfo"]["skuMap"]

    def test_equal_and_higher_volumetric_weights_pass_without_reestimation_or_changes(self):
        self.before["skuMap"] = {
            ";a;": dict(length="10", width="10", height="6", weight=100),
            ";b;": dict(length="63.5", width="48.5", height="29", weight=8000),
        }
        self.result["sku_packaging"]["rows"] = [
            dict(sku_key=key, sources={k: "original" for k in sku}, **sku)
            for key, sku in self.before["skuMap"].items()]
        report = self.check()
        self.assertEqual(report["rounds"], 1)
        self.assertEqual(report["patches"], [])
        self.assertNotIn("package_attempts", report)
        self.agent._call_llm.assert_not_called()
        skus = self.save(report)
        for key, original in self.before["skuMap"].items():
            self.assertEqual({k: skus[key][k] for k in original}, original)

    def test_stale_volume_repair_does_not_overwrite_a_valid_package(self):
        sku = self.before["skuMap"][";a;"]
        sku.update(length="63.5", width="48.5", height="29", weight=8000)
        patch = estimate(length="44", width="42", height="20")
        patch["previous"] = dict(length="63.5", width="48.5", height="29", weight=8000, netWeight=None)
        self.client.detail = Mock(return_value=deepcopy(self.before))
        saved = self.save(dict(status="passed", patches=[patch]))[";a;"]
        self.assertEqual((saved["length"], saved["width"], saved["height"], saved["weight"]),
                         ("63.5", "48.5", "29", 8000))

    def test_three_original_tent_packages_repair_together_and_leave_valid_sku_untouched(self):
        keys = [";black;", ";blue;", ";pink;"]
        original = dict(length="70", width="70", height="700", weight=350)
        self.before["skuMap"] = {key: dict(original) for key in keys}
        self.before["skuMap"][";ok;"] = dict(length="10", width="10", height="4", weight=350)
        self.result["sku_packaging"]["rows"] = [
            dict(sku_key=key, sources={k: "original" for k in original}, **sku)
            for key, sku in self.before["skuMap"].items()]
        self.agent._call_llm.return_value = {"patches": [
            estimate(key, length=25, width=20, height=4) for key in self.before["skuMap"]]}
        report = self.check()
        self.assertEqual(report["rounds"], 2)
        self.assertEqual([p["sku_key"] for p in report["patches"]], keys)
        skus = self.save(report)
        for key in keys:
            self.assertEqual(skus[key], dict(length="25", width="20", height="4", weight=350, itemNum=""))
            self.assertEqual(self.before["skuMap"][key], original)
        self.assertEqual(skus[";ok;"]["length"], "10")

    def test_original_range_format_and_net_weight_errors_can_be_repaired(self):
        for invalid, proposal in [
            (dict(height="300"), dict(height=5)),
            (dict(height="6 cm"), dict(height=5)),
            (dict(weight=99.5), dict(weight=125)),
            (dict(weight=1), dict(weight=125)),
            (dict(weight=100, netWeight=105), dict(weight=125)),
        ]:
            with self.subTest(invalid=invalid):
                self.before["skuMap"][";a;"] = dict(length="10", width="10", height="5", weight=100)
                self.before["skuMap"][";a;"].update(invalid)
                self.agent._call_llm.return_value = {"patches": [estimate(**proposal)]}
                self.client._call.reset_mock()
                report = self.check()
                self.assertEqual(report["rounds"], 2)
                self.assertEqual(package_problem(self.save(report)[";a;"]), "")

    def test_original_repair_cannot_overwrite_subsequent_edit(self):
        self.before["skuMap"][";a;"]["height"] = "300"
        report = self.check()
        live = self.client.detail.return_value["skuMap"][";a;"]
        live["height"] = "301"
        with self.assertRaisesRegex(ReturnValidationError, "重新预检"):
            self.client.return_generated(*self.args, repair_patches=report["patches"])
        self.client._call.assert_not_called()
        live["height"] = "5"
        self.assertEqual(self.save(report)[";a;"]["height"], "5")

    def test_legacy_complete_bad_package_is_repaired_after_applying_generated_fields(self):
        self.before["skuMap"][";a;"]["height"] = "7"
        del self.result["sku_packaging"]
        self.result["measurements"] = [dict(scope="包装", sku=";a;", mm=3010, field="高度")]
        report = self.check()
        self.assertEqual(report["patches"][0]["previous"]["height"], "301")
        self.assertEqual(self.save(report)[";a;"]["height"], "5.5")

    def test_estimated_height_repaired_and_saved_without_changing_original_generation(self):
        report = self.check()
        self.agent._call_llm.assert_called_once()
        context = self.agent._call_llm.call_args.args[0]
        self.assertIn("超出妙手允许范围", context["error_message"])
        self.assertEqual(context["skus"][0]["package_review"]["allowed_fields"],
                         ["length", "width", "height", "weight"])
        self.assertNotIn("price", str(context))
        record, = public_preflight(report)["patches"]
        self.assertEqual(record["kind"], "packaging")
        self.assertEqual(record["source"], "ai")
        self.assertIn("5.5", record["value"])
        self.assertIn("0.1", record["value"])
        sku = self.save(report)[";a;"]
        self.assertEqual((sku["height"], sku["weight"]), ("5.5", 100))
        self.assertEqual(self.row["height"], 0.1)
        self.assertIsNone(self.client.detail.return_value["skuMap"][";a;"]["height"])

    def test_second_estimate_uses_feedback_and_only_the_valid_change_is_recorded(self):
        self.agent._call_llm.side_effect = [
            {"patches": [estimate(height=300)]}, {"patches": [estimate(height=5.75)]},
        ]
        report = self.check()
        self.assertEqual(report["rounds"], 3)
        self.assertIn("上次重估仍不合格", self.agent._call_llm.call_args.args[0]["error_message"])
        self.assertEqual(len(report["patches"]), 1)
        self.assertEqual(self.save(report)[";a;"]["height"], "5.75")

    def test_empty_refused_and_invalid_packages_can_recover_on_the_last_attempt(self):
        for response in ({"patches": []}, {"cannot_repair": True}, {"patches": [estimate(height="5cm")]},
                         {"patches": [estimate(height=300)]}, RepairAgentError("private")):
            with self.subTest(response=response):
                self.agent._call_llm.reset_mock()
                self.agent._call_llm.side_effect = [response, response, {"patches": [estimate(height=5)]}]
                report = self.check()
                self.assertEqual((report["status"], report["rounds"]), ("passed", 4), report)
                self.assertEqual([row["accepted"] for row in report["package_attempts"]], [0, 0, 1])
                self.assertEqual(len(report["patches"]), 1)
                for call in self.agent._call_llm.call_args_list[1:]:
                    self.assertIn("上次重估", call.args[0]["error_message"])
                    self.assertNotIn("private", str(call))
                self.assertNotIn("private", str(report))

    def test_partial_repairs_retry_only_unresolved_skus_and_cache_images_for_one_run(self):
        self.before["skuMap"][";b;"] = dict(length="10", width="10", height="300", weight=100)
        evidence = ({"material": "木"}, ["https://private.invalid/sku"])
        caches = []

        def propose(request, draft, result, *, package_cache, package_attempt, package_estimates, **kwargs):
            self.assertIs(package_cache["evidence"], evidence)
            self.assertNotIn("last_reason", package_cache)
            if package_attempt == 1:
                self.assertNotIn("images", package_cache)
                caches.append(package_cache)
                package_cache.update(images=[b"private-image"], image_count=1, last_reason="另一个规格缺少依据。")
                self.assertEqual(set(package_estimates), {";a;", ";b;"})
                return [estimate(height=5)]
            self.assertIs(caches[-1], package_cache)
            self.assertEqual(package_cache["images"], [b"private-image"])
            self.assertEqual(package_attempt, 2)
            self.assertEqual(list(package_estimates), [";b;"])
            self.assertIn("另一个规格缺少依据", request)
            self.assertEqual(draft["skuMap"][";a;"]["height"], "5")
            package_cache.update(image_count=1)
            return [estimate(height=3), estimate(";b;", height=4)]

        self.agent.propose = Mock(side_effect=propose)
        for _ in range(2):
            report = self.check(package_evidence=evidence)
            self.assertEqual((report["status"], report["rounds"]), ("passed", 3), report)
            self.assertEqual([p["values"]["height"] for p in report["patches"]], ["5", "4"])
            self.assertEqual(public_preflight(report)["package_attempts"], [
                dict(attempt=1, image_count=1, requested=2, accepted=1, reason="另一个规格缺少依据。"),
                dict(attempt=2, image_count=1, requested=1, accepted=1, reason="")])
            self.assertNotIn("private", str(report))
        self.assertIsNot(caches[0], caches[1])

    def test_repeated_refusal_stops_at_global_budget_and_keeps_safe_reason(self):
        def refuse(*args, package_cache, package_attempt, **kwargs):
            package_cache["last_reason"] = "无法确认拆装方式。"
            return []

        self.agent.propose = Mock(side_effect=refuse)
        self.client.dry_run_return = Mock(wraps=self.client.dry_run_return)
        report = self.check()
        self.assertEqual((report["status"], report["rounds"]), ("review", 4))
        self.assertEqual(self.client.dry_run_return.call_count, 4)
        self.assertEqual([c.kwargs["package_attempt"] for c in self.agent.propose.call_args_list], [1, 2, 3])
        self.assertIn("无法确认拆装方式", report["message"])
        self.assertEqual(report["patches"], [])
        self.assertIn("超出妙手允许范围", report["issues"][0])

    def test_real_retry_context_expands_evidence_and_reports_only_safe_outcomes(self):
        photos = [dict(url=f"https://private.invalid/{i}", label=f"详情图 {i}") for i in range(8)]
        self.agent._call_llm.side_effect = [
            {"cannot_repair": True}, {"patches": [estimate(price=1)]}, RepairAgentError("private")]
        with patch("backend.writeback_repair._quantity_image", return_value="private-pixels") as read:
            report = self.check(package_evidence=({"安装方式": "专业安装"}, photos))
        self.assertEqual(report["status"], "review")
        self.assertEqual(read.call_count, 8)
        attempts = report["package_attempts"]
        self.assertEqual([a["image_count"] for a in attempts], [4, 6, 8])
        self.assertIn("资料不足", attempts[0]["reason"])
        self.assertIn("未通过校验", attempts[1]["reason"])
        self.assertIn("模型调用失败", report["message"])
        self.assertNotIn("private", str(report))
        for last, call in zip(attempts, self.agent._call_llm.call_args_list[1:]):
            self.assertIn(last["reason"], call.args[0]["error_message"])

    def test_vision_uses_one_repair_round_before_package_attempt_number_one(self):
        image = self.before["imgUrls"][0]
        self.before["skuMap"][";a;"].update(imgUrl=image, height="300")
        self.result["sku_quantities"] = {"rows": [
            dict(sku_key=";a;", name="蓝色", status="needs_review", quantity=None, image_url=image)]}
        self.agent.identify_quantity = Mock(return_value=dict(quantity=1, reason="图中一只收纳袋"))
        self.agent.propose = Mock(return_value=[])
        report = self.check()
        self.assertEqual((report["status"], report["rounds"]), ("review", 4))
        self.assertEqual([c.kwargs["package_attempt"] for c in self.agent.propose.call_args_list], [1, 2])
        self.assertEqual([p["op"] for p in report["patches"]], ["identify_quantity"])
        self.agent.identify_quantity.assert_called_once()

    def test_unconfigured_agent_does_not_schedule_empty_package_retries(self):
        self.agent.enabled = False
        report = self.check()
        self.assertEqual((report["status"], report["rounds"]), ("review", 1))
        self.assertNotIn("package_attempts", report)
        self.assertIn("未配置", report["message"])
        self.agent._call_llm.assert_not_called()

    def test_reestimate_can_distinguish_product_measurements_from_the_existing_package(self):
        observation = dict(scope="商品", size="均码", field="净重", unit="g", value="95",
                           quote="private", url="https://private.invalid/test")
        self.result["size_chart"] = {"observations": [
            observation, observation, dict(observation, scope="包装"), dict(observation, field="价格")]}
        self.assertEqual(self.check()["status"], "passed")
        context = self.agent._call_llm.call_args.args[0]
        self.assertEqual(context["product_measurements"],
                         [dict(size="均码", field="净重", unit="g", value="95")])
        self.assertNotIn("private", str(context))

    def test_vision_precedes_package_review_and_final_save_rechecks_both(self):
        image = self.before["imgUrls"][0]
        self.before["skuMap"][";a;"].update(imgUrl=image, height="300")
        self.result["sku_quantities"] = {"rows": [
            dict(sku_key=";a;", name="蓝色", status="needs_review", quantity=None, image_url=image)]}
        self.agent.identify_quantity = Mock(return_value=dict(quantity=1, reason="图中一只收纳袋"))
        report = self.check()
        self.assertEqual(report["rounds"], 3)
        self.assertEqual([p["op"] for p in report["patches"]], ["identify_quantity", "reestimate_package"])
        self.assertEqual(self.agent._call_llm.call_args.args[0]["skus"][0]["identified_quantity"], 1)
        sku = self.save(report)[";a;"]
        self.assertEqual((sku["height"], sku["numberOfPieces"]), ("5.5", 1))
        self.agent.identify_quantity.assert_called_once()

    def test_missing_dimensions_are_filled_after_identifying_quantity(self):
        image = self.before["imgUrls"][0]
        self.before["skuMap"][";a;"].update(imgUrl=image, length=None, width="", height=0, weight=15)
        self.row.update(length=None, width=None, height=None, weight=15,
                        sources=dict(length="missing", width="missing", height="missing", weight="original"))
        self.result["sku_quantities"] = {"rows": [
            dict(sku_key=";a;", name="蓝色", status="needs_review", quantity=None, image_url=image)]}
        self.agent.identify_quantity = Mock(return_value=dict(quantity=1, reason="图中一件"))
        self.agent._call_llm.return_value = {"patches": [estimate(length=8, width=4, height=2)]}
        report = self.check()
        self.assertEqual([p["op"] for p in report["patches"]], ["identify_quantity", "reestimate_package"])
        review = self.agent._call_llm.call_args.args[0]["skus"][0]["package_review"]
        self.assertEqual(review["allowed_fields"], ["length", "width", "height"])
        self.assertEqual(review["current"]["weight"], 15)
        self.assertIn("长度 未填", public_preflight(report)["patches"][1]["value"])
        sku = self.save(report)[";a;"]
        self.assertEqual((sku["length"], sku["width"], sku["height"], sku["weight"]), ("8", "4", "2", 15))

    def test_missing_height_cannot_change_known_values_or_bypass_range_check(self):
        self.row["height"] = None
        self.agent._call_llm.side_effect = [
            {"patches": [estimate(height=5, weight=110)]},
            {"patches": [estimate(height=5, length=9)]},
            {"patches": [estimate(height=300)]},
        ]
        report = self.check()
        self.assertEqual(report["status"], "review")
        self.assertIn("高度", report["issues"][0])
        self.assertEqual([a["accepted"] for a in report["package_attempts"]], [0, 0, 0])
        self.assertEqual(report["patches"], [])
        self.assertIn("未通过校验", report["package_attempts"][-1]["reason"])

    def test_missing_dimensions_preserve_seller_edits_and_require_complete_estimate(self):
        self.before["skuMap"][";a;"].update(length=None, width=None)
        self.row.update(length=None, width=None, height=None)
        current = deepcopy(self.before)
        current["skuMap"][";a;"]["length"] = "10"
        self.agent._call_llm.side_effect = [
            {"patches": [estimate(height=5)]}, {"patches": [estimate(width=10, height=5)]}]
        report = self.check(current)
        self.assertEqual([a["accepted"] for a in report["package_attempts"]], [0, 1])
        self.assertEqual(self.agent._call_llm.call_args.args[0]["skus"][0]["package_review"]["allowed_fields"],
                         ["width", "height"])
        current["skuMap"][";a;"]["width"] = "9"
        self.client.detail.return_value = current
        with self.assertRaisesRegex(ReturnValidationError, "重新预检"):
            self.client.return_generated(*self.args, repair_patches=report["patches"])
        self.client._call.assert_not_called()

    def test_seller_cleared_dimension_and_legacy_gaps_are_not_filled(self):
        current = deepcopy(self.before)
        current["skuMap"][";a;"]["width"] = None
        self.assertEqual(self.check(current)["status"], "review")
        del self.result["sku_packaging"]
        self.result["measurements"] = []
        self.assertEqual(self.check()["status"], "passed")
        self.agent._call_llm.assert_not_called()

    def test_existing_input_change_invalidates_the_previous_estimate(self):
        report = self.check()
        self.assertEqual(report["status"], "passed")
        self.client.detail.return_value["skuMap"][";a;"]["weight"] = 99
        with self.assertRaisesRegex(ReturnValidationError, "重新预检"):
            self.client.return_generated(*self.args, repair_patches=report["patches"])
        self.client._call.assert_not_called()

    def test_multi_field_reestimate_is_atomic_and_bound_to_the_correct_sku(self):
        self.before["skuMap"][";a;"]["width"] = None
        self.row["sources"]["width"] = "estimated"
        self.before["skuMap"][";b;"] = dict(length="10", width="10", height="2", weight=100)
        self.agent._call_llm.return_value = {"patches": [estimate(width=9.5, height=6)]}
        skus = self.save(self.check())
        self.assertEqual((skus[";a;"]["width"], skus[";a;"]["height"]), ("9.5", "6"))
        self.assertEqual(skus[";b;"]["height"], "2")

    def test_estimated_gross_weight_saved_as_integer_grams(self):
        self.before["skuMap"][";a;"].update(height="6.5", weight=None)
        self.row["weight"] = 1
        self.row["sources"].update(height="original", weight="estimated")
        self.agent._call_llm.return_value = {"patches": [estimate(weight=125)]}
        sku = self.save(self.check())[";a;"]
        self.assertEqual((sku["weight"], sku["height"]), (125, "6.5"))
        self.assertIs(type(sku["weight"]), int)

    def test_weight_must_be_whole_grams_and_above_known_net_weight(self):
        self.before["skuMap"][";a;"].update(height="6.5", weight=None, netWeight=115)
        self.row["sources"].update(height="original", weight="estimated")
        for weight in (110, 120.5):
            with self.subTest(weight=weight):
                self.agent._call_llm.return_value = {"patches": [estimate(weight=weight)]}
                report = self.check()
                self.assertEqual(report["status"], "review", report)
                self.assertFalse(report["patches"])

    def test_valid_estimated_height_is_saved_without_rounding_or_volume_comparison(self):
        self.row["height"] = "6.00001"
        sku = self.save(self.check())[";a;"]
        self.agent._call_llm.assert_not_called()
        self.assertEqual(sku["height"], "6.00001")

    def test_live_value_has_priority_even_when_it_matches_the_estimate(self):
        current = deepcopy(self.before)
        current["skuMap"][";a;"]["height"] = "0.1"
        report = self.check(current)
        self.assertEqual(report["status"], "review", report)
        self.agent._call_llm.assert_not_called()

    def test_seller_change_after_preflight_is_never_overwritten(self):
        report = self.check()
        self.assertEqual(report["status"], "passed", report)
        live = self.client.detail.return_value["skuMap"][";a;"]
        live["height"] = "300"
        with self.assertRaises(ReturnValidationError):
            self.client.return_generated(*self.args, repair_patches=report["patches"])
        self.client._call.assert_not_called()
        live["height"] = "5.25"
        self.assertEqual(self.save(report)[";a;"]["height"], "5.25")

    def test_direct_save_without_preflight_still_checks_final_estimate(self):
        self.client.detail = Mock(return_value=deepcopy(self.before))
        with self.assertRaisesRegex(ReturnValidationError, "超出妙手允许范围"):
            self.client.return_generated(*self.args)
        self.client._call.assert_not_called()

    def test_package_only_results_reject_changed_or_empty_sku_sets(self):
        report = self.check()
        self.assertEqual(report["status"], "passed")
        self.agent._call_llm.reset_mock()
        original = self.before["skuMap"][";a;"]
        for skus in ({}, {";b;": original}, {";a;": original, ";b;": original}):
            with self.subTest(keys=list(skus)):
                changed = self.check({**self.before, "skuMap": skus})
                self.assertEqual(changed["status"], "review")
                self.assertIn("SKU 明细与生成时不一致", changed["message"])
                with self.assertRaisesRegex(ReturnValidationError, "SKU 明细与生成时不一致"):
                    self.client.return_generated(*self.args, repair_patches=report["patches"])
        self.before["skuMap"] = {}
        self.assertEqual(self.check()["status"], "review")
        self.client._call.assert_not_called()
        self.agent._call_llm.assert_not_called()

    def test_general_package_limits_include_both_endpoints(self):
        base = dict(length="1", width="0.5", height="0.2", weight=99999)
        for field, minimum, maximum, below, above in (
            ("length", "1", "299.9", "0.999", "299.901"),
            ("width", "0.5", "299.9", "0.499", "299.901"),
            ("height", "0.2", "299.9", "0.199", "299.901"),
            ("weight", 2, 99999, 1, 100000),
        ):
            for value in (minimum, maximum):
                with self.subTest(field=field, value=value):
                    self.assertEqual(package_problem({**base, field: value}), "")
            for value in (below, above):
                with self.subTest(field=field, value=value):
                    self.assertIn("超出妙手允许范围", package_problem({**base, field: value}))

    def test_extreme_ai_values_cannot_force_a_pass_or_override_seller_limits(self):
        for field, value in (("height", 0.000001), ("weight", 10000000000)):
            with self.subTest(field=field):
                self.before["skuMap"][";a;"].update(height=None, weight=None)
                self.row["sources"].update(height="estimated", weight="estimated")
                self.agent._call_llm.return_value = {"patches": [estimate(**{field: value})]}
                report = self.check()
                self.assertEqual(report["status"], "review")
                self.assertFalse(report["patches"])
                self.agent._call_llm.reset_mock()
                current = deepcopy(self.before)
                current["skuMap"][";a;"][field] = value
                self.assertEqual(self.check(current)["status"], "review")
                self.agent._call_llm.assert_not_called()
                with self.assertRaisesRegex(ReturnValidationError, "超出妙手允许范围"):
                    self.client.return_generated(*self.args)
                self.assertEqual(self.client.detail.return_value, current)
                self.client._call.assert_not_called()

    def test_mixed_sources_allow_original_weight_but_reject_unrelated_sku_and_price(self):
        self.before["skuMap"][";b;"] = deepcopy(self.before["skuMap"][";a;"])
        self.result["sku_packaging"]["rows"].append({**self.row, "sku_key": ";b;", "height": 5.5})
        self.row.update(height=6.5)
        self.before["skuMap"][";a;"]["netWeight"] = 105
        self.agent._call_llm.return_value = {"patches": [
            estimate(";b;", height=4), estimate(weight=125), estimate(price=5), estimate(";unknown;", height=2),
        ]}
        report = self.check()
        self.assertEqual(len(report["patches"]), 1)
        skus = self.save(report)
        self.assertEqual((skus[";a;"]["weight"], skus[";a;"]["price"]), (125, 12))
        self.assertEqual(skus[";b;"]["height"], "5.5")

    def test_invalid_or_out_of_range_proposals_never_pass(self):
        for field in (True, 0, -1, 0.19, 300, "5 cm"):
            with self.subTest(height=field):
                self.agent._call_llm.reset_mock()
                self.agent._call_llm.return_value = {"patches": [estimate(height=field)]}
                report = self.check()
                self.assertEqual(report["status"], "review", report)
                self.assertFalse(report["patches"])
                self.assertLessEqual(self.agent._call_llm.call_count, 3)

    def test_unresolved_out_of_range_weight_clamps_into_limit_while_preserving_ai_estimates(self):
        self.before["skuMap"] = {
            ";std;": dict(length="60", width="60", height="60", weight=216000),
            ";custom;": dict(length="60", width="60", height="60", weight=216000),
        }
        self.result["sku_packaging"]["rows"] = [
            dict(sku_key=";std;", name="原木色 / 31.5\"", length="60", width="60", height="60", weight=216000,
                 sources={k: "original" for k in ("length", "width", "height", "weight")}),
            dict(sku_key=";custom;", name="原木色 / 定制尺寸", length="60", width="60", height="60", weight=216000,
                 sources={k: "original" for k in ("length", "width", "height", "weight")}),
        ]
        self.agent._call_llm.side_effect = [
            {"patches": [estimate(";std;", weight=28000)]},
            {"cannot_repair": True},
            {"cannot_repair": True},
        ]
        report = self.check()
        self.assertEqual((report["status"], report["rounds"]), ("passed", 4), report)
        by_key = {p["sku_key"]: p for p in report["patches"]}
        self.assertEqual((by_key[";std;"]["values"]["weight"], by_key[";std;"]["source"]), (28000, "ai"))
        self.assertEqual((by_key[";custom;"]["values"]["weight"], by_key[";custom;"]["source"]), (99999, "rule"))
        public_by_label = {p["label"]: p for p in public_preflight(report)["patches"]}
        self.assertEqual(public_by_label["SKU 原木色 / 定制尺寸 · 包装"]["source"], "rule")
        self.assertIn("216000 → 99999 g", public_by_label["SKU 原木色 / 定制尺寸 · 包装"]["value"])
        skus = self.save(report)
        self.assertEqual((skus[";std;"]["weight"], skus[";custom;"]["weight"]), (28000, 99999))
        self.assertIs(type(skus[";custom;"]["weight"]), int)

    def test_low_weight_clamps_to_minimum_even_when_agent_disabled(self):
        for raw_weight in (1, 0.5, "1"):
            with self.subTest(raw_weight=raw_weight):
                self.before["skuMap"] = {";a;": dict(length="10", width="10", height="5", weight=raw_weight)}
                self.result["sku_packaging"]["rows"] = [
                    dict(sku_key=";a;", name="蓝色", length="10", width="10", height="5", weight=raw_weight,
                         sources={k: "original" for k in ("length", "width", "height", "weight")})]
                self.agent.enabled = False
                self.client._call.reset_mock()
                report = self.check()
                self.assertEqual((report["status"], report["rounds"]), ("passed", 2), report)
                self.assertEqual(report["patches"][0]["source"], "rule")
                self.assertEqual(report["patches"][0]["values"], {"weight": 2})
                sku = self.save(report)[";a;"]
                self.assertEqual(sku["weight"], 2)
                self.assertIs(type(sku["weight"]), int)

    def test_weight_clamp_respects_dimensions_net_weight_and_seller_edits(self):
        # Invalid dimension still blocks even when weight is out of range.
        self.before["skuMap"] = {";a;": dict(length="60", width="60", height="300", weight=216000)}
        self.result["sku_packaging"]["rows"] = [
            dict(sku_key=";a;", name="定制尺寸", length="60", width="60", height="300", weight=216000,
                 sources={k: "original" for k in ("length", "width", "height", "weight")})]
        self.agent._call_llm.return_value = {"cannot_repair": True}
        self.assertEqual(self.check()["status"], "review")

        # Clamping 1 g to 2 g cannot violate netWeight=5 g.
        self.before["skuMap"] = {";a;": dict(length="10", width="10", height="5", weight=1, netWeight=5)}
        self.result["sku_packaging"]["rows"] = [
            dict(sku_key=";a;", name="小件", length="10", width="10", height="5", weight=1,
                 sources={k: "original" for k in ("length", "width", "height", "weight")})]
        self.assertEqual(self.check()["status"], "review")

        # Seller manual edit to an out-of-range weight after generation is never clamped.
        self.before["skuMap"] = {";a;": dict(length="60", width="60", height="60", weight=500)}
        self.result["sku_packaging"]["rows"] = [
            dict(sku_key=";a;", name="定制尺寸", length="60", width="60", height="60", weight=500,
                 sources={k: "original" for k in ("length", "width", "height", "weight")})]
        current = deepcopy(self.before)
        current["skuMap"][";a;"]["weight"] = 216000
        self.assertEqual(self.check(current)["status"], "review")


if __name__ == "__main__":
    unittest.main()
