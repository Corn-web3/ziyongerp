import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.miaoshou import Miaoshou, MiaoshouError, account_scope
from backend.miaoshou_accounts import MiaoshouAccountStore, mask_credential
from backend.storage import Store
from backend.workbench import RequestError, Workbench


class FakeCatalog:
    """In-memory multi-account catalog keyed by (app_key, sub_account_id)."""

    def __init__(self, datasets, *, app_key="", app_secret="", sub_account_id="", gate=None):
        self._datasets = datasets
        self._key = (app_key or "").strip()
        self._secret = (app_secret or "").strip()
        self._account = (sub_account_id or "").strip()
        self._gate = gate

    @property
    def configured(self):
        return bool(self._key and self._secret)

    def scope(self):
        return account_scope(self._key, self._account)

    def _entry(self):
        if not self.configured:
            raise MiaoshouError("缺少妙手配置")
        entry = self._datasets.get((self._key, self._account))
        if entry is None or entry.get("secret") != self._secret:
            raise MiaoshouError("请核对妙手应用 Key 与密钥。")
        return entry

    def test_connection(self):
        entry = self._entry()
        return {"ok": True, "total": len(entry["products"])}

    def list_products(self):
        if self._gate is not None:
            self._gate.wait(timeout=5)
        entry = self._entry()
        return [dict(item) for item in entry["products"]]

    def detail(self, shop_id, draft_id):
        entry = self._entry()
        item = next(p for p in entry["products"] if p["shop_id"] == str(shop_id) and p["draft_id"] == str(draft_id))
        return {
            "shopId": item["shop_id"], "detailId": item["draft_id"], "title": item["title"],
            "cid": item.get("cid", "100"), "categoryName": item.get("categoryName", "宠物碗"),
            "imgUrls": [], "multiLanguageTitleMap": {"en": ""},
        }

    def category_tree(self):
        return self._entry().get("tree", {})

    def generation_rules(self, shop_id, detail, **kwargs):
        return {}

    def workflow_input(self, shop_id, draft_id, detail, **kwargs):
        return {"detail": detail, "rules": {}}

    def return_generated(self, shop_id, draft_id, before, result, **kwargs):
        return "妙手已确认保存当前商品草稿。"


class FakeWorkflow:
    ready = True
    token = "fake-coze-token"
    smart_id = "smart-1"

    def image_config_error(self):
        return ""

    def generate(self, payload, on_started=None):
        detail = payload["detail"]
        return {
            "source_meta": {"shop_id": detail["shopId"], "detail_id": detail["detailId"]},
            "titles": {"zh_title": detail["title"], "en_title": f"EN {detail['title']}"},
        }


def wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class MiaoshouAccountStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_auto_seeds_default_account_preserving_exact_legacy_scope(self):
        settings_path = self.root / "legacy_settings.json"
        settings_path.write_text(json.dumps({
            "miaoshou_app_key": "legacy-key-12345678",
            "miaoshou_app_secret": "legacy-secret-abcdef",
            "miaoshou_sub_account_id": "99",
        }), encoding="utf-8")
        with patch.dict(os.environ, {"MIAOSHOU_SETTINGS_PATH": str(settings_path)}, clear=True):
            legacy_scope = Miaoshou().scope()
            accounts_path = self.root / "miaoshou_accounts.json"
            store = MiaoshouAccountStore(accounts_path)
        self.assertTrue(accounts_path.is_file())
        self.assertEqual(accounts_path.stat().st_mode & 0o777, 0o600)
        active_id, items = store.list_public()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], active_id)
        self.assertEqual(items[0]["scope"], legacy_scope)
        self.assertEqual(items[0]["app_key_masked"], mask_credential("legacy-key-12345678"))
        self.assertNotIn("legacy-secret-abcdef", json.dumps(items))

    def test_create_update_duplicate_protection_and_persistence(self):
        path = self.root / "miaoshou_accounts.json"
        store = MiaoshouAccountStore(path, seed_defaults=False)
        self.assertEqual(store.list_public(), (None, []))
        first = store.create(name="主账号", app_key="app-key-one-1111", app_secret="secret-one", sub_account_id="")
        second = store.create(name="二号账号", app_key="app-key-two-2222", app_secret="secret-two", sub_account_id="8", activate=False)
        self.assertEqual(store.active_account()["id"], first["id"])
        # Duplicate (app_key, sub_account_id) is rejected.
        with self.assertRaises(LookupError):
            store.create(name="重复账号", app_key="app-key-one-1111", app_secret="another-secret", sub_account_id="")
        # Same app_key with a different sub_account_id is a distinct scope and allowed.
        third = store.create(name="主账号子号", app_key="app-key-one-1111", app_secret="secret-one", sub_account_id="12", activate=False)
        self.assertNotEqual(third["id"], first["id"])
        # Updating name with blank key/secret keeps saved credentials intact.
        renamed = store.update(first["id"], name="主账号（宠物店）", app_key="", app_secret="")
        self.assertEqual(renamed["app_key"], "app-key-one-1111")
        self.assertEqual(renamed["app_secret"], "secret-one")
        # Reloading from disk preserves everything.
        reloaded = MiaoshouAccountStore(path, seed_defaults=False)
        active_id, public_items = reloaded.list_public()
        self.assertEqual(active_id, first["id"])
        self.assertEqual([a["name"] for a in public_items], ["主账号（宠物店）", "二号账号", "主账号子号"])
        self.assertNotIn("secret-one", json.dumps(public_items))
        self.assertNotIn("secret-two", json.dumps(public_items))
        # Deleting active account falls back to next remaining account.
        was_active, next_active = reloaded.delete(first["id"])
        self.assertTrue(was_active)
        self.assertEqual(next_active["id"], second["id"])


class WorkbenchMultiAccountTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.datasets = {
            ("key-account-1", ""): {
                "secret": "secret-1",
                "products": [
                    {"shop_id": "1001", "draft_id": "5001", "shop_name": "一号宠物店", "title": "一号店猫碗", "image_url": "", "cid": "101"},
                    {"shop_id": "1001", "draft_id": "5002", "shop_name": "一号宠物店", "title": "一号店猫砂盆", "image_url": "", "cid": "102"},
                ],
                "tree": {"1": {"cid": "101", "nameChinese": "猫碗类目"}},
            },
            ("key-account-2", ""): {
                "secret": "secret-2",
                "products": [
                    # Deliberately reuse same shop_id/draft_id to verify strict scope isolation!
                    {"shop_id": "1001", "draft_id": "5001", "shop_name": "二号家居店", "title": "二号店折叠凳", "image_url": "", "cid": "201"},
                ],
                "tree": {"1": {"cid": "201", "nameChinese": "家具类目"}},
            },
        }
        self.store = Store(self.root / "live.sqlite3")
        self.accounts = MiaoshouAccountStore(self.root / "miaoshou_accounts.json", seed_defaults=False)
        self.acc1 = self.accounts.create(name="一号账号", app_key="key-account-1", app_secret="secret-1", activate=True)
        self.sync_gate = None

        def factory(**kwargs):
            return FakeCatalog(self.datasets, gate=self.sync_gate, **kwargs)

        self.factory = factory
        catalog = factory(app_key=self.acc1["app_key"], app_secret=self.acc1["app_secret"], sub_account_id="")
        self.app = Workbench(self.store, catalog, FakeWorkflow(), "live",
                             accounts=self.accounts, catalog_factory=factory)
        self.addCleanup(lambda: self.app.pool.shutdown(wait=True))

    def test_runtime_account_switch_isolates_products_generations_guides_and_settings(self):
        # Initial sync loads account 1's 2 products.
        self.app.listing()
        self.assertTrue(wait_until(lambda: not self.app.syncing and len(self.app.listing()["items"]) == 2))
        listing1 = self.app.listing()
        self.assertEqual([p["title"] for p in listing1["items"]], ["一号店猫碗", "一号店猫砂盆"])
        p1_id = listing1["items"][0]["id"]

        # Run a generation and customize guide + image settings on account 1.
        self.app.run(p1_id)
        self.assertTrue(wait_until(lambda: self.app.detail(p1_id)["status"] == "completed"))
        self.app.configure_guide({"shop_id": "1001", "cid": "101", "name": "a1.pdf", "url": "https://example.org/a1.pdf"})
        self.app.configure_images({"mode": "stable", "review_limit": 20})

        # Add account 2 and immediately switch to it; it auto-syncs account 2's products.
        state = self.app.create_miaoshou_account({
            "name": "二号账号", "app_key": "key-account-2", "app_secret": "secret-2", "activate": True,
        })
        acc2_id = state["active_id"]
        self.assertNotEqual(acc2_id, self.acc1["id"])
        self.assertTrue(wait_until(lambda: not self.app.syncing and len(self.app.listing()["items"]) == 1))

        listing2 = self.app.listing()
        self.assertEqual([p["title"] for p in listing2["items"]], ["二号店折叠凳"])
        p2_id = listing2["items"][0]["id"]
        # Same shop_id+draft_id produces a DIFFERENT product id under account 2's scope.
        self.assertNotEqual(p1_id, p2_id)
        self.assertFalse(listing2["items"][0]["has_generation"])
        with self.assertRaises(KeyError):
            self.app.detail(p1_id)
        # Category guide and image settings are isolated per account.
        guides2 = self.app.guide_settings()["categories"]
        self.assertFalse(any(g.get("url") == "https://example.org/a1.pdf" for g in guides2))
        self.assertEqual(self.app.image_settings()["settings"]["review_limit"], 15)

        # Verify sidebar stats accurately summarize BOTH accounts from SQLite.
        accounts_by_name = {a["name"]: a for a in listing2["miaoshou"]["accounts"]}
        self.assertEqual(accounts_by_name["一号账号"]["stats"]["total"], 2)
        self.assertEqual(accounts_by_name["一号账号"]["stats"]["completed"], 1)
        self.assertEqual(accounts_by_name["一号账号"]["stats"]["shops"], ["一号宠物店"])
        self.assertEqual(accounts_by_name["二号账号"]["stats"]["total"], 1)
        self.assertEqual(accounts_by_name["二号账号"]["stats"]["completed"], 0)
        self.assertEqual(accounts_by_name["二号账号"]["stats"]["shops"], ["二号家居店"])

        # Switching back to account 1 immediately restores its cached products and completed generation!
        self.app.activate_miaoshou_account(self.acc1["id"])
        restored = self.app.listing()
        self.assertFalse(restored["syncing"])
        self.assertEqual([p["title"] for p in restored["items"]], ["一号店猫碗", "一号店猫砂盆"])
        self.assertTrue(restored["items"][0]["has_generation"])
        self.assertEqual(self.app.image_settings()["settings"]["review_limit"], 20)

    def test_switch_is_blocked_while_sync_or_writeback_is_in_progress_but_rename_is_allowed(self):
        self.app.listing()
        self.assertTrue(wait_until(lambda: not self.app.syncing and len(self.app.listing()["items"]) == 2))
        self.app.create_miaoshou_account({
            "name": "二号账号", "app_key": "key-account-2", "app_secret": "secret-2", "activate": False,
        })
        acc2_id = next(a["id"] for a in self.app.miaoshou_accounts_state()["accounts"] if a["name"] == "二号账号")

        # Hold sync mid-flight.
        gate = threading.Event()
        self.app.catalog._gate = gate
        self.app.sync()
        try:
            self.assertFalse(self.app.miaoshou_accounts_state()["can_switch"])
            with self.assertRaises(RequestError) as caught:
                self.app.activate_miaoshou_account(acc2_id)
            self.assertEqual(caught.exception.status, 409)
            # Renaming without changing credentials still succeeds while syncing.
            renamed = self.app.update_miaoshou_account(self.acc1["id"], {"name": "一号主店"})
            self.assertEqual(next(a["name"] for a in renamed["accounts"] if a["id"] == self.acc1["id"]), "一号主店")
        finally:
            gate.set()
            self.app.catalog._gate = None
        self.assertTrue(wait_until(lambda: not self.app.syncing))

        # Running writeback in DB also blocks switching.
        p1_id = self.app.listing()["items"][0]["id"]
        self.app.run(p1_id)
        self.assertTrue(wait_until(lambda: self.app.detail(p1_id)["status"] == "completed"))
        attempt, _ = self.store.claim_writeback(p1_id, self.app.scope)
        try:
            self.assertFalse(self.app.miaoshou_accounts_state()["can_switch"])
            with self.assertRaises(RequestError) as caught:
                self.app.activate_miaoshou_account(acc2_id)
            self.assertEqual(caught.exception.status, 409)
            self.assertIn("回传", str(caught.exception))
        finally:
            self.store.finish_writeback(p1_id, attempt, "success", "ok")
        self.assertTrue(self.app.miaoshou_accounts_state()["can_switch"])

    def test_connection_probe_and_non_destructive_delete(self):
        ok = self.app.test_miaoshou_account({"app_key": "key-account-2", "app_secret": "secret-2"})
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["total"], 1)
        # Saved account probe reuses stored secret when omitted.
        ok_saved = self.app.test_miaoshou_account({"account_id": self.acc1["id"]})
        self.assertTrue(ok_saved["ok"])
        self.assertEqual(ok_saved["total"], 2)
        with self.assertRaises(RequestError) as bad:
            self.app.test_miaoshou_account({"app_key": "key-account-2", "app_secret": "wrong-secret"})
        self.assertEqual(bad.exception.status, 502)

        # Sync account 1, delete its config, then re-add the same credentials -> DB history is preserved!
        self.app.listing()
        self.assertTrue(wait_until(lambda: not self.app.syncing and len(self.app.listing()["items"]) == 2))
        state = self.app.delete_miaoshou_account(self.acc1["id"])
        self.assertFalse(state["configured"])
        self.assertEqual(state["accounts"], [])
        self.assertEqual(self.app.listing()["items"], [])
        # Re-add same credentials: immediately reconnects to preserved products without losing data.
        self.app.create_miaoshou_account({
            "name": "重新绑定的一号", "app_key": "key-account-1", "app_secret": "secret-1", "activate": True,
        })
        self.assertEqual(len(self.app.listing()["items"]), 2)
