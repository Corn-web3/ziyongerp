import hashlib
import hmac
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from backend.miaoshou import (DETAIL, LIST, RULES, SAVE, SIZE_TEMPLATES, SIZE_TEMPLATE_DETAIL, SOURCE,
                              Miaoshou, MiaoshouError, MiaoshouGlobalError, MiaoshouWriteUncertain, _sku_mapping)


def row(draft_id, *shops):
    return {"collectBoxDetailId": draft_id, "title": "陶瓷碗", "thumbnail": "",
            "commonCollectBoxDetailId": 24,
            "collectBoxDetailShopList": [{"shopId": key} for key in shops]}


class MiaoshouTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"MIAOSHOU_APP_KEY": "example-app",
                                           "MIAOSHOU_APP_SECRET": "example-secret",
                                           "MIAOSHOU_SUB_ACCOUNT_ID": "7",
                                           "MIAOSHOU_REQUEST_INTERVAL": "0"}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.client = Miaoshou()

    def test_signature_matches_exact_request_body(self):
        conn = Mock()
        response = conn.getresponse.return_value
        response.status = 200
        response.read.return_value = b'{"result":"success","data":{"items":[],"total":0}}'
        with patch("backend.miaoshou.http.client.HTTPSConnection", return_value=conn), patch("time.time", return_value=15):
            self.assertEqual(self.client.list_products(), [])
        path, body, headers = conn.request.call_args.args[1:]
        signed = b"example-secret" + path.encode() + b"15example-app" + body + b"example-secret"
        self.assertEqual(headers["x-sign"], hmac.new(b"example-secret", signed, hashlib.sha256).hexdigest())
        self.assertEqual(headers["x-sub-account-id"], "7")
        self.assertEqual(json.loads(body)["filter"], {"status": "notPublished"})

    def test_short_pages_include_every_claimed_shop(self):
        data = [
            {"items": [row("90071992547409931", 11, 12), row("20")], "total": 3},
            {"items": [row(21, 12)], "total": 3},
        ]
        with patch.object(self.client, "_call", side_effect=data) as call:
            products = self.client.list_products()
        self.assertEqual([p["shop_id"] for p in products], ["11", "12", "12"])
        self.assertEqual(products[0]["draft_id"], "90071992547409931")
        self.assertEqual(call.call_args_list[-1].args, (LIST, {"pageNo": 2, "pageSize": 100, "filter": {"status": "notPublished"}}))

    def test_global_read_failures_can_stop_a_batch_without_leaking_credentials(self):
        conn = Mock()
        response = conn.getresponse.return_value
        with patch("backend.miaoshou.http.client.HTTPSConnection", return_value=conn):
            for status in (401, 403, 429, 503):
                response.status = status
                response.read.return_value = b"access denied"
                with self.subTest(status=status), self.assertRaisesRegex(MiaoshouGlobalError, str(status)):
                    self.client._call(DETAIL, {})
                with self.assertRaises(MiaoshouWriteUncertain):
                    self.client._call(SAVE, {})
            for code in ("signMissing", "signExpired", "signInvalid", "appNotFound", "ipNotInWhitelist",
                         "appNoPermission", "apiQpsRateLimit", "accountApiQpdRateLimit"):
                response.read.return_value = json.dumps(dict(result="fail", code=code, message="example-secret")).encode()
                for status in (200, 400):
                    response.status = status
                    with self.subTest(code=code, status=status), self.assertRaises(MiaoshouGlobalError) as caught:
                        self.client._call(RULES, {})
                    self.assertNotIn("example-secret", str(caught.exception))
            response.status = 200
            response.read.return_value = b'{"result":"fail","code":"invalidDraft"}'
            with self.assertRaises(MiaoshouError) as caught:
                self.client._call(DETAIL, {})
            self.assertNotIsInstance(caught.exception, MiaoshouGlobalError)
            conn.getresponse.side_effect = TimeoutError()
            with self.assertRaises(MiaoshouGlobalError):
                self.client._call(SIZE_TEMPLATES, {})
            with self.assertRaises(MiaoshouWriteUncertain):
                self.client._call(SAVE, {})
        with patch.dict(os.environ, {"MIAOSHOU_APP_SECRET": ""}), self.assertRaises(MiaoshouGlobalError):
            Miaoshou()._call(LIST, {})

    def test_unknown_total_requires_empty_page_and_repeated_or_incomplete_pages_fail(self):
        first = {"items": [row(21, 12)]}
        with patch.object(self.client, "_call", side_effect=[first, {"items": []}]) as call:
            self.assertEqual(len(self.client.list_products()), 1)
            self.assertEqual(call.call_count, 2)
        for pages in ([first, first], [{"records": [], "total": 4}], [{"items": [], "list": []}], [None]):
            with self.subTest(pages=pages), patch.object(self.client, "_call", side_effect=pages):
                with self.assertRaises(MiaoshouError):
                    self.client.list_products()

    def test_correct_claim_and_identity_required_for_readback(self):
        draft = {"detailId": "34", "shopId": 7, "title": "手套", "editModel": "site"}
        response = {"shopCollectItemInfo": draft, "claimToShopIds": [7], "editModel": "shop"}
        with patch.object(self.client, "_call", return_value=response) as call:
            self.assertEqual(self.client.detail("7", "34")["editModel"], "shop")
            call.assert_called_once_with(DETAIL, {"detailId": 34, "shopId": 7})
            with self.assertRaises(MiaoshouError):
                self.client.detail("7", "35")
            response["claimToShopIds"] = []
            with self.assertRaises(MiaoshouError):
                self.client.detail("7", "34")

    def test_builds_existing_workflow_bundle_and_checks_linked_source(self):
        draft = {"detailId": "34", "shopId": "7", "cid": "123", "skuMap": {";a;": {"itemNum": "red"}}}
        source = {"commonCollectBoxDetailId": 24, "skuMap": {";红;": {"itemNum": "red"}}, "cateList": ["用品", "碗"]}
        listing = {"items": [row(34, 7)], "total": 1}
        results = [listing, {"editCommonCollectBoxDetail": source}, {"requiredSizeChart": True}, {"sizeTemplateList": []}]
        with patch.object(self.client, "_call", side_effect=results) as call:
            bundle = self.client.workflow_input(7, 34, draft)
        self.assertEqual([c.args[0] for c in call.call_args_list], [LIST, SOURCE, RULES, SIZE_TEMPLATES])
        self.assertEqual(bundle["rules"]["sizeChartTemplate"]["status"], "unavailable")
        self.assertIs(bundle["rules"]["sizeChartTemplate"]["catalogEmpty"], True)
        self.assertEqual(bundle["sku_mapping"], {";a;": ";红;"})
        self.assertEqual(bundle["category"], "碗")
        self.assertEqual(bundle["image_mode"], "edit")
        self.assertEqual(bundle["image_limit"], 5)
        self.assertIs(bundle["rules"]["requiredSizeChart"], True)
        source["commonCollectBoxDetailId"] = 25
        with patch.object(self.client, "_call", side_effect=results), self.assertRaises(MiaoshouError):
            self.client.workflow_input(7, 34, draft)

    def test_workflow_input_marks_unsupported_when_required_size_template_is_false_and_list_empty(self):
        draft = {"detailId": "34", "shopId": "7", "cid": "1682", "skuMap": {";a;": {"itemNum": "red"}}}
        source = {"commonCollectBoxDetailId": 24, "skuMap": {";红;": {"itemNum": "red"}}, "cateList": ["狗狗包、箱"]}
        listing = {"items": [row(34, 7)], "total": 1}
        results = [listing, {"editCommonCollectBoxDetail": source},
                   {"requiredSizeChart": True, "requiredSizeTemplate": False}, {"sizeTemplateList": []}]
        with patch.object(self.client, "_call", side_effect=results):
            bundle = self.client.workflow_input(7, 34, draft)
        self.assertEqual(bundle["rules"]["sizeChartTemplate"]["status"], "unsupported")
        self.assertIs(bundle["rules"]["sizeChartTemplate"]["catalogEmpty"], True)
        self.assertIn("不支持尺码表模板", bundle["rules"]["sizeChartTemplate"]["reason"])

    def test_template_query_failure_or_incompatible_results_never_signal_an_empty_catalog(self):
        for response in (None, {}, {"sizeTemplateList": None}, {"sizeTemplateList": [{}]},
                         MiaoshouError("连接失败"), ValueError("模板不兼容")):
            with self.subTest(response=response), patch.object(self.client, "size_templates", side_effect=[response]):
                info = self.client._workflow_size_template("3", {}, required_template=False)
                self.assertEqual(info["status"], "unavailable")
                self.assertNotIn("catalogEmpty", info)

    def test_workflow_exposes_size_template_columns_but_not_sample_measurements(self):
        draft = {"detailId": "34", "shopId": "7", "cid": "42", "sizeTemplateId": 9,
                 "goodsLayerDecorationReqs": [{"type": "text", "content": {"text": "S 背长 20 cm"}}]}
        source = {"commonCollectBoxDetailId": 24, "sizeChart": "https://example.org/table.jpg",
                  "notes": '<img src="https://example.org/detail.jpg">', "sizeMap": {"S": {"name": "S"}}}
        catalog = {"classType": 0, "minSizeChartNum": 1, "sizeTemplateList": [
            {"sizeTemplateId": str(i), "sizeTemplateSource": "erp", "name": "宠物服饰"} for i in (8, 9)]}
        definition = {"sizeTemplateId": "9", "sizeSpecMeta": {"groupList": [], "elementList": [
            {"id": 123, "name": "背长", "unit": "cm", "necessary": True}]}, "sizeCharts": {
                "elementIdAndIsRangeMap": {"123": False}, "sizeItems": [{"sizeName": "示例尺码"}]}}
        results = [{"items": [row(34, 7)], "total": 1}, {"editCommonCollectBoxDetail": source},
                   {"requiredSizeTemplate": True}, catalog, definition]
        with patch.object(self.client, "_call", side_effect=results) as call:
            bundle = self.client.workflow_input(7, 34, draft)
        self.assertEqual(call.call_args_list[-2].args, (SIZE_TEMPLATES, {"cid": 42, "isRsync": 0}))
        self.assertEqual(call.call_args.args, (SIZE_TEMPLATE_DETAIL, {
            "cid": 42, "sizeTemplateId": 9, "sizeTemplateSource": "erp"}))
        self.assertEqual(bundle["rules"]["sizeChartTemplate"], {
            "status": "selected", "sizeTemplateId": "9", "sizeTemplateSource": "erp", "name": "宠物服饰",
            "selectedColumnsOnly": True, "columns": [{"id": 123, "name": "背长", "unit": "cm", "necessary": True, "isRange": False}]})
        self.assertEqual(bundle["source"]["sizeChart"], source["sizeChart"])
        self.assertEqual(bundle["source"]["notes"], source["notes"])
        self.assertEqual(bundle["detail"]["goodsLayerDecorationReqs"], draft["goodsLayerDecorationReqs"])
        del draft["sizeTemplateId"]
        with patch.object(self.client, "_call", side_effect=[*results[:-1], {**definition, "sizeTemplateId": "8"}, definition]) as call:
            equivalent = self.client.workflow_input(7, 34, draft)
        self.assertEqual(equivalent["rules"]["sizeChartTemplate"]["sizeTemplateId"], "8")
        self.assertEqual(call.call_args.args[0], SIZE_TEMPLATE_DETAIL)

    def test_partial_ambiguous_mapping_is_omitted(self):
        draft = {"skuMap": {";a;": {"itemNum": "red"}, ";b;": {"itemNum": "red"}}}
        source = {"skuMap": {";红;": {"itemNum": "red"}}}
        self.assertEqual(_sku_mapping(draft, source), {})

    def test_prepared_rules_reuse_autofill_and_template_without_skipping_source_checks(self):
        draft = {"shopId": "7", "detailId": "34", "cid": "42", "skuMap": {";a;": {"itemNum": "red"}}}
        rules = {"requiredSizeChart": True, "requiredSizeTemplate": False, "productAttributeRules": [],
                 "saleAttributeRules": [{"pid": 14, "name": "尺码", "required": True, "valueType": "SELECT",
                                         "values": [{"vid": 4, "name": "均码"}]}]}
        listing = {"items": [row(34, 7)], "total": 1}
        source = {"editCommonCollectBoxDetail": {"commonCollectBoxDetailId": 24, "cateList": ["项链"],
                                                "skuMap": {";红;": {"itemNum": "red"}}}}
        empty = {"sizeTemplateList": []}
        with patch.object(self.client, "_call", side_effect=[rules, empty, listing, source]) as call:
            prepared = self.client.generation_rules(7, draft)
            self.assertEqual([c.args[0] for c in call.call_args_list], [RULES, SIZE_TEMPLATES])
            bundle = self.client.workflow_input(7, 34, draft, prepared_rules=prepared)
            self.assertEqual([c.args[0] for c in call.call_args_list], [RULES, SIZE_TEMPLATES, LIST, SOURCE])
        self.assertEqual(prepared["saleSizeAutofill"]["status"], "autofill")
        self.assertEqual(bundle["detail"]["saleAttributes"][0]["values"][0]["name"], "均码")
        self.assertNotIn("saleAttributes", draft)
        self.assertEqual(bundle["sku_mapping"], {";a;": ";红;"})
        self.assertEqual(bundle["category"], "项链")
        with patch.object(self.client, "_call", side_effect=[listing, source, rules, empty]):
            self.assertEqual(self.client.workflow_input(7, 34, draft), bundle)
        with patch.object(self.client, "_call", side_effect=[listing, source]):
            self.assertEqual(self.client.workflow_input(7, 34, draft, prepared_rules={})["rules"], {})
        with patch.object(self.client, "_call", return_value={"items": [], "total": 0}):
            with self.assertRaisesRegex(MiaoshouError, "不在"):
                self.client.workflow_input(7, 34, draft, prepared_rules=prepared)

    def test_generation_rules_reject_non_boolean_flags_but_allow_omitted_flags(self):
        draft = {"shopId": "7", "detailId": "34", "cid": 42}
        for key in ("requiredSizeChart", "requiredSizeTemplate"):
            for value in (None, 1, 0, "true", "false", [], {}):
                with self.subTest(key=key, value=value), patch.object(self.client, "_call", return_value={key: value}) as call:
                    with self.assertRaisesRegex(MiaoshouError, "必填标志格式异常"):
                        self.client.generation_rules(7, draft)
                    call.assert_called_once_with(RULES, {"shopIds": [7], "cid": 42})
        for rules in ({}, {"requiredSizeChart": False}, {"requiredSizeTemplate": False}):
            with patch.object(self.client, "_call", return_value=rules):
                self.assertEqual(self.client.generation_rules(7, draft), rules)

    def test_generation_rules_offer_only_valid_templates_and_revalidate_the_selection(self):
        draft = {"shopId": "7", "detailId": "34", "cid": 42, "title": "宠物用品"}
        rules = {"requiredSizeTemplate": True}
        choices = [{"sizeTemplateId": str(i), "sizeTemplateSource": "erp", "name": name}
                   for i, name in enumerate(("内尺寸", "外尺寸"), 1)]
        catalog = {"classType": 0, "minSizeChartNum": 1, "sizeTemplateList": choices}
        definitions = [{"sizeTemplateId": str(i), "sizeSpecMeta": {"groupList": [], "elementList": [
                        {"id": 6, "name": "长", "unit": "cm", "necessary": True}]}, "sizeCharts": {
                        "elementIds": [6], "elementIdAndIsRangeMap": {"6": False}}} for i in (1, 2)]
        with patch.object(self.client, "_call", side_effect=[rules, catalog, *definitions]):
            info = self.client.generation_rules(7, draft)["sizeChartTemplate"]
        self.assertEqual(info["status"], "unavailable")
        self.assertEqual(info["choices"], choices)
        self.assertNotIn("catalogEmpty", info)
        choice = {"cid": "42", "sizeTemplateId": "2", "sizeTemplateSource": "erp"}
        with patch.object(self.client, "_call", side_effect=[rules, catalog, definitions[1]]) as call:
            info = self.client.generation_rules(7, draft, template_choice=choice)["sizeChartTemplate"]
            self.assertEqual(call.call_args.args[1]["sizeTemplateId"], 2)
        self.assertEqual(info["status"], "selected")
        self.assertEqual(info["name"], "外尺寸")
        self.assertIs(info["_userSelected"], True)
        with patch.object(self.client, "_call", side_effect=[rules, catalog, definitions[1]]):
            preferred = self.client.generation_rules(7, draft, preferred_template=choice)["sizeChartTemplate"]
            self.assertEqual(preferred["status"], "selected")
            self.assertNotIn("_userSelected", preferred)
        for remaining in (choices[:1], []):
            with patch.object(self.client, "_call", side_effect=[rules, {**catalog, "sizeTemplateList": remaining}]):
                info = self.client.generation_rules(7, draft, template_choice=choice)["sizeChartTemplate"]
            self.assertEqual(info["status"], "unavailable")
            self.assertNotIn("_userSelected", info)
            self.assertEqual(info.get("catalogEmpty", False), not remaining)

    def test_old_credentials_read_only_and_separate_account_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "settings.json")
            raw = '{"miaoshou_app_key":"alt","miaoshou_app_secret":"old","miaoshou_sub_account_id":"9"}'
            path.write_text(raw)
            with patch.dict(os.environ, {"MIAOSHOU_SETTINGS_PATH": str(path)}, clear=True):
                old = Miaoshou()
                self.assertTrue(old.configured)
                self.assertNotEqual(old.scope(), self.client.scope())
                self.assertEqual(path.read_text(), raw)
                with patch.dict(os.environ, {"MIAOSHOU_APP_KEY": "another-app"}):
                    self.assertFalse(Miaoshou().configured)
