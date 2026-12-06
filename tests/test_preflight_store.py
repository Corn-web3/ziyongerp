import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from backend.storage import PREFLIGHT_TIMEOUT, Store, encode


class PreflightStoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "products.sqlite3"
        self.store = Store(self.path)
        self.scope = "scope"
        self.store.synchronize(self.scope, [dict(shop_id="s", draft_id="d", shop_name="店", title="草稿")])
        self.uid = self.list_item()["id"]
        self.report = dict(status="passed", rounds=2, message="已通过", issues=[],
                           patches=[dict(field="individuallyPacked", sku_key="a", value=0)])

    def list_item(self):
        return self.store.listing(self.scope)[0][0]

    def get(self):
        return self.store.get(self.uid, self.scope)

    def generate(self, job="first"):
        self.assertIsNotNone(self.store.claim(self.uid, self.scope, job))
        self.store.received(self.uid, job, {"source_title": "标题"}, {"skuMap": {"a": {}}}, "s", "d")
        self.store.update(self.uid, job, job=None, status="pending", action="run")

    def check(self, generation="first"):
        return self.store.claim_preflight(self.uid, self.scope, generation)

    def finish(self, attempt, generation="first"):
        return self.store.finish_preflight(self.uid, generation, attempt, self.report)

    def write(self, attempt, approvals=()):
        return self.store.claim_writeback(self.uid, self.scope, generation_id="first",
                                          preflight_id=attempt, require_preflight=True,
                                          approved_attribute_pids=approvals)

    def test_save_requires_passed_revision_and_same_approvals_inside_transaction(self):
        self.generate()
        with self.assertRaises(ValueError):
            self.write(None)
        old, _ = self.check()
        self.assertTrue(self.finish(old))
        latest, row = self.store.claim_preflight(self.uid, self.scope, "first", approved_attribute_pids=["z", "a"])
        self.assertNotEqual(old, latest)
        for item in (row, row["preflight"], self.get(), self.list_item()):
            self.assertEqual(item["preflight_id"], latest)
        self.assertEqual(row["preflight"]["approved_attribute_pids"], ["a", "z"])
        self.store.finish_preflight(self.uid, "first", latest, {
            **self.report, "preflight_id": old, "approved_attribute_pids": [],
        })
        self.assertEqual(self.get()["preflight"]["preflight_id"], latest)
        self.assertEqual(self.list_item()["preflight_id"], latest)
        self.assertEqual(self.get()["preflight"]["approved_attribute_pids"], ["a", "z"])
        for revision, approvals in ((None, ["z", "a"]), (old, ["z", "a"]), (latest, []), (latest, ["a"])):
            with self.assertRaises(ValueError):
                self.write(revision, approvals)
            self.assertIsNone(self.get()["writeback"])
        write_id, _ = self.write(latest, ["z", "a"])
        self.assertIsNone(self.write(latest, ["a", "z"])[0])
        self.store.finish_writeback(self.uid, write_id, "success", "已保存")
        self.assertIsNone(self.write(latest, ["a", "z"])[0])

    def test_new_gap_at_submission_invalidates_only_the_active_passed_report(self):
        self.generate()
        for status in ("failed", "review"):
            revision, _ = self.check()
            self.store.finish_preflight(self.uid, "first", revision, {**self.report, "status": status})
            with self.assertRaisesRegex(ValueError, "尚未通过"):
                self.write(revision)
        revision, _ = self.check()
        self.finish(revision)
        write_id, _ = self.write(revision)
        with self.assertRaises(ValueError):
            self.store.finish_writeback(self.uid, "stale", "failed", "不属于本次", invalidate_preflight=True)
        self.assertEqual(self.list_item()["preflight_status"], "passed")
        self.store.finish_writeback(self.uid, write_id, "failed", "新增必填项", invalidate_preflight=True)
        result = self.get()["preflight"]
        self.assertEqual((result["status"], result["message"], result["issues"]), ("review", "新增必填项", []))
        self.assertEqual(result["patches"], self.report["patches"])
        self.assertEqual(result["preflight_id"], revision)
        with self.assertRaises(ValueError):
            self.write(revision)
        self.assertTrue(self.finish(self.check()[0]))

    def test_unpaired_unicode_in_report_fails_closed_and_entire_task_can_be_retried(self):
        self.generate()
        revision, _ = self.check()
        self.assertTrue(self.store.start_preflight(self.uid, "first", revision))
        self.store.finish_preflight(self.uid, "first", revision, {
            **self.report, "patches": [{"reason": "异常" + chr(0xd800)}],
        })
        report = self.get()["preflight"]
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["patches"], [])
        self.assertEqual(report["preflight_id"], revision)
        encode(report).encode("utf-8")
        self.assertTrue(self.finish(self.check()[0]))

    def test_timeout_starts_at_dequeue_and_recovery_rejects_late_workers(self):
        self.generate()
        with patch("backend.storage.time", return_value=10) as clock:
            old, _ = self.store.claim_preflight(self.uid, self.scope, "first", approved_attribute_pids=["a"])
            clock.return_value += PREFLIGHT_TIMEOUT * 2
            self.assertEqual(self.get()["preflight"]["status"], "running")
            self.assertTrue(self.store.start_preflight(self.uid, "first", old))
            self.assertFalse(self.store.start_preflight(self.uid, "first", old))
            clock.return_value += PREFLIGHT_TIMEOUT - 1
            self.assertEqual(self.list_item()["preflight_status"], "running")
            clock.return_value += 1
            self.assertEqual(self.list_item()["preflight_status"], "failed")
            self.assertEqual(self.get()["preflight"]["approved_attribute_pids"], ["a"])
            self.assertIn("超时", self.get()["preflight"]["message"])
            latest, _ = self.check()
            self.assertFalse(self.store.start_preflight(self.uid, "first", old))
            self.assertFalse(self.finish(old))
            self.assertTrue(self.store.start_preflight(self.uid, "first", latest))
            clock.return_value += PREFLIGHT_TIMEOUT
            # No polling in between. A late result still cannot authorize a save.
            self.assertFalse(self.finish(latest))
            self.assertEqual(self.get()["preflight"]["status"], "failed")
            self.assertTrue(self.finish(self.check()[0]))

    def test_old_passed_report_keeps_history_but_cannot_authorize_save(self):
        self.generate()
        with self.store.transaction() as db:
            # Reproduce the previous schema without requiring SQLite DROP COLUMN support.
            db.execute("ALTER TABLE generated_results RENAME TO current_results")
            db.execute("""CREATE TABLE generated_results AS
                SELECT product_id, returned_at, raw_json, before_json, verification_json, generation_id,
                       attribute_review_json, price_bases_json, template_choice_json, preflight_status,
                       preflight_attempt, preflight_json FROM current_results""")
            db.execute("UPDATE generated_results SET preflight_status='passed', preflight_json=?",
                       (encode(self.report),))
        self.store = Store(self.path)
        old = self.get()["preflight"]
        self.assertEqual(old["status"], "review")
        self.assertEqual(old["patches"], self.report["patches"])
        with self.assertRaises(ValueError):
            self.write(old["preflight_id"])
        current, _ = self.check()
        self.assertTrue(self.finish(current))
        self.assertIsNotNone(self.write(current)[0])

    def test_report_persists_separately_and_is_included_in_submission_snapshot(self):
        self.generate()
        original = self.get()
        self.assertIsNone(original["preflight"])
        self.assertEqual(self.list_item()["preflight_status"], "")
        attempt, row = self.check()
        self.assertEqual(row["preflight"]["status"], "running")
        self.assertEqual(self.list_item()["preflight_status"], "running")
        with self.assertRaises(ValueError):
            self.store.finish_preflight(self.uid, "first", attempt, {"status": "success"})
        self.assertTrue(self.finish(attempt))
        self.store = Store(self.path)
        self.assertEqual(self.list_item()["preflight_status"], "passed")
        self.assertNotIn("preflight", self.list_item())
        _, row = self.store.claim_writeback(self.uid, self.scope)
        self.assertEqual(row["generated_before"], original["generated_before"])
        self.assertEqual(row["generated_raw"], original["generated_raw"])
        self.assertEqual(row["preflight"]["patches"], self.report["patches"])
        self.assertTrue(row["preflight"]["updated_at"])
        self.assertNotIn("updated_at", self.report)

    def test_only_one_concurrent_worker_and_no_overlap_with_writeback(self):
        self.generate()

        def try_check(_):
            try:
                return self.check()[0]
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=4) as executor:
            attempts = [attempt for attempt in executor.map(try_check, range(4)) if attempt]
        self.assertEqual(len(attempts), 1)
        with self.assertRaises(ValueError):
            self.store.claim_writeback(self.uid, self.scope)
        self.assertTrue(self.finish(attempts[0]))
        write, _ = self.store.claim_writeback(self.uid, self.scope)
        with self.assertRaises(ValueError):
            self.check()
        self.store.finish_writeback(self.uid, write, "success", "已保存")
        with self.assertRaises(ValueError):
            self.check()

    def test_regeneration_replaces_report_and_invalidates_old_worker(self):
        self.generate()
        old, _ = self.check()
        self.assertTrue(self.list_item()["can_rerun"])
        self.generate("second")
        self.assertIsNone(self.get()["preflight"])
        current, _ = self.check("second")
        self.assertFalse(self.finish(old))
        self.assertFalse(self.finish(old, "second"))
        self.assertFalse(self.finish(current, "first"))
        self.assertTrue(self.finish(current, "second"))
        self.assertFalse(self.finish(current, "second"))
        self.generate("third")
        self.assertIsNone(self.get()["preflight"])

    def test_scoped_recovery_and_fresh_attempt(self):
        self.generate()
        old, _ = self.check()
        self.store.recover("other")
        self.assertEqual(self.get()["preflight"]["status"], "running")
        self.store = Store(self.path)
        self.store.recover(self.scope)
        self.assertEqual(self.get()["preflight"]["status"], "failed")
        self.assertIsNone(self.get()["writeback"])
        current, _ = self.check()
        self.assertFalse(self.finish(old))
        self.assertTrue(self.finish(current))

    def test_missing_busy_stale_and_unlisted_products(self):
        with self.assertRaises(ValueError):
            self.check()
        self.generate()
        with self.assertRaises(ValueError):
            self.check("stale")
        self.store.claim(self.uid, self.scope, "second")
        with self.assertRaises(ValueError):
            self.check()
        self.store.update(self.uid, "second", job=None, status="pending")
        self.store.synchronize(self.scope, [])
        with self.assertRaises(ValueError):
            self.check()
