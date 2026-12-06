import json
import os
import unittest
from copy import deepcopy
from unittest.mock import Mock, patch

from backend.draft_return import build_return_draft
from backend.miaoshou import SAVE, Miaoshou, MiaoshouError, MiaoshouWriteUncertain
from backend.results import generation_preview


class DraftReturnTests(unittest.TestCase):
    def setUp(self):
        with patch.dict(os.environ, {"MIAOSHOU_APP_KEY": "sample-key", "MIAOSHOU_APP_SECRET": "sample-secret",
                                     "MIAOSHOU_REQUEST_INTERVAL": "0"}):
            self.client = Miaoshou()
        self.client.category_rules = Mock(return_value={})
        self.original = "https://supplier.example/bed.png"
        self.candidate = "https://images.example/edited.png"
        self.before = {
            "detailId": "45", "shopId": "23", "editModel": "shop", "cid": "25",
            "title": "旧标题", "multiLanguageTitleMap": {"de": "Bett", "en": "Old"},
            "imgUrls": [self.original] + [f"https://supplier.example/view-{i}.png" for i in range(1, 6)],
            "mainImgAppVideoId": 876,
            "skuMap": {";p;": {"length": "6", "weight": 500, "price": "20", "imgUrl": self.original}},
            "goodsLayerDecorationReqs": [{"type": "image", "content": {"imgUrl": self.original}}],
            "saleAttributes": [{"values": [{"skuKey": "p", "imgUrls": [self.original]}]}],
        }
        self.result = {
            "titles": {"zh_title": "新标题", "en_title": "New bed"},
            "image_tasks": [{"source_url": self.original, "image_report": {"candidate_image": self.candidate,
                                                                            "use_image": self.original}}],
            "measurements": [{"scope": "包装", "sku": ";p;", "mm": 71, "field": "长度", "errors": []}],
            "source_materials": {"weight_units": {"draft_weight": "g"}},
            "skus": [{"id": ";p;", "weight": 480}], "size_chart": {"status": "待补齐", "rows": []},
        }
        self.current = deepcopy(self.before)

    def test_compose_from_fresh_shop_data_with_all_picture_slots_and_units(self):
        self.current["skuMap"][";p;"]["price"] = "25"
        self.current["multiLanguageTitleMap"]["fr"] = "Lit"
        draft = build_return_draft("23", "45", self.before, self.current, self.result)
        self.assertEqual((draft["shopId"], draft["detailId"], draft["title"]), (23, 45, "新标题"))
        self.assertEqual(draft["multiLanguageTitleMap"], {"de": "Bett", "en": "New bed", "fr": "Lit"})
        self.assertEqual(draft["imgUrls"], [self.candidate, *self.before["imgUrls"][1:5]])
        self.assertEqual(draft["saleAttributes"][0]["values"][0]["imgUrls"], [self.candidate])
        self.assertEqual(draft["goodsLayerDecorationReqs"], [])
        self.assertEqual(draft["skuMap"][";p;"], {"length": "7.1", "weight": 480, "price": "25", "imgUrl": self.candidate})
        self.assertNotIn("mainImgAppVideoId", draft)
        self.assertNotIn("sizeCharts", draft)
        self.assertEqual(self.current["imgUrls"][0], self.original)
        self.current["newPlatformField"] = {"value": 1}
        with self.assertRaisesRegex(ValueError, "newPlatformField"):
            build_return_draft("23", "45", self.before, self.current, self.result)

    def test_unchanged_suggestions_do_not_revert_remote_edits(self):
        self.result["titles"]["zh_title"] = self.before["title"]
        self.current["title"] = "运营后来改了标题"
        self.assertEqual(build_return_draft("23", "45", self.before, self.current, self.result)["title"],
                         self.current["title"])
        self.result["titles"]["zh_title"] = "AI 也改了标题"
        with self.assertRaisesRegex(ValueError, "已修改"):
            build_return_draft("23", "45", self.before, self.current, self.result)
        self.result["source_meta"] = {"shop_id": "34", "detail_id": "45"}
        with self.assertRaisesRegex(ValueError, "不匹配"):
            build_return_draft("23", "45", self.before, self.current, self.result)

    def test_protocol_relative_and_wrapped_secondary_photos_match_the_edited_source(self):
        relative = self.original.removeprefix("https:")
        photo = {"imgUrl": relative, "label": "红色"}
        self.before["saleAttributes"][0]["values"][0]["imgUrls"] = [photo]
        self.before["skuMap"][";p;"]["imgUrl"] = relative
        draft = build_return_draft("23", "45", self.before, deepcopy(self.before), self.result)
        self.assertEqual(draft["saleAttributes"][0]["values"][0]["imgUrls"], [{"imgUrl": self.candidate, "label": "红色"}])
        self.assertEqual(draft["skuMap"][";p;"]["imgUrl"], self.candidate)

    def test_every_save_sends_an_explicit_empty_product_description(self):
        field = "goodsLayerDecorationReqs"
        text = {"type": "text", "content": {"text": "产品说明"}}
        image = {"type": "image", "content": {"imgUrl": self.original}}
        self.before[field] = [image, text]
        original = deepcopy(self.before)
        for current_fields in ({field: [image, text]}, {field: [text]}, {field: []}, {field: None}, {}):
            with self.subTest(current_fields=current_fields):
                current = {k: deepcopy(v) for k, v in self.before.items() if k != field}
                current.update(deepcopy(current_fields))
                current["productGuideFileUrl"] = "https://supplier.example/manual.pdf"
                latest = deepcopy(current)
                with (patch.object(self.client, "unpublished"), patch.object(self.client, "detail", return_value=current),
                      patch.object(self.client, "_call") as send):
                    self.client.return_generated("23", "45", self.before, self.result)
                send.assert_called_once()
                endpoint, body = send.call_args.args
                self.assertEqual(endpoint, SAVE)
                draft = body["shopCollectItemInfo"]
                self.assertEqual(draft[field], [])
                self.assertEqual(draft["imgUrls"], [self.candidate, *self.before["imgUrls"][1:5]])
                self.assertEqual(draft["skuMap"][";p;"]["imgUrl"], self.candidate)
                self.assertEqual(draft["productGuideFileUrl"], current["productGuideFileUrl"])
                self.assertEqual(current, latest)
                self.assertEqual(self.before, original)

    def test_cat_tree_uses_fixed_guide_for_numeric_and_string_category_ids(self):
        guide_url = ("https://earth-rt.chengji-inc.com/app_attach_file/15235074/pddkj/2026-11-18/"
                     "391543b6-b261-44fa-a1bc-307c7677a708.pdf")
        before = {**self.before, "cid": "1497"}
        old = {"productGuideFileName": "old.pdf", "productGuideFileUrl": "https://supplier.example/old.pdf"}
        for cid, previous in ((1497, {}), ("1497", old)):
            with self.subTest(cid=cid):
                current = {**self.current, "cid": cid, **previous}
                with (patch.object(self.client, "unpublished"), patch.object(self.client, "detail", return_value=current),
                      patch.object(self.client, "_call") as send):
                    preview = self.client.dry_run_return("23", "45", before, self.result)
                    send.assert_not_called()
                    self.client.return_generated("23", "45", before, self.result)
                send.assert_called_once_with(SAVE, preview)
                draft = preview["shopCollectItemInfo"]
                self.assertEqual(draft["productGuideFileName"], "猫爬架.PDF")
                self.assertEqual(draft["productGuideFileUrl"], guide_url)
                self.assertEqual({k: current[k] for k in old if k in current}, previous)

    def test_cat_tree_in_title_does_not_change_another_category_guide(self):
        before = {**self.before, "cid": "1496", "title": "猫爬架配件"}
        self.result["titles"]["zh_title"] = "猫爬架替换抓柱"
        old = {"productGuideFileName": "post.pdf", "productGuideFileUrl": "https://supplier.example/post.pdf"}
        for previous in ({}, old):
            with self.subTest(previous=previous):
                draft = build_return_draft("23", "45", before, {**before, **previous}, self.result)
                self.assertEqual({k: draft[k] for k in old if k in draft}, previous)

    def test_every_save_uses_the_fixed_outer_packaging(self):
        package_photo = ("https://earth-rt.chengji-inc.com/picture/14984419/2026-11-09/"
                         "1b785e63-df18-4378-85b1-81c6a8d12af6.jpeg")
        cases = (
            {"outerPackageShape": None, "outerPackageType": None, "outerPackageImgUrls": []},
            {"outerPackageShape": 2, "outerPackageType": 1, "outerPackageImgUrls": [self.original]},
        )
        for previous in cases:
            with self.subTest(previous=previous):
                current = {**self.current, **previous, "productOriginProvince": "310000"}
                with (patch.object(self.client, "unpublished"), patch.object(self.client, "detail", return_value=current),
                      patch.object(self.client, "_call") as send):
                    self.client.return_generated("23", "45", self.before, self.result)
                send.assert_called_once()
                endpoint, body = send.call_args.args
                self.assertEqual(endpoint, SAVE)
                draft = body["shopCollectItemInfo"]
                self.assertEqual(draft["outerPackageShape"], 1)
                self.assertEqual(draft["outerPackageType"], 0)
                self.assertIs(type(draft["outerPackageShape"]), int)
                self.assertIs(type(draft["outerPackageType"]), int)
                self.assertEqual(draft["outerPackageImgUrls"], [package_photo])
                self.assertEqual(draft["imgUrls"], [self.candidate, *self.before["imgUrls"][1:5]])
                self.assertEqual(draft["skuMap"][";p;"]["price"], "20")
                self.assertEqual(draft["productOriginProvince"], "310000")
                self.assertEqual({field: current[field] for field in previous}, previous)

    def test_origin_province_uses_zhejiang_only_for_current_chinese_origin(self):
        country = "productOriginCountry"
        province = "productOriginProvince"
        zhejiang = "43000000000031"
        before = {**self.before, country: "CN"}
        for origin, expected in (
            ({country: "CN"}, {country: "CN", province: zhejiang}),
            ({country: "CN", province: ""}, {country: "CN", province: zhejiang}),
            ({country: "CN", province: "310000"}, {country: "CN", province: zhejiang}),
            ({country: "US", province: "CA"}, {country: "US", province: "CA"}),
            ({}, {}),
        ):
            with self.subTest(origin=origin):
                current = {**self.current, **origin}
                payload = build_return_draft("23", "45", before, current, self.result)
                self.assertEqual({k: payload[k] for k in (country, province) if k in payload}, expected)

    def test_save_fills_exposed_manufacturing_selector_for_chinese_origin(self):
        field = "manufacturingLocationRegionShortNameList"
        for country, published, expected in (
            ("CN", {field: []}, {field: ["CN"]}),
            ("CN", {field: None}, {field: ["CN"]}),
            ("CN", {field: ["US"]}, {field: ["US", "CN"]}),
            ("CN", {field: ["CN", "US"]}, {field: ["CN", "US"]}),
            ("CN", {}, {}),
            ("US", {field: []}, {field: []}),
        ):
            with self.subTest(country=country, published=published):
                current = {**self.current, "productOriginCountry": country, **deepcopy(published)}
                saved = build_return_draft("23", "45", self.before, current, self.result)
                self.assertEqual({field: saved[field]} if field in saved else {}, expected)
                self.assertEqual({field: current[field]} if field in current else {}, published)
                if country == "CN":
                    self.assertEqual(saved["productOriginProvince"], "43000000000031")

    def test_packaging_report_keeps_store_values_and_fills_only_missing_fields(self):
        original = self.before["skuMap"][";p;"]
        original.update(length="42.00", width=None, height=0, weight=4000, netWeight=3500)
        self.before["skuMap"][";two;"] = {"price": 12, "weight": None}
        self.current = deepcopy(self.before)
        self.current["skuMap"][";p;"]["height"] = "6.50"
        self.result["sku_packaging"] = {"rows": [
            {"sku_key": ";two;", "name": "双件",
             "length": 30, "width": 20, "height": 9, "weight": 850,
             "sources": dict.fromkeys(("length", "width", "height", "weight"), "estimated")},
            {"sku_key": ";p;", "name": "蘑菇窝",
             "length": 666, "width": 30.5, "height": 6, "weight": 12345,
             "sources": dict.fromkeys(("length", "width", "height", "weight"), "estimated")},
        ]}
        self.result["writeback"] = {"changes": [
            {"path": ["skuMap", ";p;", "weight"], "value": 999},
            {"path": ["skuMap", ";p;", "netWeight"], "value": 999},
        ]}
        fields = generation_preview(self.result, self.before)["measurements"]
        single = [row for row in fields if row["sku"] == "蘑菇窝"]
        self.assertEqual([(r["label"], r["value"], r["unit"]) for r in single], [
            ("长度（妙手原值）", "42.00", "cm"), ("宽度（AI 估算）", "30.5", "cm"),
            ("高度（AI 估算）", "6", "cm"), ("毛重（妙手原值）", "4000", "g")])
        self.assertEqual(len(fields), 8)
        payload = build_return_draft("23", "45", self.before, self.current, self.result)
        self.assertEqual(payload["skuMap"][";p;"], {**original, "width": "30.5", "height": "6.50",
                                                    "imgUrl": self.candidate})
        self.assertEqual(payload["skuMap"][";two;"], {"price": 12, "weight": 850,
                                                       "length": "30", "width": "20", "height": "9"})
        self.assertEqual(build_return_draft("23", "45", self.before, payload, self.result), payload)

    def test_invalid_missing_or_duplicate_packaging_estimates_are_not_written(self):
        self.before["skuMap"][";p;"] = {}
        self.current = deepcopy(self.before)
        row = {"sku_key": ";p;", "width": 3, "length": -1, "height": 42, "weight": 25.5,
               "sources": {"width": "estimated", "height": "missing", "length": "estimated", "weight": "estimated"}}
        self.result["sku_packaging"] = {"rows": [row, {**row, "sku_key": ";unknown;"}]}
        payload = build_return_draft("23", "45", self.before, self.current, self.result)
        self.assertEqual(payload["skuMap"], {";p;": {"width": "3"}})
        self.result["sku_packaging"]["rows"].append({**row, "width": 999})
        self.assertEqual(build_return_draft("23", "45", self.before, self.current, self.result)["skuMap"], {";p;": {}})
        self.assertTrue(all("待补充" in r["label"] for r in generation_preview(self.result, self.before)["measurements"]))

    def test_failed_edit_never_replaces_any_slot(self):
        task = self.result["image_tasks"][0]
        task["candidate_image"] = self.candidate
        task["image_report"].update(failed_candidate=self.candidate, verification={"status": "failed"})
        draft = build_return_draft("23", "45", self.before, self.current, self.result)
        self.assertEqual(len(draft["imgUrls"]), 5)
        self.assertTrue(set(draft["imgUrls"]) <= set(self.before["imgUrls"]))
        self.assertEqual(draft["saleAttributes"], self.before["saleAttributes"])
        self.assertEqual(draft["goodsLayerDecorationReqs"], [])
        self.assertEqual(draft["skuMap"][";p;"]["imgUrl"], self.original)

    def test_return_generated_saves_draft_with_existing_stock_without_inventory_consent(self):
        self.before["skuMap"][";p;"]["stock"] = 0
        self.current = deepcopy(self.before)
        with (patch.object(self.client, "unpublished"), patch.object(self.client, "detail", return_value=self.current),
              patch.object(self.client, "_call") as send):
            self.assertIn("确认", self.client.return_generated("23", "45", self.before, self.result))
            endpoint, body = send.call_args.args
            self.assertEqual(send.call_count, 1)
            self.assertEqual((endpoint, body["detailId"], body["shopId"]), (SAVE, 45, 23))
            self.assertEqual(body["shopCollectItemInfo"]["skuMap"][";p;"]["stock"], 0)
            preview = generation_preview(self.result, self.before)["main_images"]
            self.assertEqual(body["shopCollectItemInfo"]["imgUrls"], [item["url"] for item in preview])

    def test_image_only_return_preserves_remote_main_image_edits_and_accepts_already_applied_gallery(self):
        result = {"image_tasks": self.result["image_tasks"]}
        self.current["imgUrls"].reverse()
        with self.assertRaisesRegex(ValueError, "主图已修改"):
            build_return_draft("23", "45", self.before, self.current, result)
        current = build_return_draft("23", "45", self.before, self.before, result)
        self.assertEqual(build_return_draft("23", "45", self.before, current, result), current)

    def test_short_gallery_cannot_reach_save(self):
        self.before["imgUrls"] = self.before["imgUrls"][:2]
        with (patch.object(self.client, "unpublished"), patch.object(self.client, "detail", return_value=self.before),
              patch.object(self.client, "_call") as send):
            with self.assertRaisesRegex(MiaoshouError, "只有 2 张.*还缺 3 张"):
                self.client.return_generated("23", "45", self.before, self.result)
            send.assert_not_called()

    def test_save_envelope_requires_explicit_business_success_and_retains_errors(self):
        conn = Mock()
        response = conn.getresponse.return_value
        with patch("backend.miaoshou.http.client.HTTPSConnection", return_value=conn):
            response.status = 200
            response.read.return_value = b'{"result":"success"}'
            self.assertIsNone(self.client._call(SAVE, {}))
            response.status = 400
            response.read.return_value = json.dumps({"result": "fail", "code": "invalidSku",
                "message": "规格未填写，sample-secret"}).encode()
            with self.assertRaises(MiaoshouError) as error:
                self.client._call(SAVE, {})
            self.assertIn("invalidSku 规格未填写", str(error.exception))
            self.assertNotIn("sample-secret", str(error.exception))
            self.assertNotIsInstance(error.exception, MiaoshouWriteUncertain)
            response.read.return_value = json.dumps({"code": "invalidImage", "reason": "图片格式无效"}).encode()
            with self.assertRaisesRegex(MiaoshouError, "invalidImage 图片格式无效") as rejected:
                self.client._call(SAVE, {})
            self.assertNotIsInstance(rejected.exception, MiaoshouWriteUncertain)
            response.status = 200
            response.read.return_value = b'{"data":{}}'
            with self.assertRaises(MiaoshouWriteUncertain):
                self.client._call(SAVE, {})
            response.status = 502
            response.read.return_value = b"gateway error"
            with self.assertRaisesRegex(MiaoshouWriteUncertain, "502"):
                self.client._call(SAVE, {})
            conn.getresponse.side_effect = TimeoutError()
            with self.assertRaises(MiaoshouWriteUncertain):
                self.client._call(SAVE, {})
