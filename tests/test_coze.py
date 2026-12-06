import io
import json
import os
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from backend.coze import Coze, CozeError, CozeUncertain
from backend.results import verify_result


def receipt(changes):
    return {"writeback": {"shop_id": "40", "draft_id": "500", "status": "applied", "changes": changes}}


def response(body):
    return io.BytesIO(json.dumps(body).encode())


DRAFT = {"shopId": 40, "detailId": 500, "title": "陶瓷猫碗", "multiLanguageTitleMap": {"en": "Old title"}}
TITLE_CHANGE = {"path": ["multiLanguageTitleMap", "en"], "value": "Ceramic cat bowl"}


class ResultTests(unittest.TestCase):
    def test_real_legacy_result_is_review_even_if_generated_title_matches(self):
        sample = next(Path(__file__).resolve().parents[1].glob("Coze搜索标题*.json"))
        result = json.loads(sample.read_text())
        product = {"title": result["titles"]["zh_title"]}
        view = verify_result(result, product, product, "40", result["source_meta"]["detail_id"])
        self.assertEqual(view["outcome"], "review")
        self.assertEqual(len(view["titles"]), 2)
        self.assertTrue(view["reviews"])
        self.assertEqual(len(view["measurements"]), 3)
        self.assertEqual([(row["value"], row["unit"]) for row in view["measurements"]], [("350", "g")] * 3)
        self.assertEqual(len({row["sku"] for row in view["measurements"]}), 3)
        original_urls = {task["source_url"] for task in result["image_tasks"]}
        self.assertEqual({image["original"] for image in view["images"]}, original_urls)
        self.assertEqual(len(view["images"]), len(original_urls))
        self.assertTrue(all(not image["candidate"] for image in view["images"]))

    def test_size_sources_require_explicit_units_and_image_candidates(self):
        sample = next(Path(__file__).resolve().parents[1].glob("Coze试跑*.json"))
        result = json.loads(sample.read_text())
        result["verified_facts"]["common_product_dimensions_mm"] = {"height": 50}
        del result["source_materials"]["weight_units"]["draft_weight"]
        result["image_tasks"][0]["image_report"]["candidate_image"] = "https://example.org/candidate.jpg"
        view = verify_result(result, {}, {}, "40", result["source_meta"]["detail_id"])
        self.assertEqual(view["measurements"], [
            {"sku": "全部规格", "kind": "商品尺寸", "label": "高", "value": "50", "unit": "mm"}
        ])
        self.assertEqual(view["images"][0]["candidate"], "https://example.org/candidate.jpg")
        self.assertEqual(view["images"][0]["original"], result["image_tasks"][0]["source_url"])

    def test_authenticated_receipt_and_readback_required(self):
        output = receipt([TITLE_CHANGE])
        current = {**DRAFT, "multiLanguageTitleMap": {"en": TITLE_CHANGE["value"]}}
        view = verify_result(output, DRAFT, current, "40", "500")
        self.assertEqual(view["outcome"], "complete")
        self.assertEqual(view["changes"][0]["before"], "Old title")
        self.assertEqual(verify_result(output, current, current, "40", "500")["message"], "无需更新")
        self.assertEqual(verify_result(output, DRAFT, DRAFT, "40", "500")["outcome"], "pending")
        for bad in [{"shopId": 41}, {"detailId": 501}, {"multiLanguageTitleMap": {"en": "Manual edit"}}]:
            with self.subTest(bad=bad):
                self.assertEqual(verify_result(output, DRAFT, {**DRAFT, **bad}, "40", "500")["outcome"], "conflict")

    def test_invalid_or_cross_product_manifests_cannot_trigger_retries(self):
        for changes in [[{"path": ["skuMap", "abc", "price"], "value": 150}], [TITLE_CHANGE, TITLE_CHANGE],
                        [{"path": ["title"], "value": ""}], [{"path": ["skuMap", "absent", "length"], "value": 1}]]:
            with self.subTest(changes=changes):
                self.assertEqual(verify_result(receipt(changes), DRAFT, DRAFT, "40", "500")["outcome"], "conflict")
        output = {**receipt([TITLE_CHANGE]), "source_meta": {"detail_id": "501"}}
        self.assertEqual(verify_result(output, DRAFT, DRAFT, "40", "500")["outcome"], "conflict")
        self.assertEqual(verify_result(receipt([]), DRAFT, DRAFT, "40", "500")["outcome"], "review")

    def test_sku_key_and_numeric_measurements(self):
        detail = {**DRAFT, "skuMap": {";A.1;": {"length": "3.00"}}}
        change = {"path": ["skuMap", ";A.1;", "length"], "value": 3}
        view = verify_result(receipt([change]), detail, detail, "40", "500")
        self.assertEqual(view["outcome"], "complete")
        self.assertEqual(view["changes"][0]["path"], change["path"])


class CozeTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"COZE_API_TOKEN": "testing", "COZE_WORKFLOW_ID": "123"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.client = Coze()
        self.client.opener = MagicMock()

    def test_sync_input_and_serialized_output(self):
        data = json.dumps({"output": json.dumps({"titles": {}})})
        self.client.opener.open.return_value = response({"data": data, "code": 0})
        self.assertEqual(self.client.generate({"商品": "碗"}), {"titles": {}})
        req = self.client.opener.open.call_args.args[0]
        self.assertEqual(req.full_url, "https://api.coze.cn/v1/workflow/run")
        self.assertEqual(json.loads(json.loads(req.data)["parameters"]["input"]), {"商品": "碗"})
        self.assertGreaterEqual(self.client.opener.open.call_args.kwargs["timeout"], 600)

    def test_targeted_estimation_uses_only_dedicated_text_flow_and_requested_context(self):
        context = {"title": "狗窝", "missing": [{"id": "S-net", "size": "S", "field": "净重",
                                              "unit": "g", "gross_upper_g": 1000}]}
        cells = [{"id": "S-net", "g": 651, "reason": "小尺码的填充结构"}]
        wrapped = {"output": "```json\n" + json.dumps({"cells": cells}) + "\n```"}
        self.client.opener.open.return_value = response({"code": 0, "data": json.dumps(wrapped)})
        with patch.dict(os.environ, {"COZE_BOT_ID": "100", "COZE_APP_ID": "200", "COZE_ASYNC": "1"}):
            self.assertEqual(self.client.estimate_size_cells(context), {"cells": cells})
        self.client.opener.open.assert_called_once()
        body = json.loads(self.client.opener.open.call_args.args[0].data)
        self.assertEqual(set(body), {"workflow_id", "parameters"})
        self.assertEqual(body["workflow_id"], "7715794209534361640")
        self.assertEqual(json.loads(body["parameters"]["input"]), context)

    def test_size_repair_disabled_empty_or_colliding_config_never_generates_or_writes(self):
        self.assertEqual(self.client.estimate_size_cells({"missing": []}), {"cells": []})
        self.client.writeback_id = "999"
        for flow in ["", "bad", self.client.workflow_id, self.client.writeback_id]:
            with self.subTest(flow=flow), patch.dict(os.environ, {"COZE_SIZE_CHART_WORKFLOW_ID": flow}):
                self.client.size_chart_id = Coze().size_chart_id
                with self.assertRaisesRegex(CozeError, "独立"):
                    self.client.estimate_size_cells({"missing": [{"id": "1"}]})
        self.client.opener.open.assert_not_called()

    def test_size_repair_leaves_unusable_cells_outstanding_for_the_bounded_retry(self):
        for output in ({"titles": {}}, "invalid JSON", {"cells": "invalid list"}):
            with self.subTest(output=output):
                self.client.opener.open.return_value = response({"code": 0, "data": output})
                self.assertEqual(self.client.estimate_size_cells({"missing": [{"id": "1"}]}), {"cells": []})

    def test_size_repair_timeout_does_not_imply_an_uncertain_writeback(self):
        self.client.opener.open.side_effect = TimeoutError()
        with self.assertRaisesRegex(CozeError, "独立尺码表补齐") as error:
            self.client.estimate_size_cells({"missing": [{"id": "1"}]})
        self.assertNotIsInstance(error.exception, CozeUncertain)
        self.client.opener.open.assert_called_once()

    def test_async_launch_and_recovery_do_not_replay_generation(self):
        call_ids = []
        running = {"execute_id": "456", "execute_status": "Running"}
        output_node = {"content_type": 1, "data": json.dumps({"titles": {}}), "type_for_model": 2}
        done = {**running, "execute_status": "Success", "output": json.dumps({"Output": json.dumps(output_node)})}
        self.client.opener.open.side_effect = [
            response({"execute_id": "456"}),
            response({"code": 0, "data": [running]}), response({"code": 0, "data": [done]}),
        ]
        with patch.dict(os.environ, {"COZE_ASYNC": "1"}), patch("backend.coze.time.sleep"):
            self.assertEqual(self.client.generate({}, on_started=call_ids.append), {"titles": {}})
        requests = [call.args[0] for call in self.client.opener.open.call_args_list]
        self.assertEqual(call_ids, ["456"])
        self.assertEqual([r.get_method() for r in requests], ["POST", "GET", "GET"])
        self.assertTrue(json.loads(requests[0].data)["is_async"])
        self.assertTrue(requests[-1].full_url.endswith("/123/run_histories/456"))

    def test_timeout_and_unknown_node_errors_are_not_retryable(self):
        self.client.opener.open.side_effect = TimeoutError()
        with self.assertRaises(CozeUncertain):
            self.client.generate({})
        self.client.opener.open.side_effect = None
        self.client.opener.open.return_value = response({"code": 5000, "msg": "node failed"})
        with patch.dict(os.environ, {"COZE_RETRY_5000": "0"}), self.assertRaises(CozeUncertain):
            self.client.generate({})
        self.client.opener.open.return_value = response({"code": 4200, "msg": "请发布工作流"})
        with self.assertRaises(CozeError) as error:
            self.client.generate({})
        self.assertNotIsInstance(error.exception, CozeUncertain)

    def test_generate_and_repair_retry_5000_once_while_writeback_never_replays(self):
        ok_data = json.dumps({"output": json.dumps({"titles": {"en_title": "Bowl"}})})
        self.client.opener.open.side_effect = [
            response({"code": 5000, "msg": "internal error"}),
            response({"code": 0, "data": ok_data}),
        ]
        with patch("backend.coze.time.sleep") as sleep:
            self.assertEqual(self.client.generate({}), {"titles": {"en_title": "Bowl"}})
        self.assertEqual(self.client.opener.open.call_count, 2)
        sleep.assert_called_once()

        # Two consecutive 5000s still raise CozeUncertain with concurrency hint.
        self.client.opener.open.reset_mock()
        self.client.opener.open.side_effect = [
            response({"code": 5000, "msg": "internal error"}),
            response({"code": 5000, "msg": "internal error"}),
        ]
        with patch("backend.coze.time.sleep") as sleep, self.assertRaisesRegex(CozeUncertain, "并发超限"):
            self.client.generate({})
        self.assertEqual(self.client.opener.open.call_count, 2)
        sleep.assert_called_once()

        # Standalone size repair retries 5000 once.
        self.client.opener.open.reset_mock()
        cells = [{"id": "c1", "g": 450, "reason": "估算"}]
        self.client.opener.open.side_effect = [
            response({"code": 5000, "msg": "internal error"}),
            response({"code": 0, "data": json.dumps({"output": json.dumps({"cells": cells})})}),
        ]
        with patch("backend.coze.time.sleep") as sleep:
            self.assertEqual(self.client.estimate_size_cells({"missing": [{"id": "c1"}]}), {"cells": cells})
        self.assertEqual(self.client.opener.open.call_count, 2)
        sleep.assert_called_once()

        # Dedicated writeback workflow must NEVER auto-replay on 5000.
        self.client.opener.open.reset_mock()
        self.client.writeback_id = "999"
        output = receipt([TITLE_CHANGE])
        pending = verify_result(output, DRAFT, DRAFT, "40", "500")["changes"]
        self.client.opener.open.side_effect = [response({"code": 5000, "msg": "after write"})]
        with patch("backend.coze.time.sleep") as sleep, self.assertRaises(CozeUncertain):
            self.client.retry_write({}, output, pending)
        self.client.opener.open.assert_called_once()
        sleep.assert_not_called()

        # Non-finite or out-of-range retry delays fall back to 8s safely.
        from backend.coze import _retry_delay_seconds
        for bad in ("inf", "nan", "-3", "999", "abc"):
            with patch.dict(os.environ, {"COZE_RETRY_DELAY": bad}):
                self.assertEqual(_retry_delay_seconds(), 8.0)

    def test_4013_concurrency_limit_retries_twice_with_backoff_only_on_readonly(self):
        cells = [{"id": "c1", "g": 450, "reason": "估算"}]
        ok_repair = response({"code": 0, "data": json.dumps({"output": json.dumps({"cells": cells})})})
        self.client.opener.open.side_effect = [
            response({"code": 4013, "msg": "Model concurrency limit has been reached."}),
            response({"code": 4013, "msg": "Model concurrency limit has been reached."}),
            ok_repair,
        ]
        with patch("backend.coze.time.sleep") as sleep:
            self.assertEqual(self.client.estimate_size_cells({"missing": [{"id": "c1"}]}), {"cells": cells})
        self.assertEqual(self.client.opener.open.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [12.0, 24.0])

        # Three consecutive 4013s on generate raise CozeUncertain with concurrency hint.
        self.client.opener.open.reset_mock()
        self.client.opener.open.side_effect = [
            response({"code": 4013, "msg": "Model concurrency limit has been reached."}) for _ in range(3)
        ]
        with patch("backend.coze.time.sleep") as sleep, self.assertRaisesRegex(CozeUncertain, "每分钟调用次数超限"):
            self.client.generate({})
        self.assertEqual(self.client.opener.open.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [12.0, 24.0])

        # COZE_RETRY_5000=0 disables 4013 retries too, and retry_write never replays on 4013.
        self.client.opener.open.reset_mock()
        self.client.opener.open.side_effect = [response({"code": 4013, "msg": "busy"})]
        with patch.dict(os.environ, {"COZE_RETRY_5000": "0"}), patch("backend.coze.time.sleep") as sleep, \
                self.assertRaises(CozeUncertain):
            self.client.generate({})
        self.client.opener.open.assert_called_once()
        sleep.assert_not_called()

        self.client.opener.open.reset_mock()
        self.client.writeback_id = "999"
        output = receipt([TITLE_CHANGE])
        pending = verify_result(output, DRAFT, DRAFT, "40", "500")["changes"]
        self.client.opener.open.side_effect = [response({"code": 4013, "msg": "busy"})]
        with patch("backend.coze.time.sleep") as sleep, self.assertRaises(CozeUncertain):
            self.client.retry_write({}, output, pending)
        self.client.opener.open.assert_called_once()
        sleep.assert_not_called()

    def test_async_plan_rejection_does_not_dispatch_or_replay(self):
        self.client.opener.open.return_value = response({"code": 4026, "msg": "is_async requires Coze Professional"})
        started = []
        with patch.dict(os.environ, {"COZE_ASYNC": "1"}), self.assertRaises(CozeError) as error:
            self.client.generate({}, on_started=started.append)
        self.assertNotIsInstance(error.exception, CozeUncertain)
        self.assertEqual(started, [])
        self.client.opener.open.assert_called_once()

    def test_retry_submits_only_pending_fields_to_a_separate_flow(self):
        output = receipt([{"path": ["title"], "value": DRAFT["title"]}, TITLE_CHANGE])
        view = verify_result(output, DRAFT, DRAFT, "40", "500")
        pending = [change for change in view["changes"] if not change["verified"]]
        for config in ["", self.client.workflow_id]:
            self.client.writeback_id = config
            with self.assertRaises(CozeError):
                self.client.retry_write({}, output, pending)
        self.client.opener.open.assert_not_called()
        self.client.writeback_id = "999"
        ack = receipt([TITLE_CHANGE])
        self.client.opener.open.return_value = response({"data": ack, "code": 0})
        repaired = self.client.retry_write({}, output, pending)
        body = json.loads(self.client.opener.open.call_args.args[0].data)
        self.assertEqual(body["workflow_id"], "999")
        self.assertEqual(json.loads(body["parameters"]["input"])["changes"], [{**TITLE_CHANGE, "expected": "Old title"}])
        self.assertEqual(repaired["writeback"]["changes"], output["writeback"]["changes"])
