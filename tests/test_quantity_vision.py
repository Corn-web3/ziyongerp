import base64
import json
import unittest
from io import BytesIO
from unittest.mock import Mock, patch

from backend.writeback_repair import RepairAgentError, WritebackRepairAgent


class QuantityVisionTests(unittest.TestCase):
    def setUp(self):
        self.agent = WritebackRepairAgent(api_key="secret", base_url="https://model.example/v1", model="vision")
        self.agent.opener = Mock()
        self.sku = dict(title="猫玩具", name="大号双只装", image_url="https://cdn.example/a.jpg?sig=private")

    @patch("backend.image_probe._fetch")
    def test_one_inline_image_and_variant_per_request(self, fetch):
        from PIL import Image
        source = BytesIO()
        Image.new("RGB", (1800, 900), "white").save(source, "PNG")
        fetch.return_value = source.getvalue()
        answer = dict(quantity=2, reason="图中两只与双只装规格相符")
        text = json.dumps(answer)
        for style, endpoint, envelope in (
            ("responses", "/responses", {"output": [{"content": [{"type": "output_text", "text": text}]}]}),
            ("chat", "/chat/completions", {"choices": [{"message": {"content": text}}]}),
        ):
            with self.subTest(style=style):
                self.agent.api_style = style
                self.agent.opener.open.return_value = BytesIO(json.dumps(envelope).encode())
                self.assertEqual(self.agent.identify_quantity(**self.sku), answer)
                self.assertEqual(fetch.call_args.args[0], self.sku["image_url"])
                request = self.agent.opener.open.call_args.args[0]
                self.assertEqual(request.full_url, self.agent.base_url + endpoint)
                self.assertNotIn(b"private", request.data)
                body = json.loads(request.data)
                messages = body["input" if style == "responses" else "messages"]
                self.assertEqual([item["role"] for item in messages], ["system", "user"])
                first, second = messages[1]["content"]
                self.assertEqual(json.loads(first["text"]), {"title": "猫玩具", "name": "大号双只装"})
                if style == "responses":
                    self.assertEqual((first["type"], second["type"]), ("input_text", "input_image"))
                    url = second["image_url"]
                else:
                    self.assertEqual((first["type"], second["type"]), ("text", "image_url"))
                    url = second["image_url"]["url"]
                self.assertTrue(url.startswith("data:image/jpeg;base64,"))
                with Image.open(BytesIO(base64.b64decode(url.split(",", 1)[1]))) as image:
                    self.assertEqual(image.size, (1600, 800))

    def test_rejects_uncertain_or_malformed_quantities(self):
        valid = dict(quantity=1, reason="单只装")
        self.agent._call_llm = Mock()
        uncertain = dict(quantity=None, reason="图中主体被遮挡，无法确认")
        self.agent._call_llm.return_value = uncertain
        self.assertEqual(self.agent.identify_quantity(**self.sku), uncertain)
        for invalid in ([dict(quantity=q) for q in (True, 0, -1, "1", 1.5, 10_000_000_001)]
                        + [dict(reason=reason) for reason in (" ", None, 1, [])]
                        + [dict(status="needs_review"), dict(cannot_repair=True), dict(sku_key="unrelated")]):
            with self.subTest(invalid=invalid):
                self.agent._call_llm.return_value = {**valid, **invalid}
                self.assertIsNone(self.agent.identify_quantity(**self.sku))

    @patch("backend.writeback_repair._quantity_image")
    def test_packaging_repair_remains_text_only(self, image):
        self.agent.opener.open.return_value = BytesIO(json.dumps({"output_text": '{"patches":[]}'}).encode())
        self.assertEqual(self.agent._call_llm({"error_message": "包装异常"}), {"patches": []})
        body = json.loads(self.agent.opener.open.call_args.args[0].data)
        self.assertIn("reestimate_package", body["input"][0]["content"][0]["text"])
        self.assertEqual([item["type"] for item in body["input"][1]["content"]], ["input_text"])
        image.assert_not_called()

    @patch("socket.create_connection")
    @patch("socket.getaddrinfo", return_value=[(None, None, None, None, ("127.0.0.1", 443))])
    def test_private_or_credentialed_urls_never_reach_model(self, resolve, connect):
        for url in ("file:///tmp/a", "https://alice:secret@example.com/a", "https://private.example/a"):
            with self.subTest(url=url), self.assertRaises(RepairAgentError):
                self.agent.identify_quantity(**{**self.sku, "image_url": url})
        connect.assert_not_called()
        self.agent.opener.open.assert_not_called()

    @patch("backend.image_probe._fetch", return_value=b"not an image")
    def test_image_failure_never_falls_back_to_text_only(self, fetch):
        with self.assertRaises(RepairAgentError):
            self.agent.identify_quantity(**self.sku)
        self.agent.opener.open.assert_not_called()
        self.agent.enabled = False
        with self.assertRaises(RepairAgentError):
            self.agent.identify_quantity(**self.sku)
        fetch.assert_called_once()
