import base64
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from backend.coze import Coze, CozeError
from backend.demo import DemoCatalog, DemoWorkflow
from backend.image_actions import image_action
from backend.image_pipeline import process_images
from backend.miaoshou import Miaoshou, ReturnValidationError
from backend.preflight import simulate
from backend.storage import Store
from backend.workbench import RequestError, Workbench


def reply(data):
    return io.BytesIO(json.dumps({"code": 0, "data": data}).encode())


class ImageReviewMigrationTests(unittest.TestCase):
    def test_only_legacy_image_queue_hints_are_retired(self):
        from backend.results import generation_preview
        from backend.preflight import public_preflight
        notes = ["图片待逐张质检，共 22 项", "本次最多审核 5 张，余下 76 项图片保留待办",
                 "有 2 项图片需人工复核，详情见对应图片的 image_report", "尺寸与包装资料不一致"]
        raw = {"review_questions": notes}
        self.assertEqual(generation_preview(raw, {})["reviews"], notes)
        raw["image_plan"] = {"items": [], "selected": []}
        self.assertEqual(generation_preview(raw, {})["reviews"], notes[-1:])
        old = {"message": "图片预检未通过，当前选中 3 张合格主图，还缺 2 张。请逐张审核或补充图片。"}
        self.assertTrue(public_preflight(old)["message"].endswith("还缺 2 张。已暂停回传。"))
        self.assertIn("逐张审核", old["message"])


class ImageFlowTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {
            "COZE_API_TOKEN": "test", "COZE_WORKFLOW_ID": "10", "COZE_SMART_WORKFLOW_ID": "11",
            "COZE_IMAGE_PROCESS_WORKFLOW_ID": "12", "COZE_IMAGE_GENERATE_WORKFLOW_ID": "13",
            "COZE_APP_ID": "111", "COZE_BOT_ID": "222",
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.flow = Coze()
        self.flow.opener = Mock()

    def test_three_separate_workflows_no_product_bindings_and_no_retry_of_lost_image(self):
        self.flow.opener.open.side_effect = [
            reply({"titles": {}}), reply({"status": "approved"}), reply({"status": "review"}), TimeoutError()]
        payload = {"source_image": "https://example.org/image.jpg", "mode": "audit"}
        self.flow.generate_smart({"image_mode": "off"})
        self.flow.process_image("process", payload)
        self.flow.process_image("generate", payload)
        with self.assertRaisesRegex(CozeError, "图片工作流"):
            self.flow.process_image("generate", payload)
        bodies = [json.loads(call.args[0].data) for call in self.flow.opener.open.call_args_list]
        self.assertEqual([b["workflow_id"] for b in bodies], ["11", "12", "13", "13"])
        self.assertTrue(all(set(b) == {"workflow_id", "parameters"} for b in bodies))
        self.assertEqual(bodies[1]["parameters"]["source_image"], payload["source_image"])
        self.assertEqual(json.loads(bodies[1]["parameters"]["input"]), payload)

    def test_async_product_resumes_the_copy_not_the_stable_flow(self):
        history = [{"execute_id": "99", "execute_status": "Success", "output": {"titles": {}}}]
        self.flow.opener.open.side_effect = [io.BytesIO(b'{"execute_id":"99"}'), reply(history)]
        with patch.dict(os.environ, {"COZE_ASYNC": "1"}):
            self.flow.generate_smart({})
        self.assertTrue(self.flow.opener.open.call_args.args[0].full_url.endswith("/11/run_histories/99"))

    def test_cannot_target_a_write_or_stable_flow(self):
        for value in ("", "0", "1a", "10", "11", "13", self.flow.size_chart_id):
            self.flow.image_ids["process"] = value
            with self.assertRaises(CozeError):
                self.flow.generate_smart({})
        self.flow.opener.open.assert_not_called()

    def test_upload_uses_binary_multipart_and_only_references_file_in_workflow(self):
        target = "https://example.org/hosted.jpg"
        self.flow.opener.open.side_effect = [reply({"id": "120"}), reply({"url": target, "status": "uploaded"})]
        self.assertEqual(self.flow.upload_image(b"test-photo-bytes", "image/jpeg"), target)
        req, hosted = [call.args[0] for call in self.flow.opener.open.call_args_list]
        self.assertEqual(req.full_url, "https://api.coze.cn/v1/files/upload")
        self.assertIn(b"test-photo-bytes", req.data)
        self.assertNotIn(b"test-photo-bytes", hosted.data)
        params = json.loads(hosted.data)["parameters"]
        self.assertEqual(json.loads(params["input"]), {"mode": "upload"})
        self.assertEqual(json.loads(params["source_image"]), {"file_id": "120"})


class PreflightImageTests(unittest.TestCase):
    def test_probe_once_per_repair_loop_and_fetch_again_for_each_new_check_and_save(self):
        urls = [f"https://example.org/{n}.jpg" for n in range(5)]
        before = dict(shopId="1", detailId="2", cid="3", title="收纳袋", imgUrls=urls,
                      skuMap={";a;": dict(imgUrl=urls[0], price=100, length="10", width="10",
                                          height="5", weight=100, skuClassification=1)})
        raw = {"sku_quantities": {"rows": [
            dict(sku_key=";a;", name="蓝色三件裸装", status="identified", quantity=3, image_url=urls[0])]}}
        catalog = Miaoshou.__new__(Miaoshou)
        catalog.detail = Mock(return_value=before)
        catalog.unpublished = Mock()
        catalog.category_rules = Mock(return_value={"productAttributeRules": []})
        catalog._call = Mock()
        agent = Mock(ready=True)
        agent.propose.return_value = []
        with patch("backend.image_pipeline.probe", side_effect=lambda url: "hash-" + url) as probe:
            result = process_images(raw, before, {"mode": "smart"}, lambda kind, p: dict(
                status="approved", verified=True, score=80, kind="original", category="product", url=p["source_image"]))
            args = ("1", "2", before, result)
            probe.reset_mock()
            for count in (5, 10):
                report = simulate(lambda **kw: catalog.dry_run_return(*args, **kw), agent, result)
                self.assertEqual(report["status"], "passed", report)
                self.assertGreater(report["rounds"], 1)
                self.assertEqual(probe.call_count, count)
            probe.side_effect = lambda url: "changed" if url == urls[-1] else "hash-" + url
            with self.assertRaisesRegex(ReturnValidationError, "第 5 张主图内容已变化"):
                catalog.return_generated(*args, repair_patches=report["patches"])
            self.assertEqual(probe.call_count, 15)
            catalog._call.assert_not_called()


class ImageWorkbenchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "test.sqlite"
        self.catalog = DemoCatalog(db)
        self.flow = DemoWorkflow(self.catalog)
        self.flow.smart_id = "112"
        self.flow.image_config_error = Mock(return_value="")
        self.flow.generate_smart = Mock(return_value={"titles": {"zh_title": "测试商品"}, "image_plan": {
            "items": [], "selected": ["untrusted"]}})
        self.flow.process_image = Mock(side_effect=lambda _, p: dict(
            url=p["source_image"], status="approved", verified=True, category="product", score=90, kind="original"))
        self.store = Store(db)
        self.store.synchronize(self.catalog.scope(), self.catalog.list_products())
        self.app = Workbench(self.store, self.catalog, self.flow, "demo")
        self.addCleanup(self.app.pool.shutdown)
        self.uid = self.store.listing(self.app.scope)[0][0]["id"]
        probe = patch("backend.image_pipeline.probe", side_effect=lambda url: "hash-" + url)
        probe.start()
        self.addCleanup(probe.stop)

    def generate(self):
        self.app.configure_images({"mode": "smart", "generate_scenes": False})
        self.app.run(self.uid)
        self.app.pool.shutdown(wait=True)
        return self.app.detail(self.uid)

    def test_settings_persist_per_account_and_stable_roll_back_does_not_waive_existing_review(self):
        self.assertEqual(self.app.listing()["image_settings"]["settings"]["mode"], "stable")
        for bad in ({"retries": 2}, {"mode": "bad"}, {"scene_limit": True}, {"token": "x"}):
            with self.assertRaises(RequestError):
                self.app.configure_images(bad)
        self.flow.image_config_error.return_value = "缺少工作流"
        with self.assertRaisesRegex(RequestError, "缺少工作流"):
            self.app.configure_images({"mode": "smart"})
        self.flow.image_config_error.return_value = ""
        result = self.generate()
        self.assertEqual(Store(self.store.path).image_settings(self.app.scope)["mode"], "smart")
        self.assertEqual(self.store.image_settings("different"), {})
        self.assertEqual(len(result["result"]["main_images"]), 5)
        self.assertEqual(self.flow.process_image.call_count, 5)
        payload = self.flow.generate_smart.call_args.args[0]
        self.assertEqual((payload["image_mode"], payload["image_limit"]), ("off", 0))
        self.assertNotIn("_image_settings", payload)
        self.assertNotIn("untrusted", result["raw_result"]["image_plan"]["selected"])
        self.app.configure_images({"mode": "stable"})
        self.assertEqual(self.app.detail(self.uid)["raw_result"], result["raw_result"])
        with self.assertRaises(RequestError):
            self.app.change_images(self.uid, {"generation_id": result["generation_id"], "action": "process"})

    def test_reorder_invalidates_preflight_and_stale_actions_but_preserves_non_image_fields(self):
        first = self.generate()
        gen = first["generation_id"]
        attempt, _ = self.store.claim_preflight(self.uid, self.app.scope, gen)
        body = {"action": "select", "generation_id": gen, "ids": list(reversed(first["result"]["image_plan"]["selected"]))}
        with self.assertRaises(RequestError):
            self.app.change_images(self.uid, body)
        self.store.finish_preflight(self.uid, gen, attempt, {"status": "passed"})
        updated = self.app.change_images(self.uid, body)
        self.assertNotEqual(updated["generation_id"], gen)
        self.assertEqual(updated["result"]["main_images"], first["result"]["main_images"][::-1])
        self.assertEqual(updated["raw_result"]["titles"], first["raw_result"]["titles"])
        self.assertIsNone(self.store.get(self.uid, self.app.scope)["preflight"])
        self.flow.generate_smart.assert_called_once()
        self.assertEqual(self.flow.process_image.call_count, 5)
        with self.assertRaises(RequestError):
            self.app.change_images(self.uid, body)
        with self.assertRaises(RequestError):
            self.app.writeback(self.uid, {"generation_id": gen})

    def test_checkpoint_preserves_product_on_unexpected_image_failure(self):
        with patch("backend.workbench.process_images", side_effect=RuntimeError("stop")):
            with self.assertLogs(level="ERROR"):
                result = self.generate()
        self.assertEqual(result["result"]["main_images"], [])
        self.assertIn("图片处理未完成", result["result"]["image_plan"]["error"])
        updated = self.app.change_images(self.uid, {"generation_id": result["generation_id"], "action": "process"})
        self.assertEqual(len(updated["result"]["main_images"]), 5)
        self.flow.generate_smart.assert_called_once()

    def test_single_edit_schedules_preflight_for_only_the_new_generation(self):
        first = self.generate()
        self.app.repair_pool = Mock()
        current = self.app.change_images(self.uid, {
            "generation_id": first["generation_id"], "action": "review",
            "id": first["result"]["main_images"][0]["id"],
        })
        self.assertEqual(current["preflight"]["status"], "running")
        self.app.repair_pool.submit.assert_called_once()
        _, row, attempt, *extra = self.app.repair_pool.submit.call_args.args
        self.assertFalse(any(extra), "新的图片版本不能复用上一版的预检补丁")
        self.assertEqual(row["generation_id"], current["generation_id"])
        self.assertEqual(attempt, current["preflight"]["preflight_id"])
        self.assertNotEqual(row["generation_id"], first["generation_id"])
        self.flow.generate_smart.assert_called_once()
        self.assertEqual(self.flow.process_image.call_count, 6)

    def test_restart_releases_only_the_single_image_job_and_an_old_worker_cannot_commit(self):
        result = self.generate()
        gen = result["generation_id"]
        row = self.store.claim_image_action(self.uid, self.app.scope, gen, "held")
        self.assertEqual(self.app.detail(self.uid)["phase"], "images")
        with self.assertRaises(ValueError):
            self.store.claim_writeback(self.uid, self.app.scope, generation_id=gen)
        with self.assertRaises(ValueError):
            self.store.claim_preflight(self.uid, self.app.scope, gen)
        self.store.recover(self.app.scope)
        self.assertFalse(self.store.finish_image_action(row, "held", {"bad": True}))
        self.assertEqual(result, self.app.detail(self.uid))

    def test_rejected_command_preserves_result_and_upload_content_is_not_persisted(self):
        first = self.generate()
        gen = first["generation_id"]
        with self.assertRaises(RequestError):
            self.app.change_images(self.uid, {"generation_id": gen, "action": "select", "ids": ["unknown"]})
        self.assertEqual(first, self.app.detail(self.uid))
        for removed in ("approve", "reject"):
            with self.assertRaises(RequestError):
                self.app.change_images(self.uid, {"generation_id": gen, "action": removed, "id": "img-1"})
        self.assertEqual(first, self.app.detail(self.uid))
        command = {"generation_id": gen, "action": "upload"}
        with self.assertRaises(ValueError):
            image_action({**command, "file": "data:image/jpeg;base64,YWJjZA=="})
        self.flow.upload_image = Mock(return_value="https://example.org/file.jpg")
        from PIL import Image
        buffer = io.BytesIO()
        Image.new("RGB", (48, 48), "red").save(buffer, format="JPEG")
        image = buffer.getvalue()
        url = "data:image/jpeg;base64," + base64.b64encode(image).decode()
        updated = self.app.change_images(self.uid, {**command, "file": url})
        self.flow.upload_image.assert_called_once_with(image, "image/jpeg")
        self.assertNotIn(url, str(self.store.get(self.uid, self.app.scope)))
        self.assertEqual(updated["result"]["image_plan"]["items"][-1]["kind"], "原图通过")
