"""Independent image processing and the final, fail-closed gallery boundary."""
from copy import deepcopy
import unittest
from unittest.mock import Mock, patch

from backend.draft_return import build_return_draft, return_main_images
from backend.image_pipeline import DEFAULT_SETTINGS, process_images, reviewable_plan, validate_settings
from backend.results import generation_preview, result_image_gallery


def image(i):
    return f"https://example.com/{i}.jpg"


def approved(url, kind="original", category="product", **extra):
    return {**dict(status="approved", verified=True, url=url, score=83, kind=kind,
                   reason="合格", category=category, edited=kind in ("edited", "translated")), **extra}


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.settings = {**DEFAULT_SETTINGS, "mode": "smart"}
        self.before = {"shopId": "8", "detailId": "5", "title": "猫窝", "imgUrls": [image(i) for i in range(7)]}
        self.raw = {"titles": {"zh_title": "原结果"}, "skus": [], "image_tasks": []}
        self.call = Mock(side_effect=lambda kind, payload: approved(payload["source_image"]))
        patcher = patch("backend.image_pipeline.probe", side_effect=lambda url: f"hash-{url}")
        self.probe = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch("backend.image_pipeline.similar", side_effect=lambda left, right: left == right)
        self.similar = patcher.start()
        self.addCleanup(patcher.stop)

    def run_images(self, **settings):
        return process_images(self.raw, self.before, {**self.settings, **settings}, self.call)

    def action(self, raw, name, **fields):
        return process_images(raw, self.before, self.settings, self.call, action=dict(action=name, **fields))

    def test_settings_are_bounded_and_typed(self):
        self.assertEqual(validate_settings({}), DEFAULT_SETTINGS)
        self.assertEqual(validate_settings({"mode": "smart"})["scene_limit"], 2)
        legacy = validate_settings({"translate_dimensions": True, "filter_ads": False})
        self.assertFalse(legacy["translate_dimensions"])
        self.assertTrue(legacy["filter_ads"])
        for settings in ({"review_limit": True}, {"review_limit": 0}, {"retries": 2}, {"scene_limit": -1},
                         {"auto_edit": "true"}, {"generate_scenes": 1}, {"mode": "evil"}, {"target": 0}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                validate_settings(settings)

    def test_ad_unknown_and_duplicate_do_not_fill_slots(self):
        self.before["imgUrls"].insert(0, image(0))
        self.raw["image_tasks"] = [{"role": "详情图", "source_url": image(8)},
                                   {"role": "SKU图", "source_url": image(9)}]
        self.probe.side_effect = lambda url: "hash-" + (image(2) if url == image(3) else url)
        self.call.side_effect = [
            approved(image(0), category="ad"), {"status": "review", "reason": "原文不确定"},
            approved(image(2)), approved(image(4)), approved(image(5)), approved(image(6)), approved(image(8)),
        ]
        out = self.run_images()
        plan = out["image_plan"]
        self.assertNotIn("image_plan", self.raw)
        self.assertEqual(plan["stats"], {"reviewed": 7, "edited": 0, "generated": 0, "rejected": 3})
        self.assertEqual([item["status"] for item in plan["items"][:4]],
                         ["rejected", "rejected", "approved", "rejected"])
        self.assertEqual(plan["items"][-1]["status"], "pending")
        expected = [image(n) for n in (2, 4, 5, 6, 8)]
        self.assertEqual(return_main_images(self.before, self.before, out), expected)
        preview = generation_preview(out, self.before)
        self.assertEqual(preview["image_plan"], plan)
        self.assertEqual([item["url"] for item in preview["main_images"]], expected)

    def test_short_plan_never_falls_back_to_legacy_or_originals(self):
        self.raw["image_tasks"] = [{"source_url": image(0), "candidate_image": image("bad")}]
        out = self.run_images(review_limit=2, generate_scenes=False)
        self.assertEqual(len(result_image_gallery(out, self.before)), 2)
        with self.assertRaisesRegex(ValueError, "还缺 3 张"):
            return_main_images(self.before, self.before, out)
        out["image_plan"] = None
        self.assertEqual(result_image_gallery(out, self.before), [])
        with self.assertRaisesRegex(ValueError, "审核记录"):
            return_main_images(self.before, self.before, out)

    def test_cached_approvals_require_same_product_settings_and_unchanged_source_and_result(self):
        settings = {**self.settings, "review_limit": 2, "generate_scenes": False}
        self.call.side_effect = [approved(image("fixed"), "edited"), approved(image(1))]
        initial = process_images(self.raw, self.before, settings, self.call)["image_plan"]
        self.call.reset_mock()
        self.call.side_effect = lambda _, p: approved(p["source_image"])

        def regenerate(**kwargs):
            return process_images(self.raw, self.before, settings, self.call,
                                  previous_plan=initial, **kwargs)["image_plan"]

        cached = regenerate()
        self.assertEqual(cached["stats"]["cached"], 2)
        self.assertEqual(cached["items"][0]["kind"], "去字通过")
        self.call.assert_not_called()
        initial["cache_key"][0] = 2
        self.assertEqual(regenerate()["stats"]["reviewed"], 2)
        initial["cache_key"][0] = 3
        self.probe.side_effect = lambda url: ("changed-" if url in (image(1), image("fixed")) else "hash-") + url
        self.assertEqual(regenerate()["stats"]["reviewed"], 2)
        self.probe.side_effect = lambda url: "hash-" + url
        self.assertEqual(regenerate(action={"action": "process"})["stats"]["reviewed"], 2)
        self.before["shopId"] = "9"
        self.assertEqual(regenerate()["stats"]["reviewed"], 2)
        self.before["shopId"] = "8"
        settings["auto_edit"] = False
        self.assertEqual(regenerate()["stats"]["reviewed"], 2)

    def test_upload_must_be_readable_and_failed_edits_cannot_fall_back_to_source(self):
        self.call.side_effect = [{"status": "retry", "edited": True}, approved(image(0))]
        out = self.run_images(review_limit=1, generate_scenes=False)
        self.assertEqual(out["image_plan"]["selected"], [])
        self.probe.side_effect = ValueError("private")
        with self.assertRaisesRegex(ValueError, "上传图片无法读取"):
            self.action(out, "upload", url="https://127.0.0.1/file")
        self.assertNotIn("127.0.0.1", str(out))

    def test_scene_does_not_send_changed_reference_to_model(self):
        out = self.run_images(review_limit=1, generate_scenes=False)
        self.probe.side_effect = lambda url: "changed"
        result = self.action(out, "generate")
        self.assertEqual(self.call.call_count, 1)
        self.assertEqual(result["image_plan"]["items"][-1]["status"], "rejected")
        self.assertEqual(result["image_plan"]["selected"], ["img-1"])

    def test_smart_write_never_uses_legacy_variant_candidate(self):
        self.before["skuMap"] = {"a": {"imgUrl": image(0)}}
        self.raw["image_tasks"] = [{"source_url": image(0), "candidate_image": image("bad")}]
        out = self.run_images()
        payload = build_return_draft("8", "5", self.before, self.before, out)
        self.assertEqual(payload["skuMap"]["a"]["imgUrl"], image(0))
        self.assertNotIn(image("bad"), payload["imgUrls"])

    def test_audit_retry_and_edit_retry_are_independent_with_a_single_budget_slot(self):
        self.call.side_effect = [
            {"status": "retry", "edited": False},
            {"status": "retry", "edited": True, "feedback": "左上角还残留促销文字"},
            approved(image("fixed"), "edited"), approved(image(1)),
        ]
        out = self.run_images(review_limit=2, edit_limit=1, generate_scenes=False)
        payloads = [request.args[1] for request in self.call.call_args_list]
        self.assertEqual([request["mode"] for request in payloads], ["auto", "auto", "edit", "auto"])
        self.assertEqual(payloads[2]["source_image"], image(0))
        self.assertEqual(payloads[2]["feedback"], "左上角还残留促销文字")
        self.assertFalse(payloads[-1]["allow_edit"])
        self.assertEqual(out["image_plan"]["stats"]["edited"], 1)
        self.assertEqual(out["image_plan"]["items"][0]["kind"], "去字通过")

    def test_failed_edit_and_invalid_probe_are_isolated(self):
        def read(url):
            if url == image(2):
                raise ValueError("unavailable")
            return "hash-" + url
        self.probe.side_effect = read
        self.call.side_effect = [{"status": "retry", "edited": True, "url": image("try1")},
                                 {"status": "retry", "edited": True, "url": image("try2")},
                                 RuntimeError("secret remote details"), approved(image(3))]
        out = self.run_images(review_limit=4, generate_scenes=False)
        items = out["image_plan"]["items"]
        self.assertEqual([item["status"] for item in items[:4]], ["rejected", "rejected", "rejected", "approved"])
        self.assertNotIn("secret", str(items))
        self.assertEqual(items[0]["failed_candidate"], image("try2"))
        self.assertFalse(any(item["can_approve"] for item in items[:3]))
        self.assertEqual(len(out["image_plan"]["selected"]), 1)

    def test_no_dimension_overlays_even_with_legacy_translation_setting(self):
        self.call.side_effect = [approved(image("cm"), "translated", "dimensions"),
                                 approved(image(1), "original", "dimensions"),
                                 approved(image("clean"), "edited", "product")]
        plan = self.run_images(review_limit=3, generate_scenes=False, translate_dimensions=True)["image_plan"]
        self.assertEqual(plan["selected"], ["img-3"])
        self.assertEqual([i["status"] for i in plan["items"][:3]], ["rejected", "rejected", "approved"])
        self.assertFalse(any(c.args[1]["translate_dimensions"] for c in self.call.call_args_list))
        self.assertEqual(self.call.call_count, 3)

    def test_generate_only_missing_verified_scenes_and_do_not_forge_a_real_cover(self):
        self.call.side_effect = [approved(image(0), category="detail"), approved(image(1), score=95),
                                 approved(image(2), "original", "product"), approved(image(3)),
                                 approved(image("scene1"), "generated", "scene", auto_verified=True)]
        out = self.run_images(review_limit=4)
        plan = out["image_plan"]
        self.assertEqual(plan["stats"]["generated"], 1)
        self.assertEqual(self.call.call_args.args[0], "generate")
        self.assertEqual(self.call.call_args.args[1]["source_image"], image(1))
        scene = plan["items"][-1]
        self.assertEqual(scene["status"], "approved")
        self.assertFalse(scene["can_approve"])
        self.assertTrue(scene["auto_verified"])
        images = return_main_images(self.before, self.before, out)
        self.assertEqual(images, [image(1), image("scene1"), image(2), image(0), image(3)])
        self.call.side_effect = [approved(image("retry"), "generated", "scene", verified=False)]
        with self.assertRaisesRegex(ValueError, "保留"):
            self.action(out, "generate", id=scene["id"])
        self.assertEqual(images, return_main_images(self.before, self.before, out))

    def test_scene_preflight_requires_same_verified_reference_and_candidate(self):
        self.call.side_effect = [approved(image(i)) for i in range(4)] + [
            approved(image("scene"), "generated", "scene", auto_verified=True)]
        out = self.run_images(review_limit=4)
        for changed in (image(0), image("scene")):
            self.probe.side_effect = lambda url: "changed" if url == changed else "hash-" + url
            with self.assertRaisesRegex(ValueError, "已变化"):
                return_main_images(self.before, self.before, out)
        self.probe.side_effect = lambda url: "hash-" + url
        for invalid in ({"verified": False}, {"auto_verified": False}, {"category": "product"},
                        {"url": image(0)}, {"reference_fingerprint": "unverified"}):
            bad = deepcopy(out)
            bad["image_plan"]["items"][-1].update(invalid)
            with self.assertRaises(ValueError):
                return_main_images(self.before, self.before, bad)
        self.call.side_effect = [{"status":"rejected", "reason":"not safe"}]
        updated = self.action(out, "review", id="img-1")
        self.assertEqual(len(updated["image_plan"]["selected"]), 3)
        self.assertEqual(updated["image_plan"]["items"][-1]["status"], "rejected")

    def test_legacy_approval_review_and_scene_are_not_promoted_or_mutated(self):
        self.call.side_effect = [approved(image(i)) for i in range(4)] + [
            approved(image("scene"), "generated", "scene", auto_verified=True)]
        out = self.run_images(review_limit=4)
        plan = out["image_plan"]
        plan["items"][-1].pop("auto_verified")
        plan["items"][1].update(status="review", kind="待人工复核", can_approve=True, reason="无法可靠定位笔画。")
        plan["items"][2].update(manual=True, kind="人工确认")
        plan["items"][3].update(category="dimensions")
        display = reviewable_plan(plan)
        self.assertEqual(len(plan["selected"]), 5)
        self.assertEqual(display["selected"], ["img-1"])
        self.assertFalse(any(i["can_approve"] for i in display["items"]))
        self.assertNotIn("review", [i["status"] for i in display["items"]])
        self.assertEqual(display["stats"]["rejected"], 4)
        self.assertEqual(display["items"][1]["reason"], "无法可靠定位笔画。")
        self.assertEqual(len(result_image_gallery(out, self.before)), 1)
        with self.assertRaisesRegex(ValueError, "还缺 4 张"):
            return_main_images(self.before, self.before, out)
        with self.assertRaises(ValueError):
            self.action(out, "approve", id=plan["items"][-1]["id"])

    def test_refresh_scene_replaces_only_after_automatic_verification(self):
        self.call.side_effect = [approved(image(0)), approved(image("scene"), "generated", "scene", auto_verified=True),
                                 approved(image(0)), approved(image("new"), "generated", "scene", auto_verified=True)]
        out = self.run_images(review_limit=1, scene_limit=1)
        scene_id = out["image_plan"]["items"][-1]["id"]
        out = self.action(out, "review", id="img-1")
        self.assertEqual(self.call.call_count, 3)
        self.assertEqual(out["image_plan"]["selected"], ["img-1", scene_id])
        out = self.action(out, "generate", id=scene_id)
        self.assertEqual(out["image_plan"]["selected"], ["img-1", scene_id])
        self.assertEqual(out["image_plan"]["items"][-1]["url"], image("new"))
        self.assertEqual(out["image_plan"]["items"][-1]["status"], "approved")

    def test_legacy_scene_verdicts_are_skipped_even_when_marked_verified(self):
        self.call.side_effect = [approved(image(0)), approved(image("legacy"), "generated", "scene"),
                                 approved(image("manual"), "generated", "scene", auto_verified=True, requires_manual=True)]
        plan = self.run_images(review_limit=1)["image_plan"]
        self.assertEqual(plan["selected"], ["img-1"])
        self.assertEqual([i["status"] for i in plan["items"][-2:]], ["rejected", "rejected"])

    def test_each_distinct_source_gets_an_audit_slot(self):
        self.before["imgUrls"] = [image(i) for i in range(19)]
        self.probe.side_effect = lambda url: "hash-" + (image(0) if url in self.before["imgUrls"][:15] else url)
        out = self.run_images(review_limit=5, generate_scenes=False)
        self.assertEqual(self.call.call_count, 5)
        self.assertEqual(return_main_images(self.before, self.before, out),
                         [image(0), image(15), image(16), image(17), image(18)])

    def test_lookahead_prefers_clean_distant_sources_with_no_extra_remote_budget(self):
        self.before["imgUrls"] = [image(i) for i in range(120)]
        self.call.inspect_source.side_effect = lambda url: {"role": "plain" if url == image(119) else "overlay"}
        self.call.side_effect = lambda _, p: (approved(p["source_image"]) if p["source_image"] == image(119)
                                              else {"status": "review", "reason": "文字定位不确定"})
        plan = self.run_images(review_limit=6, generate_scenes=False)["image_plan"]
        self.assertEqual(plan["selected"], ["img-120"])
        self.assertEqual(self.call.call_count, 6)
        self.assertLessEqual(self.call.inspect_source.call_count, 16)
        self.assertFalse(any(i["status"] == "review" for i in plan["items"]))

    def test_edited_image_reaudit_never_replaces_selected_edit_with_original(self):
        self.call.side_effect = [approved(image("fixed"), "edited"), approved(image("fixed")), approved(image(0))]
        out = self.run_images(review_limit=1, generate_scenes=False)
        audited = self.action(out, "review", id="img-1")
        self.assertEqual(self.call.call_args.args[1]["source_image"], image("fixed"))
        item = audited["image_plan"]["items"][0]
        self.assertEqual((item["original"], item["url"], item["kind"]), (image(0), image("fixed"), "去字通过"))
        with self.assertRaisesRegex(ValueError, "保留"):
            self.action(audited, "edit", id="img-1")
        self.call.side_effect = [dict(status="rejected", category="ad", reason="文字仍存在")]
        failed = self.action(audited, "review", id="img-1")
        self.assertEqual(failed["image_plan"]["selected"], [])
        self.assertFalse(failed["image_plan"]["items"][0]["can_approve"])

    def test_same_crop_prefers_clean_version_even_if_the_removed_banner_changes_the_hash(self):
        self.call.inspect_source.side_effect = lambda url: {"role": "plain" if url == image(0) else "overlay"}
        self.call.same_composition.return_value = True
        self.before["imgUrls"] = [image(1), image(0)]
        self.call.side_effect = [approved(image("cleaned"), "edited"), approved(image(0))]
        result = self.run_images(generate_scenes=False)
        self.assertEqual(result["image_plan"]["selected"], ["img-2"])
        self.before["imgUrls"].reverse()
        self.call.side_effect = [approved(image(0))]
        result = self.run_images(generate_scenes=False)
        self.assertEqual(result["image_plan"]["selected"], ["img-1"])
        self.assertEqual(result["image_plan"]["stats"]["reviewed"], 1)

    def test_badge_difference_never_gets_a_manual_exception(self):
        self.call.inspect_source.return_value = {"role": "plain"}
        self.call.same_composition.return_value = False
        self.similar.side_effect = lambda a, b: a == b or {a, b} == {"hash-" + image(0), "hash-" + image(1)}
        result = self.run_images(review_limit=6, generate_scenes=False)
        item = result["image_plan"]["items"][1]
        self.assertEqual(item["status"], "rejected")
        self.assertFalse(item["can_approve"])
        with self.assertRaises(ValueError):
            self.action(result, "approve", id="img-2")
        self.assertNotIn(image(1), return_main_images(self.before, self.before, result))

    def test_invalid_generated_images_never_approved(self):
        self.call.side_effect = [approved(image(0)), approved(image("bad"), "generated", "scene", verified=False),
                                 approved(image(0), "generated", "scene")]
        plan = self.run_images(review_limit=1)["image_plan"]
        self.assertEqual(plan["stats"]["generated"], 2)
        self.assertEqual(len(plan["selected"]), 1)
        self.assertFalse(any(item["can_approve"] for item in plan["items"][-2:]))

    def test_single_image_operations_and_no_manual_override(self):
        self.call.side_effect = [{"status": "review", "reason": "需人工核对", "category": "product"}]
        out = self.run_images(review_limit=1, generate_scenes=False)
        old = deepcopy(out)
        with self.assertRaises(ValueError):
            self.action(out, "approve", id="img-1")
        self.assertEqual(out, old)
        result = out
        self.assertEqual(result["image_plan"]["items"][0]["kind"], "已淘汰")
        self.assertNotIn("人工", result["image_plan"]["items"][0]["reason"])
        with self.assertRaisesRegex(ValueError, "真实商品"):
            self.action(result, "generate")
        self.call.side_effect = [approved(image(1)), approved(image("edited"), "edited"), approved(image("upload"))]
        result = self.action(result, "review", id="img-2")
        self.assertEqual(self.call.call_args.args[1]["mode"], "audit")
        result = self.action(result, "edit", id="img-2")
        self.assertEqual(self.call.call_args.args[1]["mode"], "edit")
        result = self.action(result, "upload", url=image("upload"))
        self.assertEqual(result["titles"], self.raw["titles"])
        self.assertEqual([i["url"] for i in result_image_gallery(result, self.before)],
                         [image("edited"), image("upload")])
        with self.assertRaises(ValueError):
            self.action(result, "upload", url="file:///etc/passwd")

    def test_selection_order_is_shared_and_rejects_unknown_duplicate_or_unreviewed_ids(self):
        out = self.run_images()
        ids = out["image_plan"]["selected"]
        result = self.action(out, "select", ids=ids[::-1])
        self.assertEqual(return_main_images(self.before, self.before, result), list(reversed(self.before["imgUrls"][:5])))
        self.assertEqual(self.call.call_count, 5)
        for bad_ids in ([ids[0], ids[0]], ["not-an-id"], ["img-6"], ids + ["img-6"], "img-1"):
            with self.subTest(ids=bad_ids), self.assertRaises(ValueError):
                self.action(out, "select", ids=bad_ids)
        self.assertEqual(len(self.action(out, "select", ids=[])["image_plan"]["selected"]), 0)

    def test_new_negative_review_disqualifies_a_previously_selected_original(self):
        out = self.run_images()
        self.call.side_effect = [{"status": "rejected", "category": "ad", "reason": "工厂宣传图"}]
        updated = self.action(out, "review", id="img-1")
        self.assertNotIn("img-1", updated["image_plan"]["selected"])
        self.assertEqual(updated["image_plan"]["items"][0]["status"], "rejected")
        with self.assertRaisesRegex(ValueError, "还缺 1 张"):
            return_main_images(self.before, self.before, updated)

    def test_final_verification_rereads_live_bytes_and_rejects_stale_or_tampered_plans(self):
        out = self.run_images()
        self.probe.side_effect = ValueError("no image")
        with self.assertRaisesRegex(ValueError, "无法访问"):
            return_main_images(self.before, self.before, out)
        self.probe.side_effect = lambda url: "changed"
        with self.assertRaisesRegex(ValueError, "内容已变化"):
            return_main_images(self.before, self.before, out)
        self.probe.side_effect = lambda url: "hash-" + url
        for changes in ({"status": "review"}, {"verified": False}, {"category": "ad"},
                        {"url": image("forged")}, {"fingerprint": "hash-" + image(1)}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                tampered = deepcopy(out)
                tampered["image_plan"]["items"][0].update(changes)
                return_main_images(self.before, self.before, tampered)


if __name__ == "__main__":
    unittest.main()
