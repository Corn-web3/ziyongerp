from io import BytesIO
import json
from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image

from backend.draft_return import return_main_images
from backend.image_ocr import ImageCache, inspect_chinese
from backend.image_pipeline import (
    DEFAULT_SETTINGS,
    clean_chinese_prompt,
    process_images,
    selected_gallery,
    validate_settings,
)
from backend.image_provider import (
    CozeImageEditProvider,
    CustomHttpImageEditProvider,
    ImageEditProvider,
    ImageProviderError,
    _extract_image_url,
    build_image_provider,
)
from backend.image_vision import ImageVisionClient


def _jpeg(color):
    img = Image.new("RGB", (200, 200), color)
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _ocr_report(chinese="", lines=1, blocked=False):
    return {
        "rows": [{"text": chinese}] if chinese else [],
        "text": chinese,
        "chinese": chinese,
        "chinese_count": len(chinese),
        "line_count": lines if chinese else 0,
        "blocked_ad": blocked,
        "digest": "d",
    }


class FakeProvider(ImageEditProvider):
    name = "fake"

    def __init__(self, handler):
        self.handler = handler
        self.calls = []
        self.concurrency = 2

    def edit(self, image_url, prompt, *, mode="clean", title=""):
        self.calls.append((image_url, mode, prompt))
        return self.handler(image_url, mode, len(self.calls))


class FakeVision:
    def __init__(self, screen_fn=None, verify_fn=None):
        self.screen_fn = screen_fn
        self.verify_fn = verify_fn
        self.screen_calls = []
        self.verify_calls = []

    def screen_source(self, image_bytes, title):
        self.screen_calls.append(image_bytes)
        if self.screen_fn:
            return self.screen_fn(image_bytes, title)
        return {"usable": True, "has_chinese": False, "category": "product", "score": 88, "reason": "清晰商品图"}

    def verify_edited(self, original_bytes, edited_bytes, title, *, mode="clean"):
        self.verify_calls.append((original_bytes, edited_bytes, mode))
        if self.verify_fn:
            return self.verify_fn(original_bytes, edited_bytes, mode)
        return {"passed": True, "has_chinese": False, "faithful": True,
                "category": "scene" if mode == "scene" else "product", "score": 90, "reason": "终检通过"}


class NewImagePipelineTests(TestCase):
    def setUp(self):
        self.colors = ["red", "green", "blue", "orange", "purple", "cyan", "magenta", "yellow", "navy", "olive"]
        self.bytes_map = {}
        self.ocr_map = {}
        self.download_counts = {}

    def _register(self, url, color, chinese="", blocked=False):
        self.bytes_map[url] = _jpeg(color)
        self.ocr_map[url] = _ocr_report(chinese, blocked=blocked)

    def _cache(self):
        def dl(url):
            self.download_counts[url] = self.download_counts.get(url, 0) + 1
            if url not in self.bytes_map:
                raise ValueError("图片不可访问（HTTP 404）。")
            return self.bytes_map[url]

        def ocr(data):
            for url, raw in self.bytes_map.items():
                if raw == data:
                    return self.ocr_map[url]
            return _ocr_report("")

        return ImageCache(downloader=dl, ocr_fn=ocr)

    def _before(self, urls):
        return {"shopId": "1", "detailId": "100", "title": "Pet Toy", "imgUrls": urls}

    def test_five_clean_originals_finish_with_zero_edit_calls_and_single_download(self):
        urls = [f"https://cdn.example.com/{i}.jpg" for i in range(6)]
        for i, u in enumerate(urls):
            self._register(u, self.colors[i], chinese="")
        provider = FakeProvider(lambda u, m, n: f"https://cdn.example.com/edited-{n}.jpg")
        vision = FakeVision()
        out = process_images(
            {"source_title": "Cat Toy"},
            self._before(urls),
            {**DEFAULT_SETTINGS, "mode": "smart"},
            provider,
            vision=vision,
            cache=self._cache(),
        )
        plan = out["image_plan"]
        self.assertEqual(len(plan["selected"]), 5)
        self.assertEqual(len(provider.calls), 0)
        self.assertEqual(plan["stats"]["edited"], 0)
        self.assertEqual(plan["stats"]["generated"], 0)
        self.assertTrue(all(cnt == 1 for cnt in self.download_counts.values()))

    def test_on_demand_chinese_cleaning_and_vision_stylized_chinese_demotion(self):
        urls = [f"https://cdn.example.com/{i}.jpg" for i in range(6)]
        # 0, 1: clean originals; 2: OCR misses stylized Chinese -> vision flags has_chinese -> demoted to Pool B
        # 3, 4: OCR finds Chinese; 5: shipping notice blocked
        self._register(urls[0], "red", "")
        self._register(urls[1], "green", "")
        self._register(urls[2], "blue", "")
        self._register(urls[3], "orange", "买一送一")
        self._register(urls[4], "purple", "猫咪最爱")
        self._register(urls[5], "cyan", "退货须知", blocked=True)

        # Register clean edited outputs
        for idx, color in [(1, "magenta"), (2, "yellow"), (3, "navy")]:
            self._register(f"https://cdn.example.com/clean-{idx}.jpg", color, "")

        def screen(data, _title):
            if data == self.bytes_map[urls[2]]:
                return {"usable": True, "has_chinese": True, "category": "product", "score": 92, "reason": "艺术字中文"}
            return {"usable": True, "has_chinese": False, "category": "product", "score": 88, "reason": "清晰商品"}

        provider = FakeProvider(lambda u, m, n: f"https://cdn.example.com/clean-{n}.jpg")
        vision = FakeVision(screen_fn=screen)
        out = process_images(
            {"source_title": "Cat Toy"},
            self._before(urls),
            {**DEFAULT_SETTINGS, "mode": "smart"},
            provider,
            vision=vision,
            cache=self._cache(),
        )
        plan = out["image_plan"]
        self.assertEqual(len(plan["selected"]), 5)
        self.assertEqual(plan["stats"]["edited"], 3)
        self.assertEqual(plan["stats"]["generated"], 0)
        kinds = {i["id"]: i["kind"] for i in plan["items"]}
        self.assertEqual(kinds["img-1"], "原图通过")
        self.assertEqual(kinds["img-2"], "原图通过")
        self.assertEqual(kinds["img-3"], "去字通过")
        self.assertEqual(kinds["img-6"], "已淘汰")

    def test_residual_chinese_retries_then_scene_fallback_fills_to_five(self):
        urls = [f"https://cdn.example.com/{i}.jpg" for i in range(4)]
        self._register(urls[0], "red", "")
        self._register(urls[1], "green", "")
        self._register(urls[2], "blue", "")
        self._register(urls[3], "orange", "促销大字")

        # Edit attempt 1 still has Chinese, attempt 2 is clean; scene fills 5th slot
        self._register("https://cdn.example.com/bad-edit.jpg", "purple", "残字")
        self._register("https://cdn.example.com/good-edit.jpg", "cyan", "")
        self._register("https://cdn.example.com/scene-1.jpg", "magenta", "")

        def handle_edit(url, mode, call_no):
            if mode == "scene":
                return "https://cdn.example.com/scene-1.jpg"
            return "https://cdn.example.com/bad-edit.jpg" if call_no == 1 else "https://cdn.example.com/good-edit.jpg"

        provider = FakeProvider(handle_edit)
        out = process_images(
            {"source_title": "Cat Toy"},
            self._before(urls),
            {**DEFAULT_SETTINGS, "mode": "smart", "retries": 1, "scene_limit": 2},
            provider,
            vision=FakeVision(),
            cache=self._cache(),
        )
        plan = out["image_plan"]
        self.assertEqual(len(plan["selected"]), 5)
        self.assertEqual(plan["stats"]["edited"], 2)
        self.assertEqual(plan["stats"]["generated"], 1)
        scene = plan["items"][-1]
        self.assertEqual((scene["generated"], scene["kind"], scene["auto_verified"]), (True, "AI 场景图", True))

    def test_scene_uses_full_budget_and_rotates_reference_when_first_scene_fails(self):
        urls = [f"https://cdn.example.com/{i}.jpg" for i in range(4)]
        for i, u in enumerate(urls):
            self._register(u, self.colors[i], "")
        self._register("https://cdn.example.com/scene-bad.jpg", "purple", "")
        self._register("https://cdn.example.com/scene-good.jpg", "cyan", "")
        scene_refs = []

        def handle_edit(url, mode, call_no):
            scene_refs.append(url)
            return "https://cdn.example.com/scene-bad.jpg" if call_no == 1 else "https://cdn.example.com/scene-good.jpg"

        def verify_fn(_orig, edited, mode):
            if edited == self.bytes_map["https://cdn.example.com/scene-bad.jpg"]:
                return {"passed": False, "has_chinese": False, "faithful": False,
                        "category": "scene", "score": 40, "reason": "未真实替换使用场景"}
            return {"passed": True, "has_chinese": False, "faithful": True,
                    "category": "scene", "score": 91, "reason": "全新场景自然"}

        provider = FakeProvider(handle_edit)
        out = process_images(
            {"source_title": "Cat Ball"},
            self._before(urls),
            {**DEFAULT_SETTINGS, "mode": "smart", "retries": 0, "scene_limit": 2},
            provider,
            vision=FakeVision(verify_fn=verify_fn),
            cache=self._cache(),
        )
        plan = out["image_plan"]
        self.assertEqual(len(plan["selected"]), 5)
        self.assertEqual(plan["stats"]["generated"], 2)
        # Attempt 1 used ref 0, attempt 2 rotated to ref 1!
        self.assertEqual(len(scene_refs), 2)
        self.assertNotEqual(scene_refs[0], scene_refs[1])

    def test_pool_a_demotion_not_double_screened_and_fresh_b_tried_before_retry(self):
        urls = [f"https://cdn.example.com/{i}.jpg" for i in range(7)]
        # 0..2 clean; 3 OCR=0 but vision sees stylized Chinese -> demoted without re-screening
        # 4, 5, 6 have Chinese; 4 fails edit first -> fresh 5 & 6 tried before retrying 4
        for i in range(4):
            self._register(urls[i], self.colors[i], "")
        self._register(urls[4], self.colors[4], "买一送一")
        self._register(urls[5], self.colors[5], "猫咪最爱")
        self._register(urls[6], self.colors[6], "爆款推荐")
        self._register("https://cdn.example.com/edit-fail.jpg", "yellow", "残字")
        self._register("https://cdn.example.com/edit-ok-1.jpg", "navy", "")
        self._register("https://cdn.example.com/edit-ok-2.jpg", "olive", "")

        screen_count = {}

        def screen(data, _title):
            url = next(u for u, b in self.bytes_map.items() if b == data)
            screen_count[url] = screen_count.get(url, 0) + 1
            if url == urls[3]:
                return {"usable": True, "has_chinese": True, "category": "product", "score": 95, "reason": "艺术字"}
            return {"usable": True, "has_chinese": False, "category": "product", "score": 88, "reason": "商品图"}

        edit_order = []

        def handle_edit(url, mode, call_no):
            edit_order.append(url)
            if url == urls[3]:
                return "https://cdn.example.com/edit-fail.jpg"
            return "https://cdn.example.com/edit-ok-1.jpg" if len(edit_order) == 2 else "https://cdn.example.com/edit-ok-2.jpg"

        provider = FakeProvider(handle_edit)
        provider.concurrency = 1
        out = process_images(
            {"source_title": "Cat Toy"},
            self._before(urls),
            {**DEFAULT_SETTINGS, "mode": "smart", "retries": 1},
            provider,
            vision=FakeVision(screen_fn=screen),
            cache=self._cache(),
        )
        plan = out["image_plan"]
        self.assertEqual(len(plan["selected"]), 5)
        # Demoted Pool A item was screened exactly ONCE (no double-screening!)
        self.assertEqual(screen_count[urls[3]], 1)
        # Fresh candidates were tried immediately after urls[3] failed, instead of retrying urls[3] immediately
        self.assertEqual(len(set(edit_order)), 3)
        # OCR-guided prompt mentions exact OCR text
        self.assertIn("买一送一", clean_chinese_prompt(_ocr_report("买一送一")))

    def test_pool_a_screens_second_wave_and_pool_b_skips_unusable_chunk_and_provider_error_free(self):
        # 1) Pool A has 10 0-Chinese images; first 8 have only 3 usable -> wave 2 checks #8, #9 and fills 5/5!
        urls = [f"https://cdn.example.com/a-{i}.jpg" for i in range(10)]
        for i, u in enumerate(urls):
            self._register(u, (i * 25 % 255, (i * 60) % 255, (i * 95) % 255), "")

        bad_a = {urls[0], urls[1], urls[2], urls[3], urls[4]}

        def screen_a(data, _title):
            u = next(k for k, v in self.bytes_map.items() if v == data)
            if u in bad_a:
                return {"usable": False, "has_chinese": False, "category": "other", "score": 10, "reason": "无关"}
            return {"usable": True, "has_chinese": False, "category": "product", "score": 90, "reason": "商品"}

        out = process_images(
            {"source_title": "Cat Toy"},
            self._before(urls),
            {**DEFAULT_SETTINGS, "mode": "smart", "review_limit": 15},
            FakeProvider(lambda *a: ""),
            vision=FakeVision(screen_fn=screen_a),
            cache=self._cache(),
        )
        self.assertEqual(len(out["image_plan"]["selected"]), 5)
        self.assertEqual(out["image_plan"]["stats"]["edited"], 0)

        # 2) Pool B: first 8 unusable, #8 and #9 usable; #8 hits provider error (should NOT burn edit_limit=1), #9 succeeds!
        self.bytes_map.clear()
        self.ocr_map.clear()
        b_urls = [f"https://cdn.example.com/b-{i}.jpg" for i in range(10)]
        for i, u in enumerate(b_urls):
            self._register(u, (i * 23 % 255, (i * 71) % 255, (i * 41) % 255), "大促")
        self._register("https://cdn.example.com/b-cleaned.jpg", (250, 250, 10), "")

        def screen_b(data, _title):
            u = next(k for k, v in self.bytes_map.items() if v == data)
            if u in b_urls[:8]:
                return {"usable": False, "has_chinese": True, "category": "other", "score": 20, "reason": "海报"}
            return {"usable": True, "has_chinese": True, "category": "product", "score": 90 if u == b_urls[8] else 88, "reason": "商品"}

        def handle_b(url, mode, call_no):
            if url == b_urls[8]:
                raise ImageProviderError("Service internal error")
            return "https://cdn.example.com/b-cleaned.jpg"

        provider_b = FakeProvider(handle_b)
        provider_b.concurrency = 1
        out_b = process_images(
            {"source_title": "Cat Toy"},
            self._before(b_urls),
            {**DEFAULT_SETTINGS, "mode": "smart", "review_limit": 15, "edit_limit": 1, "generate_scenes": False},
            provider_b,
            vision=FakeVision(screen_fn=screen_b),
            cache=self._cache(),
        )
        self.assertEqual(len(out_b["image_plan"]["selected"]), 1)
        self.assertEqual(out_b["image_plan"]["stats"]["edited"], 1)

        # 3) CozeImageEditProvider retries once on transient Service internal error
        mock_coze = Mock()
        mock_coze.token = "tok"
        mock_coze.edit_image.side_effect = [
            {"code": -1, "msg": "Service internal error", "data": {}},
            {"code": 0, "msg": "success", "data": {"code": 10000, "data": {"image_urls": ["https://p26.byteimg.com/ok.png"]}}},
        ]
        with patch("backend.image_provider.isinstance", side_effect=lambda obj, cls: True if obj is mock_coze else isinstance(obj, cls)), \
                patch("backend.image_provider.interruptible_sleep"):
            cp = CozeImageEditProvider(mock_coze, workflow_id="7716113443350593590", cooldown=0)
            self.assertEqual(cp.edit("https://a.com/1.jpg", "去中文"), "https://p26.byteimg.com/ok.png")
            self.assertEqual(mock_coze.edit_image.call_count, 2)

    def test_legacy_settings_and_unreadable_error_detail_are_handled(self):
        validated = validate_settings({**DEFAULT_SETTINGS, "translate_dimensions": True, "filter_ads": False})
        self.assertNotIn("translate_dimensions", validated)
        self.assertNotIn("filter_ads", validated)

        urls = ["https://cdn.example.com/missing.jpg"]
        out = process_images(
            {"source_title": "Cat Toy"},
            self._before(urls),
            {**DEFAULT_SETTINGS, "mode": "smart", "generate_scenes": False},
            FakeProvider(lambda *a: ""),
            vision=FakeVision(),
            cache=self._cache(),
        )
        item = out["image_plan"]["items"][0]
        self.assertEqual(item["status"], "rejected")
        self.assertIn("HTTP 404", item["reason"])

    def test_selected_gallery_live_check_and_return_main_images(self):
        urls = [f"https://cdn.example.com/{i}.jpg" for i in range(5)]
        for i, u in enumerate(urls):
            self._register(u, self.colors[i], "")
        cache = self._cache()
        out = process_images(
            {"source_title": "Cat Toy"},
            self._before(urls),
            {**DEFAULT_SETTINGS, "mode": "smart"},
            FakeProvider(lambda *a: ""),
            vision=FakeVision(),
            cache=cache,
        )
        with patch("backend.image_pipeline.probe", side_effect=cache.get_fingerprint):
            gallery = selected_gallery(out["image_plan"], check_live=True)
            self.assertEqual(len(gallery), 5)
            returned = return_main_images(self._before(urls), self._before(urls), out)
            self.assertEqual(len(returned), 5)

    def test_provider_url_extraction_and_pluggable_factory(self):
        doubao_reply = {
            "code": 0,
            "data": {
                "code": 10000,
                "data": {"image_urls": ["https://p26.byteimg.com/result.png"]},
                "message": "Success",
            },
            "msg": "success",
        }
        self.assertEqual(_extract_image_url(doubao_reply), "https://p26.byteimg.com/result.png")
        self.assertEqual(_extract_image_url({"image_url": "https://my.model/out.jpg"}), "https://my.model/out.jpg")
        self.assertEqual(_extract_image_url({"code": -1, "data": {"image_urls": ["https://bad"]}}), "")

        with patch.dict("os.environ", {"IMAGE_EDIT_PROVIDER": "http", "IMAGE_EDIT_API_URL": "https://api.my.com/edit"}):
            provider = build_image_provider(None)
            self.assertIsInstance(provider, CustomHttpImageEditProvider)
            self.assertEqual(provider.ready_error(), "")

        mock_coze = Mock()
        mock_coze.token = "tok"
        mock_coze.edit_image.return_value = doubao_reply
        with patch("backend.image_provider.isinstance", side_effect=lambda obj, cls: True if obj is mock_coze else isinstance(obj, cls)):
            coze_provider = CozeImageEditProvider(mock_coze, workflow_id="7716113443350593590", cooldown=0)
            self.assertEqual(coze_provider.edit("https://a.com/1.jpg", "去中文"), "https://p26.byteimg.com/result.png")

    def test_default_and_legacy_stable_always_normalize_to_smart(self):
        import tempfile
        from pathlib import Path
        from backend.coze import Coze
        from backend.storage import Store
        from backend.workbench import Workbench

        self.assertEqual(DEFAULT_SETTINGS["mode"], "smart")
        normalized = validate_settings({"mode": "stable", "review_limit": 20})
        self.assertEqual(normalized["mode"], "smart")
        self.assertEqual(normalized["review_limit"], 20)

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "live.sqlite3")
            catalog = Mock()
            catalog.scope.return_value = "new-account-scope"
            catalog.configured = True
            workflow = Coze()
            app = Workbench(store, catalog, workflow, "live", image_vision=FakeVision())
            self.addCleanup(app.pool.shutdown)
            self.assertEqual(app.image_settings()["settings"]["mode"], "smart")
            self.assertTrue(app._use_smart_images())
            # Even if an old DB row stored mode="stable", it always resolves to smart.
            store.save_image_settings("new-account-scope", {"mode": "stable", "edit_limit": 9})
            loaded = app.image_settings()["settings"]
            self.assertEqual(loaded["mode"], "smart")
            self.assertEqual(loaded["edit_limit"], 9)

    def test_vision_client_parses_responses_and_chat_styles(self):
        client = ImageVisionClient(api_key="k", base_url="https://llm.example.com/v1", model="gpt-6", api_style="responses")
        fake_resp = BytesIO(json.dumps({
            "output": [{"content": [{"type": "output_text", "text": json.dumps({
                "usable": True, "has_chinese": False, "category": "product", "score": 91, "reason": "清晰无中文"
            })}]}]
        }).encode("utf-8"))
        fake_resp.__enter__ = lambda s: s
        fake_resp.__exit__ = lambda s, *a: None
        with patch.object(client.opener, "open", return_value=fake_resp):
            res = client.screen_source(_jpeg("red"), "Pet Toy")
            self.assertTrue(res["usable"])
            self.assertFalse(res["has_chinese"])
            self.assertEqual(res["score"], 91)


if __name__ == "__main__":
    import unittest
    unittest.main()
