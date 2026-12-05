import unittest
from copy import deepcopy

from backend.attributes import apply_attribute_review


class AttributeReturnValuesTest(unittest.TestCase):
    def setUp(self):
        self.rules = [
            dict(pid=2, templatePid=701 + index, refPid=801 + index, name=name,
                 required=True, valueType="TABLE", valueUnit=["%"], valueInputSum=100,
                 chooseMaxNum=2, minValue="0", maxValue="100", valuePrecision=2,
                 values=[dict(vid=11, name="棉"), dict(vid=12, name="涤纶")])
            for index, name in enumerate(["封面纺织纤维成分", "填充纺织纤维成分"])
        ]
        self.rules.append(dict(pid=3, templatePid=703, refPid=803, valueType="STRING",
                               name="海绵厚度（cm）", valueUnit=["cm"], minValue="0", maxValue="99",
                               valuePrecision=2, valueRule=2, propertyValueType=1))

    @staticmethod
    def fibers(cotton):
        return [dict(vid=11, name="棉", numberValue=cotton, valueUnit="%"),
                dict(vid=12, name="涤纶", numberValue=100 - cotton, valueUnit="%")]

    @staticmethod
    def row(rule, values, status):
        return dict(pid=str(rule["pid"]), templatePid=str(rule["templatePid"]), refPid=str(rule["refPid"]),
                    name=rule["name"], valueType=rule["valueType"], selected=values, status=status)

    def test_two_fiber_tables_and_measured_value_roundtrip(self):
        rows = [self.row(self.rules[0], self.fibers(30), "fill"),
                self.row(self.rules[1], self.fibers(70), "fill"),
                self.row(self.rules[2], [dict(vid=0, name="3.5", valueUnit="cm")], "fill")]
        before = dict(cid=1495, attributes=[])
        saved = deepcopy(before)
        self.assertTrue(apply_attribute_review(saved, before, rows, self.rules, set()))
        values = [a["values"] for a in saved["attributes"]]
        self.assertEqual(values, [r["selected"] for r in rows])
        self.assertEqual([a["templatePid"] for a in saved["attributes"]], ["701", "702", "703"])
        copy = deepcopy(saved)
        self.assertTrue(apply_attribute_review(copy, before, rows, self.rules, set()))
        self.assertEqual(copy, saved)

        changes = [self.row(r, self.fibers(50), "conflict") for r in self.rules[:2]]
        updated = deepcopy(saved)
        self.assertTrue(apply_attribute_review(updated, saved, changes, self.rules, {"template:702"}))
        self.assertEqual(updated["attributes"][0]["values"], self.fibers(30))
        self.assertEqual(updated["attributes"][1]["values"], self.fibers(50))
        with self.assertRaisesRegex(ValueError, "修改"):
            apply_attribute_review(updated, saved, [self.row(self.rules[1], self.fibers(20), "conflict")],
                                   self.rules, {"template:702"})

    def test_revalidate_units_and_percentage_totals_against_fresh_rules(self):
        before = dict(cid=1495, attributes=[])
        bad = self.fibers(50)
        bad[1]["numberValue"] = 49
        with self.assertRaisesRegex(ValueError, "100%"):
            apply_attribute_review(deepcopy(before), before, [self.row(self.rules[0], bad, "fill")], self.rules, set())
        chosen = self.row(self.rules[2], [dict(vid=0, name="2", valueUnit="cm")], "fill")
        fresh = deepcopy(self.rules)
        fresh[-1]["valueUnit"] = ["mm"]
        with self.assertRaisesRegex(ValueError, "单位"):
            apply_attribute_review(deepcopy(before), before, [chosen], fresh, set())
