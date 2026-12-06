import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from backend.coze import CozeError, CozeUncertain
from backend.demo import DemoCatalog, DemoWorkflow, SHOP
from backend.draft_return import build_return_draft
from backend.miaoshou import MiaoshouError, MiaoshouWriteUncertain
from backend.storage import Store, encode
from backend.workbench import RequestError, Workbench


class JobsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        db = Path(directory.name) / "work.sqlite"
        self.catalog = DemoCatalog(db)
        self.flow = DemoWorkflow(self.catalog)
        self.store = Store(db)
        self.app = Workbench(self.store, self.catalog, self.flow, "demo")
        self.addCleanup(self.app.pool.shutdown)
        self.store.synchronize(self.app.scope, self.catalog.list_products())
        self.ids = {p["draft_id"]: p["id"] for p in self.store.listing(self.app.scope)[0]}

    def wait(self, draft):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            product = self.app.detail(self.ids[draft])
            if product["job_status"] != "running":
                return product
            time.sleep(.01)
        self.fail("Worker did not finish")

    def test_original_reads_current_shop_draft_without_dispatch_or_state_changes(self):
        uid = self.ids["10001"]
        initial = self.store.get(uid, self.app.scope)
        original = self.catalog.detail(SHOP, "10001")
        self.store.synchronize("different-account", self.catalog.list_products())
        foreign = self.store.listing("different-account")[0][0]["id"]
        with patch.object(self.catalog, "detail", return_value=original) as detail, \
             patch.object(self.catalog, "workflow_input") as prepare, patch.object(self.flow, "generate") as run:
            self.assertEqual(self.app.original(uid), {"draft": original})
            with self.assertRaises(KeyError):
                self.app.original(foreign)
            detail.assert_called_once_with(SHOP, "10001")
            prepare.assert_not_called()
            run.assert_not_called()
        self.assertEqual(self.store.get(uid, self.app.scope), initial)

    def test_original_reports_miaoshou_read_failure(self):
        with patch.object(self.catalog, "detail", side_effect=MiaoshouError("无法连接妙手开放平台")):
            with self.assertRaisesRegex(RequestError, "无法连接妙手开放平台") as raised:
                self.app.original(self.ids["10001"])
        self.assertEqual(raised.exception.status, 502)

    def test_missing_weight_is_repaired_before_promoting_without_rerunning_product(self):
        draft = "10001"
        before = self.catalog.detail(SHOP, draft)
        before.update(skuMap={";s;": {"weight": 1000}}, saleAttributes=[
            {"name": "尺码", "values": [{"name": "S", "skuKey": "s"}]}])
        template = {"status": "selected", "name": "狗窝", "sizeTemplateId": "42", "sizeTemplateSource": "erp",
                    "columns": [{"id": 8, "name": "净重", "unit": "g", "necessary": True, "isRange": False}]}
        rules = {"requiredSizeChart": True, "sizeChartTemplate": template, "allowEstimatedNetWeight": True}
        raw = {"size_chart": {"required": True, "generation_complete": False, "size_rows": []}}
        with (patch.object(self.catalog, "detail", return_value=before),
              patch.object(self.catalog, "workflow_input", return_value={"detail": before, "rules": rules}),
              patch.object(self.flow, "generate", return_value=raw) as product,
              patch.object(self.flow, "estimate_size_cells", create=True, side_effect=[
                  {"cells": []}, {"cells": [{"id": "c1", "g": 620, "reason": "按构造估算"}]}]) as repair):
            self.app.run(self.ids[draft])
            outcome = self.wait(draft)
        self.assertTrue(outcome["has_generation"])
        self.assertTrue(outcome["result"]["size_chart"]["ready_for_writeback"])
        self.assertEqual(outcome["raw_result"]["size_chart_before_repair"], raw["size_chart"])
        self.assertEqual(product.call_count, 1)
        self.assertEqual(repair.call_count, 2)
        self.assertIn("c1", repair.call_args.args[0]["previous_errors"])

    def test_unresolved_mandatory_template_stops_before_running_paid_nodes(self):
        draft = "10001"
        rules = {"requiredSizeChart": True, "requiredSizeTemplate": True,
                 "sizeChartTemplate": {"status": "unavailable", "reason": "候选模板测量部位不同"}}
        with (patch.object(self.catalog, "workflow_input", return_value={"rules": rules}),
              patch.object(self.flow, "generate") as generate):
            self.app.run(self.ids[draft])
            outcome = self.wait(draft)
        generate.assert_not_called()
        self.assertFalse(outcome["has_generation"])
        self.assertIn("候选模板测量部位不同", outcome["error"])

    def test_required_chart_from_input_is_checked_before_promoting_a_generation(self):
        draft = "10001"
        uid = self.ids[draft]
        before = self.catalog.detail(SHOP, draft)
        payload = {"detail": before, "rules": {"requiredSizeChart": True}}
        empty = {"titles": {"en_title": "Hat"}, "size_chart": {"required": False, "generation_complete": True}}
        chart = {"required": True, "generation_complete": True, "ready_for_writeback": False,
                 "status": "已生成尺码表", "size_rows": [{"size": "均码", "scope": "商品",
                      "cells": [{"field": "高", "mm": 200, "basis": "estimated"}]}]}
        good = {**empty, "size_chart": chart}
        with patch.object(self.catalog, "workflow_input", return_value=payload), \
                patch.object(self.flow, "generate", side_effect=[empty, good, empty]):
            self.app.run(uid)
            failed = self.wait(draft)
            self.assertFalse(failed["has_generation"])
            self.assertIn("必填尺码表", failed["stage"])
            self.assertIn("regenerate", failed["recovery_options"])
            # The persisted unsuccessful response must stay out of completed products after restart.
            Store(self.store.path)
            self.assertFalse(self.app.detail(uid)["has_generation"])
            self.app.resolve(uid, {"resolution": "regenerate"})
            completed = self.wait(draft)
            self.assertTrue(completed["has_generation"])
            self.assertEqual(completed["result"]["size_chart"]["status"], "已生成尺码表")
            self.assertFalse(completed["result"]["size_chart"]["ready_for_writeback"])
            self.app.resolve(uid, {"resolution": "regenerate"})
            failed_rerun = self.wait(draft)
            self.assertEqual(failed_rerun["generation_id"], completed["generation_id"])
            self.assertEqual(failed_rerun["raw_result"], good)
            self.assertIn("必填尺码表", failed_rerun["stage"])

    def test_sku_submission_detail_matches_save_and_reports_invalid_generation(self):
        shop, draft = "23", "45"
        self.store.synchronize(self.app.scope, [{"shop_id": shop, "draft_id": draft, "shop_name": "店",
                                                "title": "SKU 预览测试"}])
        uid = next(p["id"] for p in self.store.listing(self.app.scope)[0] if p["draft_id"] == draft)
        images = [f"https://supplier.example/{i}.jpg" for i in range(5)]
        before = {"detailId": draft, "shopId": shop, "imgUrls": images,
                  "skuMap": {";a;": {"price": 17, "imgUrl": images[0]}}}
        price = {"sku_key": ";a;", "status": "priced", "original_price": 17,
                 "adjusted_price": 51, "multiplier": 3}
        count = {"sku_key": ";a;", "status": "identified", "image_url": images[0], "quantity": 1}
        raw = {"sku_pricing": {"currency": "CNY", "rows": [price]}, "sku_quantities": {"rows": [count]}}
        for generation in ("valid", "invalid"):
            if generation == "invalid":
                count.update(status="needs_review", quantity=None, reason="SKU 预览图不清晰")
            self.store.claim(uid, self.app.scope, generation)
            self.store.received(uid, generation, raw, before, shop, draft)
            self.store.update(uid, generation, status="pending", job=None, action="run")
            product = self.app.detail(uid)
            self.assertEqual(product["generation_id"], generation)
            preview = product["result"]["sku_submission"]
            if generation == "valid":
                sent = build_return_draft(shop, draft, before, before, raw)["skuMap"][";a;"]
                row, = preview["rows"]
                self.assertEqual((row["key"], row["original_price"]), (";a;", 17))
                self.assertEqual((row["price"], row["classification"], row["quantity"], row["total"]),
                                 (sent["price"], sent["skuClassification"],
                                  sent["numberOfPieces"], sent["numberOfPiecesNew"]))
            else:
                self.assertIn("SKU 预览图不清晰", preview["error"])
                self.assertNotIn("rows", preview)
                self.assertEqual(product["raw_result"], raw)

    def test_historical_attributes_use_generation_snapshot_and_do_not_propose_or_write(self):
        draft_id = "10001"
        uid = self.ids[draft_id]
        with self.assertRaises(RequestError):
            self.app.attributes(uid)
        old = self.catalog.detail(SHOP, draft_id)
        parent = dict(pid=5, templatePid=15, refPid=25, name="是否纺织品")
        table = dict(pid=2, templatePid=16, refPid=26, name="封面成分")
        old.update(cid="1495", attributes=[
            {**parent, "values": [{"vid": 1, "name": "是"}]},
            {**table, "values": [{"vid": 8, "name": "涤纶", "numberValue": 100, "valueUnit": "%"}]},
        ])
        rules = [
            {**parent, "required": True}, {**table, "required": True, "valueType": "TABLE"},
            {**table, "templatePid": 17, "name": "填充成分", "required": True, "valueType": "TABLE"},
            {"pid": 3, "name": "隐藏项", "required": True, "parentTemplatePid": 15,
             "showCondition": [{"parentRefPid": 25, "parentVids": [2]}]},
            {"pid": 4, "name": "选填", "required": False},
        ]
        with patch.object(self.catalog, "detail", return_value=old):
            self.app.run(uid)
            self.wait(draft_id)
        initial = self.store.get(uid, self.app.scope)
        with patch.object(self.catalog, "category_rules", return_value={"productAttributeRules": rules}) as fetch, \
             patch.object(self.catalog, "detail") as current, patch.object(self.flow, "generate") as run:
            response = self.app.attributes(uid)
            self.assertEqual(response["source"], "draft")
            self.assertEqual(response["generation_id"], initial["generation_id"])
            rows = response["rows"]
            self.assertEqual([(r["name"], r["status"]) for r in rows],
                             [("是否纺织品", "keep"), ("封面成分", "keep"), ("填充成分", "review")])
            self.assertEqual(rows[1]["current"], old["attributes"][1]["values"])
            self.assertEqual(rows[2]["current"], [])
            self.assertTrue(all(r["selected"] == [] for r in rows))
            fetch.assert_called_once_with(SHOP, "1495")
            current.assert_not_called()
            run.assert_not_called()
            self.assertEqual(self.store.get(uid, self.app.scope), initial)
            fetch.return_value = {}
            with self.assertRaisesRegex(RequestError, "未返回"):
                self.app.attributes(uid)

    def test_simultaneous_clicks_refresh_and_completion(self):
        release = threading.Event()
        original = self.flow.generate

        def hold(*args, **kwargs):
            release.wait(3)
            return original(*args, **kwargs)

        with patch.object(self.flow, "generate", side_effect=hold) as generate:
            with ThreadPoolExecutor(6) as clients:
                responses = list(clients.map(self.app.run, [self.ids["10001"]] * 6))
            self.assertTrue(all(x["status"] == "running" for x in responses))
            self.store.synchronize(self.app.scope, self.catalog.list_products())
            release.set()
            product = self.wait("10001")
            self.assertEqual(product["action"], "details")
            self.assertTrue(product["result"]["changes"][0]["verified"])
            self.app.run(self.ids["10001"])
            self.assertEqual(generate.call_count, 1)

    def test_partial_retries_only_write(self):
        with patch.object(self.flow, "generate", wraps=self.flow.generate) as generate:
            self.app.run(self.ids["10003"])
            failed = self.wait("10003")
            self.assertTrue(failed["has_result"])
            self.assertEqual(failed["action"], "retry")
            self.assertEqual(failed["status"], "completed")
            self.app.run(self.ids["10003"])
            verified = self.wait("10003")
            self.assertEqual(verified["job_status"], "completed")
            self.assertEqual(verified["raw_result"], failed["raw_result"])
            self.assertEqual(verified["generated_at"], failed["generated_at"])
            self.assertEqual(verified["result"]["outcome"], "complete")
            self.assertEqual(generate.call_count, 1)

    def test_submit_saved_generation_to_demo_without_rerunning_coze(self):
        uid = self.ids["10003"]
        self.app.run(uid)
        product = self.wait("10003")
        body = {"generation_id": product["generation_id"]}
        with patch.object(self.flow, "generate") as generate, \
             patch.object(self.catalog, "return_generated", wraps=self.catalog.return_generated) as submit:
            receipt = self.app.writeback(uid, body)["writeback"]
            self.assertEqual(receipt["status"], "success")
            self.assertEqual(self.app.writeback(uid, body)["writeback"], receipt)
            self.assertEqual(self.app.detail(uid)["writeback"], receipt)
            self.assertEqual(self.catalog.detail(SHOP, "10003")["multiLanguageTitleMap"]["en"],
                             product["raw_result"]["titles"]["en_title"])
            self.assertEqual(self.catalog.detail(SHOP, "10003")["imgUrls"],
                             [item["url"] for item in product["result"]["main_images"]])
            self.assertIsNone(self.app.detail(self.ids["10002"])["writeback"])
            submit.assert_called_once()
            generate.assert_not_called()

    def generate_attribute_result(self, **output_fields):
        before = self.catalog.detail(SHOP, "10002")
        before["attributes"] = [{"pid": "5", "values": [{"vid": 10, "name": "马"}]}]
        payload = {"detail": before, "rules": {"productAttributeRules": [
            {"pid": 5, "refPid": 105, "templatePid": 205, "name": "目标物种", "required": True,
             "valueType": "SELECT", "chooseMaxNum": 1, "values": [{"vid": 11, "name": "猫"}]},
            {"pid": 6, "refPid": 106, "templatePid": 206, "name": "材质", "required": True,
             "valueType": "SELECT", "chooseMaxNum": 1, "values": [{"vid": 21, "name": "铁"}]},
        ]}, "source": {"sourceAttrs": [{"name": "适用对象", "value": "猫"}]}}
        raw = {"attribute_suggestions": [{"pid": 5, "selected_vids": [11], "evidence": "适用对象：猫"}],
               "attribute_review": [{"pid": "6", "status": "fill", "selected": [{"vid": 21, "name": "铁"}]}]}
        raw.update(output_fields)
        with patch.object(self.catalog, "detail", return_value=before), \
             patch.object(self.catalog, "workflow_input", return_value=payload), \
             patch.object(self.flow, "generate", return_value=raw):
            self.app.run(self.ids["10002"])
            return self.wait("10002")

    def test_new_workflow_policy_persists_inferred_choice_in_result(self):
        product = self.generate_attribute_result(attribute_selection_policy="required_choices_v1",
            attribute_suggestions=[{"pid": 6, "selected_vids": [21], "basis": "inferred", "reason": "按商品用途推断"}])
        row = product["result"]["attribute_review"][1]
        self.assertEqual((row["status"], row["selection_basis"], row["evidence"], row["selected"]),
                         ("fill", "inferred", "", [{"vid": 21, "name": "铁"}]))
        self.assertEqual(row, self.app.detail(product["id"])["result"]["attribute_review"][1])
        with patch.object(self.catalog, "category_rules") as fetch:
            attributes = self.app.attributes(product["id"])
            self.assertEqual(attributes["rows"], product["result"]["attribute_review"])
            self.assertEqual(attributes["source"], "generation")
            fetch.assert_not_called()

    def test_persist_validated_attributes_and_approve_only_this_generations_conflicts(self):
        product = self.generate_attribute_result()
        uid = product["id"]
        rows = product["result"]["attribute_review"]
        self.assertEqual([(r["pid"], r["status"]) for r in rows], [("5", "conflict"), ("6", "review")])
        self.assertEqual(product["raw_result"]["attribute_review"][0]["status"], "fill")
        self.assertEqual(self.app.detail(uid)["result"]["attribute_review"], rows)
        body = {"generation_id": product["generation_id"]}
        with patch.object(self.catalog, "return_generated", return_value="已保存") as save:
            for malformed in [None, 5, "5", [5], ["5", "5"], ["6"], ["99"], [{}]]:
                with self.assertRaises(RequestError):
                    self.app.writeback(uid, {**body, "approved_attribute_pids": malformed})
            save.assert_not_called()
            approved = {**body, "approved_attribute_pids": ["5"]}
            self.app.writeback(uid, approved)
            self.app.writeback(uid, approved)
            save.assert_called_once()
            self.assertEqual(save.call_args.args[3]["attribute_review"], rows)
            self.assertEqual(save.call_args.kwargs["approved_attribute_pids"], ["5"])
            # A second browser cannot mistake the first browser's submission
            # for a receipt covering a different selection.
            with self.assertRaises(RequestError):
                self.app.writeback(uid, body)

    def test_conflicts_can_be_left_unapproved(self):
        product = self.generate_attribute_result()
        with patch.object(self.catalog, "return_generated", return_value="已保存") as save:
            self.app.writeback(product["id"], {"generation_id": product["generation_id"]})
            self.assertEqual(save.call_args.kwargs["approved_attribute_pids"], [])

    def test_historical_outputs_cannot_supply_their_own_attribute_review(self):
        uid = self.ids["10002"]
        self.store.claim(uid, self.app.scope, "legacy")
        before = self.catalog.detail(SHOP, "10002")
        raw = {"attribute_review": [{"pid": "6", "status": "fill"}], "titles": {"en_title": "Test"}}
        self.store.received(uid, "legacy", raw, before, SHOP, "10002")
        self.store.update(uid, "legacy", status="pending", job=None, action="review")
        product = self.app.detail(uid)
        self.assertNotIn("attribute_review", product["result"])
        self.assertEqual(product["raw_result"], raw)
        with patch.object(self.catalog, "return_generated", return_value="已保存") as save:
            self.app.writeback(uid, {"generation_id": product["generation_id"]})
            self.assertNotIn("attribute_review", save.call_args.args[3])

    def test_manual_write_error_and_uncertainty_are_visible_in_detail(self):
        uid = self.ids["10002"]
        self.app.run(uid)
        body = {"generation_id": self.wait("10002")["generation_id"]}
        for problem, status in [(MiaoshouError("类目与草稿不符"), "failed"),
                                (MiaoshouWriteUncertain("连接中断，结果待核对"), "unknown")]:
            with patch.object(self.catalog, "return_generated", side_effect=problem) as submit:
                with self.assertRaises(RequestError) as error:
                    self.app.writeback(uid, body)
                self.assertEqual(error.exception.writeback, self.app.detail(uid)["writeback"])
                self.assertEqual(error.exception.writeback["status"], status)
                self.assertIn(str(problem), error.exception.writeback["message"])
                submit.assert_called_once()

    def test_writeback_saves_with_existing_stock_without_inventory_consent(self):
        uid = self.ids["10002"]
        detail = self.catalog.detail(SHOP, "10002")
        detail["skuMap"] = {"one": {"stock": 0}, "two": {"stock": 11}}
        with patch.object(self.catalog, "detail", return_value=detail):
            self.app.run(uid)
            product = self.wait("10002")
        self.assertNotIn("inventory_warning", product)
        body = {"generation_id": product["generation_id"]}
        with patch.object(self.catalog, "return_generated", return_value="保存成功") as submit:
            for invalid in [{**body, "shop_id": "another"}, {"generation_id": "old"}]:
                with self.assertRaises(RequestError):
                    self.app.writeback(uid, invalid)
            submit.assert_not_called()
            receipt = self.app.writeback(uid, body)
            self.assertEqual(receipt["writeback"]["status"], "success")
            submit.assert_called_once()

    def test_generation_succeeds_without_writeback_and_survives_failed_rerun_or_archiving(self):
        self.app.run(self.ids["10002"])
        product = self.wait("10002")
        self.assertEqual((product["status"], product["action"]), ("completed", "review"))
        self.assertTrue(product["result"]["reviews"])
        uid = self.ids["10002"]
        with patch.object(self.flow, "generate", side_effect=CozeError("额度不足")):
            self.app.resolve(uid, {"resolution": "regenerate"})
            retried = self.wait("10002")
        self.assertEqual(retried["status"], "completed")
        self.assertEqual(retried["raw_result"], product["raw_result"])
        self.assertEqual(retried["result"], product["result"])
        self.assertIn("额度", retried["error"])
        self.store.synchronize(self.app.scope, [])
        rows, _ = self.store.listing(self.app.scope)
        self.assertEqual(rows, [])
        self.assertEqual(self.app.detail(uid)["raw_result"], product["raw_result"])
        self.store.synchronize(self.app.scope, self.catalog.list_products())
        restored = next(p for p in self.store.listing(self.app.scope)[0] if p["id"] == uid)
        self.assertEqual(restored["status"], "completed")
        self.assertNotIn("raw_result", restored)
        self.assertEqual(self.app.detail(uid)["generation_id"], product["generation_id"])
        self.assertFalse(self.store.listing("other-account")[0])

    def test_unlisted_jobs_and_results_are_excluded_from_current_collection(self):
        self.app.run(self.ids["10002"])
        self.wait("10002")
        self.store.claim(self.ids["10003"], self.app.scope, "in-flight")
        self.store.synchronize(self.app.scope, self.catalog.list_products()[:1])
        self.assertEqual(self.app.detail(self.ids["10003"])["job_status"], "running")
        self.assertEqual([row["draft_id"] for row in self.store.listing(self.app.scope)[0]], ["10001"])
        with patch.object(self.catalog, "list_products") as refresh:
            restarted = Workbench(self.store, self.catalog, self.flow, "demo")
            self.addCleanup(restarted.pool.shutdown)
            page = restarted.listing()
            refresh.assert_not_called()
        self.assertEqual([row["draft_id"] for row in page["items"]], ["10001"])
        self.assertNotIn("template_audit", page)
        self.assertTrue(restarted.detail(self.ids["10002"])["has_generation"])

    def test_backfill_imports_only_actual_matched_coze_responses(self):
        raw = {"source_meta": {"shop_id": SHOP, "detail_id": "10001"},
               "titles": {"en_title": "Old output"},
               "image_tasks": [{"source_url": "https://example.com/old.jpg", "role": "主图"}]}
        with self.store.transaction() as db:
            for draft, uid in self.ids.items():
                before = self.catalog.detail(SHOP, draft)
                db.execute("""UPDATE products SET raw_json=?,before_json=?,view_json=?,manual_receipt=?
                              WHERE id=?""", (encode(raw), encode(before), encode({"images": []}),
                                              int(draft == "10003"), uid))
        restarted = Workbench(Store(self.store.path), self.catalog, self.flow, "demo")
        self.addCleanup(restarted.pool.shutdown)
        historical = restarted.detail(self.ids["10001"])
        self.assertEqual(historical["raw_result"], raw)
        self.assertEqual(historical["status"], "completed")
        self.assertIsNone(historical["generated_at"])
        self.assertEqual(historical["result"]["titles"][0]["after"], "Old output")
        self.assertEqual(historical["result"]["images"][0]["original"], "https://example.com/old.jpg")
        for draft in ("10002", "10003"):
            self.assertEqual(restarted.detail(self.ids[draft])["status"], "pending")
            self.assertIsNone(restarted.detail(self.ids[draft])["raw_result"])

    def test_result_can_be_opened_while_waiting_for_miaoshou(self):
        started, release = threading.Event(), threading.Event()
        initial = self.catalog.detail(SHOP, "10002")
        reads = iter((False, True))

        def detail(*args):
            if next(reads):
                started.set()
                release.wait(3)
            return initial

        raw = {"review_questions": ["需核实图片"]}
        with patch.object(self.catalog, "detail", side_effect=detail), \
             patch.object(self.flow, "generate", return_value=raw):
            self.app.run(self.ids["10002"])
            try:
                self.assertTrue(started.wait(2))
                product = self.app.detail(self.ids["10002"])
                self.assertEqual((product["status"], product["job_status"]), ("completed", "running"))
                self.assertEqual(product["raw_result"], raw)
                self.assertFalse(product["result"]["changes"])
            finally:
                release.set()
            self.wait("10002")

    def test_foreign_response_cannot_be_opened_or_counted(self):
        raw = {"source_meta": {"shop_id": "other", "detail_id": "10001"},
               "titles": {"en_title": "Not this product"}}
        with patch.object(self.flow, "generate", return_value=raw):
            self.app.run(self.ids["10001"])
            product = self.wait("10001")
        self.assertEqual(product["status"], "pending")
        self.assertIsNone(product["raw_result"])
        self.assertFalse(product["result"]["titles"])

    def test_recheck_after_failed_readback_does_not_regenerate(self):
        real_detail = self.catalog.detail
        count = [0]

        def fail_second(*args):
            count[0] += 1
            if count[0] == 2:
                raise MiaoshouError("回读暂时不可用")
            return real_detail(*args)

        with patch.object(self.catalog, "detail", side_effect=fail_second), \
             patch.object(self.flow, "generate", wraps=self.flow.generate) as generate:
            self.app.run(self.ids["10001"])
            product = self.wait("10001")
            self.assertEqual((product["status"], product["action"]), ("completed", "check"))
            self.app.run(self.ids["10001"])
            self.assertEqual(self.wait("10001")["status"], "completed")
            self.assertEqual(generate.call_count, 1)

    def test_indeterminate_call_cannot_be_replayed(self):
        with patch.object(self.flow, "generate", side_effect=CozeUncertain("超时")) as generate:
            self.app.run(self.ids["10001"])
            product = self.wait("10001")
            self.assertFalse(product["has_generation"])
            self.assertEqual(product["action"], "check")
            self.app.run(self.ids["10001"])
            self.assertEqual(self.wait("10001")["action"], "check")
            self.assertEqual(generate.call_count, 1)

    def test_restart_can_resume_async_without_resubmitting(self):
        uid = self.ids["10002"]
        before = self.catalog.detail(self.catalog.list_products()[1]["shop_id"], "10002")
        self.store.claim(uid, self.app.scope, "old")
        self.store.update(uid, "old", phase="dispatch", execute_id="1234",
                          before_json=encode(before), input_json=encode({"detail": before}))
        self.store.recover(self.app.scope)
        with patch.object(self.flow, "resume", create=True, return_value={"review_questions": ["需复核"]}) as resume, \
             patch.object(self.flow, "generate") as generate:
            self.app.run(uid)
            self.assertEqual(self.wait("10002")["action"], "review")
            resume.assert_called_once_with("1234")
            generate.assert_not_called()

    def test_preflight_failure_can_retry(self):
        with patch.object(self.flow, "generate", side_effect=CozeError("工作流未发布")):
            self.app.run(self.ids["10001"])
            self.assertEqual(self.wait("10001")["action"], "retry")

    def test_first_open_syncs_once_even_if_collection_is_empty(self):
        store = Store(self.store.path.with_name("new.sqlite"))
        store.synchronize("different-account", self.catalog.list_products())
        with patch.object(self.catalog, "list_products", return_value=[]) as refresh:
            for _ in range(2):
                app = Workbench(store, self.catalog, self.flow, "demo")
                try:
                    self.assertEqual(app.listing()["items"], [])
                finally:
                    app.pool.shutdown(wait=True)
                self.assertTrue(store.has_synced(app.scope))
            refresh.assert_called_once_with()

    def test_sync_error_preserves_cache_and_account_isolation(self):
        with patch.object(self.catalog, "list_products", side_effect=MiaoshouError("同步失败")):
            self.app._sync()
        self.assertEqual(len(self.store.listing(self.app.scope)[0]), 3)
        self.assertTrue(self.app.sync_error)
        self.assertFalse(self.store.listing("other-account")[0])
        with self.assertRaises(KeyError):
            self.store.get(self.ids["10001"], "other-account")

    def test_coze_generation_serializes_concurrent_runs_by_default(self):
        lock = threading.Lock()
        active = [0]
        peak = [0]
        first_entered = threading.Event()
        release_first = threading.Event()
        original = self.flow.generate

        def slow_generate(*args, **kwargs):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
                is_first = not first_entered.is_set()
                first_entered.set()
            try:
                if is_first:
                    release_first.wait(2)
                return original(*args, **kwargs)
            finally:
                with lock:
                    active[0] -= 1

        with patch.object(self.flow, "generate", side_effect=slow_generate):
            self.app.run(self.ids["10001"])
            self.assertTrue(first_entered.wait(2))
            self.app.run(self.ids["10002"])
            # Give the second worker time to reach the queue before releasing the first.
            time.sleep(0.08)
            self.assertEqual(peak[0], 1)
            release_first.set()
            first = self.wait("10001")
            second = self.wait("10002")
        self.assertEqual(peak[0], 1)
        self.assertTrue(first["has_generation"])
        self.assertTrue(second["has_generation"])

    def test_coze_slot_enforces_cooldown_only_after_first_call(self):
        import os
        from backend.workbench import _coze_cooldown_seconds
        from backend.coze import Coze
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("COZE_COOLDOWN_SECONDS", None)
            self.assertEqual(_coze_cooldown_seconds(self.flow), 0.0)
            self.assertEqual(_coze_cooldown_seconds(Coze()), 8.0)
        for bad in ("inf", "nan", "-1", "999"):
            with patch.dict(os.environ, {"COZE_COOLDOWN_SECONDS": bad}):
                self.assertEqual(_coze_cooldown_seconds(self.flow), 8.0)

        sleeps = []
        notified = []
        with patch.dict(os.environ, {"COZE_COOLDOWN_SECONDS": "10"}), \
                patch("backend.workbench.time.sleep", side_effect=sleeps.append), \
                patch("backend.workbench.time.monotonic", side_effect=[100.0, 102.0, 110.0]):
            with self.app._coze_slot(on_cooldown=lambda: notified.append("first")):
                pass
            with self.app._coze_slot(on_cooldown=lambda: notified.append("second")):
                pass
        self.assertEqual(notified, ["second"])
        self.assertEqual(sleeps, [8.0])

    def test_listing_and_detail_distinguish_generating_from_fifo_queued_items(self):
        entered = {draft: threading.Event() for draft in ("10001", "10002", "10003")}
        releases = {draft: threading.Event() for draft in ("10001", "10002", "10003")}
        releases["10002"].set()
        order = []
        detail_calls = []
        original_generate = self.flow.generate
        original_detail = self.catalog.detail

        def tracked_detail(shop_id, draft_id):
            detail_calls.append(draft_id)
            return original_detail(shop_id, draft_id)

        def controlled_generate(payload, **kwargs):
            draft = payload["detail"]["detailId"]
            order.append(draft)
            entered[draft].set()
            releases[draft].wait(3)
            return original_generate(payload, **kwargs)

        with patch.object(self.catalog, "detail", side_effect=tracked_detail), \
                patch.object(self.flow, "generate", side_effect=controlled_generate):
            try:
                first_resp = self.app.run(self.ids["10001"])
                self.assertEqual((first_resp["run_state"], first_resp["queue_position"]), ("generating", None))
                self.assertTrue(entered["10001"].wait(2))
                third_resp = self.app.run(self.ids["10003"])
                second_resp = self.app.run(self.ids["10002"])
                self.assertEqual((third_resp["run_state"], third_resp["queue_position"]), ("queued", 1))
                self.assertEqual((second_resp["run_state"], second_resp["queue_position"]), ("queued", 2))

                by_draft = {item["draft_id"]: item for item in self.app.listing()["items"]}
                self.assertEqual((by_draft["10001"]["run_state"], by_draft["10001"]["queue_position"], by_draft["10001"]["phase"]),
                                 ("generating", None, "dispatch"))
                self.assertEqual((by_draft["10003"]["run_state"], by_draft["10003"]["queue_position"], by_draft["10003"]["phase"]),
                                 ("queued", 1, "queued"))
                self.assertEqual((by_draft["10002"]["run_state"], by_draft["10002"]["queue_position"], by_draft["10002"]["phase"]),
                                 ("queued", 2, "queued"))
                # Queued products must not eagerly read Miaoshou before their turn.
                self.assertEqual(detail_calls, ["10001"])

                releases["10001"].set()
                self.assertTrue(entered["10003"].wait(3))
                self.wait("10001")
                mid = {item["draft_id"]: item for item in self.app.listing()["items"]}
                self.assertEqual((mid["10001"]["run_state"], mid["10001"]["queue_position"]), (None, None))
                self.assertEqual((mid["10003"]["run_state"], mid["10003"]["queue_position"]), ("generating", None))
                self.assertEqual((mid["10002"]["run_state"], mid["10002"]["queue_position"]), ("queued", 1))
            finally:
                for event in releases.values():
                    event.set()
            for draft in ("10001", "10003", "10002"):
                done = self.wait(draft)
                self.assertIsNone(done["run_state"])
                self.assertIsNone(done["queue_position"])
        self.assertEqual(order, ["10001", "10003", "10002"])

    def test_preflight_failure_advances_queued_item_and_rerun_enters_queue(self):
        self.app.run(self.ids["10001"])
        completed = self.wait("10001")
        started, release = threading.Event(), threading.Event()
        original_input = self.catalog.workflow_input

        def gated_input(shop_id, draft_id, detail, **kwargs):
            if draft_id == "10002":
                started.set()
                release.wait(3)
                raise MiaoshouError("缺少模板")
            return original_input(shop_id, draft_id, detail, **kwargs)

        with patch.object(self.catalog, "workflow_input", side_effect=gated_input):
            try:
                self.app.run(self.ids["10002"])
                self.assertTrue(started.wait(2))
                rerun_resp = self.app.rerun(self.ids["10001"], {"last_run_at": completed["last_run_at"]})
                third_resp = self.app.run(self.ids["10003"])
                self.assertEqual((rerun_resp["job_status"], rerun_resp["run_state"], rerun_resp["queue_position"]),
                                 ("running", "queued", 1))
                self.assertEqual((third_resp["job_status"], third_resp["run_state"], third_resp["queue_position"]),
                                 ("running", "queued", 2))
            finally:
                release.set()
            failed = self.wait("10002")
            rerun_done = self.wait("10001")
            third_done = self.wait("10003")
        self.assertIn("缺少模板", failed["error"])
        self.assertIsNone(failed["run_state"])
        self.assertTrue(rerun_done["has_generation"])
        self.assertTrue(third_done["has_generation"])
