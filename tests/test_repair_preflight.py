import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

from backend.miaoshou import Miaoshou, SAVE
from backend.preflight import simulate
from backend.storage import Store
from backend.workbench import RequestError, Workbench
from backend.writeback_repair import RepairAgentError, WritebackRepairAgent, validate_patch


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.client = Miaoshou.__new__(Miaoshou)
        self.client.scope = lambda: "shop"
        self.client._call = Mock()
        self.client.unpublished = Mock()
        images = [f"https://example.com/{n}.jpg" for n in range(5)]
        self.before = {"shopId": "1", "detailId": "2", "cid": "3", "title": "花朵宠物玩具",
                       "imgUrls": images, "skuMap": {}, "attributes": []}
        self.result = {"source_meta": {"shop_id": "1", "detail_id": "2"}, "sku_quantities": {"rows": []}}
        for i, name in enumerate(("三件裸装", "单只", "三件OPP袋", "三件每只独立包装")):
            key = f";{i};"
            self.before["skuMap"][key] = {"imgUrl": images[i], "skuClassification": 1, "price": 19,
                                            "stock": 9, "itemNum": "private"}
            self.result["sku_quantities"]["rows"].append(dict(
                sku_key=key, name=name, status="identified", quantity=1 if i == 1 else 3, image_url=images[i]))
        self.rules = {"productAttributeRules": []}
        self.client.detail = Mock(return_value=deepcopy(self.before))
        self.client.category_rules = Mock(return_value=self.rules)
        self.client.workflow_input = Mock(return_value={"detail": self.before, "rules": {}})
        self.agent = WritebackRepairAgent(api_key="secret", base_url="https://example.com/v1", model="test")
        self.agent._call_llm = Mock(return_value={"patches": []})
        self.pack = dict(op="set_sku_field", sku_key=";0;", field="individuallyPacked", value=0, reason="裸装")
        self.rule = dict(name="图案", required=True, pid=4, templatePid=5, refPid=6, valueType="SELECT",
                         chooseMaxNum=1, values=[{"vid": 7, "name": "花朵"}])
        self.attr = dict(op="set_attribute", pid="4", template_pid="5", vids=[7], reason="花朵图案")

    def check(self):
        def dry(**kwargs):
            return self.client.dry_run_return("1", "2", self.before, self.result, **kwargs)
        report = simulate(dry, self.agent, self.result)
        self.client._call.assert_not_called()
        return report

    def test_bulk_repair_then_attribute_only_accept_requested_targets(self):
        self.rules["productAttributeRules"].append(self.rule)
        self.agent._call_llm.side_effect = [
            {"patches": [{**self.pack, "value": 1}, {**self.pack, "sku_key": ";3;"}, {**self.pack, "sku_key": ";1;"}, {**self.pack, "field": "price"},
                         {**self.pack, "field": "stock"}, self.attr]},
            {"patches": [self.attr]}]
        report = self.check()
        self.assertEqual((report["status"], report["rounds"]), ("passed", 3))
        self.assertEqual([(p.get("sku_key"), p.get("value"), p["source"]) for p in report["patches"]],
                         [(";0;", 0, "rule"), (";2;", 0, "default"), (";3;", 1, "rule"), (None, None, "ai")])
        self.assertEqual(self.agent._call_llm.call_count, 2)
        first = self.agent._call_llm.call_args_list[0].args[0]
        self.assertEqual(first["error_message"].count("是否独立包装"), 1)
        for secret in ("private", "example.com", "stock", "price", "secret"):
            self.assertNotIn(secret, json.dumps(first))
        self.assertEqual(self.before, self.client.detail.return_value)

    def test_model_failure_uses_declared_defaults_and_keeps_sensitive_attributes_for_review(self):
        self.agent._call_llm.side_effect = RepairAgentError("private")
        self.rules["productAttributeRules"].append({**self.rule, "name": "认证"})
        report = self.check()
        self.assertEqual(report["status"], "review")
        self.assertEqual(len(report["patches"]), 3)
        self.assertIn("认证", report["issues"][0])
        self.assertNotIn("private", str(report))
        self.assertIn("模型调用失败", report["message"])
        self.agent._call_llm.assert_called_once()

    def test_model_cannot_invent_option_or_fill_inactive_attribute(self):
        for rule, candidate in [(self.rule, {**self.attr, "vids": [99]}),
                                (self.rule, {**self.attr, "template_pid": "6"}),
                                ({**self.rule, "parentTemplatePid": 17}, self.attr),
                                ({**self.rule, "required": False}, self.attr),
                                ({**self.rule, "name": "品牌"}, self.attr)]:
            self.assertIsNone(validate_patch(candidate, self.before, rules=[rule]))
        self.assertIsNone(validate_patch({**self.pack, "value": True}, self.before))

    def test_unrelated_blocker_does_not_invoke_model(self):
        self.before["imgUrls"] = []
        self.client.detail.return_value = deepcopy(self.before)
        self.assertEqual(self.check()["status"], "review")
        self.agent._call_llm.assert_not_called()

    def test_repeated_identical_gap_stops_early(self):
        def dry(context, repair_patches):
            context["rules"] = {"productAttributeRules": [self.rule]}
            return {"shopCollectItemInfo": {"attributes": []}}
        self.agent._call_llm.return_value = {"patches": [self.attr]}
        report = simulate(dry, self.agent, {})
        self.assertEqual((report["status"], report["rounds"]), ("review", 2))
        self.agent._call_llm.assert_called_once()

    def test_auto_preflight_manual_recheck_and_only_explicit_write_saves(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(Path(tmp.name) / "test.sqlite3")
        store.synchronize("shop", [dict(shop_id="1", shop_name="测试", draft_id="2", title="花朵玩具")])
        uid = store.listing("shop")[0][0]["id"]
        workflow = Mock(ready=True)
        workflow.generate.return_value = self.result
        app = Workbench(store, self.client, workflow, "live", repair_agent=self.agent)
        self.addCleanup(app.repair_pool.shutdown)
        self.addCleanup(app.pool.shutdown)
        app.run(uid)
        app.pool.shutdown(wait=True)
        app.repair_pool.submit(lambda: None).result(timeout=3)
        detail = app.detail(uid)
        self.assertEqual(detail["preflight"]["status"], "passed", detail["preflight"])
        self.assertEqual(len(detail["preflight"]["patches"]), 3)
        self.assertEqual(len(detail["result"]["sku_submission"]["rows"]), 4)
        self.assertEqual(detail["raw_result"], self.result)
        self.assertIsNone(detail["writeback"])
        body = {"generation_id": detail["generation_id"]}
        with self.assertRaises(RequestError):
            app.preflight(uid, {**body, "patches": [self.pack]})
        with self.assertRaises(RequestError):
            app.preflight(uid, {"generation_id": "old"})
        # An already fixed flag should no longer trigger the original snapshot warning.
        self.client.detail.return_value["skuMap"][";0;"]["individuallyPacked"] = 0
        self.assertEqual(app.preflight(uid, body)["preflight"]["status"], "running")
        app.repair_pool.shutdown(wait=True)
        self.assertEqual(len(app.detail(uid)["result"]["sku_submission"]["rows"]), 4)
        self.assertEqual(len(app.detail(uid)["preflight"]["patches"]), 2)
        self.client._call.assert_not_called()
        workflow.generate.assert_called_once()
        self.client.detail.return_value["skuMap"][";0;"]["individuallyPacked"] = 1
        for stale in (None, detail["preflight"]["preflight_id"]):
            with self.assertRaises(RequestError) as rejected:
                app.writeback(uid, {**body, "preflight_id": stale})
            self.assertEqual(rejected.exception.status, 409)
        self.client._call.assert_not_called()
        body["preflight_id"] = app.detail(uid)["preflight"]["preflight_id"]
        self.assertEqual(app.writeback(uid, body)["writeback"]["status"], "success")
        self.client._call.assert_called_once()
        path, request = self.client._call.call_args.args
        self.assertEqual(path, SAVE)
        skus = request["shopCollectItemInfo"]["skuMap"]
        self.assertEqual(skus[";0;"]["individuallyPacked"], 1)
        self.assertEqual(skus[";2;"]["individuallyPacked"], 0)
        self.assertNotIn("individuallyPacked", skus[";1;"])
        self.assertEqual(skus[";0;"]["stock"], 9)

    def legacy_app(self, review=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(Path(tmp.name) / "test.sqlite3")
        store.synchronize("shop", [dict(shop_id="1", shop_name="测试", draft_id="2", title="花朵玩具")])
        uid = store.listing("shop")[0][0]["id"]
        store.claim(uid, "shop", "g")
        store.received(uid, "g", self.result, self.before, "1", "2", attribute_review=review)
        store.update(uid, "g", job=None, status="pending", action="review")
        app = Workbench(store, self.client, Mock(ready=True), "live", repair_agent=self.agent)
        self.addCleanup(app.repair_pool.shutdown)
        self.addCleanup(app.pool.shutdown)
        return app, uid

    def inspect(self, app, uid, approvals=()):
        running = app.preflight(uid, {"generation_id": "g", "approved_attribute_pids": list(approvals)})["preflight"]
        app.repair_pool.submit(lambda: None).result(timeout=4)
        report = app.detail(uid)["preflight"]
        self.assertEqual(report["preflight_id"], running["preflight_id"])
        self.assertEqual(report["approved_attribute_pids"], sorted(approvals))
        self.client._call.assert_not_called()
        return report

    def test_conflict_auto_corrects_activates_child_and_stale_report_cannot_authorize_save(self):
        species = dict(name="目标物种", required=True, pid=10, templatePid=11, refPid=12, valueType="SELECT",
                       chooseMaxNum=1, values=[{"vid": 20, "name": "马"}, {"vid": 21, "name": "猫"}])
        pattern = dict(self.rule, showCondition=[{"parentRefPid": 12, "parentVids": [21]}])
        self.rules["productAttributeRules"] = [species, pattern]
        self.before["attributes"] = [dict(pid="10", templatePid="11", refPid="12", name="目标物种",
                                          values=[species["values"][0]])]
        self.client.detail.return_value = deepcopy(self.before)
        self.agent._call_llm.return_value = {"patches": [self.attr]}
        review = [dict(pid="10", templatePid="11", refPid="12", name="目标物种", status="conflict",
                       selected=[species["values"][1]], valueType="SELECT", current=[species["values"][0]])]
        app, uid = self.legacy_app(review)
        with self.assertRaises(RequestError):
            app.preflight(uid, {"generation_id": "g", "approved_attribute_pids": ["fake"]})
        # An older pre-upgrade report recorded without the conflict cannot authorize save.
        old_attempt, _ = app.store.claim_preflight(uid, "shop", "g", approved_attribute_pids=[])
        app.store.finish_preflight(uid, "g", old_attempt, dict(status="passed", message="ok", issues=[], patches=[], rounds=1))
        with self.assertRaisesRegex(RequestError, "不一致"):
            app.writeback(uid, dict(generation_id="g", preflight_id=old_attempt))
        self.client._call.assert_not_called()

        # Running preflight automatically applies the conflict correction and repairs the activated child.
        running = app.preflight(uid, {"generation_id": "g"})["preflight"]
        app.repair_pool.submit(lambda: None).result(timeout=4)
        report = app.detail(uid)["preflight"]
        self.assertEqual(report["preflight_id"], running["preflight_id"])
        self.assertEqual(report["approved_attribute_pids"], ["template:11"])
        self.assertEqual(report["status"], "passed", report)
        self.assertTrue(any(p.get("label") == "商品属性 · 图案" for p in report["patches"]))
        self.client._call.assert_not_called()

        send = dict(generation_id="g", preflight_id=report["preflight_id"])
        self.assertEqual(app.writeback(uid, send)["writeback"]["status"], "success")
        self.assertEqual([a["values"][0]["vid"] for a in
                          self.client._call.call_args.args[1]["shopCollectItemInfo"]["attributes"]], [21, 7])

    def test_changed_category_invalidates_even_a_clean_report(self):
        for sku in self.client.detail.return_value["skuMap"].values():
            sku["individuallyPacked"] = 0
        app, uid = self.legacy_app()
        report = self.inspect(app, uid)
        self.assertEqual((report["status"], report["patches"]), ("passed", []))
        self.client.detail.return_value["cid"] = "4"
        with self.assertRaisesRegex(RequestError, "类目已变化"):
            app.writeback(uid, dict(generation_id="g", preflight_id=report["preflight_id"]))
        self.assertEqual(app.detail(uid)["preflight"]["status"], "review")
        self.client._call.assert_not_called()

    def test_disabling_preflight_rejects_old_pages_but_allows_fresh_manual_submission(self):
        for sku in self.client.detail.return_value["skuMap"].values():
            sku["individuallyPacked"] = 0
        app, uid = self.legacy_app()
        report = self.inspect(app, uid)
        app.repair_pool = None
        self.assertIsNone(app.detail(uid)["preflight"])
        for key in (report["preflight_id"], "wrong-id"):
            with self.assertRaisesRegex(RequestError, "预检已关闭") as rejected:
                app.writeback(uid, dict(generation_id="g", preflight_id=key))
            self.assertEqual(rejected.exception.status, 409)
        self.client._call.assert_not_called()
        self.assertEqual(app.writeback(uid, dict(generation_id="g"))["writeback"]["status"], "success")
        self.client._call.assert_called_once()

    def test_new_requirement_invalidates_report_without_sending(self):
        app, uid = self.legacy_app()
        first = self.inspect(app, uid)
        self.rules["productAttributeRules"].append(dict(self.rule, name="认证"))
        body = dict(generation_id="g", preflight_id=first["preflight_id"])
        with self.assertRaisesRegex(RequestError, "认证"):
            app.writeback(uid, body)
        self.assertEqual(app.detail(uid)["preflight"]["status"], "review")
        with self.assertRaisesRegex(RequestError, "尚未通过"):
            app.writeback(uid, body)
        self.client._call.assert_not_called()

    def test_explicit_packaging_skips_llm_and_changed_facts_stop_submission(self):
        self.result["sku_quantities"]["rows"][2]["name"] = "三件非独立包装"
        app, uid = self.legacy_app()
        first = self.inspect(app, uid)
        self.agent._call_llm.assert_not_called()
        self.assertEqual([p["value"] for p in first["patches"]],
                         ["否（非独立包装）", "否（非独立包装）", "是（独立包装）"])
        self.client.detail.return_value["saleAttributes"] = [
            {"name": "款式", "values": [{"skuKey": "2", "name": "每只独立包装"}]}]
        with self.assertRaisesRegex(RequestError, "包装说明"):
            app.writeback(uid, dict(generation_id="g", preflight_id=first["preflight_id"]))
        self.client._call.assert_not_called()

    def test_persistence_errors_do_not_lock_preflight(self):
        from unittest.mock import patch
        app, uid = self.legacy_app()
        self.agent._call_llm.return_value = {"patches": [dict(self.pack, sku_key=";2;", reason=chr(0xd800))]}
        report = self.inspect(app, uid)
        self.assertEqual(report["status"], "passed")
        json.dumps(report, ensure_ascii=False).encode()
        with patch.object(app.store, "finish_preflight", side_effect=OSError("locked")), \
                patch.object(app.store, "start_preflight", side_effect=OSError("locked")), \
                patch("backend.workbench.time.sleep"), self.assertLogs(level="ERROR"):
            app.preflight(uid, {"generation_id": "g"})
            app.repair_pool.submit(lambda: None).result(timeout=4)
        self.assertEqual(app.detail(uid)["preflight"]["status"], "failed")
        self.assertEqual(self.inspect(app, uid)["status"], "passed")

    def test_legacy_parent_identity_restored_before_required_child_checks(self):
        child = dict(self.rule, name="认证", pid=8, templatePid=9, refPid=10,
                     showCondition=[{"parentRefPid": 6, "parentVids": [7]}])
        self.rules["productAttributeRules"] = [self.rule, child]
        self.agent._call_llm.return_value = {"patches": [self.attr]}
        for existing in ([], [{"vid": 7, "name": "花朵"}]):
            legacy = [{"pid": 4, "name": "图案", "values": existing}]
            self.client.detail.return_value["attributes"] = deepcopy(legacy)
            report = self.check()
            self.assertEqual(report["status"], "review")
            self.assertIn("认证", str(report["issues"]))
            self.assertEqual(self.client.detail.return_value["attributes"], legacy)
        self.rules["productAttributeRules"].append(dict(self.rule, templatePid=15))
        self.assertIn("无法对应", self.check()["message"])

    def test_explicit_packaging_negations_and_conflict(self):
        from backend.writeback_repair import packaging_fact
        for name, value in (("不是每件独立包装", 0), ("独立小袋包装", 1), ("无独立包装", 0),
                            ("每个单独包装", 1), ("共用包装", 0), ("OPP 袋", None)):
            self.result["sku_quantities"]["rows"][0]["name"] = name
            self.assertEqual(packaging_fact(";0;", self.before, self.result), value, name)
        self.result["sku_quantities"]["rows"][0]["name"] = "裸装 每件独立包装"
        self.assertEqual(self.check()["status"], "review")
        self.agent._call_llm.assert_not_called()

    def test_oversized_custom_sale_value_trimmed_in_preflight_and_writeback(self):
        for sku in self.before["skuMap"].values():
            sku["individuallyPacked"] = 0
        long_name = "银河探险家【大号】-50cm*10cm-适合20斤内【多猫家庭必备 耐抓耐磨四季通用】"
        short_name = "银河探险家【小号】-38cm*8cm-适合8斤内【经济款 耐抓耐磨四季通用】"
        self.before["saleAttributes"] = [{
            "parentSpecId": 1001, "name": "颜色",
            "values": [
                {"vid": 0, "skuKey": "0", "name": long_name},
                {"vid": 0, "skuKey": "1", "name": short_name},
                {"vid": 0, "skuKey": "2", "name": "经典款"},
                {"vid": 0, "skuKey": "3", "name": "加厚款"},
            ],
        }]
        self.client.detail.return_value = deepcopy(self.before)
        app, uid = self.legacy_app()
        report = self.inspect(app, uid)
        self.assertEqual(report["status"], "passed", report)
        self.agent._call_llm.assert_not_called()
        self.assertEqual(len(report["patches"]), 1)
        patch = report["patches"][0]
        self.assertEqual(patch["kind"], "sale_value")
        self.assertEqual(patch["source"], "rule")
        self.assertLessEqual(len(patch["value"]), 40)
        self.assertEqual(patch["value"], "银河探险家【大号】-50cm*10cm-适合20斤内【多猫家庭必备】")

        # Writeback applies the trimmed custom name while keeping skuKey and sibling names unchanged.
        self.assertEqual(app.writeback(uid, dict(generation_id="g", preflight_id=report["preflight_id"]))["writeback"]["status"], "success")
        sent = self.client._call.call_args.args[1]["shopCollectItemInfo"]
        values = sent["saleAttributes"][0]["values"]
        self.assertEqual(values[0]["skuKey"], "0")
        self.assertEqual(values[0]["name"], patch["value"])
        self.assertEqual(values[1]["name"], short_name)
        self.assertEqual(set(sent["skuMap"]), set(self.before["skuMap"]))

    def test_oversized_sale_values_avoid_sibling_collisions_and_respect_manual_edits(self):
        for sku in self.before["skuMap"].values():
            sku["individuallyPacked"] = 0
        prefix = "超长款式名称" * 7  # 42 chars
        self.before["saleAttributes"] = [{
            "parentSpecId": 1001, "name": "颜色",
            "values": [
                {"vid": 0, "skuKey": "0", "name": prefix + "A款"},
                {"vid": 0, "skuKey": "1", "name": prefix + "B款"},
                {"vid": 999, "skuKey": "2", "name": prefix + "官方枚举不改动"},
                {"vid": 0, "skuKey": "3", "name": "普通款"},
            ],
        }]
        self.client.detail.return_value = deepcopy(self.before)
        # LLM cannot forge a trim_sale_value patch.
        forged = dict(op="trim_sale_value", axis_index=0, sku_key="0", value="伪造")
        self.assertIsNone(validate_patch(forged, self.before, source="ai"))

        app, uid = self.legacy_app()
        report = self.inspect(app, uid)
        self.assertEqual(report["status"], "passed", report)
        self.assertEqual(len(report["patches"]), 2)
        trimmed_names = [p["value"] for p in report["patches"]]
        self.assertEqual(len(set(trimmed_names)), 2)
        self.assertTrue(all(1 <= len(n) <= 40 for n in trimmed_names))

        # If seller changed the oversized option to a different >40 string, writeback stops and asks to recheck.
        self.client.detail.return_value["saleAttributes"][0]["values"][0]["name"] = prefix + "C款修改后"
        with self.assertRaisesRegex(RequestError, "重新预检"):
            app.writeback(uid, dict(generation_id="g", preflight_id=report["preflight_id"]))
        self.client._call.assert_not_called()

        # If seller manually shortened option 0 to <= 40 chars, obsolete repair is ignored and seller edit wins.
        self.client.detail.return_value["saleAttributes"][0]["values"][0]["name"] = "手动精简款"
        self.client.detail.return_value["saleAttributes"][0]["values"][1]["name"] = prefix + "B款"
        report2 = self.inspect(app, uid)
        self.assertEqual(len(report2["patches"]), 1)
        self.client.detail.return_value["saleAttributes"][0]["values"][1]["name"] = "手动精简B"
        self.assertEqual(app.writeback(uid, dict(generation_id="g", preflight_id=report2["preflight_id"]))["writeback"]["status"], "success")
        sent_values = self.client._call.call_args.args[1]["shopCollectItemInfo"]["saleAttributes"][0]["values"]
        self.assertEqual(sent_values[0]["name"], "手动精简款")
        self.assertEqual(sent_values[1]["name"], "手动精简B")
        self.assertEqual(sent_values[2]["name"], prefix + "官方枚举不改动")

    def test_oversized_sale_value_syncs_existing_size_chart_names(self):
        for sku in self.before["skuMap"].values():
            sku["individuallyPacked"] = 0
        long_size = "超大号加宽加厚耐磨不掉屑猫抓板猫窝一体圆形适用20斤以内多猫家庭通用款"
        self.before["saleAttributes"] = [{
            "parentSpecId": 3001, "name": "尺码",
            "values": [{"vid": 0, "skuKey": str(i), "name": long_size if i == 0 else f"尺码{i}"} for i in range(4)],
        }]
        self.before["sizeCharts"] = [{
            "sizeTemplateId": "100", "sizeTemplateSource": "erp",
            "sizeItems": [{"sizeName": long_size, "elementValueList": []}],
        }]
        self.client.detail.return_value = deepcopy(self.before)
        app, uid = self.legacy_app()
        report = self.inspect(app, uid)
        self.assertEqual(report["status"], "passed", report)
        self.assertEqual(app.writeback(uid, dict(generation_id="g", preflight_id=report["preflight_id"]))["writeback"]["status"], "success")
        sent = self.client._call.call_args.args[1]["shopCollectItemInfo"]
        trimmed = sent["saleAttributes"][0]["values"][0]["name"]
        self.assertLessEqual(len(trimmed), 40)
        self.assertEqual(sent["sizeCharts"][0]["sizeItems"][0]["sizeName"], trimmed)
