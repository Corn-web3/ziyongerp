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
        # Location-guided prompt must NOT leak raw Chinese OCR text into the diffusion prompt!
        ocr_box = {
            "rows": [{"text": "买一送一", "box": [40, 30, 260, 120], "confidence": 1.0}],
            "text": "买一送一", "chinese": "买一送一", "chinese_count": 4, "line_count": 1, "blocked_ad": False, "digest": "d",
        }
        prompt = clean_chinese_prompt(ocr_box, feedback="去字后仍检出残留中文（過口苔木）。")
        self.assertNotIn("买一送一", prompt)
        self.assertNotIn("過口苔木", prompt)
        self.assertIn("左上角", prompt)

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

        plan_resp = BytesIO(json.dumps({
            "output": [{"content": [{"type": "output_text", "text": json.dumps({
                "view": "flat_lay",
                "subject_preserve": "黑色腰带、足球网兜和黑色弹力连接绳",
                "scenes": [
                    "保持俯拍平铺视角不变，将背景替换为阳光户外绿茵草坪表面",
                    "保持俯拍平铺视角不变，将背景替换为深灰健身房橡胶地垫表面",
                ],
            })}]}]
        }).encode("utf-8"))
        plan_resp.__enter__ = lambda s: s
        plan_resp.__exit__ = lambda s, *a: None
        with patch.object(client.opener, "open", return_value=plan_resp):
            planned = client.plan_scenes(_jpeg("blue"), "足球颠球训练器", category="运动器材", count=2)
            self.assertEqual(planned["view"], "flat_lay")
            self.assertIn("弹力连接绳", planned["subject_preserve"])
            self.assertEqual(len(planned["scenes"]), 2)

    def test_clean_first_ordering_relay_retry_low_conf_rescue_and_dynamic_scenes(self):
        from backend.image_pipeline import scene_prompt

        # 1) Dense text triggers solid-panel wipe instruction without leaking text; relay uses relay wording.
        dense_ocr = {
            "rows": [
                {"text": "进口潜水面料防水防尘耐用贴合", "box": [100, 100, 450, 280], "confidence": 0.9},
                {"text": "加厚魔术贴随意调节长度适配多球", "box": [550, 720, 900, 880], "confidence": 0.9},
            ],
            "text": "进口潜水面料防水防尘耐用贴合 加厚魔术贴随意调节长度适配多球",
            "chinese": "进口潜水面料防水防尘耐用贴合加厚魔术贴随意调节长度适配多球",
            "chinese_count": 28, "line_count": 2, "blocked_ad": False, "digest": "d",
        }
        dense_p = clean_chinese_prompt(dense_ocr)
        self.assertNotIn("潜水面料", dense_p)
        self.assertIn("左上角", dense_p)
        self.assertIn("右下角", dense_p)
        self.assertIn("抹平为干净平滑的纯色背景", dense_p)

        relay_p = clean_chinese_prompt(
            {"rows": [{"text": "只住", "box": [120, 270, 260, 320], "confidence": 0.3}], "chinese": "只住", "chinese_count": 2},
            relay=True,
        )
        self.assertIn("已初步去字", relay_p)
        self.assertIn("左上角", relay_p)
        self.assertNotIn("只住", relay_p)

        # 2) Clean-first ordering: lightly-labeled SKU (2 chars) is tried BEFORE dense 30-char main poster!
        dense_main = "https://cdn.example.com/dense-main.jpg"
        light_sku = "https://cdn.example.com/light-sku.jpg"
        self.bytes_map[dense_main] = _jpeg((10, 20, 30))
        self.ocr_map[dense_main] = dense_ocr
        self.bytes_map[light_sku] = _jpeg((200, 180, 40))
        self.ocr_map[light_sku] = {
            "rows": [{"text": "热卖", "box": [50, 50, 150, 120], "confidence": 0.9}],
            "text": "热卖", "chinese": "热卖", "chinese_count": 2, "line_count": 1, "blocked_ad": False, "digest": "d",
        }
        # Cleaned light_sku has 1-2 low-confidence false-positive OCR chars (0.3) -> rescued by vision!
        low_conf_out = "https://cdn.example.com/light-clean.jpg"
        self.bytes_map[low_conf_out] = _jpeg((210, 190, 50))
        self.ocr_map[low_conf_out] = {
            "rows": [{"text": "只住", "box": [120, 270, 260, 320], "confidence": 0.3}],
            "text": "只住", "chinese": "只住", "chinese_count": 2, "line_count": 1, "blocked_ad": False, "digest": "d",
        }
        # dense_main: attempt 1 reduces 28 chars -> 4 chars (relay eligible!), attempt 2 relays from pass-1 URL!
        pass1_url = "https://cdn.example.com/dense-pass1.jpg"
        pass2_url = "https://cdn.example.com/dense-pass2.jpg"
        self.bytes_map[pass1_url] = _jpeg((30, 40, 50))
        self.ocr_map[pass1_url] = {
            "rows": [{"text": "残留文字", "box": [50, 800, 250, 900], "confidence": 0.9}],
            "text": "残留文字", "chinese": "残留文字", "chinese_count": 4, "line_count": 1, "blocked_ad": False, "digest": "d",
        }
        self.bytes_map[pass2_url] = _jpeg((60, 80, 100))
        self.ocr_map[pass2_url] = _ocr_report("")
        scene_out = "https://cdn.example.com/scene-grass.jpg"
        self.bytes_map[scene_out] = _jpeg((20, 180, 60))
        self.ocr_map[scene_out] = _ocr_report("")

        def handle(url, mode, call_no):
            if mode == "scene":
                return scene_out
            if url == light_sku:
                return low_conf_out
            if url == dense_main:
                return pass1_url
            if url == pass1_url:
                return pass2_url
            return pass2_url

        class PlanningVision(FakeVision):
            def __init__(self):
                super().__init__()
                self.plan_calls = 0

            def plan_scenes(self, image_bytes, title, *, category="", count=3):
                self.plan_calls += 1
                return {
                    "view": "flat_lay",
                    "subject_preserve": "黑色腰带与弹力连接绳",
                    "scenes": ["保持俯拍平铺视角，将背景替换为户外绿茵草坪表面"],
                }

        before = {
            "shopId": "1", "detailId": "200", "title": "足球颠球带", "categoryName": "健身器材",
            "imgUrls": [dense_main],
            "skuMap": {";a;": {"imgUrl": light_sku}},
        }
        provider = FakeProvider(handle)
        provider.concurrency = 1
        vision = PlanningVision()
        out = process_images(
            {"source_title": "足球颠球带"},
            before,
            {**DEFAULT_SETTINGS, "retries": 1, "scene_limit": 1},
            provider,
            vision=vision,
            cache=self._cache(),
        )
        plan = out["image_plan"]
        # 1) light_sku edited FIRST (rescued via low-conf vision check!), then dense_main pass 1, then relay from pass1_url!
        clean_calls = [(u, p) for u, m, p in provider.calls if m == "clean"]
        self.assertEqual([u for u, _ in clean_calls], [light_sku, dense_main, pass1_url])
        self.assertIn("已初步去字", clean_calls[2][1])
        # 2) Dynamic scene planning ran ONCE for the scene fallback and injected flat_lay + subject_preserve!
        self.assertEqual(vision.plan_calls, 1)
        scene_calls = [p for _, m, p in provider.calls if m == "scene"]
        self.assertEqual(len(scene_calls), 1)
        self.assertIn("绿茵草坪", scene_calls[0])
        self.assertIn("严禁改变俯拍平铺视角", scene_calls[0])
        self.assertIn("黑色腰带与弹力连接绳", scene_calls[0])
        # Planned scene with subject_preserve must NOT echo the raw 1688 Chinese title!
        self.assertNotIn("足球颠球带", scene_calls[0])
        self.assertEqual(len(plan["selected"]), 3)
        # Verify fallback scene_prompt has no hardcoded living room sofa either.
        self.assertNotIn("客厅", scene_prompt("足球颠球带", 1))
        self.assertNotIn("沙发", scene_prompt("足球颠球带", 2))

    def test_review_fixes_low_conf_original_enters_pool_a_and_heavy_garble_does_not_relay(self):
        # 1) Clean original with 0.3-confidence OCR false positive is approved directly in Pool A with 0 edits!
        fp_orig = "https://cdn.example.com/fp-orig.jpg"
        self.bytes_map[fp_orig] = _jpeg((12, 140, 210))
        self.ocr_map[fp_orig] = {
            "rows": [{"text": "只住", "box": [120, 270, 260, 320], "confidence": 0.3}],
            "text": "只住", "chinese": "只住", "chinese_count": 2, "line_count": 1, "blocked_ad": False, "digest": "d",
        }
        # 2) Heavy poster (30 chars) whose pass 1 leaves 20 garbled chars (>10) must retry from ORIGINAL, NOT relay!
        heavy = "https://cdn.example.com/heavy.jpg"
        garbled = "https://cdn.example.com/garbled-pass1.jpg"
        cleaned = "https://cdn.example.com/heavy-clean.jpg"
        self.bytes_map[heavy] = _jpeg((220, 40, 40))
        self.ocr_map[heavy] = {
            "rows": [{"text": "一二三四五六七八九十一二三四五六七八九十一二三四五六七八九十", "box": [100, 100, 500, 500], "confidence": 0.9}],
            "text": "一" * 30, "chinese": "一" * 30, "chinese_count": 30, "line_count": 1, "blocked_ad": False, "digest": "d",
        }
        self.bytes_map[garbled] = _jpeg((220, 80, 80))
        self.ocr_map[garbled] = {
            "rows": [{"text": "過口苔木面脚阴水哈监防全阳绑的茄报征昭佬", "box": [100, 100, 500, 500], "confidence": 0.3}],
            "text": "過口苔木面脚阴水哈监防全阳绑的茄报征昭佬",
            "chinese": "過口苔木面脚阴水哈监防全阳绑的茄报征昭佬",
            "chinese_count": 20, "line_count": 1, "blocked_ad": False, "digest": "d",
        }
        self.bytes_map[cleaned] = _jpeg((40, 200, 40))
        self.ocr_map[cleaned] = _ocr_report("")

        def handle(url, mode, call_no):
            return garbled if call_no == 1 else cleaned

        provider = FakeProvider(handle)
        provider.concurrency = 1
        out = process_images(
            {"source_title": "健身器材"},
            self._before([fp_orig, heavy]),
            {**DEFAULT_SETTINGS, "retries": 1, "generate_scenes": False},
            provider,
            vision=FakeVision(),
            cache=self._cache(),
        )
        plan = out["image_plan"]
        self.assertEqual(len(plan["selected"]), 2)
        # fp_orig passed directly as 原图通过 with 0 edits; heavy retried from ORIGINAL (not garbled pass 1)!
        self.assertEqual([u for u, _, _ in provider.calls], [heavy, heavy])
        by_orig = {i["original"]: i for i in plan["items"]}
        self.assertEqual(by_orig[fp_orig]["kind"], "原图通过")
        self.assertEqual(by_orig[heavy]["kind"], "去字通过")

    def test_detail_collage_never_promoted_to_scene_ref_and_vision_retries_timeout(self):
        # 1) Detail collage cleaned with high score must stay category="detail" and NOT be used as scene reference;
        #    untouched original product shot (even with lower score) is preferred over cleaned edit as scene reference!
        collage = "https://cdn.example.com/collage-01-02.jpg"
        cleaned_prod = "https://cdn.example.com/cleaned-prod.jpg"
        untouched_prod = "https://cdn.example.com/untouched-prod.jpg"
        collage_out = "https://cdn.example.com/collage-clean.jpg"
        cleaned_prod_out = "https://cdn.example.com/prod-clean.jpg"
        scene_out = "https://cdn.example.com/scene-ok.jpg"

        self._register(collage, (10, 120, 220), "进口面料")
        self._register(cleaned_prod, (80, 80, 80), "促销")
        self._register(untouched_prod, (240, 240, 240), "")
        self._register(collage_out, (20, 140, 230), "")
        self._register(cleaned_prod_out, (90, 90, 90), "")
        self._register(scene_out, (40, 180, 60), "")

        def screen(data, _title):
            if data == self.bytes_map[collage]:
                return {"usable": True, "has_chinese": True, "category": "detail", "score": 85, "reason": "双栏拼图"}
            if data == self.bytes_map[cleaned_prod]:
                return {"usable": True, "has_chinese": True, "category": "product", "score": 88, "reason": "商品图"}
            return {"usable": True, "has_chinese": False, "category": "product", "score": 90, "reason": "原图商品"}

        def verify(_orig, edited, mode):
            # Even if verify_edited mistakenly returns category="product" with 99 score for collage, code keeps "detail"!
            if edited == self.bytes_map[collage_out]:
                return {"passed": True, "has_chinese": False, "faithful": True, "category": "product", "score": 99, "reason": "ok"}
            if edited == self.bytes_map[cleaned_prod_out]:
                return {"passed": True, "has_chinese": False, "faithful": True, "category": "product", "score": 96, "reason": "ok"}
            return {"passed": True, "has_chinese": False, "faithful": True, "category": "scene", "score": 92, "reason": "ok"}

        scene_refs = []

        def handle(url, mode, call_no):
            if mode == "scene":
                scene_refs.append(url)
                return scene_out
            if url == collage:
                return collage_out
            return cleaned_prod_out

        provider = FakeProvider(handle)
        provider.concurrency = 1
        out = process_images(
            {"source_title": "颠球袋"},
            self._before([collage, cleaned_prod, untouched_prod]),
            {**DEFAULT_SETTINGS, "retries": 0, "scene_limit": 1},
            provider,
            vision=FakeVision(screen_fn=screen, verify_fn=verify),
            cache=self._cache(),
        )
        by_orig = {i["original"]: i for i in out["image_plan"]["items"] if not i.get("generated")}
        self.assertEqual(by_orig[collage]["category"], "detail")
        # Scene ref MUST be untouched_prod (score 90, 原图通过), NOT collage (detail) and NOT cleaned_prod (score 96, 去字通过)!
        self.assertEqual(scene_refs, [untouched_prod])
        # Cover image #1 MUST be a real product shot, NOT the detail collage!
        selected_first = next(i for i in out["image_plan"]["items"] if i["id"] == out["image_plan"]["selected"][0])
        self.assertEqual(selected_first["category"], "product")

        # 2) ImageVisionClient retries once on transient timeout and succeeds!
        client = ImageVisionClient(api_key="k", base_url="https://llm.example.com/v1", model="gpt-6", api_style="responses")
        ok_resp = BytesIO(json.dumps({
            "output": [{"content": [{"type": "output_text", "text": json.dumps({
                "usable": True, "has_chinese": False, "category": "product", "score": 90, "reason": "ok"
            })}]}]
        }).encode("utf-8"))
        ok_resp.__enter__ = lambda s: s
        ok_resp.__exit__ = lambda s, *a: None
        with patch.object(client.opener, "open", side_effect=[TimeoutError("timed out"), ok_resp]) as mock_open, \
                patch("backend.image_vision.interruptible_sleep"):
            res = client.screen_source(_jpeg("red"), "颠球袋")
            self.assertTrue(res["usable"])
            self.assertEqual(mock_open.call_count, 2)

        # 3) Clean & relay prompts explicitly instruct removing colored circular/square promo badges!
        self.assertIn("整个角标徽章图形连同内部文字一并彻底擦除", clean_chinese_prompt())
        self.assertIn("整个角标图形连同内部文字一并彻底擦除", clean_chinese_prompt(relay=True))


if __name__ == "__main__":
    import unittest
    unittest.main()
