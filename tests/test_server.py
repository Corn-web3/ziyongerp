import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from backend.server import make_handler


class MemorySocket:
    def __init__(self, request):
        self.request = request
        self.sent = bytearray()

    def makefile(self, *args):
        return io.BytesIO(self.request)

    def sendall(self, message):
        self.sent.extend(message)


class ServerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.token_path = self.root / "coze.token"
        self.app = SimpleNamespace(mode="live", workflow=SimpleNamespace(token=""),
                                   listing=lambda: {"items": []})

    def request(self, method, path, payload=None, origin="http://127.0.0.1:8786", managed=False):
        body = json.dumps(payload).encode() if payload is not None else b""
        headers = f"{method} {path} HTTP/1.0\r\nHost: 127.0.0.1:8786\r\nOrigin: {origin}\r\n"
        headers += f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
        sock = MemorySocket(headers.encode() + body)
        make_handler(self.app, self.root / "dist", self.token_path, managed)(sock, ("127.0.0.1", 1), None)
        head, result = bytes(sock.sent).split(b"\r\n\r\n", 1)
        return int(head.split()[1]), json.loads(result)

    def test_coze_stop_all_only_accepts_a_local_empty_post(self):
        result = dict(stopped=3, queued=2, unconfirmed=1, message="已停止本地任务")
        self.app.stop_all = Mock(return_value=result)
        path = "/api/coze/stop-all"
        self.assertEqual(self.request("GET", path)[0], 404)
        self.assertEqual(self.request("POST", path, {}, origin="https://example.org")[0], 403)
        self.assertEqual(self.request("POST", path, {"scope": "foreign"})[0], 400)
        self.app.stop_all.assert_not_called()
        self.assertEqual(self.request("POST", path, {}), (200, result))
        self.app.stop_all.assert_called_once_with()

    def test_guide_settings_use_local_json_api(self):
        settings = {"shops": [], "categories": []}
        self.app.guide_settings = Mock(return_value=settings)
        self.app.configure_guide = Mock(return_value=settings)
        path = "/api/guide-settings"
        self.assertEqual(self.request("GET", path), (200, settings))
        body = dict(shop_id="1", cid="3", name="说明书.pdf", url="https://example.org/manual.pdf")
        self.assertEqual(self.request("POST", path, body, origin="https://example.org")[0], 403)
        self.assertEqual(self.request("POST", path, body), (200, settings))
        self.app.configure_guide.assert_called_once_with(body)

    def test_token_is_write_only_persistent_and_replaceable(self):
        for value in ("first-test-token", "second-test-token"):
            status, result = self.request("POST", "/api/config/coze", {"token": value})
            self.assertEqual((status, result), (200, {"saved": True}))
            self.assertEqual(self.app.workflow.token, value)
            self.assertEqual(self.token_path.read_text(), value)
            self.assertEqual(self.token_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.request("GET", "/api/config/coze")[0], 404)
        self.assertNotIn("second-test-token", str(self.request("GET", "/api/products")))

    def test_token_from_environment_cannot_be_replaced(self):
        self.assertEqual(self.request("POST", "/api/config/coze", {"token":"replacement"}, managed=True)[0], 409)
        self.assertFalse(self.token_path.exists())

    def test_rejects_other_origins_without_saving(self):
        self.assertEqual(self.request("POST", "/api/config/coze", {"token":"example"},
                                      origin="https://example.org")[0], 403)
        self.assertFalse(self.token_path.exists())

    def test_batch_template_audit_is_removed_and_editor_requires_local_post(self):
        self.app.open_editor = Mock(return_value={"opened": True, "selected": True})
        path = "/api/template-audit"
        for body in ({}, {"refresh_all": True}):
            self.assertEqual(self.request("POST", path, body)[0], 404)
        body = {"cid": "40284"}
        self.assertEqual(self.request("GET", path + "/open")[0], 404)
        self.assertEqual(self.request("POST", path + "/open", body, origin="https://example.org")[0], 403)
        self.app.open_editor.assert_not_called()
        self.assertEqual(self.request("POST", path + "/open", body), (200, {"opened": True, "selected": True}))
        self.app.open_editor.assert_called_once_with(body)

    def test_original_draft_route_is_read_only(self):
        uid = "a" * 32
        draft = {"shopId": "123", "detailId": "456", "title": "原商品"}
        self.app.original = Mock(return_value={"draft": draft})
        self.app.run = Mock()
        path = f"/api/products/{uid}/original"
        self.assertEqual(self.request("GET", path), (200, {"draft": draft}))
        self.assertEqual(self.request("POST", path, {})[0], 404)
        self.app.original.assert_called_once_with(uid)
        self.app.run.assert_not_called()

    def test_image_settings_and_generation_scoped_actions_are_local_only(self):
        uid = "a" * 32
        path = f"/api/products/{uid}/images"
        config = {"settings": {"mode": "stable"}, "ready": True}
        self.app.image_settings = Mock(return_value=config)
        self.app.configure_images = Mock(return_value=config)
        self.app.change_images = Mock(return_value={"generation_id": "new"})
        self.assertEqual(self.request("GET", "/api/image-settings"), (200, config))
        self.assertEqual(self.request("POST", "/api/image-settings", config["settings"]), (200, config))
        self.app.configure_images.assert_called_once_with(config["settings"])
        body = {"generation_id": "old", "action": "upload", "file": "x" * 6000}
        self.assertEqual(self.request("GET", path)[0], 404)
        self.assertEqual(self.request("POST", path, body, origin="https://wrong.example")[0], 403)
        self.assertEqual(self.request("POST", f"/api/products/{uid}/run", {"file": "x" * 70000})[0], 413)
        self.app.change_images.assert_not_called()
        self.assertEqual(self.request("POST", path, body), (200, {"generation_id": "new"}))
        self.app.change_images.assert_called_once_with(uid, body)

    def test_conflicting_requests_and_browser_failure_have_distinct_responses(self):
        from backend.workbench import RequestError
        path = "/api/template-audit"
        conflict = RequestError("请稍后再试", 409)
        self.app.sync = Mock(side_effect=conflict)
        self.app.open_editor = Mock(side_effect=conflict)
        for route, body in (("/api/sync", {}), (path + "/open", {"cid": "1"})):
            self.assertEqual(self.request("POST", route, body), (409, {"error": "请稍后再试"}))
        self.app.open_editor.side_effect = RequestError("无法打开", 502, code="template_editor_unavailable")
        self.assertEqual(self.request("POST", path + "/open", {"cid": "1"}),
                         (502, {"error": "无法打开", "code": "template_editor_unavailable"}))

    def test_preflight_is_a_separate_local_post_never_a_write(self):
        uid = "b" * 32
        path = f"/api/products/{uid}/preflight"
        body = {"generation_id": "test-generation"}
        reply = {"preflight": {"status": "running"}}
        self.app.preflight = Mock(return_value=reply)
        self.app.writeback = Mock()
        self.assertEqual(self.request("GET", path)[0], 404)
        self.assertEqual(self.request("POST", path, body, origin="https://example.org")[0], 403)
        self.assertEqual(self.request("POST", path, body), (202, reply))
        self.app.preflight.assert_called_once_with(uid, body)
        self.app.writeback.assert_not_called()

    def test_rerun_submits_the_displayed_attempt_to_a_separate_endpoint(self):
        uid = "a" * 32
        self.app.rerun = Mock(return_value={"job_status": "running"})
        body = {"last_run_at": "2026-12-05T12:00:00+00:00"}
        path = f"/api/products/{uid}/rerun"
        self.assertEqual(self.request("GET", path)[0], 404)
        self.assertEqual(self.request("POST", path, body), (202, {"job_status": "running"}))
        self.app.rerun.assert_called_once_with(uid, body)

    def test_generation_preflight_can_request_creation_or_selection_before_dispatch(self):
        from backend.workbench import RequestError
        uid = "a" * 32
        path = f"/api/products/{uid}/run"
        template = {"cid": "3", "category_name": "宠物窝", "category_path": "宠物用品 > 宠物窝"}
        self.app.run = Mock()
        for code in ("size_template_missing", "size_template_incompatible", "size_template_choice", "sale_size_blocked"):
            self.app.run.side_effect = RequestError("请确认模板", 409, code=code, template=template)
            self.assertEqual(self.request("POST", path, {}),
                             (409, {"code": code, "error": "请确认模板", "template": template}))
        self.app.run.side_effect = None
        self.app.run.return_value = {"job_status": "running"}
        choice = {"template_choice": {"cid": "3", "sizeTemplateId": "4", "sizeTemplateSource": "erp"}}
        self.assertEqual(self.request("POST", path, choice)[0], 202)
        self.app.run.assert_called_with(uid, choice)
        sale_choice = {"sale_size_choice": {"cid": "3", "axis_name": "尺码", "rows": [{"sku_key": ";a;", "size_vid": 1}]}}
        self.assertEqual(self.request("POST", path, sale_choice)[0], 202)
        self.app.run.assert_called_with(uid, sale_choice)
        self.assertEqual(self.request("POST", path, {**choice, "skip": True})[0], 400)

    def test_writeback_route_preserves_business_receipt_and_error(self):
        from backend.workbench import RequestError
        uid = "b" * 32
        path = f"/api/products/{uid}/writeback"
        body = {"generation_id": "test-generation"}
        self.app.writeback = Mock(return_value={"writeback": {"status": "success", "message": "草稿已保存"}})
        self.assertEqual(self.request("GET", path)[0], 404)
        self.assertEqual(self.request("POST", path, body)[1]["writeback"]["status"], "success")
        receipt = {"status": "failed", "message": "此店铺缺少编辑权限"}
        self.app.writeback.side_effect = RequestError(receipt["message"], 502, receipt)
        self.assertEqual(self.request("POST", path, body), (502, {"error": receipt["message"], "writeback": receipt}))
        self.app.writeback.assert_called_with(uid, body)

    def test_miaoshou_account_routes_are_local_json_only(self):
        aid = "c" * 32
        state = {"active_id": aid, "configured": True, "can_switch": True, "busy_reason": "", "accounts": []}
        self.app.miaoshou_accounts_state = Mock(return_value=state)
        self.app.create_miaoshou_account = Mock(return_value=state)
        self.app.update_miaoshou_account = Mock(return_value=state)
        self.app.activate_miaoshou_account = Mock(return_value=state)
        self.app.delete_miaoshou_account = Mock(return_value=state)
        self.app.test_miaoshou_account = Mock(return_value={"ok": True, "total": 2, "message": "连接成功"})
        self.assertEqual(self.request("GET", "/api/miaoshou/accounts"), (200, state))
        body = {"name": "二号账号", "app_key": "k2", "app_secret": "s2", "activate": True}
        self.assertEqual(self.request("POST", "/api/miaoshou/accounts", body, origin="https://example.org")[0], 403)
        self.assertEqual(self.request("POST", "/api/miaoshou/accounts", body), (200, state))
        self.app.create_miaoshou_account.assert_called_once_with(body)
        self.assertEqual(self.request("POST", "/api/miaoshou/accounts/test", {"app_key": "k2", "app_secret": "s2"}),
                         (200, {"ok": True, "total": 2, "message": "连接成功"}))
        self.assertEqual(self.request("POST", f"/api/miaoshou/accounts/{aid}", {"name": "改名"}), (200, state))
        self.app.update_miaoshou_account.assert_called_once_with(aid, {"name": "改名"})
        self.assertEqual(self.request("POST", f"/api/miaoshou/accounts/{aid}/activate", {"extra": 1})[0], 400)
        self.assertEqual(self.request("POST", f"/api/miaoshou/accounts/{aid}/activate", {}), (200, state))
        self.app.activate_miaoshou_account.assert_called_once_with(aid)
        self.assertEqual(self.request("POST", f"/api/miaoshou/accounts/{aid}/delete", {"extra": 1})[0], 400)
        self.assertEqual(self.request("POST", f"/api/miaoshou/accounts/{aid}/delete", {}), (200, state))
        self.app.delete_miaoshou_account.assert_called_once_with(aid)
