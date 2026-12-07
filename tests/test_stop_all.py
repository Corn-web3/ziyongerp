"""Cancellation races use only temporary demo data and controlled workflow responses."""
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from backend.demo import DemoCatalog, DemoWorkflow
from backend.storage import Store
from backend.workbench import RequestError, Workbench


class StopAllTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, COZE_MAX_CONCURRENCY="1", COZE_COOLDOWN_SECONDS="0")
        env.start()
        self.addCleanup(env.stop)
        db = Path(home.name) / "work.sqlite3"
        self.catalog = DemoCatalog(db)
        self.flow = DemoWorkflow(self.catalog)
        self.store = Store(db)
        self.store.synchronize(self.catalog.scope(), self.catalog.list_products())
        self.app = Workbench(self.store, self.catalog, self.flow, "demo")
        self.addCleanup(self.app.pool.shutdown)
        self.ids = [item["id"] for item in self.app.listing()["items"]]
        self.entered, self.release = threading.Event(), threading.Event()
        self.addCleanup(self.release.set)

    def blocked(self, *_args, **_kwargs):
        self.entered.set()
        self.release.wait(5)
        return {"titles": {"en_title": "Late response"}}

    def wait_idle(self, uid):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            detail = self.app.detail(uid)
            if detail["job_status"] != "running":
                return detail
            time.sleep(.01)
        self.fail("Work did not finish")

    def test_stop_clears_fifo_once_and_discards_late_response(self):
        first, second, third = self.ids
        self.flow.generate = Mock(side_effect=self.blocked)
        self.app.run(first)
        self.assertTrue(self.entered.wait(2))
        self.app.run(second)
        self.app.run(third)
        self.assertEqual(self.app.listing()["coze_active"], 3)
        result = self.app.stop_all()
        self.assertEqual((result["stopped"], result["queued"], result["unconfirmed"]), (3, 2, 1))
        self.assertTrue(result["message"])
        self.assertEqual(self.app.listing()["coze_active"], 0)
        for uid in self.ids:
            detail = self.app.detail(uid)
            self.assertNotEqual(detail["job_status"], "running")
            self.assertIsNone(detail["queue_position"])
            self.assertIsNone(detail["run_state"])
            self.assertIsNone(self.store.get(uid, self.app.scope)["job"])
        self.assertEqual(self.app.detail(first)["action"], "check")
        for uid in (second, third):
            self.assertIn(self.app.detail(uid)["action"], ("run", "retry"))
        again = self.app.stop_all()
        self.assertEqual((again["stopped"], again["queued"], again["unconfirmed"]), (0, 0, 0))
        self.release.set()
        self.app.pool.shutdown(wait=True)
        self.flow.generate.assert_called_once()
        self.assertFalse(self.app.detail(first)["has_generation"])
        self.assertEqual(self.app.detail(first)["action"], "check")

    def test_new_run_after_stop_preserves_previous_result_and_other_account(self):
        first, second, third = self.ids
        self.store.synchronize("other", self.catalog.list_products())
        foreign = self.store.listing("other")[0][0]["id"]
        self.store.claim(foreign, "other", "other-job")
        self.flow.generate = Mock(return_value={"titles": {"en_title": "Original"}})
        self.app.run(first)
        saved = self.wait_idle(first)
        self.flow.generate.side_effect = self.blocked
        self.app.run(second)
        self.assertTrue(self.entered.wait(2))
        self.app.rerun(first, {"last_run_at": saved["last_run_at"]})
        self.app.run(third)
        self.app.stop_all()
        self.assertEqual(self.store.get(foreign, "other")["job"], "other-job")
        self.assertEqual(self.app.detail(first)["generation_id"], saved["generation_id"])
        self.assertEqual(self.app.detail(first)["raw_result"], saved["raw_result"])
        self.flow.generate.side_effect = None
        self.flow.generate.return_value = {"titles": {"en_title": "Fresh result"}}
        self.release.set()
        self.app.run(third)
        self.assertEqual(self.wait_idle(third)["raw_result"], self.flow.generate.return_value)
        self.app.pool.shutdown(wait=True)
        self.assertEqual(self.flow.generate.call_count, 3)
        self.assertFalse(self.app.detail(second)["has_generation"])

    def test_stop_interrupts_cooldown_and_prevents_dispatch(self):
        uid = self.ids[0]
        self.flow.generate = Mock()
        with patch.dict(os.environ, COZE_COOLDOWN_SECONDS="100"):
            self.app._last_coze_finished = time.monotonic()
            self.app.run(uid)
            deadline = time.monotonic() + 2
            try:
                while self.app.detail(uid)["stage"] != "等待扣子频率冷却":
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.01)
            finally:
                result = self.app.stop_all()
        self.assertEqual((result["stopped"], result["unconfirmed"]), (1, 0))
        self.app.pool.shutdown(wait=True)
        self.flow.generate.assert_not_called()

    def test_stop_during_live_template_check_prevents_late_enqueue(self):
        uid = self.ids[0]
        self.app.mode = "live"
        original = self.catalog.detail
        def blocked_read(*args):
            self.blocked()
            return original(*args)
        self.catalog.detail = blocked_read
        self.catalog.generation_rules = Mock(return_value={})
        self.flow.generate = Mock()
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.app.run, uid)
            try:
                self.assertTrue(self.entered.wait(2))
                self.assertEqual(self.app.listing()["coze_active"], 1)
                self.assertEqual(self.app.stop_all()["stopped"], 1)
            finally:
                self.release.set()
            with self.assertRaisesRegex(RequestError, "已停止"):
                future.result(timeout=3)
        self.assertEqual(self.app.listing()["coze_active"], 0)
        self.assertIsNone(self.app.detail(uid)["last_run_at"])
        self.flow.generate.assert_not_called()

    def test_stop_during_preparation_never_dispatches(self):
        uid = self.ids[0]
        original = self.catalog.workflow_input

        def waiting(*args, **kwargs):
            self.blocked()
            return original(*args, **kwargs)

        self.catalog.workflow_input = waiting
        self.flow.generate = Mock()
        self.app.run(uid)
        self.assertTrue(self.entered.wait(2))
        result = self.app.stop_all()
        self.assertEqual((result["stopped"], result["unconfirmed"]), (1, 0))
        self.release.set()
        self.app.pool.shutdown(wait=True)
        self.flow.generate.assert_not_called()
        self.assertIn(self.app.detail(uid)["action"], ("run", "retry"))

    def test_explicit_rerun_of_same_item_survives_old_worker_exit(self):
        uid = self.ids[0]
        self.flow.generate = Mock(side_effect=self.blocked)
        self.app.run(uid)
        self.assertTrue(self.entered.wait(2))
        self.app.stop_all()
        stopped = self.app.detail(uid)
        self.flow.generate.side_effect = None
        self.flow.generate.return_value = {"titles": {"en_title": "Replacement"}}
        self.app.rerun(uid, {"last_run_at": stopped["last_run_at"]})
        self.release.set()
        self.wait_idle(uid)
        self.app.pool.shutdown(wait=True)
        self.assertEqual(self.flow.generate.call_count, 2)
        self.assertEqual(self.app.detail(uid)["raw_result"], self.flow.generate.return_value)

    def test_stop_preserves_known_async_execution_for_later_lookup(self):
        uid = self.ids[0]

        def started(_payload, on_started):
            on_started("123456")
            return self.blocked()

        self.flow.generate = Mock(side_effect=started)
        self.app.run(uid)
        self.assertTrue(self.entered.wait(2))
        self.app.stop_all()
        self.release.set()
        self.app.pool.shutdown(wait=True)
        row = self.store.get(uid, self.app.scope)
        self.assertEqual((row["action"], row["execute_id"]), ("check", "123456"))
        self.assertIsNone(row["raw_json"])

    def test_manual_image_cancellation_preserves_current_generation(self):
        uid = self.ids[0]
        self.flow.generate = Mock(return_value={"titles": {"en_title": "Original"}})
        self.app.run(uid)
        saved = self.wait_idle(uid)
        self.flow.image_config_error = Mock(return_value="")
        self.app.image_provider = Mock(concurrency=1)
        self.app.image_provider.ready_error.return_value = ""
        self.app.image_provider.edit.side_effect = lambda *_a, **_kw: self.blocked()
        self.app.image_vision = None
        self.app.configure_images({"mode": "smart", "generate_scenes": False})
        body = {"generation_id": saved["generation_id"], "action": "process"}
        fake_ocr = {"chinese_count": 3, "chinese": "大促特卖", "line_count": 1, "blocked_ad": False, "rows": [], "text": "大促特卖", "digest": "d"}
        with patch("backend.image_ocr.download_image", return_value=b"raw"), \
                patch("backend.image_ocr.fingerprint", side_effect=lambda b: f"fp-{id(b)}"), \
                patch("backend.image_ocr.inspect_chinese", return_value=fake_ocr), \
                ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.app.change_images, uid, body)
            try:
                self.assertTrue(self.entered.wait(2))
                self.assertEqual(self.app.stop_all()["stopped"], 1)
                self.assertNotEqual(self.app.detail(uid)["job_status"], "running")
            finally:
                self.release.set()
            with self.assertRaises(RequestError):
                future.result(timeout=3)
        self.app.image_provider.edit.assert_called_once()
        detail = self.app.detail(uid)
        self.assertEqual(detail["generation_id"], saved["generation_id"])
        self.assertEqual(detail["raw_result"], saved["raw_result"])
