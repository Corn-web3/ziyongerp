import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from backend.storage import Store


class ManualWritebackStoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "products.sqlite3"
        self.store = Store(self.path)
        self.scope = "scope"
        self.store.synchronize(self.scope, [dict(shop_id="s", draft_id="d", shop_name="店", title="草稿")])
        self.uid = self.store.listing(self.scope)[0][0]["id"]

    def generate(self, job):
        self.assertIsNotNone(self.store.claim(self.uid, self.scope, job))
        self.store.received(self.uid, job, {"source_title": "标题"}, {}, "s", "d")
        self.store.update(self.uid, job, job=None, status="pending", action="run")

    def claim_write(self):
        return self.store.claim_writeback(self.uid, self.scope)

    def test_template_preference_is_scoped_and_only_saved_on_business_success(self):
        self.generate("first")
        template = ("1495", "475634", "erp")
        attempt, _ = self.claim_write()
        self.store.finish_writeback(self.uid, attempt, "failed", "拒绝保存", saved_template=template)
        self.assertIsNone(self.store.preferred_size_template(self.scope, "s", "1495"))
        attempt, _ = self.claim_write()
        self.store.finish_writeback(self.uid, attempt, "success", "已保存", saved_template=template)
        reopened = Store(self.path)
        self.assertEqual(reopened.preferred_size_template(self.scope, "s", "1495"),
                         {"sizeTemplateId": "475634", "sizeTemplateSource": "erp"})
        for scope, shop, category in (("other", "s", "1495"), (self.scope, "t", "1495"),
                                      (self.scope, "s", "123")):
            self.assertIsNone(reopened.preferred_size_template(scope, shop, category))

    def test_atomic_claim_and_generation_specific_success(self):
        self.generate("first")
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(self.claim_write) for _ in range(4)]
            attempts = [future.result()[0] for future in futures]
        sends = [a for a in attempts if a]
        self.assertEqual(len(sends), 1)
        self.assertIsNone(self.store.claim(self.uid, self.scope, "conflicting-generation"))
        row = self.store.get(self.uid, self.scope)
        self.assertIsNone(self.store.resolve(row, status="running", job="conflicting-resolution"))
        receipt = self.store.finish_writeback(self.uid, sends[0], "success", "已保存")
        self.assertEqual(self.store.listing(self.scope)[0][0]["writeback_status"], "success")
        attempt, current = self.claim_write()
        self.assertIsNone(attempt)
        self.assertEqual(current["writeback"], receipt)
        self.generate("second")
        self.assertIsNone(self.store.get(self.uid, self.scope)["writeback"])
        self.assertEqual(self.store.listing(self.scope)[0][0]["writeback_status"], "")
        with self.assertRaises(ValueError):
            self.store.claim_writeback(self.uid, self.scope, generation_id="first")
        self.assertIsNotNone(self.claim_write()[0])

    def test_recovery_and_retry_are_bound_to_the_latest_attempt(self):
        self.generate("first")
        attempt, _ = self.claim_write()
        self.store.recover("other-scope")
        self.assertEqual(self.store.get(self.uid, self.scope)["writeback"]["status"], "running")
        self.store = Store(self.path)
        self.store.recover(self.scope)
        self.assertEqual(self.store.get(self.uid, self.scope)["writeback"]["status"], "unknown")
        retry, _ = self.claim_write()
        self.assertNotEqual(attempt, retry)
        with self.assertRaises(ValueError):
            self.store.finish_writeback(self.uid, attempt, "success", "过期回执")
        self.store.finish_writeback(self.uid, retry, "failed", "草稿已锁定")
        self.assertEqual(self.store.get(self.uid, self.scope)["writeback"]["message"], "草稿已锁定")
        self.assertIsNotNone(self.claim_write()[0])

    def test_unavailable_generation_or_draft(self):
        with self.assertRaises(KeyError):
            self.store.claim_writeback(self.uid, "other")
        with self.assertRaises(ValueError):
            self.claim_write()
        self.generate("first")
        self.store.claim(self.uid, self.scope, "second")
        with self.assertRaises(ValueError):
            self.claim_write()
        self.store.update(self.uid, "second", job=None, status="pending")
        self.store.synchronize(self.scope, [])
        with self.assertRaises(ValueError):
            self.claim_write()

    def test_existing_generation_without_version_can_be_sent_after_upgrade(self):
        self.generate("prior-version")
        with sqlite3.connect(self.path) as db:
            db.execute("ALTER TABLE generated_results RENAME TO old_generations")
            db.execute("""CREATE TABLE generated_results (
                product_id TEXT PRIMARY KEY REFERENCES products(id), returned_at TEXT,
                raw_json TEXT NOT NULL, before_json TEXT, verification_json TEXT
            )""")
            db.execute("""INSERT INTO generated_results SELECT product_id,returned_at,raw_json,
                       before_json,verification_json FROM old_generations""")
        self.store = Store(self.path)
        attempt, row = self.claim_write()
        self.assertTrue(attempt)
        version = row["generation_id"]
        self.assertRegex(version, r"^[0-9a-f]{32}$")
        self.assertEqual(row["generated_raw"], '{"source_title":"标题"}')
        self.store.finish_writeback(self.uid, attempt, "success", "已保存")
        self.store = Store(self.path)
        self.assertEqual(self.store.get(self.uid, self.scope)["generation_id"], version)
        self.generate("post-upgrade")
        self.assertIsNotNone(self.claim_write()[0])

    def test_legacy_receipt_migrates_with_the_generation_it_belongs_to(self):
        self.generate("prior-version")
        attempt, _ = self.claim_write()
        receipt = self.store.finish_writeback(self.uid, attempt, "success", "已保存")
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE generated_results SET generation_id=''")
            db.execute("UPDATE manual_writebacks SET generation_id=''")
        self.store = Store(self.path)
        row = self.store.get(self.uid, self.scope)
        self.assertTrue(row["generation_id"])
        self.assertEqual(row["writeback"], receipt)
        self.assertIsNone(self.claim_write()[0])
        self.generate("new-generation")
        self.assertIsNone(Store(self.path).get(self.uid, self.scope)["writeback"])
