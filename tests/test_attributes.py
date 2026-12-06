import unittest
from copy import deepcopy
from unittest.mock import patch

from backend.attributes import REQUIRED_CHOICES_POLICY, generation_rules, review_attributes
from backend.draft_return import build_return_draft
from backend.miaoshou import Miaoshou, RULES, SAVE


def rule(pid, name, options, **flags):
    return dict(dict(pid=pid, templatePid=100 + pid, refPid=200 + pid, name=name, required=True,
                     valueType="SELECT", chooseMaxNum=1, values=[dict(vid=i, name=s) for i, s in options]), **flags)


def proposal(pid, *vids, evidence="猫"):
    return dict(pid=pid, selected_vids=list(vids), evidence=evidence, reason="依据货源资料")


class AttributeTests(unittest.TestCase):
    def setUp(self):
        self.species = rule(5, "目标物种", [(11, "马"), (12, "猫")])
        self.material = rule(6, "主体材质", [(31, "亚麻"), (32, "黄麻")])
        self.child = rule(8, "习性", [(41, "攀爬")], showCondition=[{"parentRefPid": 205, "parentVids": [12]}])
        self.rules = [self.child, self.material, self.species]
        self.before = dict(shopId="15", detailId="10", cid=1497, title="猫爬架",
                           imgUrls=[f"https://supplier.example/cat-tree-{i}.jpg" for i in range(5)],
                           attributes=[dict(pid="5", templatePid="105", refPid="205", name="目标物种",
                                            values=[{"vid": 11, "name": "马"}])])
        self.payload = {"detail": self.before, "rules": {"productAttributeRules": generation_rules(self.rules)},
                        "source": {"sourceAttrs": [{"name": "适用对象", "value": "猫"}, {"name": "特点", "value": "攀爬"}]}}

    def test_required_coverage_current_conflict_and_parent_order(self):
        self.assertEqual([r["pid"] for r in self.payload["rules"]["productAttributeRules"]], [5, 8, 6])
        rows = review_attributes(self.payload, [proposal(5, 12, evidence="适用对象：猫"), proposal(8, 41, evidence="攀爬")])
        self.assertEqual([r["status"] for r in rows], ["conflict", "fill", "review"])
        self.assertEqual(rows[0]["selected"], [{"vid": 12, "name": "猫"}])
        self.assertEqual(rows[0]["current"], [{"vid": 11, "name": "马"}])
        result = {"attribute_review": rows, "titles": {"zh_title": "猫爬架"}}
        protected = build_return_draft("15", "10", self.before, self.before, result, attribute_rules=self.rules)
        self.assertEqual(protected["attributes"], self.before["attributes"])
        saved = build_return_draft("15", "10", self.before, self.before, result, attribute_rules=self.rules,
                                   approved_attribute_pids=["5"])
        self.assertEqual([a["values"][0]["vid"] for a in saved["attributes"]], [12, 41])

    def test_workflow_input_keeps_mandatory_fields_and_their_parents(self):
        client = Miaoshou.__new__(Miaoshou)
        self.species["required"] = False
        extra = rule(99, "品牌", [(101, "品牌")], required=False)
        source_rules = {"productAttributeRules": [extra] + self.rules, "requiredSizeChart": True}
        with patch.object(client, "unpublished", return_value={}), patch.object(client, "_call", return_value=source_rules):
            payload = client.workflow_input("15", "10", self.before)
        self.assertIs(payload["rules"]["requiredSizeChart"], True)
        rules = payload["rules"]["productAttributeRules"]
        self.assertEqual([r["pid"] for r in rules], [5, 8, 6])
        self.assertEqual(rules[0]["values"], self.species["values"])
        self.assertEqual(rules[1]["showCondition"], self.child["showCondition"])

    def test_invalid_enum_evidence_duplicate_cardinality_and_unsupported_fields(self):
        for bad in (proposal(5, 32), proposal(5, 11, 12), proposal(5, 12, 12), proposal(5, True),
                    proposal(5, 12, evidence="从未出现在商品中的文字")):
            self.assertEqual(review_attributes(self.payload, [bad])[0]["status"], "review")
        self.payload["source"]["notesText"] = "此测试的原始资料同时提到马。"
        own = proposal(5, 11, evidence="马")
        self.assertEqual(review_attributes(self.payload, [own])[0]["status"], "keep")
        self.assertEqual(review_attributes(self.payload, [own, own])[0]["status"], "review")
        self.assertEqual(review_attributes(self.payload, [own])[1]["status"], "inactive")
        self.material.update(valueType="TABLE")
        self.payload["rules"]["productAttributeRules"] = generation_rules(self.rules)
        self.assertEqual(review_attributes(self.payload, [proposal(6, 32)])[-1]["status"], "review")

    def test_multiselect_rechecks_latest_membership_and_concurrent_updates(self):
        self.material["chooseMaxNum"] = 2
        self.payload["rules"]["productAttributeRules"] = generation_rules(self.rules)
        self.payload["source"]["sourceAttrs"].append({"name": "材质", "value": "亚麻、黄麻"})
        result = {"attribute_review": review_attributes(self.payload, [proposal(6, 32, 31, evidence="亚麻、黄麻")])}
        new = deepcopy(self.rules)
        new[1]["values"].pop()
        with self.assertRaisesRegex(ValueError, "可选值"):
            build_return_draft("15", "10", self.before, self.before, result, attribute_rules=new)
        current = deepcopy(self.before)
        current["attributes"].append({"pid": 6, "values": [{"vid": 32, "name": "黄麻"}]})
        with self.assertRaisesRegex(ValueError, "已修改"):
            build_return_draft("15", "10", self.before, current, result, attribute_rules=self.rules)
        current = deepcopy(self.before)
        current["cid"] = 1498
        with self.assertRaisesRegex(ValueError, "类目已变化"):
            build_return_draft("15", "10", self.before, current, result, attribute_rules=self.rules)

    def test_option_parent_restriction_and_inactive_field(self):
        self.child["values"][0]["parentVidList"] = [11]
        self.payload["rules"]["productAttributeRules"] = generation_rules(self.rules)
        rows = review_attributes(self.payload, [proposal(5, 12), proposal(8, 41)])
        self.assertEqual(rows[1]["status"], "review")

    def test_live_format_empty_unit_and_alternative_wood_groups(self):
        self.species["valueUnit"] = [""]
        self.child.pop("showCondition")
        self.child.update(parentTemplatePid=106, templatePropertyValueParentList=[
            {"parentVidList": [31]}, {"parentVidList": [32]}])
        self.payload["rules"]["productAttributeRules"] = generation_rules(self.rules)
        rows = {r["pid"]:r for r in review_attributes(self.payload, [proposal(5, 12), proposal(8, 41, evidence="攀爬")])}
        self.assertEqual(rows["5"]["status"], "conflict")
        self.assertEqual(rows["8"]["status"], "inactive")
        self.payload["source"]["sourceAttrs"].append({"name": "主体材质", "value": "黄麻"})
        rows = {r["pid"]:r for r in review_attributes(self.payload, [
            proposal(6, 32, evidence="主体材质：黄麻"), proposal(8, 41, evidence="攀爬")])}
        self.assertEqual((rows["6"]["status"], rows["8"]["status"]), ("fill", "fill"))

    def test_verbatim_but_unrelated_evidence_does_not_support_an_option(self):
        self.material.update(values=[{"vid": 31, "name": "聚酯纤维"}, {"vid": 32, "name": "木纤维板"}])
        self.payload["source"]["sourceAttrs"].append({"name": "材质", "value": "绒布"})
        self.payload["rules"]["productAttributeRules"] = generation_rules(self.rules)
        for pid,vid,quote in [(6,31,"绒布"),(6,32,"材质：绒布"),(5,11,"适用对象：猫")]:
            rows = {r["pid"]:r for r in review_attributes(self.payload, [proposal(pid, vid, evidence=quote)])}
            self.assertEqual(rows[str(pid)]["status"], "review")

    def test_required_select_inference_retains_valid_original_but_fills_missing_value(self):
        guess = dict(basis="inferred", evidence="模型虚构的原文", reason="根据猫爬架的用途推断")
        rows = review_attributes(self.payload, [dict(proposal(5, 12), **guess), dict(proposal(6, 32), **guess)],
                                 policy=REQUIRED_CHOICES_POLICY)
        species, child, material = rows
        self.assertEqual((species["status"], species["selection_basis"], species["selected"][0]["vid"]),
                         ("keep", "existing", 11))
        self.assertEqual(child["status"], "inactive")
        self.assertEqual((material["status"], material["selection_basis"], material["selected"][0]["vid"],
                          material["evidence"]), ("fill", "inferred", 32, ""))
        saved = build_return_draft("15", "10", self.before, self.before, {"attribute_review": rows},
                                   attribute_rules=self.rules)
        self.assertEqual([a["values"][0]["vid"] for a in saved["attributes"]], [11, 32])

    def test_new_policy_resolves_exact_structured_species_label_even_if_model_copied_the_wrong_id(self):
        self.species["values"].append({"vid": 13, "name": "狗"})
        self.payload["rules"]["productAttributeRules"] = generation_rules(self.rules)
        for copied in (13, 999):
            response = dict(proposal(5, copied, evidence="适用对象：猫"), basis="evidence")
            row = review_attributes(self.payload, [response], policy=REQUIRED_CHOICES_POLICY)[0]
            self.assertEqual((row["status"], row["selection_basis"], row["selected"], row["evidence"]),
                             ("conflict", "evidence", [{"vid": 12, "name": "猫"}], "适用对象：猫"))
            self.assertEqual(review_attributes(self.payload, [response])[0]["status"], "review")

    def test_id_correction_requires_a_unique_unambiguous_structured_value_and_permitted_parent(self):
        mismatch = dict(proposal(5, 11, evidence="适用对象：猫"), basis="evidence")
        def check(payload):
            row = review_attributes(payload, [mismatch], policy=REQUIRED_CHOICES_POLICY)[0]
            self.assertEqual(row["selection_basis"], "existing")
        for attr in ({"name": "适用对象", "value": "猫和狗"}, {"name": "曾养宠物", "value": "猫"}):
            payload = deepcopy(self.payload)
            payload["source"] = {"sourceAttrs": [attr], "notesText": "适用对象：猫"}
            check(payload)
        payload = deepcopy(self.payload)
        payload["source"]["sourceAttrs"].append({"name": "目标物种", "value": "狗"})
        check(payload)
        payload = deepcopy(self.payload)
        payload["rules"]["productAttributeRules"][0]["values"].append({"vid": 99, "name": "猫"})
        check(payload)
        payload = deepcopy(self.payload)
        payload["rules"]["productAttributeRules"][0]["values"][1]["parentVidList"] = [89]
        check(payload)

    def test_missing_or_invalid_model_answers_choose_legal_neutral_option_and_handle_empty_list(self):
        self.material["values"] += [{"vid": 33, "name": "通用", "parentVidList": [12]}, {"vid": 34, "name": "其他"}]
        self.payload["rules"]["productAttributeRules"] = generation_rules(self.rules)
        for response in ([], [dict(proposal(6, 99), basis="inferred")], [proposal(6, 31, evidence="其他货号：亚麻")]):
            row = review_attributes(self.payload, response, policy=REQUIRED_CHOICES_POLICY)[2]
            self.assertEqual((row["status"], row["selected"][0]["vid"], row["selection_basis"], row["evidence"]),
                             ("fill", 34, "fallback", ""))
        self.material["values"] = []
        self.payload["rules"]["productAttributeRules"] = generation_rules(self.rules)
        row = review_attributes(self.payload, [], policy=REQUIRED_CHOICES_POLICY)[2]
        self.assertEqual(row["status"], "review")
        self.assertIn("没有可选择", row["reason"])

    def test_image_evidence_requires_product_url_ocr_quote_and_matching_option(self):
        image = "https://example.com/sku-param.jpg"
        other = "https://example.com/other-sku.jpg"
        quote = "主要材质：黄麻"
        self.before["goodsLayerDecorationReqs"] = [{"type": "image", "content": {"imgUrl": image}}]
        response = dict(proposal(6, 32, evidence=quote), basis="image", source_url=image)
        def result(suggestion, reports):
            return review_attributes(self.payload, [suggestion], policy=REQUIRED_CHOICES_POLICY,
                                     image_evidence=reports)[2]
        ocr = [{"source_url": image, "quote": quote}]
        matched = result(response, ocr)
        self.assertEqual((matched["selection_basis"], matched["selected"][0]["vid"], matched["source_url"],
                          matched["evidence"]), ("image", 32, image, quote))
        for suggestion, reports in [(response, []), (dict(response, source_url=other), [{"source_url": other, "quote": quote}]),
                                    (dict(response, evidence=quote+"编造"), ocr), (dict(response, selected_vids=[31]), ocr)]:
            row = result(suggestion, reports)
            self.assertEqual((row["selection_basis"], row["evidence"]), ("fallback", ""))
            self.assertNotIn("source_url", row)

    def test_evidence_corrects_original_and_can_activate_required_child_fallback(self):
        rows = review_attributes(self.payload, [dict(proposal(5, 12, evidence="适用对象：猫"), basis="evidence")],
                                 policy=REQUIRED_CHOICES_POLICY)
        self.assertEqual([(r["status"], r["selection_basis"]) for r in rows],
                         [("conflict", "evidence"), ("fill", "fallback"), ("fill", "fallback")])
        result = {"attribute_review": rows}
        protected = build_return_draft("15", "10", self.before, self.before, result, attribute_rules=self.rules)
        self.assertEqual([a["values"][0]["vid"] for a in protected["attributes"]], [11, 31])
        saved = build_return_draft("15", "10", self.before, self.before, result, attribute_rules=self.rules,
                                   approved_attribute_pids=["5"])
        self.assertEqual([a["values"][0]["vid"] for a in saved["attributes"]], [12, 41, 31])

    def test_parent_correction_cannot_leave_a_populated_inactive_child(self):
        self.child["showCondition"][0]["parentVids"] = [11]
        self.before["attributes"].append({"pid": 8, "refPid": 208, "templatePid": 108,
                                          "name": "习性", "values": [{"vid": 41, "name": "攀爬"}]})
        self.payload["rules"]["productAttributeRules"] = generation_rules(self.rules)
        rows = review_attributes(self.payload, [proposal(5, 12)])
        with self.assertRaisesRegex(ValueError, "已有属性失效"):
            build_return_draft("15", "10", self.before, self.before, {"attribute_review": rows},
                               attribute_rules=self.rules, approved_attribute_pids=["5"])

    def test_normal_write_entry_fetches_fresh_rules_and_patches_current_draft(self):
        client = Miaoshou.__new__(Miaoshou)
        # A parent correction activates the required child. Include all required values.
        rows = review_attributes(self.payload, [dict(proposal(5, 12, evidence="适用对象：猫"), basis="evidence")],
                                 policy=REQUIRED_CHOICES_POLICY)
        with (patch.object(client, "detail", return_value=self.before), patch.object(client, "unpublished"),
              patch.object(client, "_call", side_effect=[{"productAttributeRules": self.rules}, None]) as send):
            client.return_generated("15", "10", self.before, {"attribute_review": rows}, approved_attribute_pids=["5"])
            self.assertEqual([c.args[0] for c in send.call_args_list], [RULES, SAVE])
            self.assertEqual(send.call_args.args[1]["shopCollectItemInfo"]["attributes"][0]["values"], [{"vid": 12, "name": "猫"}])
