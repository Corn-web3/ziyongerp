import unittest

from backend.results import matches_product, preview_result, result_image_gallery


class GenerationPreviews(unittest.TestCase):
    def test_main_gallery_prefers_edits_then_fills_five_from_snapshot(self):
        originals = [f"https://example.com/{i}.jpg" for i in range(9)]
        edit = "https://example.com/new.jpg"
        before = {"imgUrls": [{"imgUrl": originals[0].removeprefix("https:")}, originals[0], *originals[1:]]}
        raw = {"image_tasks": [{"role": "主图", "source_url": originals[1], "candidate_image": edit},
                               {"role": "SKU图", "source_url": originals[1], "candidate_image": edit},
                               {"source_url": originals[1], "candidate_image": edit + "?other-edit"}]}
        gallery = result_image_gallery(raw, before)
        self.assertEqual([row["url"] for row in gallery], [edit, originals[0], *originals[2:5]])
        self.assertEqual([row["kind"] for row in gallery], ["候选图"] + ["补充原图"] * 4)
        self.assertEqual(preview_result(raw, before, None, "1", "2")["main_images"], gallery)
        many = {"image_tasks": [{"source_url": url, "candidate_image": url + "?edit"} for url in originals]}
        self.assertEqual([row["url"] for row in result_image_gallery(many, before)],
                         [url + "?edit" for url in originals[:5]])

    def test_main_gallery_recovers_original_last_and_never_uses_failed_output(self):
        urls = [f"https://example.com/{i}.jpg" for i in range(6)]
        source, failed, sku, detail, variant, main = urls
        before = {"imgUrls": [source, failed, main], "skuMap": {"A": {"imgUrl": sku}},
                  "saleAttributes": [{"values": [{"imgUrls": [variant]}]}],
                  "goodsLayerDecorationReqs": [{"type": "image", "content": {"imgUrl": detail}}]}
        raw = {"image_tasks": [{"role": "主图", "source_url": source,
                                "image_report": {"review_status": "去字未通过", "failed_candidate": failed}}]}
        gallery = result_image_gallery(raw, before)
        self.assertEqual([item["url"] for item in gallery], [main, variant, sku, detail, source])
        self.assertEqual((gallery[-1]["kind"], gallery[-1]["status"]), ("补充原图", "去字未通过"))
        del before["goodsLayerDecorationReqs"]
        self.assertEqual(len(result_image_gallery(raw, before)), 4)

    def test_failed_verification_beats_stale_candidate_and_grouped_sku_original(self):
        source = "https://example.com/source.jpg"
        rejected = "https://example.com/attempt2.jpg"
        raw = {"image_tasks": [{"source_url": source, "role": "主图", "review_status": "待人工复核",
                                "candidate_image": rejected,
                                "image_report": {"review_status": "去字未通过", "failed_candidate": rejected,
                                                 "verification": {"status": "failed", "remaining_text": "可爱出行",
                                                                  "reason": "右上角仍有文字"}}}],
               "skus": [{"id": "A", "imgUrl": source}]}
        image, = preview_result(raw, {}, None, "1", "2")["images"]
        self.assertEqual(image["candidate"], "")
        self.assertEqual(image["role"], "主图、SKU图")
        self.assertIn("去字未通过", image["status"])
        self.assertEqual(image["erase_failure"], {"image": rejected, "reason": "右上角仍有文字",
                                                  "remaining_text": "可爱出行"})

    def test_groups_duplicate_originals_preserving_roles_skus_and_candidates(self):
        photo, processed = "https://example.com/original.jpg", "https://example.com/candidate.jpg"
        raw = {
            "image_tasks": [
                {"role": "主图", "source_url": photo},
                {"role": "SKU图", "sku": "A", "source_url": photo},
                {"role": "SKU图", "sku": "B", "source_url": photo},
                {"role": "SKU图", "sku": "A", "source_url": photo},
                {"role": "详情图", "image_report": {"source_image": photo, "candidate_image": processed}},
                {"source_url": "javascript:test", "candidate_image": "file:///private/photo.png"},
            ],
            "skus": [{"id": "A", "imgUrl": photo, "variants": [{"value": "小号"}]}],
        }
        view = preview_result(raw, {}, {"outcome": "pending", "message": "回读中", "changes": []}, "1", "2")
        self.assertEqual((view["outcome"], view["message"]), ("pending", "回读中"))
        self.assertEqual(len(view["images"]), 2)
        self.assertEqual(view["images"][0], {
            "original": photo, "candidate": "", "role": "主图、SKU图", "sku": "小号、B", "status": "",
        })
        self.assertEqual(view["images"][1]["candidate"], processed)

    def test_measurement_records_from_normalized_workflow_output(self):
        size = {"sku": "A", "scope": "包装", "field": "长度", "mm": 560,
                "raw": {"sku": "A", "field": "长度", "value": "56", "unit": "cm"}}
        view = preview_result({"measurements": [size, size, {"field": "高度", "mm": 420}]}, {}, None, "1", "2")
        self.assertEqual(len(view["measurements"]), 2)
        self.assertEqual(view["measurements"][0],
                         {"sku": "A", "kind": "包装尺寸", "label": "长度", "value": "56", "unit": "cm"})
        self.assertEqual(view["measurements"][1]["unit"], "mm")
        self.assertEqual(view["measurements"][1]["value"], "420")

    def test_previews_never_include_another_draft(self):
        raw = {"source_meta": {"shop_id": "other"}, "titles": {"zh_title": "另一家店"},
               "image_tasks": [{"source_url": "https://example.com/other.png"}]}
        view = preview_result(raw, {}, {"outcome": "complete", "changes": [{"label": "不相关"}]}, "1", "2")
        self.assertFalse(matches_product(raw, {}, "1", "2"))
        self.assertEqual(view["outcome"], "conflict")
        self.assertEqual([view[key] for key in ("changes", "images", "titles")], [[], [], []])
