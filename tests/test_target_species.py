import unittest
from copy import deepcopy

from backend.attributes import RICH_CHOICES_POLICY, apply_attribute_review, review_attributes


class TargetSpeciesTests(unittest.TestCase):
    def setUp(self):
        self.rule = dict(pid=3, templatePid=301, refPid=41, name="目标物种", required=True,
                         valueType="SELECT", chooseMaxNum=1,
                         values=[dict(vid=k, name=v) for k, v in [(91, "马"), (92, "狗"), (93, "猫")]])
        self.old = dict(pid=3, templatePid=301, refPid=41, name="目标物种", values=[dict(vid=91, name="马")])
        self.payload = dict(detail=dict(attributes=[self.old], cid=321), source={},
                            rules=dict(productAttributeRules=[self.rule]))

    def review(self, vid=None, **kwargs):
        proposal = dict(dict(pid=3, templatePid=301, selected_vids=[vid], basis="inferred"), **kwargs)
        return review_attributes(self.payload, [proposal] if vid else [], policy=RICH_CHOICES_POLICY)[0]

    def test_explicit_dog_title_beats_model_and_legal_original(self):
        self.payload["detail"]["title"] = "彩虹恶魔翅膀胸背带中小型犬背心式"
        self.payload["category"] = "狗狗牵引"
        for original in (dict(vid=91, name="马"), dict(vid=93, name="猫")):
            self.old["values"] = [original]
            row = self.review(91, basis="existing")
            self.assertEqual((row["status"], row["selection_basis"], row["selected"][0]["name"]),
                             ("conflict", "evidence", "狗"))
            self.assertIn("中小型犬", row["evidence"])
        other = dict(self.rule, name="图案")
        self.payload["rules"]["productAttributeRules"] = [other]
        self.assertEqual(self.review(92)["selected"], self.old["values"])

    def test_categorical_cat_and_both_species(self):
        self.payload["category"] = "宠物用品/猫咪用品/猫爬架"
        self.assertEqual(self.review(91)["selected"], [dict(vid=93, name="猫")])
        self.payload["category"] = "宠物"
        self.payload["detail"]["title"] = "猫狗通用宠物碗"
        row = self.review(93, basis="evidence", evidence="猫")
        self.assertEqual((row["selected"][0]["name"], row["selection_basis"], row["evidence"]), ("猫", "inferred", ""))

    def test_legality_and_no_unsuitable_default(self):
        self.payload["detail"]["title"] = "小型犬牵引绳"
        self.rule["values"][1]["parentVidList"] = [501]
        row = self.review(93)
        self.assertEqual((row["status"], row["selected"]), ("review", []))
        self.rule["values"] = [dict(vid=91, name="马")]
        self.assertEqual(self.review(91)["selected"], [])

    def test_missing_model_and_incidental_or_negative_mentions(self):
        for title in ("龙猫用品", "带猫咪图案的背带", "不适用于猫咪", "图腾胸背带"):
            self.payload["detail"]["title"] = title
            row = self.review(91)
            self.assertEqual((row["selected"][0]["name"], row["selection_basis"], row["evidence"]),
                             ("狗", "fallback", ""))
        self.old["values"] = [dict(vid=93, name="猫")]
        self.assertEqual(self.review()["selection_basis"], "existing")

    def test_conflict_approval_and_old_out_of_scope_fill(self):
        self.payload["source"] = {"sourceAttrs": [{"name": "适用对象", "value": "小型犬"}]}
        row = self.review(92)
        before = self.payload["detail"]
        target = deepcopy(before)
        self.assertFalse(apply_attribute_review(target, before, [row], [self.rule], set()))
        self.assertEqual(target, before)
        self.assertTrue(apply_attribute_review(target, before, [row], [self.rule], {"template:301"}))
        self.assertEqual(target["attributes"][0]["values"], [dict(vid=92, name="狗")])
        old_fill = dict(row, status="fill", selected=[dict(vid=91, name="马")])
        with self.assertRaisesRegex(ValueError, "猫或狗"):
            apply_attribute_review(deepcopy(before), before, [old_fill], [self.rule], set())
