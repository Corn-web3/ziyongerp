import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.coze import CozeError
from backend.demo import DemoCatalog, DemoWorkflow, SHOP
from backend.storage import Store, encode
from backend.workbench import RequestError, Workbench


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "recovery.sqlite"
        self.catalog = DemoCatalog(self.db)
        self.workflow = DemoWorkflow(self.catalog)
        self.store = Store(self.db)
        self.app = Workbench(self.store, self.catalog, self.workflow, "demo")
        self.addCleanup(self.app.pool.shutdown)
        self.store.synchronize(self.app.scope, self.catalog.list_products())
        self.uid = self.store.listing(self.app.scope)[0][0]["id"]
        self.before = self.catalog.detail(SHOP, "10001")

    def interrupt(self, **extra):
        fields = dict(action="check", status="pending", job=None, phase="",
                      before_json=encode(self.before), input_json=encode({"detail": self.before}), execute_id="997")
        self.store.claim(self.uid, self.app.scope, "old")
        self.store.update(self.uid, "old", **{**fields, **extra})

    def wait_for_job(self):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            row = self.app.detail(self.uid)
            if row["job_status"] != "running":
                return row
            time.sleep(.01)
        self.fail("Recovery worker did not finish")

    def test_confirmed_no_write_allows_later_run_without_dispatch(self):
        self.interrupt()
        with patch.object(self.workflow, "generate") as generate:
            self.assertEqual(self.app.detail(self.uid)["recovery_options"], ["no_write", "receipt"])
            action = self.app.resolve(self.uid, {"resolution": "no_write"})
            self.assertEqual((action["status"], action["action"]), ("pending", "run"))
            # A concurrent earlier "check" click must not become a new generation.
            self.assertIsNone(self.store.claim(self.uid, self.app.scope, "stale", expected_action="check"))
            self.assertNotIn("recovery_options", action)
            self.assertIsNone(self.store.get(self.uid, self.app.scope)["execute_id"])
            with self.assertRaises(RequestError) as dup:
                self.app.resolve(self.uid, {"resolution": "no_write"})
            self.assertEqual(dup.exception.status, 409)
            generate.assert_not_called()

    def test_manual_receipt_remains_read_only_across_readback_and_restart(self):
        self.interrupt()
        receipt = {"writeback": {"shop_id": SHOP, "draft_id": "10001", "status": "applied",
                                  "changes": [{"path": ["multiLanguageTitleMap", "en"], "value": "Remote title"}]}}
        with patch.object(self.workflow, "generate") as gen, patch.object(self.workflow, "retry_write") as write:
            self.app.resolve(self.uid, {"resolution": "receipt", "result": receipt})
            self.assertEqual(self.wait_for_job()["action"], "check")
            self.app.run(self.uid)
            self.assertEqual(self.wait_for_job()["action"], "check")
            self.catalog.write("10001", "", "Remote title")
            restarted = Workbench(Store(self.db), self.catalog, self.workflow, "demo")
            self.addCleanup(restarted.pool.shutdown)
            restarted.run(self.uid)
            checked = self.wait_for_job()
            self.assertEqual(checked["job_status"], "completed")
            self.assertEqual(checked["status"], "pending")
            self.assertIsNone(checked["raw_result"])
            gen.assert_not_called()
            write.assert_not_called()

    def test_reject_wrong_shop_and_disallowed_fields_without_changing_job(self):
        self.interrupt()
        for shop, path in [("other", ["title"]), (SHOP, ["skuMap", "one", "price"])]:
            with self.subTest(shop=shop):
                result = {"writeback": {"shop_id": shop, "draft_id": "10001", "status": "applied",
                                        "changes": [{"path": path, "value": "unused"}]}}
                with self.assertRaises(RequestError):
                    self.app.resolve(self.uid, {"resolution": "receipt", "result": result})
        self.assertEqual(self.store.get(self.uid, self.app.scope)["execute_id"], "997")
        self.assertIsNone(self.store.get(self.uid, self.app.scope)["raw_json"])

    def test_only_explicit_regeneration_of_review_preserves_last_view_while_running(self):
        previous = {"outcome": "review", "reviews": ["上次的建议"]}
        self.interrupt(action="review", view_json=encode(previous), raw_json=encode({"review_questions": ["旧"]}))
        entered, release = threading.Event(), threading.Event()

        def generate(*args, **kwargs):
            entered.set()
            release.wait(3)
            return {"review_questions": ["新的建议"]}

        with patch.object(self.workflow, "generate", side_effect=generate) as call:
            self.app.run(self.uid)
            call.assert_not_called()
            self.assertEqual(self.app.detail(self.uid)["recovery_options"], ["regenerate"])
            self.app.resolve(self.uid, {"resolution": "regenerate"})
            self.assertTrue(entered.wait(1))
            self.assertEqual(self.app.detail(self.uid)["result"], previous)
            with self.assertRaises(RequestError) as dup:
                self.app.resolve(self.uid, {"resolution": "regenerate"})
            self.assertEqual(dup.exception.status, 409)
            release.set()
            self.assertEqual(self.wait_for_job()["result"]["reviews"], ["新的建议"])
            call.assert_called_once()

    def test_conflict_requires_human_reconciliation(self):
        self.interrupt(action="review", view_json=encode({"outcome": "conflict"}), raw_json=encode({}))
        self.assertNotIn("recovery_options", self.app.detail(self.uid))
        with self.assertRaises(RequestError) as err:
            self.app.resolve(self.uid, {"resolution": "regenerate"})
        self.assertEqual(err.exception.status, 409)

    def test_explicit_rerun_after_uncertain_attempt_generates_once_from_current_draft(self):
        self.interrupt(view_json=encode({"outcome": "conflict"}), error="上次调用的结果未知")
        body = {"last_run_at": self.app.detail(self.uid)["last_run_at"]}
        self.catalog.write("10001", self.before["multiLanguageTitleMap"]["en"], "Updated draft")
        entered, release = threading.Event(), threading.Event()

        def generate(payload, **kwargs):
            self.assertEqual(payload["detail"]["multiLanguageTitleMap"]["en"], "Updated draft")
            entered.set()
            release.wait(3)
            return {"review_questions": ["新的建议"]}

        with patch.object(self.workflow, "generate", side_effect=generate) as call, \
             patch.object(self.workflow, "resume", create=True) as resume, \
             patch.object(self.catalog, "return_generated") as write:
            try:
                self.assertTrue(self.app.detail(self.uid)["can_rerun"])
                self.app.rerun(self.uid, body)
                self.assertTrue(entered.wait(1))
                self.assertFalse(self.app.detail(self.uid)["can_rerun"])
                self.assertIsNone(self.store.get(self.uid, self.app.scope)["execute_id"])
                self.assertIsNone(self.app.detail(self.uid)["result"])
                with self.assertRaises(RequestError):
                    self.app.rerun(self.uid, body)
            finally:
                release.set()
            self.assertTrue(self.wait_for_job()["has_generation"])
            with self.assertRaises(RequestError):
                self.app.rerun(self.uid, body)
            call.assert_called_once()
            resume.assert_not_called()
            write.assert_not_called()

    def test_completed_rerun_retains_last_success_and_excludes_active_writeback(self):
        self.assertFalse(self.app.detail(self.uid)["can_rerun"])
        with self.assertRaises(RequestError):
            self.app.rerun(self.uid, {"last_run_at": None})
        self.app.run(self.uid)
        completed = self.wait_for_job()
        self.assertEqual(completed["job_status"], "completed")
        body = {"last_run_at": completed["last_run_at"]}
        attempt, _ = self.store.claim_writeback(self.uid, self.app.scope)
        self.assertFalse(self.app.detail(self.uid)["can_rerun"])
        listed = next(p for p in self.store.listing(self.app.scope)[0] if p["id"] == self.uid)
        self.assertFalse(listed["can_rerun"])
        with self.assertRaises(RequestError):
            self.app.rerun(self.uid, body)
        self.store.finish_writeback(self.uid, attempt, "failed", "测试回执")
        with patch.object(self.workflow, "generate", side_effect=CozeError("暂不可用")) as generate:
            self.app.rerun(self.uid, body)
            failed = self.wait_for_job()
            generate.assert_called_once()
        self.assertTrue(failed["can_rerun"])
        self.assertEqual(failed["raw_result"], completed["raw_result"])
        self.assertEqual(failed["generation_id"], completed["generation_id"])
        self.assertEqual(failed["writeback"]["message"], "测试回执")
        self.store.synchronize(self.app.scope, [])
        self.assertFalse(self.app.detail(self.uid)["can_rerun"])
