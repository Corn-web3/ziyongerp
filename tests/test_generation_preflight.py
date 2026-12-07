import tempfile
import threading
import time
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

from backend.coze import Coze, CozeError
from backend.miaoshou import (CATEGORY_TREE, DETAIL, LIST, RULES, SAVE, SIZE_TEMPLATE_DETAIL, SIZE_TEMPLATES,
                              Miaoshou, MiaoshouError)
from backend.storage import Store
from backend.workbench import RequestError, Workbench


class GenerationPreflightTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        settings = patch.dict("os.environ", {"MIAOSHOU_APP_KEY": "unit", "MIAOSHOU_APP_SECRET": "test",
                                             "COZE_COOLDOWN_SECONDS": "0"})
        settings.start()
        self.addCleanup(settings.stop)
        self.draft = {
            "shopId": "1", "detailId": "2", "cid": "3", "title": "可拆洗宠物窝", "editModel": "shop",
            "saleAttributes": [{"name": "尺码", "values": [{"skuKey": "S", "name": "S"}]}],
            "skuMap": {";S;": {"weight": 900, "stock": 3}},
        }
        self.templates = []
        self.fields = {"5": "长", "6": "宽"}
        self.draft_ids = ["2"]
        self.length = {"sizeTemplateId": "5", "sizeTemplateSource": "erp", "name": "甲款"}
        self.catalog = Miaoshou()
        self.catalog._call = Mock(side_effect=self.remote)
        self.model = Mock(spec=Coze, ready=True)
        self.model.generate.return_value = {
            "source_meta": {"detail_id": "2", "shop_id": "1"}, "titles": {"en_title": "Pet bed"},
            "size_chart": {"status": "已生成尺码表", "required": True, "generation_complete": True,
                           "size_rows": [{"size": "S", "scope": "商品", "cells": [
                               {"field": "长", "mm": 450, "basis": "reported", "reason": "货源标注"}]}]},
        }
        self.store = Store(Path(tmp.name) / "work.sqlite3")
        self.store.synchronize(self.catalog.scope(), [
            {"shop_id": "1", "shop_name": "店铺", "draft_id": "2", "title": self.draft["title"]}])
        self.app = Workbench(self.store, self.catalog, self.model, "live")
        self.addCleanup(self.app.pool.shutdown)
        self.uid = self.store.listing(self.app.scope)[0][0]["id"]

    def remote(self, endpoint, data):
        if endpoint == LIST:
            return {"total": len(self.draft_ids), "items": [
                {"collectBoxDetailId": int(d), "collectBoxDetailShopList": [{"shopId": 1}]} for d in self.draft_ids]}
        if endpoint == DETAIL:
            return {"claimToShopIds": [1], "shopCollectItemInfo": dict(deepcopy(self.draft), detailId=str(data["detailId"]))}
        if endpoint == RULES:
            return {"requiredSizeChart": True, "requiredSizeTemplate": True}
        if endpoint == CATEGORY_TREE:
            return {"cateTree": {"1": {"cid": "1", "nameChinese": "宠物用品", "children": {
                "3": {"cid": "3", "nameChinese": "宠物窝"}}}}}
        if endpoint == SIZE_TEMPLATES:
            if isinstance(self.templates, Exception):
                raise self.templates
            return {"classType": 0, "minSizeChartNum": 1, "sizeTemplateList": deepcopy(self.templates)}
        if endpoint == SIZE_TEMPLATE_DETAIL:
            tid = str(data["sizeTemplateId"])
            field = self.fields[tid]
            return {"sizeTemplateId": tid, "sizeSpecMeta": {"groupList": [], "elementList": [
                {"id": 4, "name": field, "unit": "cm", "necessary": True}]},
                    "sizeCharts": {"elementIds": [4], "elementIdAndIsRangeMap": {"4": False}}}
        if endpoint == SAVE:
            return {}
        self.fail(f"Unexpected API call: {endpoint}")

    def calls_to(self, endpoint):
        return [c.args[1] for c in self.catalog._call.call_args_list if c.args[0] == endpoint]

    def blocked(self, start, uid=None):
        uid = uid or self.uid
        before = self.store.get(uid, self.app.scope)
        with patch.object(self.store, "claim", wraps=self.store.claim) as claim, \
                patch.object(self.store, "resolve", wraps=self.store.resolve) as resolve:
            with self.assertRaises(RequestError) as caught:
                start()
            claim.assert_not_called()
            resolve.assert_not_called()
        self.assertEqual(self.store.get(uid, self.app.scope), before)
        self.assertEqual(self.model.method_calls, [])
        return caught.exception

    def wait_for_job(self, uid):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            detail = self.app.detail(uid)
            if detail["job_status"] != "running":
                return detail
            time.sleep(.01)
        self.fail("Generation did not finish")

    def generate(self, *args):
        self.catalog._call.reset_mock()
        self.app.run(self.uid, *args)
        detail = self.wait_for_job(self.uid)
        self.assertEqual(detail["status"], "completed", detail["error"])
        self.assertEqual(detail["raw_result"], self.model.generate.return_value)
        self.model.generate.assert_called_once()
        selected = self.model.generate.call_args.args[0]["rules"]["sizeChartTemplate"]
        self.assertEqual((selected["status"], selected["sizeTemplateId"]), ("selected", "5"))
        self.assertEqual(self.calls_to(RULES), [{"cid": 3, "shopIds": [1]}])
        self.assertEqual(self.calls_to(SIZE_TEMPLATES), [{"cid": 3, "isRsync": 0}])
        self.assertEqual(self.calls_to(SIZE_TEMPLATE_DETAIL),
                         [{"cid": 3, "sizeTemplateId": 5, "sizeTemplateSource": "erp"}])
        self.assertEqual(self.calls_to(CATEGORY_TREE), [])
        return detail

    def test_refresh_and_restart_do_not_check_templates_or_read_old_audit_data(self):
        with self.store.transaction() as db:
            db.execute("CREATE TABLE template_indexes (scope TEXT PRIMARY KEY, data_json TEXT NOT NULL)")
            db.execute("INSERT INTO template_indexes VALUES (?,?)", (self.app.scope, "unused legacy data"))
        store = Store(self.store.path)
        with patch.object(store, "listing", wraps=store.listing) as listing:
            restarted = Workbench(store, self.catalog, self.model, "live")
            listing.assert_not_called()
        self.addCleanup(restarted.pool.shutdown)
        self.assertNotIn("template_audit", restarted.listing())
        self.catalog._call.assert_not_called()
        restarted.sync()
        restarted.pool.shutdown(wait=True)
        page = restarted.listing()
        self.assertFalse(page["sync_error"])
        self.assertEqual([p["id"] for p in page["items"]], [self.uid])
        self.assertNotIn("template_audit", page)
        self.assertEqual([c.args[0] for c in self.catalog._call.call_args_list], [LIST])
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT data_json FROM template_indexes").fetchone()[0], "unused legacy data")

    @patch("backend.workbench.open_template_editor")
    def test_first_run_stops_before_claim_then_uses_new_template_without_duplicate_reads(self, editor):
        error = self.blocked(lambda: self.app.run(self.uid))
        self.assertEqual((error.status, error.code), (409, "size_template_missing"))
        self.assertEqual(error.template["cid"], "3")
        self.assertEqual(error.template["category_name"], "宠物窝")
        self.assertEqual(error.template["category_path"], "宠物用品 > 宠物窝")
        self.assertEqual(self.calls_to(CATEGORY_TREE), [{}])
        self.assertEqual(self.calls_to(SIZE_TEMPLATES), [{"cid": 3, "isRsync": 0}])
        self.assertEqual(self.calls_to(SIZE_TEMPLATE_DETAIL), [])
        self.assertEqual(self.calls_to(LIST), [])
        self.assertNotIn("template_audit", self.app.listing())
        self.templates = [self.length]
        self.generate()
        self.catalog._call.reset_mock()
        with self.assertRaises(RequestError):
            self.app.open_editor({"cid": "3"})
        editor.assert_not_called()
        self.catalog._call.assert_not_called()

    def test_rerun_and_review_regeneration_preserve_previous_result_and_timestamp(self):
        self.templates = [self.length]
        previous = self.generate()
        self.assertIn("regenerate", previous["recovery_options"])
        self.model.reset_mock()
        self.templates = []
        for action in (lambda: self.app.rerun(self.uid, {"last_run_at": previous["last_run_at"]}),
                       lambda: self.app.resolve(self.uid, {"resolution": "regenerate"})):
            error = self.blocked(action)
            self.assertEqual((error.status, error.code), (409, "size_template_missing"))
            self.assertEqual(self.app.detail(self.uid), previous)

    def test_ambiguous_templates_require_a_choice_and_honor_it_on_retry(self):
        self.templates = [self.length, {"sizeTemplateId": "6", "sizeTemplateSource": "api", "name": "乙款"}]
        error = self.blocked(lambda: self.app.run(self.uid))
        self.assertEqual((error.status, error.code), (409, "size_template_choice"))
        self.assertEqual(error.template["cid"], "3")
        self.assertCountEqual(error.template["choices"], self.templates)
        self.generate({"template_choice": {"cid": "3", "sizeTemplateId": "5", "sizeTemplateSource": "erp"}})

    def test_deleted_choice_never_falls_back_to_a_different_available_template(self):
        self.templates = [self.length]
        choice = {"cid": "3", "sizeTemplateId": "6", "sizeTemplateSource": "api"}
        error = self.blocked(lambda: self.app.run(self.uid, {"template_choice": choice}))
        self.assertEqual(error.status, 409)
        self.assertNotEqual(error.code, "size_template_missing")
        self.assertEqual(self.calls_to(SIZE_TEMPLATE_DETAIL), [])

    def generate_with_manual_choice(self):
        # Both templates accept the model's length column, but measure different things.
        self.fields["6"] = "长"
        self.templates = [dict(self.length, name="内尺寸"), dict(self.length, sizeTemplateId="6", name="外尺寸")]
        self.draft["imgUrls"] = [f"https://product.example/{i}.jpg" for i in range(5)]
        error = self.blocked(lambda: self.app.run(self.uid))
        self.assertEqual(error.code, "size_template_choice")
        choice = {"cid": "3", "sizeTemplateId": "5", "sizeTemplateSource": "erp"}
        detail = self.generate({"template_choice": choice})
        self.assertNotIn("sizeTemplateId", detail["raw_result"]["size_chart"])
        return detail

    def test_manual_choice_survives_other_draft_preference_failed_rerun_and_restart(self):
        self.draft_ids.append("4")
        self.store.synchronize(self.app.scope, self.catalog.list_products())
        other_uid = self.store.listing(self.app.scope)[0][1]["id"]
        original = self.generate_with_manual_choice()
        other_choice = {"cid": "3", "sizeTemplateId": "6", "sizeTemplateSource": "erp"}
        self.model.generate.return_value = dict(self.model.generate.return_value,
                                                source_meta={"shop_id": "1", "detail_id": "4"})
        self.app.run(other_uid, {"template_choice": other_choice})
        other = self.wait_for_job(other_uid)
        self.app.writeback(other_uid, {"generation_id": other["generation_id"]})
        self.assertEqual(self.store.preferred_size_template(self.app.scope, "1", "3")["sizeTemplateId"], "6")

        # This replaces the current job's input, but must not change the previous successful result.
        self.model.generate.side_effect = CozeError("额度不足")
        self.app.rerun(self.uid, {"last_run_at": original["last_run_at"], "template_choice": other_choice})
        self.assertIn("额度不足", self.wait_for_job(self.uid)["error"])
        self.app.pool.shutdown()
        self.app = Workbench(Store(self.store.path), self.catalog, self.model, "live")
        self.addCleanup(self.app.pool.shutdown)
        self.app.writeback(self.uid, {"generation_id": original["generation_id"]})
        self.assertEqual([(body["detailId"], body["shopCollectItemInfo"]["sizeCharts"][0]["sizeTemplateId"])
                          for body in self.calls_to(SAVE)], [(4, "6"), (2, "5")])
        self.assertEqual(self.app.detail(self.uid)["raw_result"], original["raw_result"])

    def test_manual_choice_deleted_after_generation_stops_writeback(self):
        detail = self.generate_with_manual_choice()
        self.templates = self.templates[1:]
        self.catalog._call.reset_mock()
        with self.assertRaises(RequestError) as caught:
            self.app.writeback(self.uid, {"generation_id": detail["generation_id"]})
        self.assertEqual(caught.exception.writeback["status"], "failed")
        self.assertEqual(self.calls_to(SAVE), [])
        self.assertEqual(self.calls_to(SIZE_TEMPLATE_DETAIL), [])

    def test_both_writeback_passes_use_the_choice_when_a_new_required_column_needs_repair(self):
        detail = self.generate_with_manual_choice()
        self.model.estimate_size_cells.return_value = {"cells": [{"id": "c1", "mm": 350, "reason": "按比例估算宽度"}]}

        def updated_template(endpoint, data):
            response = self.remote(endpoint, data)
            if endpoint == SIZE_TEMPLATE_DETAIL:
                response["sizeSpecMeta"]["elementList"].append({"id": 9, "name": "宽", "unit": "cm", "necessary": True})
                response["sizeCharts"] = {"elementIds": [4, 9], "elementIdAndIsRangeMap": {"4": False, "9": False}}
            return response

        self.catalog._call.reset_mock()
        self.catalog._call.side_effect = updated_template
        self.app.writeback(self.uid, {"generation_id": detail["generation_id"]})
        self.model.estimate_size_cells.assert_called_once()
        self.assertEqual([item["sizeTemplateId"] for item in self.calls_to(SIZE_TEMPLATE_DETAIL)], [5, 5])
        self.assertEqual(len(self.calls_to(SAVE)), 1)
        chart = self.calls_to(SAVE)[0]["shopCollectItemInfo"]["sizeCharts"][0]
        self.assertEqual(chart["sizeTemplateId"], "5")
        self.assertIn({"elementId": 9, "elementValue": "35"}, chart["sizeItems"][0]["elementValueList"])

    @patch("backend.workbench.open_template_editor")
    def test_template_transport_failure_is_not_reported_as_an_empty_catalog(self, editor):
        self.templates = MiaoshouError("连接失败")
        error = self.blocked(lambda: self.app.run(self.uid))
        self.assertNotIn(error.code, ("size_template_missing", "size_template_choice"))
        with self.assertRaises(RequestError):
            self.app.open_editor({"cid": "3"})
        editor.assert_not_called()

    def test_gap_opens_only_the_current_category_and_reuses_tree(self):
        tree = self.remote(CATEGORY_TREE, {})["cateTree"]
        tree["1"]["children"]["8"] = {"cid": "8", "nameChinese": "宠物垫"}
        self.catalog._call.side_effect = lambda endpoint, body: (
            {"cateTree": tree} if endpoint == CATEGORY_TREE else self.remote(endpoint, body))
        with patch("backend.workbench.open_template_editor") as editor:
            for cid, name in (("3", "宠物窝"), ("8", "宠物垫")):
                self.draft["cid"] = cid
                error = self.blocked(lambda: self.app.run(self.uid))
                self.assertEqual(error.code, "size_template_missing")
                with self.assertRaises(RequestError):
                    self.app.open_editor({"cid": "3" if cid == "8" else "8"})
                editor.assert_not_called()
                self.app.open_editor({"cid": cid})
                editor.assert_called_once_with("宠物用品 > " + name)
                editor.reset_mock()
        self.assertEqual(self.calls_to(CATEGORY_TREE), [{}])
        self.assertEqual(self.calls_to(SAVE), [])

    @patch("backend.workbench.open_template_editor")
    def test_editor_requires_live_gap_and_rejects_removed_drafts(self, editor):
        with self.assertRaises(RequestError):
            self.app.open_editor({"cid": "3"})
        self.blocked(lambda: self.app.run(self.uid))
        for invalid in ({}, {"cid": "2"}, {"cid": "3", "url": "https://example.org"}, {"cid": 3}):
            with self.assertRaises(RequestError):
                self.app.open_editor(invalid)
        editor.assert_not_called()
        editor.side_effect = OSError("sensitive local details")
        with self.assertRaises(RequestError) as failure:
            self.app.open_editor({"cid": "3"})
        self.assertEqual(failure.exception.status, 502)
        self.assertEqual(failure.exception.code, "template_editor_unavailable")
        self.assertNotIn("sensitive", str(failure.exception))
        editor.reset_mock()
        self.draft_ids.clear()
        self.app.sync()
        self.app.pool.shutdown(wait=True)
        self.assertEqual(self.app.listing()["items"], [])
        with self.assertRaises(RequestError) as stale:
            self.app.open_editor({"cid": "3"})
        self.assertEqual(stale.exception.status, 409)
        editor.assert_not_called()

    @patch("backend.workbench.open_template_editor")
    def test_editor_uses_resolved_path_after_an_earlier_lookup_failed_for_the_same_category(self, editor):
        self.draft_ids.append("4")
        self.store.synchronize(self.app.scope, self.catalog.list_products())
        other_uid = self.store.listing(self.app.scope)[0][1]["id"]
        tree = self.remote(CATEGORY_TREE, {})["cateTree"]
        with patch.object(self.catalog, "category_tree", side_effect=[MiaoshouError("连接失败"), tree]):
            first = self.blocked(lambda: self.app.run(self.uid))
            second = self.blocked(lambda: self.app.run(other_uid), other_uid)
        self.assertEqual(first.template["category_path"], "")
        self.assertEqual(second.template["category_path"], "宠物用品 > 宠物窝")
        self.app.open_editor({"cid": "3"})
        editor.assert_called_once_with("宠物用品 > 宠物窝")

    @patch("backend.workbench.open_template_editor")
    def test_incomplete_category_path_leaves_selection_manual(self, editor):
        tree = {"1": {"cid": 1, "children": {"3": {"cid": 3, "nameChinese": "宠物窝"}}}}
        with patch.object(self.catalog, "category_tree", return_value=tree):
            error = self.blocked(lambda: self.app.run(self.uid))
        self.assertEqual(error.template["category_path"], "")
        self.app.open_editor({"cid": "3"})
        editor.assert_called_once_with("")

    def test_queued_draft_with_changed_category_cannot_use_preflight_template(self):
        self.templates = [self.length]
        self.app._gen_limit = 1
        self.app._gen_active.add("busy")
        queued = self.app.run(self.uid)
        self.assertEqual(queued["run_state"], "queued")
        self.draft["cid"] = "8"
        self.app._finish_generation("busy")
        self.assertIn("排队期间商品资料已变化", self.wait_for_job(self.uid)["error"])
        self.model.generate.assert_not_called()
        self.assertEqual(self.calls_to(LIST), [])

    def test_double_click_does_not_start_a_second_preflight(self):
        entered, release = threading.Event(), threading.Event()
        def slow_detail(endpoint, body):
            if endpoint == DETAIL:
                entered.set()
                self.assertTrue(release.wait(3))
            return self.remote(endpoint, body)
        self.catalog._call.side_effect = slow_detail
        first = self.app.pool.submit(self.app.run, self.uid)
        try:
            self.assertTrue(entered.wait(3))
            with self.assertRaisesRegex(RequestError, "正在检查尺码模板"):
                self.app.run(self.uid)
        finally:
            release.set()
        with self.assertRaisesRegex(RequestError, "缺少必填"):
            first.result(3)
        self.assertEqual(len(self.calls_to(DETAIL)), 1)
        self.assertEqual(len(self.calls_to(SIZE_TEMPLATES)), 1)
        self.model.generate.assert_not_called()

    def test_optional_category_without_a_chart_does_not_fetch_templates(self):
        with patch.object(self.catalog, "category_rules", return_value={
            "requiredSizeTemplate": False, "requiredSizeChart": False,
        }):
            self.app.run(self.uid)
            self.assertEqual(self.wait_for_job(self.uid)["status"], "completed")
        self.model.generate.assert_called_once()
        self.assertEqual(self.calls_to(SIZE_TEMPLATES), [])
        self.assertEqual(self.calls_to(CATEGORY_TREE), [])

    @patch("backend.workbench.open_template_editor", return_value={"opened": True, "selected": True})
    def test_incompatible_templates_prompt_creation_and_open_miaoshou_editor(self, editor):
        bad = {"sizeTemplateId": "7", "sizeTemplateSource": "erp", "name": "狗背带"}
        self.templates = [bad]

        def with_lbs(endpoint, data):
            if endpoint == SIZE_TEMPLATE_DETAIL and str(data["sizeTemplateId"]) == "7":
                return {"sizeTemplateId": "7", "sizeSpecMeta": {"groupList": [], "elementList": [
                    {"id": 10002, "name": "胸围全围", "unit": "cm", "necessary": False},
                    {"id": 10037, "name": "适合重量", "unit": "lbs", "necessary": False}]},
                        "sizeCharts": {"elementIds": [10002, 10037],
                                       "elementIdAndIsRangeMap": {"10002": False, "10037": False}}}
            return self.remote(endpoint, data)

        self.catalog._call.side_effect = with_lbs
        error = self.blocked(lambda: self.app.run(self.uid))
        self.assertEqual((error.status, error.code), (409, "size_template_incompatible"))
        self.assertIn("当前没有兼容的尺码模板", str(error))
        self.assertIn("适合重量 lbs", error.template["reason"])
        self.assertEqual(error.template["cid"], "3")
        self.assertEqual(error.template["category_name"], "宠物窝")
        self.assertEqual(error.template["category_path"], "宠物用品 > 宠物窝")
        self.assertEqual(error.template["recommended_columns"], ["胸围全围(cm)"])
        self.assertEqual(error.template["compatible_columns"], ["胸围全围(cm)"])
        self.assertEqual(error.template["incompatible_columns"], ["适合重量(lbs)"])
        self.assertEqual(error.template["existing_templates"], ["狗背带"])
        self.assertEqual(self.app.open_editor({"cid": "3"}), {"opened": True, "selected": True})
        editor.assert_called_once_with("宠物用品 > 宠物窝")

        # Even if the old incompatible template stays in Miaoshou, adding a compatible one unblocks generation.
        editor.reset_mock()
        self.templates = [bad, self.length]
        self.catalog._call.reset_mock()
        self.app.run(self.uid)
        detail = self.wait_for_job(self.uid)
        self.assertEqual(detail["status"], "completed", detail["error"])
        selected = self.model.generate.call_args.args[0]["rules"]["sizeChartTemplate"]
        self.assertEqual((selected["status"], selected["sizeTemplateId"]), ("selected", "5"))
        with self.assertRaises(RequestError):
            self.app.open_editor({"cid": "3"})
        editor.assert_not_called()

    @patch("backend.workbench.open_template_editor")
    def test_malformed_template_detail_does_not_open_incompatible_modal(self, editor):
        self.templates = [self.length]

        def broken_detail(endpoint, data):
            if endpoint == SIZE_TEMPLATE_DETAIL:
                return {"sizeTemplateId": "999", "sizeSpecMeta": {}, "sizeCharts": {}}
            return self.remote(endpoint, data)

        self.catalog._call.side_effect = broken_detail
        error = self.blocked(lambda: self.app.run(self.uid))
        self.assertEqual(error.status, 409)
        self.assertNotIn(error.code, ("size_template_missing", "size_template_incompatible", "size_template_choice"))
        with self.assertRaises(RequestError):
            self.app.open_editor({"cid": "3"})
        editor.assert_not_called()

    @patch("backend.workbench.open_template_editor", return_value={"opened": True, "selected": True})
    def test_required_chart_with_incompatible_template_prompts_creation_even_if_template_flag_false(self, editor):
        bad = {"sizeTemplateId": "7", "sizeTemplateSource": "erp", "name": "狗背带"}
        self.templates = [bad]

        def with_range(endpoint, data):
            if endpoint == RULES:
                return {"requiredSizeChart": True, "requiredSizeTemplate": False}
            if endpoint == SIZE_TEMPLATE_DETAIL:
                return {"sizeTemplateId": "7", "sizeSpecMeta": {"groupList": [], "elementList": [
                    {"id": 4, "name": "长", "unit": "cm", "necessary": True}]},
                        "sizeCharts": {"elementIds": [4], "elementIdAndIsRangeMap": {"4": True}}}
            return self.remote(endpoint, data)

        self.catalog._call.side_effect = with_range
        error = self.blocked(lambda: self.app.run(self.uid))
        self.assertEqual((error.status, error.code), (409, "size_template_incompatible"))
        self.assertIn("范围", error.template["reason"])
        self.assertEqual(self.app.open_editor({"cid": "3"}), {"opened": True, "selected": True})
        editor.assert_called_once_with("宠物用品 > 宠物窝")

    def test_blocked_required_sale_size_prompts_modal_before_claim_and_allows_retry_after_fix(self):
        self.templates = [self.length]
        self.draft["saleAttributes"] = [
            {"name": "颜色", "values": [
                {"skuKey": "a", "name": "蓝色 18cm"},
                {"skuKey": "b", "name": "蓝色 23cm"},
                {"skuKey": "c", "name": "蓝色 30cm"},
            ]},
        ]
        self.draft["skuMap"] = {";a;": {"weight": 100}, ";b;": {"weight": 120}, ";c;": {"weight": 150}}

        def with_sale_rule(endpoint, data):
            if endpoint == RULES:
                return {
                    "requiredSizeChart": True,
                    "requiredSizeTemplate": True,
                    "saleAttributeRules": [
                        {"name": "尺码", "required": True, "mainSale": False, "valueType": "SELECT",
                         "chooseMaxNum": 10, "values": [{"vid": 1, "name": "S"}, {"vid": 2, "name": "M"}, {"vid": 3, "name": "L"}]},
                    ],
                }
            return self.remote(endpoint, data)

        self.catalog._call.side_effect = with_sale_rule
        error = self.blocked(lambda: self.app.run(self.uid))
        self.assertEqual((error.status, error.code), (409, "sale_size_blocked"))
        self.assertEqual(error.template["cid"], "3")
        self.assertEqual(error.template["category_path"], "宠物用品 > 宠物窝")
        self.assertEqual(error.template["kind"], "embedded_sizes")
        self.assertEqual(error.template["axis_name"], "尺码")
        self.assertTrue(error.template["can_configure"])
        self.assertEqual(error.template["allowed_options"], ["S", "M", "L"])
        self.assertEqual([r["suggested_color"] for r in error.template["sku_rows"]], ["蓝色", "蓝色", "蓝色"])

        # Submitting sale_size_choice directly from the modal proceeds without opening Miaoshou.
        self.model.generate.return_value = {
            "source_meta": {"detail_id": "2", "shop_id": "1"}, "titles": {"en_title": "Pet bed"},
            "size_chart": {"status": "已生成尺码表", "required": True, "generation_complete": True,
                           "size_rows": [
                               {"size": sz, "scope": "商品", "cells": [{"field": "长", "mm": mm, "basis": "reported", "reason": "货源"}]}
                               for sz, mm in (("S", 180), ("M", 230), ("L", 300))
                           ]},
        }
        choice_body = {
            "sale_size_choice": {
                "cid": "3", "axis_name": "尺码",
                "rows": [
                    {"sku_key": ";a;", "size_vid": 1, "color": "蓝色"},
                    {"sku_key": ";b;", "size_vid": 2, "color": "蓝色"},
                    {"sku_key": ";c;", "size_vid": 3, "color": "蓝色"},
                ],
            }
        }
        detail = self.generate(choice_body)
        self.assertEqual(detail["result"]["sale_size_autofill"]["mode"], "split")
        self.assertEqual(detail["result"]["sale_size_autofill"]["source"], "manual")
        self.assertEqual(detail["result"]["sale_size_autofill"]["sizes"], ["S", "M", "L"])

    def test_unambiguous_embedded_sizes_auto_split_without_modal(self):
        self.templates = [self.length]
        self.draft["saleAttributes"] = [
            {"name": "颜色", "values": [
                {"skuKey": "a", "name": "蓝色 S 18cm"},
                {"skuKey": "b", "name": "蓝色 M 23cm"},
                {"skuKey": "c", "name": "蓝色 L 30cm"},
            ]},
        ]
        self.draft["skuMap"] = {";a;": {"weight": 100}, ";b;": {"weight": 120}, ";c;": {"weight": 150}}
        self.model.generate.return_value = {
            "source_meta": {"detail_id": "2", "shop_id": "1"}, "titles": {"en_title": "Pet bed"},
            "size_chart": {"status": "已生成尺码表", "required": True, "generation_complete": True,
                           "size_rows": [
                               {"size": sz, "scope": "商品", "cells": [{"field": "长", "mm": mm, "basis": "reported", "reason": "货源"}]}
                               for sz, mm in (("S", 180), ("M", 230), ("L", 300))
                           ]},
        }

        def with_sale_rule(endpoint, data):
            if endpoint == RULES:
                return {
                    "requiredSizeChart": True,
                    "requiredSizeTemplate": True,
                    "saleAttributeRules": [
                        {"name": "尺码", "required": True, "mainSale": False, "valueType": "SELECT",
                         "chooseMaxNum": 10, "values": [{"vid": 1, "name": "S"}, {"vid": 2, "name": "M"}, {"vid": 3, "name": "L"}]},
                    ],
                }
            return self.remote(endpoint, data)

        self.catalog._call.side_effect = with_sale_rule
        detail = self.generate()
        self.assertEqual(detail["result"]["sale_size_autofill"]["mode"], "split")
        self.assertEqual(detail["result"]["sale_size_autofill"]["source"], "auto")
        self.assertEqual(detail["result"]["sale_size_autofill"]["sizes"], ["S", "M", "L"])
