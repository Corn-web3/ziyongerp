import unittest
from unittest.mock import Mock, call, patch

from backend.miaoshou import CATEGORY_TREE, SIZE_TEMPLATES, Miaoshou, MiaoshouError, MiaoshouGlobalError
from backend.template_audit import audit_templates, empty_index, remember_product


def product(draft, shop="1", **fields):
    return dict(shop_id=shop, shop_name="店铺 " + shop, draft_id=draft, title="商品 " + draft, **fields)


class TemplateAuditTests(unittest.TestCase):
    def setUp(self):
        self.index = empty_index()
        self.catalog = Mock(spec=Miaoshou)
        self.catalog.detail.return_value = {"cid": 40284}
        self.catalog.category_tree.return_value = {
            "11": {"cid": 11, "nameChinese": "宠物用品", "children": {
                "40284": {"cid": "40284", "nameChinese": "猫项链", "children": {}}
            }}
        }
        self.catalog.category_rules.return_value = {"requiredSizeTemplate": True}
        self.catalog.size_templates.return_value = {"sizeTemplateList": []}

    def test_only_current_drafts_all_statuses_deduped_by_shop_and_draft_then_category(self):
        products = [product("7", status="completed"), product("7", "2"), product("8", status="running"),
                    product("8"), product("9", listed=False)]
        progress = Mock()
        result = audit_templates(self.catalog, products, index=self.index, progress=progress)
        self.assertEqual((result["product_count"], result["category_count"]), (3, 1))
        self.assertEqual(result["issues"], [])
        self.assertEqual(self.catalog.detail.call_args_list, [call("1", "7"), call("2", "7"), call("1", "8")])
        self.assertEqual(self.catalog.category_rules.call_args_list, [call("1", "40284"), call("2", "40284")])
        self.catalog.size_templates.assert_called_once_with("40284")
        self.catalog.category_tree.assert_called_once_with()
        self.assertEqual(progress.call_args_list, [call(1, 3, 0, 0), call(2, 3, 0, 0), call(3, 3, 0, 0), call(3, 3, 1, 1)])
        item, = result["items"]
        self.assertEqual(item["category_path"], "宠物用品 > 猫项链")
        self.assertEqual(item["category_name"], "猫项链")
        self.assertEqual(item["cid"], "40284")
        self.assertEqual(len(item["products"]), 3)
        self.assertEqual(self.index["drafts"]["1:7"], "40284")

    def test_recheck_after_creation_reuses_draft_categories_but_queries_templates_again(self):
        products = [product("7")]
        self.assertEqual(len(audit_templates(self.catalog, products, index=self.index)["items"]), 1)
        self.catalog.size_templates.return_value = {"sizeTemplateList": [
            {"sizeTemplateId": "223", "sizeTemplateSource": "erp"},
            {"sizeTemplateId": 901, "sizeTemplateSource": "api"}]}
        result = audit_templates(self.catalog, products, index=self.index)
        self.assertEqual(result["items"], [])
        self.assertEqual(result["issues"], [])
        self.catalog.detail.assert_called_once_with("1", "7")
        self.catalog.category_tree.assert_called_once_with()
        self.assertEqual(self.catalog.size_templates.call_count, 2)

    def test_incomplete_category_path_is_not_sent_to_the_picker(self):
        self.catalog.category_tree.return_value = {
            "11": {"cid": 11, "children": {"40284": {"cid": 40284, "nameChinese": "猫项链"}}}}
        item, = audit_templates(self.catalog, [product("7")])["items"]
        self.assertEqual(item["cid"], "40284")
        self.assertEqual(item["category_path"], "")

    def test_shop_rules_are_independent_and_chart_required_does_not_imply_template_required(self):
        self.catalog.category_rules.side_effect = [
            {"requiredSizeTemplate": False, "requiredSizeChart": True},
            {"requiredSizeTemplate": True}, MiaoshouError("店铺无权限"), {"requiredSizeChart": True},
            {"requiredSizeTemplate": False}]
        products = [product("7", shop=str(n), cid="1") for n in range(1, 5)] + [product("8", cid=2)]
        result = audit_templates(self.catalog, products, index=self.index)
        self.catalog.detail.assert_not_called()
        self.assertEqual(self.catalog.size_templates.call_args_list, [call("1"), call("2")])
        self.assertEqual(result["category_count"], 2)
        self.assertEqual([p["shop_id"] for p in result["items"][0]["products"]], ["2"])
        self.assertEqual([i["products"][0]["shop_id"] for i in result["issues"]], ["3", "4"])

    def test_partial_failures_and_invalid_catalogs_are_not_reported_as_missing(self):
        self.catalog.detail.side_effect = [MiaoshouError("无法读取商品"), {"cid": 0}]
        self.catalog.category_tree.side_effect = MiaoshouError("类目树读取失败")
        self.catalog.size_templates.side_effect = [
            None, {}, {"sizeTemplateList": None}, {"sizeTemplateList": [{}]},
            {"sizeTemplateList": [{"sizeTemplateSource": "erp", "sizeTemplateId": 0}]},
            MiaoshouError("模板读取失败"), {"sizeTemplateList": []}]
        products = [product("1"), product("2")] + [
            product(str(n), cid=n, category_name="类目 " + str(n)) for n in range(3, 10)]
        result = audit_templates(self.catalog, products, index=self.index)
        self.assertEqual(len(result["issues"]), 8)
        self.assertEqual(result["issues"][0]["message"], "无法读取商品")
        self.assertEqual(result["issues"][-1]["message"], "模板读取失败")
        missing, = result["items"]
        self.assertEqual(missing["cid"], "9")
        self.assertEqual(missing["category_name"], "类目 9")

    def test_template_first_no_rules_or_tree_for_covered_categories(self):
        entries = [{"sizeTemplateId": 73, "sizeTemplateSource": "erp", "name": "猫项链"}]
        self.catalog.size_templates.return_value = {"sizeTemplateList": entries}
        rows = [product("7"), product("8", "2")]
        audit_templates(self.catalog, rows, index=self.index)
        self.catalog.size_templates.assert_called_once_with("40284")
        self.catalog.category_rules.assert_not_called()
        self.catalog.category_tree.assert_not_called()
        self.catalog.reset_mock()
        audit_templates(self.catalog, rows, index=self.index)
        self.assertEqual(self.catalog.mock_calls, [])
        self.assertEqual(self.index["templates"]["40284"][0]["name"], "猫项链")
        self.catalog.size_templates.return_value = {"sizeTemplateList": []}
        result = audit_templates(self.catalog, rows, index=self.index, refresh_all=True)
        self.assertEqual(result["items"][0]["cid"], "40284")
        self.catalog.detail.assert_not_called()
        self.assertEqual(self.catalog.category_rules.call_count, 2)

    def test_new_products_reuse_the_inventory_and_only_missing_or_unknown_are_queried(self):
        remember_product(self.index, "1", "1", {"cid": 40284}, {"requiredSizeTemplate": True,
            "sizeChartTemplate": {"status": "selected", "sizeTemplateId": 9, "sizeTemplateSource": "erp"}})
        remember_product(self.index, "1", "2", {"cid": 3}, {"requiredSizeTemplate": False})
        rows = [product("1"), product("2"), product("3"), product("4", cid=4)]
        self.assertEqual(audit_templates(None, rows, index=self.index)["pending_count"], 2)
        result = audit_templates(self.catalog, rows, index=self.index)
        self.catalog.detail.assert_called_once_with("1", "3")
        self.catalog.size_templates.assert_called_once_with("4")
        self.assertEqual(result["items"][0]["cid"], "4")
        self.assertEqual(result["pending_count"], 0)
        self.catalog.reset_mock()
        audit_templates(self.catalog, rows, index=self.index)
        self.assertEqual(self.catalog.mock_calls, [call.size_templates("4")])

    def test_errors_retry_without_deleting_last_known_inventory(self):
        self.index["templates"]["1"] = [{"id": "5", "source": "erp"}]
        self.catalog.size_templates.side_effect = MiaoshouError("暂时不可用")
        rows = [product("7", cid=1)]
        failed = audit_templates(self.catalog, rows, index=self.index, refresh_all=True)
        self.assertEqual(len(failed["issues"]), 1)
        self.assertEqual(self.index["templates"]["1"][0]["id"], "5")
        self.assertEqual(audit_templates(None, rows, index=self.index), failed)
        self.catalog.size_templates.side_effect = None
        self.assertEqual(len(audit_templates(self.catalog, rows, index=self.index)["items"]), 1)

    def test_reloading_template_lists_reuses_categories_unless_explicitly_requested(self):
        rows = [product("7")]
        self.index["drafts"]["1:7"] = "3"
        self.catalog.category_rules.return_value = {"requiredSizeTemplate": False}
        audit_templates(self.catalog, rows, index=self.index, refresh_all=True)
        self.catalog.detail.assert_not_called()
        self.catalog.size_templates.assert_called_once_with("3")
        self.catalog.reset_mock()
        audit_templates(self.catalog, rows, index=self.index, refresh_all=True, refresh_categories=True)
        self.catalog.detail.assert_called_once_with("1", "7")
        self.catalog.size_templates.assert_called_once_with("40284")
        self.assertEqual(self.index["drafts"]["1:7"], "40284")
        self.catalog.reset_mock()
        audit_templates(self.catalog, rows, index=self.index)
        self.assertEqual(self.catalog.mock_calls, [])

    def test_empty_list_does_not_call_miaoshou(self):
        self.assertEqual(audit_templates(self.catalog, []),
                         dict(items=[], issues=[], product_count=0, category_count=0, pending_count=0))
        self.assertEqual(self.catalog.mock_calls, [])

    def test_rule_failure_only_retries_rule_and_global_failure_stops_other_shops(self):
        rows = [product("7", cid=1), product("8", shop="2", cid=1)]
        self.index["required"].update({"1:1": True, "2:1": False})
        self.catalog.category_rules.side_effect = MiaoshouGlobalError("权限不足")
        with self.assertRaises(MiaoshouGlobalError):
            audit_templates(self.catalog, rows, index=self.index, refresh_all=True)
        self.catalog.category_rules.assert_called_once_with("1", "1")
        interim = audit_templates(None, rows, index=self.index)
        self.assertEqual((len(interim["issues"]), interim["pending_count"], interim["items"]), (1, 1, []))
        self.catalog.reset_mock()
        self.catalog.category_rules.side_effect = None
        self.catalog.category_rules.return_value = {"requiredSizeTemplate": False}
        result = audit_templates(self.catalog, rows, index=self.index)
        self.catalog.size_templates.assert_not_called()
        self.assertEqual(result["items"], [])
        self.assertEqual(self.catalog.category_rules.call_count, 2)

    def test_new_template_created_during_rule_failure_is_detected_on_first_retry(self):
        rows = [product("7", cid=1)]
        self.catalog.category_rules.side_effect = MiaoshouError("类目规则读取失败")
        self.assertTrue(audit_templates(self.catalog, rows, index=self.index)["issues"])
        self.catalog.reset_mock()
        self.catalog.category_rules.side_effect = None
        self.catalog.size_templates.return_value = {"sizeTemplateList": [
            {"sizeTemplateId": 123, "sizeTemplateSource": "erp"}]}
        result = audit_templates(self.catalog, rows, index=self.index)
        self.assertEqual((result["items"], result["issues"], result["pending_count"]), ([], [], 0))
        self.assertEqual(self.catalog.mock_calls, [call.category_rules("1", "1"), call.size_templates("1")])

    def test_interrupted_category_reload_resumes_at_failed_draft_and_keeps_completed_reads(self):
        rows = [product(str(i)) for i in range(1, 4)]
        self.index["drafts"].update({f"1:{i}": "9" for i in range(1, 4)})
        self.index["templates"]["9"] = [{"id": "5", "source": "erp"}]
        self.catalog.detail.side_effect = [{"cid": 1}, MiaoshouGlobalError("已限流")]
        with self.assertRaises(MiaoshouGlobalError):
            audit_templates(self.catalog, rows, index=self.index, refresh_all=True, refresh_categories=True)
        interim = audit_templates(None, rows, index=self.index)
        self.assertEqual((len(interim["issues"]), interim["pending_count"]), (1, 2))
        self.catalog.reset_mock()
        self.catalog.detail.side_effect = [{"cid": 1}, {"cid": 9}]
        result = audit_templates(self.catalog, rows, index=self.index)
        self.assertEqual(self.catalog.detail.call_args_list, [call("1", "2"), call("1", "3")])
        self.assertEqual(self.catalog.size_templates.call_args_list, [call("1"), call("9")])
        self.assertEqual([item["cid"] for item in result["items"]], ["1", "9"])
        self.assertEqual(self.index["refresh"], {})

    def test_global_failure_fetching_tree_keeps_confirmed_missing_category(self):
        self.catalog.category_tree.side_effect = MiaoshouGlobalError("权限不足")
        rows = [product("7", cid=1)]
        with self.assertRaises(MiaoshouGlobalError):
            audit_templates(self.catalog, rows, index=self.index)
        self.assertEqual(audit_templates(None, rows, index=self.index)["items"][0]["cid"], "1")

    def test_signed_client_read_payloads(self):
        with patch.object(Miaoshou, "_call", side_effect=[{"cateTree": {}}, {"sizeTemplateList": []}]) as request:
            client = Miaoshou()
            self.assertEqual(client.category_tree(), {})
            self.assertEqual(client.size_templates("40284"), {"sizeTemplateList": []})
            self.assertEqual(request.call_args_list, [call(CATEGORY_TREE, {}),
                                                      call(SIZE_TEMPLATES, {"cid": 40284, "isRsync": 0})])


if __name__ == "__main__":
    unittest.main()
