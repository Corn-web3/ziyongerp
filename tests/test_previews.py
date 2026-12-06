import unittest

from backend.results import matches_product, preview_result, required_chart_error, result_image_gallery


class GenerationPreviews(unittest.TestCase):
    def test_required_dog_bed_chart_checks_each_size_against_selected_template(self):
        sizes = ("S", "M", "L", "XL")
        draft = {"saleAttributes": [{"name": "尺码", "values": [
            {"skuKey": size, "name": f"{size}:尺寸见选项图"} for size in sizes]}],
            "skuMap": {f";{style};{size};": {"weight": 500} for style in range(4) for size in sizes}}
        fields = ("长", "宽", "净重", "高")
        columns = [{"id": i, "name": f, "unit": "g" if f == "净重" else "cm",
                    "necessary": f != "高", "isRange": False} for i, f in enumerate(fields, start=1)]
        rules = {"requiredSizeChart": True, "requiredSizeTemplate": True, "sizeChartTemplate": {
            "status": "selected", "sizeTemplateId": "474714", "sizeTemplateSource": "erp", "columns": columns}}
        rows = [{"size": s, "scope": "商品", "cells": [{"field": f, "mm": 350} for f in ("长度", "宽度", "高度")]}
                for s in sizes]
        result = {"size_chart": {"generation_complete": True, "size_rows": rows}}
        self.assertIn("净重", required_chart_error(result, draft, rules))
        for row in rows[:-1]:
            row["cells"].append({"field": "净重", "g": 350, "basis": "estimated"})
        self.assertIn("XL", required_chart_error(result, draft, rules))
        for key, sku in draft["skuMap"].items():
            if key.endswith(";XL;"):
                sku["netWeight"] = 375
        self.assertEqual(required_chart_error(result, draft, rules), "")
        rows[0]["cells"][-1] = {"field": "净重", "mm": 350}
        self.assertIn("单位", required_chart_error(result, draft, rules))

    def test_required_template_unavailable_keeps_provisional_chart_for_review(self):
        rules = {"requiredSizeChart": True, "requiredSizeTemplate": True, "sizeChartTemplate": {
            "status": "unavailable", "reason": "多个模板的必填列不同"}}
        result = {"size_chart": {"generation_complete": True, "ready_for_writeback": False,
                  "size_rows": [{"size": "S", "cells": [{"field": "长度", "mm": 350}]}]}}
        self.assertIn("多个模板的必填列不同", required_chart_error(result, {}, rules))
        rules["requiredSizeTemplate"] = False
        self.assertEqual(required_chart_error(result, {}, rules), "")

    def test_unsupported_template_passes_required_chart_error_and_exposes_size_reference_images(self):
        rules = {"requiredSizeChart": True, "requiredSizeTemplate": False,
                 "sizeChartTemplate": {"status": "unsupported"}}
        self.assertEqual(required_chart_error({"size_chart": {"generation_complete": False, "rows": []}}, {}, rules), "")
        self.assertEqual(required_chart_error({}, {}, rules), "")

        main_img = "https://example.com/main-size.jpg"
        detail_img = "https://example.com/detail-size.jpg"
        before = {"imgUrls": [main_img, "https://example.com/2.jpg", "https://example.com/3.jpg",
                              "https://example.com/4.jpg", "https://example.com/5.jpg"]}
        raw = {
            "image_tasks": [{"role": "主图", "source_url": main_img, "image_report": {"kind": "size_chart"}}],
            "size_chart": {
                "status": "已生成尺码表", "required": True, "template_required": False,
                "generation_complete": True, "ready_for_writeback": False,
                "observations": [
                    {"source": "image", "url": detail_img},
                    {"source": "image", "url": detail_img},
                    {"source": "text", "url": "https://example.com/ignored-text.jpg"},
                ],
                "size_rows": [{"size": "小号", "cells": [{"field": "长度", "mm": 350}]}],
            },
        }
        view = preview_result(raw, before, None, "1", "2")
        self.assertIs(view["size_chart"]["template_required"], False)
        self.assertEqual(view["size_chart"]["reference_images"], [
            {"url": main_img, "in_main_images": True},
            {"url": detail_img, "in_main_images": False},
        ])

    def test_reused_native_chart_checks_each_rows_required_element_ids(self):
        rules = {"requiredSizeChart": True, "sizeChartTemplate": {"status": "selected", "sizeTemplateId": "22",
                 "columns": [{"id": 9, "name": "净重", "necessary": True}]}}
        chart = {"sizeTemplateId": "22", "sizeItems": [{"sizeName": s, "elementValueList": [
            {"elementId": 7, "elementValue": 100}]} for s in ("S", "M")]}
        result = {"size_chart": {"status": "沿用妙手已有尺码表"}}
        before = {"sizeCharts": [chart]}
        chart["sizeItems"][0]["elementValueList"].append({"elementId": 9, "elementValue": 400})
        self.assertIn("必填值", required_chart_error(result, before, rules))
        chart["sizeItems"][1]["elementValueList"].append({"elementId": 9, "elementValue": 600})
        self.assertEqual(required_chart_error(result, before, rules), "")

    def test_required_chart_keeps_grams_separate_from_millimetres(self):
        cells = [{"field": "长度", "mm": 300}, {"field": "净重", "g": 750, "basis": "estimated"}]
        result = {"size_chart": {"required": True, "generation_complete": True,
                                 "size_rows": [{"size": "S", "cells": cells}]}}
        self.assertEqual(required_chart_error(result, {}), "")
        for bad in ({"field": "净重", "mm": 90}, {"field": "长度", "g": 750},
                    {"field": "净重", "mm": 90, "g": 750}, {"field": "净重", "g": 0}):
            cells[1] = bad
            self.assertTrue(required_chart_error(result, {}), bad)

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
