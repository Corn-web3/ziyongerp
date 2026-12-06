"""Exercise packaging estimates through real draft assembly, with both external calls stubbed."""
from copy import deepcopy
import unittest
from unittest.mock import Mock

from backend.miaoshou import Miaoshou, ReturnValidationError, SAVE
from backend.package_volume import package_problem
from backend.preflight import public_preflight, simulate
from backend.writeback_repair import WritebackRepairAgent


def estimate(key=";a;", **values):
    return dict(op="reestimate_package", sku_key=key, values=values, reason="按该款折叠后的包装重新估算")


class VolumePreflightTests(unittest.TestCase):
    def setUp(self):
        self.before = dict(shopId="1", detailId="2", cid="3", title="折叠收纳袋",
                           imgUrls=[f"https://shop.example/{i}.jpg" for i in range(5)],
                           skuMap={";a;": dict(length="10", width="10", height=None, weight=100, price=12)})
        self.row = dict(sku_key=";a;", name="蓝色", length="10", width="10", height=6.5, weight=100,
                        sources=dict(length="original", width="original", height="estimated", weight="original"))
        self.result = {"sku_packaging": {"rows": [self.row]}}
        self.args = ("1", "2", self.before, self.result)
        self.client = Miaoshou.__new__(Miaoshou)
        self.client.unpublished = Mock()
        self.client.category_rules = Mock(return_value={"productAttributeRules": []})
        self.client._call = Mock()
        self.agent = WritebackRepairAgent(api_key="test", base_url="https://model.example/v1", model="test")
        self.agent._call_llm = Mock(return_value={"patches": [estimate(height=5.5)]})

    def check(self, current=None):
        self.client.detail = Mock(return_value=deepcopy(self.before if current is None else current))
        original = deepcopy(self.args)
        report = simulate(lambda **kw: self.client.dry_run_return(*self.args, **kw), self.agent, self.result)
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

    def test_original_values_including_exact_equality_require_review_without_model(self):
        self.before["skuMap"][";a;"]["height"] = "6"
        self.before["skuMap"][";b;"] = dict(length="10", width="10", height="6.5", weight=100)
        # Even a stale report claiming the height was estimated cannot grant permission.
        report = self.check()
        self.assertEqual(report["status"], "review", report)
        self.assertEqual(sum("材积重量" in item for item in report["issues"]), 2)
        self.assertFalse(report["patches"])
        self.agent._call_llm.assert_not_called()

    def test_estimated_height_repaired_and_saved_without_changing_original_generation(self):
        report = self.check()
        self.agent._call_llm.assert_called_once()
        context = self.agent._call_llm.call_args.args[0]
        self.assertIn("材积重量", context["error_message"])
        self.assertEqual(context["skus"][0]["package_review"]["allowed_fields"], ["height"])
        self.assertNotIn("price", str(context))
        record, = public_preflight(report)["patches"]
        self.assertEqual(record["kind"], "packaging")
        self.assertEqual(record["source"], "ai")
        self.assertIn("5.5", record["value"])
        self.assertIn("6.5", record["value"])
        sku = self.save(report)[";a;"]
        self.assertEqual((sku["height"], sku["weight"]), ("5.5", 100))
        self.assertEqual(self.row["height"], 6.5)
        self.assertIsNone(self.client.detail.return_value["skuMap"][";a;"]["height"])

    def test_second_estimate_uses_feedback_and_only_the_valid_change_is_recorded(self):
        self.agent._call_llm.side_effect = [
            {"patches": [estimate(height=6)]}, {"patches": [estimate(height=5.75)]},
        ]
        report = self.check()
        self.assertEqual(report["rounds"], 3)
        self.assertIn("上次重估仍不合格", self.agent._call_llm.call_args.args[0]["error_message"])
        self.assertEqual(len(report["patches"]), 1)
        self.assertEqual(self.save(report)[";a;"]["height"], "5.75")

    def test_incomplete_package_report_is_not_a_pass(self):
        self.row["height"] = None
        report = self.check()
        self.assertEqual(report["status"], "review")
        self.assertIn("高度", report["issues"][0])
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

    def test_compare_before_rounding_and_leave_compliant_estimate_alone(self):
        self.row["height"] = "5.99999"
        sku = self.save(self.check())[";a;"]
        self.agent._call_llm.assert_not_called()
        self.assertEqual(sku["height"], "5.99999")

    def test_live_value_has_priority_even_when_it_matches_the_estimate(self):
        current = deepcopy(self.before)
        current["skuMap"][";a;"]["height"] = "6.5"
        report = self.check(current)
        self.assertEqual(report["status"], "review", report)
        self.agent._call_llm.assert_not_called()

    def test_seller_change_after_preflight_is_never_overwritten(self):
        report = self.check()
        self.assertEqual(report["status"], "passed", report)
        live = self.client.detail.return_value["skuMap"][";a;"]
        live["height"] = "7"
        with self.assertRaises(ReturnValidationError):
            self.client.return_generated(*self.args, repair_patches=report["patches"])
        self.client._call.assert_not_called()
        live["height"] = "5.25"
        self.assertEqual(self.save(report)[";a;"]["height"], "5.25")

    def test_direct_save_without_preflight_still_checks_final_estimate(self):
        self.client.detail = Mock(return_value=deepcopy(self.before))
        with self.assertRaisesRegex(ReturnValidationError, "材积重量"):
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
                    self.assertEqual(package_problem({**base, field: value}), ("", False))
            for value in (below, above):
                with self.subTest(field=field, value=value):
                    self.assertIn("超出妙手允许范围", package_problem({**base, field: value})[0])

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

    def test_unrelated_sku_and_original_weight_cannot_be_reestimated(self):
        self.before["skuMap"][";b;"] = deepcopy(self.before["skuMap"][";a;"])
        self.result["sku_packaging"]["rows"].append({**self.row, "sku_key": ";b;", "height": 5.5})
        self.agent._call_llm.return_value = {"patches": [
            estimate(";b;", height=4), estimate(weight=125), estimate(price=5), estimate(";unknown;", height=2),
        ]}
        report = self.check()
        self.assertEqual(report["status"], "review", report)
        self.assertFalse(report["patches"])

    def test_invalid_or_still_oversized_proposals_never_pass(self):
        for field in (True, 0, -1, 6, 6.1, "5 cm"):
            with self.subTest(height=field):
                self.agent._call_llm.reset_mock()
                self.agent._call_llm.return_value = {"patches": [estimate(height=field)]}
                report = self.check()
                self.assertEqual(report["status"], "review", report)
                self.assertFalse(report["patches"])
                self.assertLessEqual(self.agent._call_llm.call_count, 3)


if __name__ == "__main__":
    unittest.main()
