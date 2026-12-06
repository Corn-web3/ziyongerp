"""Exercise real repair request serialization without contacting suppliers or the model."""
import base64
import json
import unittest
from io import BytesIO
from unittest.mock import Mock, patch

from backend.writeback_repair import RepairAgentError, WritebackRepairAgent


class PackageVisionTests(unittest.TestCase):
    def setUp(self):
        self.agent = WritebackRepairAgent(api_key="test", base_url="https://model.example/v1", model="vision")
        self.agent.opener = Mock()
        self.agent.opener.open.side_effect = self.response
        self.urls = [f"https://cdn.example/{n}.jpg?sig=private" for n in range(8)]
        self.pixels = {url: "data:image/jpeg;base64," + base64.b64encode(f"picture-{n}".encode()).decode()
                       for n, url in enumerate(self.urls)}
        image = patch("backend.writeback_repair._quantity_image", side_effect=self.read_image)
        self.download = image.start()
        self.addCleanup(image.stop)
        self.failed = set()
        self.facts = {"货源属性": {"包装方式": "弹簧骨架扭转折叠后装入圆袋"}}
        self.draft = dict(title="可折叠猫帐篷", skuMap={
            "k": dict(length="70", width="70", height="700", weight=350, imgUrl=self.urls[0]),
            "other": dict(length="10", width="10", height="5", weight=350, imgUrl=self.urls[1]),
        })
        self.estimates = {"k": ["length", "width", "height", "weight"]}

    def read_image(self, url, timeout):
        if url in self.failed:
            raise RepairAgentError("无法下载 " + url)
        return self.pixels[url]

    def response(self, request, **kwargs):
        proposal = dict(op="reestimate_package", sku_key="k", values=dict(length=25, width=20, height=4),
                        reason="依据折叠收纳图估算装箱尺寸")
        text = json.dumps(dict(patches=[proposal]))
        if self.agent.api_style == "responses":
            envelope = dict(output_text=text, status="completed")
        else:
            envelope = dict(choices=[dict(message=dict(content=text), finish_reason="stop")])
        return BytesIO(json.dumps(envelope).encode())

    def propose(self, cache, attempt=1):
        patches = self.agent.propose("包装高度 700 cm 超出妙手允许范围", self.draft, {}, package_estimates=self.estimates,
                                     package_attempt=attempt, package_cache=cache)
        request = self.agent.opener.open.call_args.args[0]
        self.assertNotIn(b"cdn.example", request.data)
        self.assertNotIn(b"sig=private", request.data)
        body = json.loads(request.data)
        responses = self.agent.api_style == "responses"
        endpoint = "/responses" if responses else "/chat/completions"
        self.assertEqual(request.full_url, self.agent.base_url + endpoint)
        system, user = body["input" if responses else "messages"]
        prompt = system["content"][0]["text"] if responses else system["content"]
        self.assertIn("reestimate_package", prompt)
        self.assertIn("装箱", prompt)
        self.assertNotIn("只识别当前 SKU 的售卖件数", prompt)
        content = user["content"]
        context = json.loads(content[0]["text"])
        self.assertEqual(context["package_evidence"], self.facts)
        self.assertEqual(context["package_attempt"], attempt)
        if responses:
            images = [part["image_url"] for part in content if part["type"] == "input_image"]
        else:
            images = [part["image_url"]["url"] for part in content if part["type"] == "image_url"]
        patch_item, = patches
        self.assertEqual(patch_item["sku_key"], "k")
        self.assertEqual(cache["image_count"], len(images))
        self.assertEqual(len(context["package_images"]), len(images))
        by_label = {item["label"]: item for item in cache["evidence"][1]}
        for label, pixels in zip(context["package_images"], images):
            source = by_label[label["label"]]
            self.assertEqual(label.get("sku_key"), source.get("sku_key"))
            self.assertNotEqual(label.get("sku_key"), "other")
            self.assertEqual(pixels, self.pixels[source["url"]])
        return images

    def test_both_model_styles_receive_only_requested_and_shared_photos(self):
        candidates = [
            dict(url=self.urls[1], label="其他款", sku_key="other"),
            dict(url=self.urls[0], label="当前款", sku_key="k"),
            dict(url=self.urls[2], label="尺寸图"),
            dict(url=self.urls[2], label="重复尺寸图"),
        ]
        for style in ("responses", "chat"):
            with self.subTest(style=style):
                self.agent.api_style = style
                self.download.reset_mock()
                images = self.propose({"evidence": (self.facts, candidates)})
                expected = [self.urls[0], self.urls[2]]
                self.assertCountEqual(images, [self.pixels[url] for url in expected])
                self.assertCountEqual([call.args[0] for call in self.download.call_args_list], expected)

    def test_unavailable_image_does_not_discard_other_evidence(self):
        self.failed.add(self.urls[0])
        candidates = [dict(url=self.urls[0], label="尺寸图"), dict(url=self.urls[2], label="收纳图")]
        images = self.propose({"evidence": (self.facts, candidates)})
        self.assertEqual(images, [self.pixels[self.urls[2]]])
        self.assertEqual(self.download.call_count, 2)

    def test_retry_expands_image_budget_and_reuses_successful_downloads(self):
        candidates = [dict(url=url, label=f"商品图 {i}") for i, url in enumerate(self.urls)]
        cache = {"evidence": (self.facts, candidates)}
        first = self.propose(cache)
        second = self.propose(cache, attempt=2)
        self.assertEqual((len(first), len(second)), (4, 6))
        self.assertTrue(set(first) <= set(second))
        self.assertEqual(len(set(second)), 6)
        self.assertEqual(self.download.call_count, 6)

    def test_non_packaging_repair_never_loads_evidence(self):
        cache = {"evidence": (self.facts, [dict(url=self.urls[0], label="尺寸图")])}
        patches = self.agent.propose("缺少是否独立包装", self.draft, {}, package_estimates={}, package_cache=cache)
        self.assertEqual(patches, [])
        self.download.assert_not_called()
        request = self.agent.opener.open.call_args.args[0]
        content = json.loads(request.data)["input"][1]["content"]
        self.assertEqual([part["type"] for part in content], ["input_text"])
        self.assertNotIn("package_evidence", json.loads(content[0]["text"]))
