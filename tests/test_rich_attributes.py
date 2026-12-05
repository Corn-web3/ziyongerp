import unittest
from decimal import Decimal

from backend.attributes import RICH_CHOICES_POLICY, generation_rules, review_attributes
from backend.rich_values import validate_values


def select(pid, template, name, options, **extra):
    return dict(dict(pid=pid, templatePid=template, refPid=template + 100, name=name, required=True,
                     valueType="SELECT", chooseMaxNum=1, values=[{"vid": v, "name": n} for v, n in options]), **extra)


def table(template, name, options, parent_selection):
    return select(2, template, name, options, valueType="TABLE", chooseMaxNum=4, valueUnit=["%"],
                  minValue="0", maxValue="100", valuePrecision=2, valueInputSum=100, parentTemplatePid=130,
                  templatePropertyValueParentList=[{"parentVidList": [parent_selection]}])


def measure(template, name, unit):
    return select(template, template, name, [], valueType="STRING", valueUnit=[unit], minValue="0",
                  maxValue="9999", valuePrecision=255, chooseMaxNum=0, valueRule=2, propertyValueType=1,
                  parentTemplatePid=140, showCondition=[{"parentRefPid": 240, "parentVids": [1]}])


class RichAttributeTests(unittest.TestCase):
    def setUp(self):
        self.rules = [
            select(1, 105, "材质", [(51, "尼龙"), (52, "海绵"), (53, "pp棉"), (54, "牛津布")], chooseMaxNum=3),
            select(3, 130, "是否纺织品", [(10, "是"), (11, "否")]),
            table(151, "封面纺织纤维成分", [(60, "涤纶"), (61, "亚麻")], 10),
            table(152, "填充纺织纤维成分", [(62, "棉"), (63, "聚酯纤维")], 10),
            table(153, "填充物成分", [(65, "海绵")], 11),
            select(4, 140, "是否海绵制品", [(1, "是"), (2, "否")], required=False),
            measure(161, "海绵密度（D）", "D"), measure(162, "海绵厚度（cm）", "cm"),
        ]
        self.payload = {
            "rules": {"productAttributeRules": generation_rules(self.rules)},
            "detail": {"attributes": [{"pid": 4, "templatePid": 140, "refPid": 240,
                                       "values": [{"vid": 1, "name": "是"}]}]},
            "source": {"sourceAttrs": [{"name": "填充物", "value": "PP棉、海绵"}]}}
        self.proposals = [
            {"templatePid": 105, "pid": 1, "basis": "evidence", "selected_vids": [54, 53, 52],
             "evidence": "两段模型自己拼接的原文"},
            {"templatePid": 130, "pid": 3, "basis": "inferred", "selected_vids": [10]},
            {"templatePid": 151, "pid": 2, "basis": "inferred",
             "components": [{"vid": 60, "percent": 50}, {"vid": 61, "percent": 20}, {"vid": 62, "percent": 30}]},
            {"templatePid": 152, "pid": 2, "basis": "inferred",
             "components": [{"vid": 62, "percent": 40}, {"vid": 63, "percent": 60}]},
            {"templatePid": 161, "pid": 161, "basis": "inferred", "number_value": 25, "unit": "D"},
            {"templatePid": 162, "pid": 162, "basis": "inferred", "number_value": 3.5, "unit": "cm"}]

    def review(self):
        return {r["templatePid"]: r for r in review_attributes(self.payload, self.proposals, policy=RICH_CHOICES_POLICY)}

    def test_independent_templates_and_composition_totals(self):
        rows = self.review()
        self.assertFalse(any(r["status"] == "review" for r in rows.values()))
        self.assertEqual(rows["153"]["status"], "inactive")
        for template in ("151", "152"):
            self.assertEqual(sum(Decimal(str(v["numberValue"])) for v in rows[template]["selected"]), 100)
            self.assertEqual(rows[template]["selection_basis"], "inferred")
        self.assertEqual([v["vid"] for v in rows["151"]["selected"]], [60, 61])
        self.assertEqual([v["numberValue"] for v in rows["152"]["selected"]], [40, 60])
        self.assertEqual(rows["161"]["selected"], [{"vid": 0, "name": "25", "valueUnit": "D"}])
        self.assertEqual(rows["162"]["selected"], [{"vid": 0, "name": "3.5", "valueUnit": "cm"}])
        self.assertEqual(rows["161"]["selection_basis"], "inferred")

    def test_multiselect_retains_each_evidenced_value_even_if_model_returns_garbage(self):
        self.proposals[0]["selected_vids"] = [54, 999]
        row = self.review()["105"]
        self.assertEqual([v["vid"] for v in row["selected"]], [52, 53])
        self.assertEqual(row["selection_basis"], "evidence")
        self.assertEqual(row["evidence"], "填充物：PP棉、海绵")

    def test_changed_percentages_with_same_component_ids_are_not_mistaken_for_existing(self):
        self.payload["detail"]["attributes"].extend([
            {"pid": 2, "templatePid": 151, "values": [{"vid": 60, "name": "涤纶", "numberValue": 100}]},
            {"pid": 2, "templatePid": 152, "values": [
                {"vid": 62, "name": "棉", "numberValue": 10}, {"vid": 63, "name": "聚酯纤维", "numberValue": 90}]}])
        self.payload["source"]["sourceAttrs"].append({"name": "填充纺织纤维成分", "value": "棉40%，聚酯纤维60%"})
        self.proposals[3].update(basis="evidence", evidence="填充纺织纤维成分：棉40%，聚酯纤维60%")
        rows = self.review()
        self.assertEqual(rows["151"]["status"], "keep")
        self.assertEqual((rows["152"]["status"], rows["152"]["selection_basis"]), ("conflict", "evidence"))
        self.proposals[3]["components"][0]["percent"], self.proposals[3]["components"][1]["percent"] = 60, 40
        self.assertEqual(self.review()["152"]["status"], "keep")

    def test_unrelated_dimensions_and_zero_density_are_not_reported_as_measurements(self):
        self.payload["source"]["sourceAttrs"].append({"name": "包装高度", "value": "3.5cm"})
        self.proposals[4]["number_value"] = 0
        self.proposals[5].update(basis="evidence", evidence="包装高度：3.5cm")
        rows = self.review()
        self.assertEqual(rows["161"]["selection_basis"], "fallback")
        self.assertGreater(Decimal(rows["161"]["selected"][0]["name"]), 0)
        self.assertEqual(rows["162"]["selection_basis"], "inferred")
        self.assertFalse(rows["162"]["evidence"])

    def test_numeric_units_and_exact_totals_checked_on_write(self):
        with self.assertRaises(ValueError):
            validate_values(self.rules[-1], [{"name": 3, "valueUnit": "D"}], {"1"})
        with self.assertRaises(ValueError):
            validate_values(self.rules[-1], [{"name": "Infinity", "valueUnit": "cm"}], {"1"})
        with self.assertRaises(ValueError):
            validate_values(self.rules[2], [{"vid": 60, "name": "涤纶", "numberValue": 99}], {"10"})

    def test_source_measurement_wins_over_model_guess(self):
        self.payload["source"]["sourceAttrs"].append({"name": "海绵密度（D）", "value": "30"})
        row = self.review()["161"]
        self.assertEqual((row["selection_basis"], row["selected"][0]["name"]), ("evidence", "30"))

    def test_legacy_component_identified_by_ref_and_name_is_not_reused_for_its_sibling(self):
        self.payload["detail"]["attributes"].append({"pid": 2, "refPid": 251, "name": "封面纺织纤维成分",
                                                    "values": [{"vid": 61, "name": "亚麻", "numberValue": "100"}]})
        rows = self.review()
        self.assertEqual(rows["151"]["status"], "keep")
        self.assertEqual(rows["152"]["status"], "fill")

    def test_conflicting_parent_pointers_are_not_trusted(self):
        self.payload["detail"]["attributes"].append({"pid": 19, "templatePid": 220, "refPid": 240, "values": [{"vid": 1}]})
        rows = self.review()
        self.assertEqual(rows["161"]["status"], "review")
        self.assertEqual(rows["162"]["status"], "review")
