import tempfile
import time
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

from backend.coze import Coze
from backend.miaoshou import (CATEGORY_TREE, DETAIL, LIST, RULES, SAVE, SIZE_TEMPLATES, SIZE_TEMPLATE_DETAIL,
                              Miaoshou, MiaoshouError, MiaoshouWriteUncertain)
from backend.storage import Store
from backend.workbench import RequestError, Workbench


class ChartRepairWritebackTests(unittest.TestCase):
    """Exercise the real save preparation, including both reads around asynchronous model work."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "store.sqlite3")
        settings = patch.dict("os.environ", {"MIAOSHOU_APP_KEY": "unit", "MIAOSHOU_APP_SECRET": "test",
                                             "MIAOSHOU_ESTIMATE_NET_WEIGHT": "1"})
        settings.start()
        self.addCleanup(settings.stop)
        self.sizes = ["S", "M", "L", "XL"]
        self.before = {
            "shopId": "1", "detailId": "2", "cid": "3", "title": "可拆洗狗沙发", "editModel": "shop",
            "imgUrls": [f"https://product.example/{i}.jpg" for i in range(5)],
            "saleAttributes": [{"name": "尺码", "values": [{"skuKey": s, "name": s} for s in self.sizes]}],
            "skuMap": {f";{color};{size};": {"weight": 1200, "stock": 3}
                       for size in self.sizes for color in ("red", "blue", "green", "orange")},
        }
        self.before["skuMap"][";red;S;"]["netWeight"] = 580
        self.current = deepcopy(self.before)
        self.raw = {"source_meta": {"detail_id": "2", "shop_id": "1"},
                    "titles": {"en_title": "Dog sofa"},
                    "size_chart": {"status": "已生成尺码表", "required": True, "generation_complete": True,
                                   "ready_for_writeback": False, "size_rows": [
                                       {"size": size, "scope": "商品", "cells": [
                                           {"field": "长", "mm": 450 + i * 50, "basis": "reported",
                                            "reason": "货源尺码说明"}]} for i, size in enumerate(self.sizes)]}}
        self.catalog = Miaoshou()
        self.catalog._call = Mock(side_effect=self.remote)
        self.model = Mock(spec=Coze)
        self.model.estimate_size_cells.side_effect = self.estimate
        self.during_estimate = None
        self.save_error = None
        self.saved = []
        self.templates = [{"sizeTemplateId": "5", "sizeTemplateSource": "erp", "name": "狗沙发"}]
        self.store.synchronize(self.catalog.scope(), [{"shop_id": "1", "shop_name": "店铺", "draft_id": "2", "title": "狗沙发"}])
        self.app = Workbench(self.store, self.catalog, self.model, "live")
        self.addCleanup(self.app.pool.shutdown)
        self.uid = self.store.listing(self.app.scope)[0][0]["id"]
        self.store.claim(self.uid, self.app.scope, "legacy")
        self.store.received(self.uid, "legacy", self.raw, self.before, "1", "2")
        self.store.update(self.uid, "legacy", job=None, status="pending", action="review")
        prior = self.app.detail(self.uid)
        self.body = {"generation_id": prior["generation_id"]}

    def remote(self, endpoint, data):
        if endpoint == LIST:
            return {"total": 1, "items": [{"collectBoxDetailId": 2, "collectBoxDetailShopList": [{"shopId": 1}]}]}
        if endpoint == DETAIL:
            return {"claimToShopIds": [1], "shopCollectItemInfo": deepcopy(self.current)}
        if endpoint == RULES:
            return {"requiredSizeChart": True, "requiredSizeTemplate": True}
        if endpoint == CATEGORY_TREE:
            return {"cateTree": {"3": {"cid": "3", "nameChinese": "狗沙发"}}}
        if endpoint == SIZE_TEMPLATES:
            return {"classType": 0, "minSizeChartNum": 1, "sizeTemplateList": deepcopy(self.templates)}
        if endpoint == SIZE_TEMPLATE_DETAIL:
            return {"sizeTemplateId": "5", "groupId": 1, "sizeSpecMeta": {"elementList": [
                {"id": 4, "name": "长", "unit": "cm", "necessary": True},
                {"id": 9, "name": "净重", "unit": "g", "necessary": True}], "groupList": [{"id": 1, "name": "尺码"}]},
                    "sizeCharts": {"elementIds": [4, 9], "elementIdAndIsRangeMap": {"4": False, "9": False}}}
        self.assertEqual(endpoint, SAVE)
        self.saved.append(deepcopy(data["shopCollectItemInfo"]))
        if self.save_error:
            raise self.save_error

    def estimate(self, context):
        if self.during_estimate:
            self.during_estimate()
        self.assertEqual([(item["size"], item["field"]) for item in context["missing"]],
                         [("M", "净重"), ("L", "净重"), ("XL", "净重")])
        return {"cells": [{"id": item["id"], "g": 600 + i * 100, "reason": "按商品尺寸及内衬结构推断"}
                          for i, item in enumerate(context["missing"])]}

    def assert_gaps(self, expected, *, check=False, restart=False):
        if restart:
            self.app.pool.shutdown()
            self.app = Workbench(Store(self.store.path), self.catalog, self.model, "live")
            self.addCleanup(self.app.pool.shutdown)
        if check:
            self.app.recheck_templates()
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            page = self.app.listing()
            audit = page["template_audit"]
            if audit["status"] != "running" and page["items"][0]["job_status"] != "running":
                break
            time.sleep(.01)
        else:
            self.fail("Template check or generation did not finish")
        self.assertEqual(audit["status"], "done")
        self.assertEqual((audit["product_count"], audit["pending_count"], audit["issues"]), (1, 0, []))
        self.assertEqual([item["cid"] for item in audit["items"]], expected)

    def test_agent_previews_legacy_chart_and_saves_the_same_estimate(self):
        from backend.writeback_repair import WritebackRepairAgent
        app = Workbench(self.store, self.catalog, self.model, "live", repair_agent=WritebackRepairAgent())
        self.addCleanup(app.pool.shutdown)
        self.addCleanup(app.repair_pool.shutdown)
        app.preflight(self.uid, self.body)
        app.repair_pool.shutdown(wait=True)
        detail = app.detail(self.uid)
        self.assertEqual(detail["preflight"]["status"], "passed", detail["preflight"])
        self.assertTrue(detail["result"]["size_chart"]["ready_for_writeback"])
        self.assertEqual(detail["raw_result"], self.raw)
        self.assertEqual(self.saved, [])
        app.writeback(self.uid, {**self.body, "preflight_id": detail["preflight_id"]})
        self.model.estimate_size_cells.assert_called_once()
        self.assertEqual(len(self.saved), 1)

    def test_generation_observes_deleted_template_and_persists_gap_before_dispatch(self):
        self.assert_gaps([], check=True)
        self.templates = []
        template = self.catalog._workflow_size_template("3", self.before, required_template=True)
        self.assertEqual(template["status"], "unavailable")
        self.assertTrue(template.get("catalogEmpty"))
        before = self.app.detail(self.uid)
        with self.assertRaises(RequestError) as caught:
            self.app.rerun(self.uid, {"last_run_at": before["last_run_at"]})
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "size_template_missing"))
        self.assertEqual(caught.exception.template["cid"], "3")
        self.assertEqual(self.app.detail(self.uid), before)
        self.assert_gaps(["3"])
        self.model.generate.assert_not_called()
        self.catalog._call.reset_mock()
        self.assert_gaps(["3"], restart=True)
        self.catalog._call.assert_not_called()

    def test_malformed_catalog_is_not_evidence_of_deletion(self):
        self.assert_gaps([], check=True)
        self.templates = None
        template = self.catalog._workflow_size_template("3", self.before, required_template=True)
        self.assertFalse(template.get("catalogEmpty"))
        before = self.app.detail(self.uid)
        with self.assertRaises(RequestError) as caught:
            self.app.rerun(self.uid, {"last_run_at": before["last_run_at"]})
        self.assertNotIn(caught.exception.code, ("size_template_missing", "size_template_choice"))
        self.assertEqual(self.app.detail(self.uid), before)
        self.assert_gaps([])
        self.model.generate.assert_not_called()
        self.catalog._call.reset_mock()
        self.assert_gaps([], restart=True)
        self.catalog._call.assert_not_called()

    def cache_gap_then_create_template(self):
        with patch.object(self, "templates", []):
            self.assert_gaps(["3"], check=True)

    def test_successful_writeback_fills_cached_gap_and_incremental_check_makes_no_calls(self):
        self.cache_gap_then_create_template()
        # This new template needs no repair. Its ID is only available from the
        # verified template actually used for submission, not the legacy AI output.
        def length_only(endpoint, data):
            response = self.remote(endpoint, data)
            if endpoint == SIZE_TEMPLATE_DETAIL:
                response["sizeSpecMeta"]["elementList"] = response["sizeSpecMeta"]["elementList"][:1]
                response["sizeCharts"] = {"elementIds": [4], "elementIdAndIsRangeMap": {"4": False}}
            return response

        self.catalog._call.side_effect = length_only
        self.assertEqual(self.app.writeback(self.uid, self.body)["writeback"]["status"], "success")
        self.model.estimate_size_cells.assert_not_called()
        self.assertNotIn("sizeTemplateId", self.app.detail(self.uid)["raw_result"]["size_chart"])
        self.assertEqual(len(self.saved), 1)
        self.catalog._call.reset_mock()
        self.assert_gaps([])
        self.assert_gaps([], restart=True)
        self.assert_gaps([], check=True)
        self.catalog._call.assert_not_called()

    def test_writeback_observes_deleted_template_and_does_not_save(self):
        self.assert_gaps([], check=True)
        self.templates = []
        with self.assertRaises(RequestError) as caught:
            self.app.writeback(self.uid, self.body)
        self.assertEqual(caught.exception.writeback["status"], "failed")
        self.assertEqual(self.saved, [])
        self.assert_gaps(["3"])
        self.assert_gaps(["3"], restart=True)

    def test_legacy_missing_values_are_repaired_and_saved_once_on_the_same_click(self):
        receipt = self.app.writeback(self.uid, self.body)["writeback"]
        self.assertEqual(receipt["status"], "success")
        self.assertIn("4 行", receipt["message"])
        self.assertEqual(len(self.saved), 1)
        payload = self.saved[0]
        self.assertEqual(len(payload["skuMap"]), 16)
        submitted = {row["sizeName"]: {c["elementId"]: c["elementValue"] for c in row["elementValueList"]}
                     for row in payload["sizeCharts"][0]["sizeItems"]}
        self.assertEqual(submitted, {s: {4: str(45 + i * 5), 9: weight}
                                     for i, (s, weight) in enumerate(zip(self.sizes, ["580", "600", "700", "800"]))})
        detail = self.app.detail(self.uid)
        self.assertEqual(detail["raw_result"]["size_chart_before_repair"], self.raw["size_chart"])
        self.assertEqual(detail["raw_result"]["titles"], self.raw["titles"])
        preview = detail["result"]["size_chart"]
        self.assertTrue(preview["ready_for_writeback"])
        net = {row["size"]: next(c for c in row["cells"] if c["field"] == "净重") for row in preview["size_rows"]}
        self.assertEqual(net["S"]["basis"], "reported")
        self.assertEqual(net["M"]["basis"], "estimated")
        self.assertEqual(net["M"]["reason"], "按商品尺寸及内衬结构推断")
        self.assertEqual(self.app.writeback(self.uid, self.body)["writeback"], receipt)
        self.assertEqual(len(self.saved), 1)
        self.model.estimate_size_cells.assert_called_once()
        self.model.generate.assert_not_called()

    def assert_submission_error(self, expected_state, message, saves):
        with self.assertRaisesRegex(RequestError, message) as caught:
            self.app.writeback(self.uid, self.body)
        self.assertEqual(caught.exception.writeback["status"], expected_state)
        self.assertEqual(self.app.detail(self.uid)["writeback"], caught.exception.writeback)
        self.assertEqual(len(self.saved), saves)
        self.model.estimate_size_cells.assert_called_once()
        self.model.generate.assert_not_called()

    def test_stock_changed_during_estimation_does_not_block_save(self):
        self.during_estimate = lambda: self.current["skuMap"][";red;S;"].update(stock=4)
        receipt = self.app.writeback(self.uid, self.body)["writeback"]
        self.assertEqual(receipt["status"], "success")
        self.assertEqual(len(self.saved), 1)

    def test_repeated_invalid_estimates_exhaust_repair_without_saving_the_draft(self):
        def use_gross(context):
            return {"cells": [{"id": item["id"], "g": 1200, "reason": "等于毛重的估算"}
                              for item in context["missing"]]}
        self.model.estimate_size_cells.side_effect = use_gross
        with self.assertRaises(RequestError) as caught:
            self.app.writeback(self.uid, self.body)
        self.assertEqual(caught.exception.writeback["status"], "failed")
        calls = self.model.estimate_size_cells.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(calls[1].args[0]["previous_errors"]), 3)
        self.assertEqual(self.saved, [])
        self.assertEqual(self.app.detail(self.uid)["raw_result"], self.raw)

    def test_sale_size_changed_during_estimation_blocks_the_first_save(self):
        self.during_estimate = lambda: self.current["saleAttributes"][0]["values"][0].update(name="XS")
        self.assert_submission_error("failed", "尺码|规格", 0)

    def test_remote_business_rejection_is_reported_without_resubmitting(self):
        self.cache_gap_then_create_template()
        self.save_error = MiaoshouError("妙手拒绝回传：SKU 不可保存")
        self.assert_submission_error("failed", "SKU 不可保存", 1)
        self.assert_gaps(["3"])
        self.assert_gaps(["3"], restart=True)

    def test_uncertain_response_stays_unknown_without_resubmitting(self):
        self.cache_gap_then_create_template()
        self.save_error = MiaoshouWriteUncertain("与妙手连接中断，未取得保存回执")
        self.assert_submission_error("unknown", "未取得保存回执", 1)
        self.assert_gaps(["3"])
        self.assert_gaps(["3"], restart=True)
