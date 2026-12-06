"""Rules for the assembled payload, independent of model availability and remote I/O."""
from copy import deepcopy
import unittest
from unittest.mock import Mock

from backend.miaoshou import Miaoshou, ReturnValidationError
from backend.preflight import simulate
from backend.return_checks import return_gaps


def select(pid, name, *ids, **extra):
    return dict(pid=pid, templatePid=pid + 10, refPid=pid + 20, name=name, valueType="SELECT",
                chooseMaxNum=1, required=True, values=[{"vid": i, "name": str(i)} for i in ids], **extra)


def attribute(rule, *ids):
    return {**{k: rule[k] for k in ("pid", "templatePid", "refPid", "name")},
            "values": [{"vid": i, "name": str(i)} for i in ids]}


class ReturnChecksTests(unittest.TestCase):
    def setUp(self):
        self.pattern = select(1, "图案", 7, 8)
        self.child = select(2, "花型", 9, parentTemplatePid=11,
                            templatePropertyValueParentList=[{"parentVidList": [7, 8]}])
        self.child["values"][0]["parentVidList"] = [8]

    def test_stale_duplicate_non_option_and_over_limit_existing_choices_need_review(self):
        rules = {"productAttributeRules": [self.pattern]}
        for ids in ((888,), (7, 8), (7, 7), (None,), (True,)):
            with self.subTest(ids=ids):
                draft = {"attributes": [attribute(self.pattern, *ids)]}
                original = deepcopy(draft)
                targets, issues = return_gaps(draft, rules, {})
                self.assertEqual(targets, {})
                self.assertIn("图案", issues[0])
                self.assertEqual(draft, original)
        self.pattern["chooseMaxNum"] = 2
        for ids, valid in [(("7", 8), True), ((7, 7), False)]:
            targets, issues = return_gaps({"attributes": [attribute(self.pattern, *ids)]}, rules, {})
            self.assertEqual(targets, {})
            self.assertEqual(not issues, valid)

    def test_parent_fill_cannot_invalidate_existing_child_even_when_optional(self):
        for required in (True, False):
            child = {**self.child, "required": required}
            rules = {"productAttributeRules": [child, self.pattern]}
            draft = {"attributes": [attribute(child, 9)]}
            targets, issues = return_gaps(draft, rules, {})
            self.assertEqual(list(targets), [("set_attribute", "1", "11")])
            self.assertEqual(len(issues), 1)
            draft["attributes"].append(attribute(self.pattern, 7))
            targets, issues = return_gaps(draft, rules, {})
            self.assertEqual(targets, {})
            self.assertIn("父属性", issues[0])
            draft["attributes"][-1] = attribute(self.pattern, 8)
            self.assertEqual(return_gaps(draft, rules, {}), ({}, []))

    def test_not_applicable_children_and_sale_rules_do_not_create_gaps(self):
        self.child["templatePropertyValueParentList"] = [{"parentVidList": [8]}]
        rules = {"productAttributeRules": [self.pattern, self.child, {**self.pattern, "isSale": True}]}
        draft = {"attributes": [attribute(self.pattern, 7)]}
        self.assertEqual(return_gaps(draft, rules, {}), ({}, []))
        draft["attributes"].append(attribute(self.child, 9))
        targets, issues = return_gaps(draft, rules, {})
        self.assertFalse(targets)
        self.assertIn("显示条件", issues[0])

    def test_missing_nonselect_required_and_malformed_rules_do_not_pass(self):
        for rule in [select(4, "认证", 12), {**self.pattern, "valueType": "STRING"}]:
            targets, issues = return_gaps({}, {"productAttributeRules": [rule]}, {})
            self.assertFalse(targets)
            self.assertEqual(len(issues), 1)
        for rules in ({"not": "a list"}, [None]):
            self.assertTrue(return_gaps({}, {"productAttributeRules": rules}, {})[1])

    def test_existing_measurements_and_composition_follow_current_rules(self):
        measure = dict(self.pattern, name="厚度", valueType="STRING", valueUnit=["cm"], valueRule=2,
                       propertyValueType=1, minValue="0", maxValue="99", valuePrecision=1)
        table = dict(self.pattern, name="成分", valueType="TABLE", valueUnit=["%"], valueInputSum=100,
                     minValue="0", maxValue="100", valuePrecision=2)
        for rule, value, reason in [
            (measure, dict(name="7", valueUnit="cm"), None),
            (measure, dict(name="700", valueUnit="km"), "单位"),
            (measure, dict(name="700", valueUnit="cm"), "范围"),
            (measure, dict(name="7.11", valueUnit="cm"), "小数"),
            (table, dict(vid=7, name="7", numberValue=30), "合计"),
            (table, dict(vid=7, name="7", numberValue=100), None),
        ]:
            with self.subTest(value=value):
                draft = {"attributes": [dict(attribute(rule), values=[value])]}
                targets, issues = return_gaps(draft, {"productAttributeRules": [rule]}, {})
                self.assertFalse(targets)
                if reason:
                    self.assertIn(reason, issues[0])
                else:
                    self.assertFalse(issues)

    def test_legacy_quantities_flags_and_accessories(self):
        valid = {"skuClassification": 2, "numberOfPieces": 3, "pieceUnitCode": 1, "individuallyPacked": 0}
        for bad, fragment in [
            (dict(skuClassification=True), "SKU 分类"), (dict(skuClassification=4), "SKU 分类"),
            (dict(skuClassification=1), "单品"), (dict(numberOfPieces=1), "多件装"),
            (dict(numberOfPieces=None), "分类数量"), (dict(numberOfPieces=True), "分类数量"),
            (dict(numberOfPiecesNew=0), "共计内含数量"), (dict(individuallyPacked=5), "独立包装"),
            (dict(individuallyPacked=False), "独立包装"), (dict(individuallyPacked="1"), "独立包装"),
            (dict(skuClassification=3), "配件"), (dict(skuClassification=3, productSkuAccessories=[{}]), "配件"),
        ]:
            with self.subTest(bad=bad):
                targets, issues = return_gaps({"skuMap": {";a;": {**valid, **bad}}}, {}, {})
                self.assertFalse(targets)
                self.assertIn(fragment, issues[0])
        for sku in ({}, {"skuClassification": None}, valid,
                    {**valid, "skuClassification": 1, "numberOfPieces": 1, "pieceUnitCode": 2},
                    {**valid, "skuClassification": 3, "productSkuAccessories": [{"name": "小球"}]}):
            self.assertEqual(return_gaps({"skuMap": {";a;": sku}}, {}, {}), ({}, []))

    def test_missing_packaging_and_units_are_targets_not_overwrites(self):
        draft = {"skuMap": {";a;": {"skuClassification": 2, "numberOfPieces": 3, "numberOfPiecesNew": 3}}}
        targets, issues = return_gaps(draft, {}, {})
        self.assertEqual(len(issues), 3)
        self.assertEqual({k[2] for k in targets}, {"individuallyPacked", "pieceUnitCode", "pieceNewUnitCode"})

    def test_live_rule_change_and_legacy_sku_errors_block_dispatch(self):
        client = Miaoshou.__new__(Miaoshou)
        client.unpublished = Mock()
        client._call = Mock()
        draft = dict(detailId="41", shopId="31", cid="21", title="测试草稿",
                     imgUrls=[f"https://example.org/{n}.jpg" for n in range(5)],
                     attributes=[attribute(self.pattern, 7)], skuMap={";a;": {}})
        rules = {"productAttributeRules": [self.pattern]}
        client.detail = Mock(return_value=deepcopy(draft))
        client.category_rules = Mock(return_value=rules)
        result = {"source_meta": {"shop_id": "31", "detail_id": "41"}}
        args = ("31", "41", draft, result)
        agent = Mock(ready=False)

        def check():
            return simulate(lambda **kw: client.dry_run_return(*args, **kw), agent, result)

        self.assertEqual(check()["status"], "passed")
        for changed, issue in [
            ({"productAttributeRules": [self.pattern, select(3, "认证", 12)]}, "认证"),
            ({"productAttributeRules": [select(1, "图案", 8)]}, "图案"),
            (rules, "分类数量"),
        ]:
            with self.subTest(issue=issue):
                client.category_rules.return_value = changed
                if issue == "分类数量":
                    client.detail.return_value["skuMap"][";a;"] = {
                        "skuClassification": 2, "numberOfPieces": 1, "pieceUnitCode": 1,
                        "individuallyPacked": 0,
                    }
                self.assertEqual(check()["status"], "review")
                with self.assertRaisesRegex(ReturnValidationError, issue):
                    client.return_generated(*args)
                client._call.assert_not_called()
                agent.propose.assert_not_called()

    def test_preassembly_uses_identified_quantity_and_defers_final_checks(self):
        draft = {"skuMap": {";a;": {"skuClassification": 1, "numberOfPieces": None}}}
        result = {"sku_quantities": {"rows": [{"sku_key": ";a;", "status": "identified", "quantity": 3}]}}
        targets, issues = return_gaps(draft, {"productAttributeRules": [self.pattern]}, result, assembled=False)
        self.assertEqual(list(targets), [("set_sku_field", ";a;", "individuallyPacked")])
        self.assertEqual(len(issues), 1)


if __name__ == "__main__":
    unittest.main()
