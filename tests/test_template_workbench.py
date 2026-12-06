import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from backend.demo import DemoCatalog, DemoWorkflow
from backend.miaoshou import MiaoshouGlobalError
from backend.storage import Store, encode
from backend.template_editor import open_template_editor
from backend.workbench import RequestError, Workbench


class TemplateWorkbenchTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        path = Path(root.name) / 'work.sqlite'
        self.catalog = DemoCatalog(path)
        self.app = Workbench(Store(path), self.catalog, DemoWorkflow(self.catalog), "demo")
        self.addCleanup(self.app.pool.shutdown)

    def wait_for_audit(self):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            page = self.app.listing()
            if not page["syncing"] and page["template_audit"]["status"] != "running":
                return page["template_audit"]
            time.sleep(.01)
        self.fail("Audit timed out")

    def test_first_sync_then_recheck_after_creation(self):
        with patch.object(self.catalog, "size_templates") as initial_query:
            self.assertEqual(self.wait_for_audit()["pending_count"], 3)
            self.app.sync()
            self.wait_for_audit()
            initial_query.assert_not_called()
        self.app.recheck_templates()
        initial = self.wait_for_audit()
        self.assertEqual(initial["product_count"], 3)
        self.assertEqual(initial["category_count"], 1)
        self.assertEqual(len(initial["items"]), 1)
        with self.assertRaises(RequestError):
            self.app.open_editor({"cid": "1"})  # demo stays isolated
        with patch.object(self.catalog, "size_templates", return_value={"sizeTemplateList": [
                {"sizeTemplateId": 2, "sizeTemplateSource": "erp"}]}) as lookup:
            self.app.recheck_templates()
            self.assertEqual(self.wait_for_audit()["items"], [])
            lookup.assert_called_once_with("1")

    def test_restart_and_refresh_reuse_database_without_any_template_calls(self):
        self.wait_for_audit()
        self.app.recheck_templates()
        checked = self.wait_for_audit()
        self.assertTrue(checked["checked_at"])
        with patch.object(self.catalog, "list_products", wraps=self.catalog.list_products) as listing, \
                patch.object(self.catalog, "detail") as detail, \
                patch.object(self.catalog, "size_templates") as templates, \
                patch.object(self.catalog, "category_rules") as rules:
            self.app = Workbench(Store(self.app.store.path), self.catalog, DemoWorkflow(self.catalog), "demo")
            self.addCleanup(self.app.pool.shutdown)
            for _ in range(5):
                self.assertEqual(self.wait_for_audit(), checked)
            listing.assert_not_called()
            self.app.sync()
            self.assertEqual(self.wait_for_audit(), checked)
            listing.assert_called_once()
            templates.assert_not_called()
            detail.assert_not_called()
            rules.assert_not_called()
            self.assertEqual(self.app.store.template_index("another-account")["templates"], {})

    def test_upgrade_seeds_known_drafts_and_templates_but_never_revives_a_deleted_template(self):
        store, scope = self.app.store, "previous-account"
        store.synchronize(scope, [{"shop_id": "1", "draft_id": "2", "shop_name": "店铺", "title": "商品"}])
        detail = {"cid": 7}
        rules = {"requiredSizeTemplate": True, "sizeChartTemplate": {
            "status": "selected", "sizeTemplateId": "77", "sizeTemplateSource": "erp", "name": "已有模板"}}
        with store.transaction() as db:
            db.execute("UPDATE products SET before_json=?, input_json=? WHERE scope=?",
                       (encode(detail), encode({"detail": detail, "rules": rules}), scope))
        index = store.template_index(scope)
        self.assertEqual(index["drafts"], {"1:2": "7"})
        self.assertEqual(index["templates"]["7"][0]["name"], "已有模板")
        index["templates"]["7"] = []
        store.save_template_index(scope, index)
        self.assertEqual(Store(store.path).template_index(scope)["templates"]["7"], [])

    def test_inflight_audit_rejects_overlapping_requests_and_keeps_results(self):
        started, release = threading.Event(), threading.Event()

        def blocked(cid):
            started.set()
            release.wait(4)
            return {"sizeTemplateList": [{"sizeTemplateId": "5", "sizeTemplateSource": "erp"}]}

        self.wait_for_audit()
        with patch.object(self.catalog, "size_templates", side_effect=blocked) as lookup, \
                patch.object(self.catalog, "list_products") as listing:
            self.app.recheck_templates()
            try:
                self.assertTrue(started.wait(3))
                for action in (self.app.sync, self.app.recheck_templates,
                               lambda: self.app.recheck_templates(refresh_all=True, refresh_categories=True)):
                    with self.assertRaises(RequestError) as caught:
                        action()
                    self.assertEqual(caught.exception.status, 409)
                self.assertEqual(self.app.listing()["template_audit"]["status"], "running")
                listing.assert_not_called()
            finally:
                release.set()
            checked = self.wait_for_audit()
            self.assertEqual((checked["product_count"], checked["items"], checked["pending_count"]), (3, [], 0))
            self.assertFalse(self.app.recheck_templates())
            self.assertEqual(self.wait_for_audit(), checked)
            lookup.assert_called_once_with("1")

    def test_product_refresh_rejects_template_check(self):
        started, release = threading.Event(), threading.Event()
        products = self.catalog.list_products()

        def blocked():
            started.set()
            release.wait(4)
            return products

        with patch.object(self.catalog, "list_products", side_effect=blocked), \
                patch.object(self.catalog, "size_templates") as lookup:
            self.app.sync()
            try:
                self.assertTrue(started.wait(3))
                with self.assertRaises(RequestError) as caught:
                    self.app.recheck_templates(refresh_all=True)
                self.assertEqual(caught.exception.status, 409)
                self.assertTrue(self.app.listing()["syncing"])
            finally:
                release.set()
            self.assertEqual(self.wait_for_audit()["pending_count"], 3)
            lookup.assert_not_called()

    def test_full_refresh_keeps_only_evidence_newer_than_each_category_lookup(self):
        rows = [dict(row, cid=str(i)) for i, row in enumerate(self.catalog.list_products(), 1)]
        started, release = threading.Event(), threading.Event()

        def lookup(cid):
            if cid == "2":
                started.set()
                release.wait(4)
                return {"sizeTemplateList": [{"sizeTemplateId": "5", "sizeTemplateSource": "erp"}]}
            return {"sizeTemplateList": []}

        with patch.object(self.catalog, "list_products", return_value=rows), \
                patch.object(self.catalog, "detail") as details, \
                patch.object(self.catalog, "size_templates", side_effect=lookup) as templates, \
                patch.object(self.catalog, "category_rules", wraps=self.catalog.category_rules) as rules:
            self.wait_for_audit()
            self.app.recheck_templates(refresh_all=True)
            try:
                self.assertTrue(started.wait(3))
                # Generation sees a template after the first lookup but before the third.
                for row in (rows[0], rows[2]):
                    self.app._remember_template(row["shop_id"], row["draft_id"], row, {
                        "requiredSizeTemplate": True, "sizeChartTemplate": {
                            "status": "selected", "sizeTemplateId": "7", "sizeTemplateSource": "erp"}})
            finally:
                release.set()
            checked = self.wait_for_audit()
            self.assertEqual((checked["status"], checked["issues"], checked["pending_count"]), ("done", [], 0))
            self.assertEqual([item["cid"] for item in checked["items"]], ["3"])
            self.assertEqual(templates.call_args_list, [call("1"), call("2"), call("3")])
            self.assertEqual(rules.call_args_list, [call(rows[0]["shop_id"], "1"), call(rows[2]["shop_id"], "3")])
            details.assert_not_called()
            saved = self.app.store.template_index(self.app.scope)["templates"]
            self.assertEqual(saved["1"][0]["id"], "7")
            self.assertEqual(saved["3"], [])

    def test_bad_credentials_stop_after_one_request_for_35_products(self):
        rows = [dict(shop_id="1", shop_name="店铺", draft_id=str(i), title="商品") for i in range(1, 36)]
        with patch.object(self.catalog, "list_products", return_value=rows), \
                patch.object(self.catalog, "detail", side_effect=MiaoshouGlobalError("密钥无效")) as detail, \
                patch.object(self.catalog, "size_templates") as lookup:
            self.wait_for_audit()
            self.app.recheck_templates()
            failed = self.wait_for_audit()
            self.assertEqual((failed["status"], failed["error"], failed["checked_at"]), ("error", "密钥无效", None))
            self.assertEqual((len(failed["issues"]), failed["pending_count"]), (1, 34))
            detail.assert_called_once()
            lookup.assert_not_called()

    def test_partial_check_survives_restart_and_retries_only_unresolved_categories(self):
        rows = [dict(row, cid=str(i)) for i, row in enumerate(self.catalog.list_products(), 1)]
        covered = {"sizeTemplateList": [{"sizeTemplateId": 5, "sizeTemplateSource": "erp"}]}
        with patch.object(self.catalog, "list_products", return_value=rows), \
                patch.object(self.catalog, "size_templates",
                             side_effect=[covered, MiaoshouGlobalError("已限流")]) as lookup:
            self.wait_for_audit()
            self.app.recheck_templates()
            failed = self.wait_for_audit()
            self.assertEqual((failed["status"], failed["checked_at"]), ("error", None))
            self.assertEqual([args[0][0] for args in lookup.call_args_list], ["1", "2"])
        with patch.object(self.catalog, "detail") as details, \
                patch.object(self.catalog, "size_templates", return_value=covered) as lookup:
            self.app = Workbench(Store(self.app.store.path), self.catalog, DemoWorkflow(self.catalog), "demo")
            self.addCleanup(self.app.pool.shutdown)
            reopened = self.wait_for_audit()
            self.assertEqual((len(reopened["issues"]), reopened["pending_count"]), (1, 1))
            lookup.assert_not_called()
            self.app.recheck_templates()
            checked = self.wait_for_audit()
            self.assertEqual((checked["issues"], checked["pending_count"], checked["items"]), ([], 0, []))
            self.assertTrue(checked["checked_at"])
            self.assertCountEqual([args[0][0] for args in lookup.call_args_list], ["2", "3"])
            details.assert_not_called()

    def test_interrupted_full_refresh_resumes_unvisited_cached_categories_after_restart(self):
        rows = [dict(row, cid=str(i)) for i, row in enumerate(self.catalog.list_products(), 1)]
        covered = {"sizeTemplateList": [{"sizeTemplateId": 5, "sizeTemplateSource": "erp"}]}
        with patch.object(self.catalog, "list_products", return_value=rows) as listing, \
                patch.object(self.catalog, "detail") as details, \
                patch.object(self.catalog, "category_rules", wraps=self.catalog.category_rules) as rules, \
                patch.object(self.catalog, "size_templates", return_value=covered) as lookup:
            self.wait_for_audit()
            self.app.recheck_templates()
            initial = self.wait_for_audit()
            self.assertEqual(lookup.call_args_list, [call("1"), call("2"), call("3")])
            self.assertTrue(initial["checked_at"])
            self.assertFalse(self.app.recheck_templates())

            lookup.reset_mock()
            lookup.side_effect = [covered, MiaoshouGlobalError("已限流")]
            self.app.recheck_templates(refresh_all=True)
            failed = self.wait_for_audit()
            self.assertEqual((failed["status"], failed["checked_at"]), ("error", initial["checked_at"]))
            self.assertEqual(lookup.call_args_list, [call("1"), call("2")])
            rules.assert_not_called()

            lookup.reset_mock()
            lookup.side_effect = [covered, {"sizeTemplateList": []}]
            self.app = Workbench(Store(self.app.store.path), self.catalog, DemoWorkflow(self.catalog), "demo")
            self.addCleanup(self.app.pool.shutdown)
            reopened = self.wait_for_audit()
            self.assertEqual([issue["cid"] for issue in reopened["issues"]], ["2"])
            self.assertEqual((reopened["pending_count"], reopened["items"]), (1, []))
            lookup.assert_not_called()
            self.assertTrue(self.app.recheck_templates())
            checked = self.wait_for_audit()
            self.assertEqual((checked["status"], checked["issues"], checked["pending_count"]), ("done", [], 0))
            self.assertEqual([item["cid"] for item in checked["items"]], ["3"])
            self.assertEqual(lookup.call_args_list, [call("2"), call("3")])
            rules.assert_called_once_with(rows[2]["shop_id"], "3")
            listing.assert_called_once_with()
            details.assert_not_called()

    @patch("backend.workbench.open_template_editor")
    def test_editor_only_accepts_current_gap_and_uses_server_category_path(self, editor):
        self.app.mode = "live"
        self.catalog.category_tree = Mock(return_value={
            "1": {"cid": "1", "nameChinese": "宠物碗"}})
        self.wait_for_audit()
        self.app.recheck_templates()
        self.wait_for_audit()
        for invalid in ({}, {"cid": "2"}, {"cid": "1", "url": "https://example.org"}, {"cid": 1}):
            with self.assertRaises(RequestError):
                self.app.open_editor(invalid)
        editor.assert_not_called()
        editor.return_value = {"opened": True, "selected": True}
        self.assertTrue(self.app.open_editor({"cid": "1"})["selected"])
        editor.assert_called_once_with("宠物碗")
        editor.side_effect = OSError("sensitive local details")
        with self.assertRaises(RequestError) as failure:
            self.app.open_editor({"cid": "1"})
        self.assertEqual(failure.exception.status, 502)
        self.assertEqual(failure.exception.code, "template_editor_unavailable")
        self.assertNotIn("sensitive", str(failure.exception))

    @patch("backend.template_editor.subprocess.run")
    def test_browser_receipts_and_timeout(self, run):
        for stdout, stderr, selected in (("", "editor:selected\n", True), ("editor:open\n", "", False)):
            run.return_value = subprocess.CompletedProcess([], 0, stdout, stderr)
            self.assertEqual(open_template_editor("宠物用品 > 猫项链"), {"opened": True, "selected": selected})
        run.return_value.stdout = ""
        with self.assertRaises(OSError):
            open_template_editor("")
        run.side_effect = subprocess.TimeoutExpired("ego-browser", 45)
        with self.assertRaises(OSError):
            open_template_editor("宠物用品")
