"""Exercise the workbench's actual preflight path without reading or saving a live draft."""
import json
import unittest
from unittest.mock import Mock, patch

from backend.miaoshou import Miaoshou
from backend.workbench import Workbench, _package_evidence
from backend.writeback_repair import WritebackRepairAgent


class PackagePreflightIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.sku = "https://cdn.example/variant.jpg"
        self.joint = "https://cdn.example/joint.jpg"
        self.before = dict(shopId="1", detailId="2", cid="3", title="可拆装猫跑轮",
                           imgUrls=[f"https://cdn.example/{n}.jpg" for n in range(5)],
                           skuMap={";a;": dict(length="90", width="32", height="980", weight=8000,
                                               imgUrl=self.sku, price=12)})
        payload = dict(source=dict(sourceAttrs=[dict(name="安装方式", value="专业安装")],
                                   goodsLayerDecorationReqs=[dict(type="image", content=dict(imgUrl=self.joint))]))
        raw = json.dumps(dict(attribute_image_evidence=[dict(source_url=self.joint, quote="榫卯内侧连接")]))
        self.row = dict(id="local", generation_id="g", shop_id="1", draft_id="2",
                        generated_before=json.dumps(self.before), input_json=json.dumps(payload),
                        raw_json=raw, generated_raw=raw, attribute_review_json=None,
                        template_choice_json=None, price_bases_json=None, preflight=dict(approved_attribute_pids=[]))

    def test_only_same_generation_supplier_data_is_used(self):
        self.row["raw_json"] = '{"newer":true}'
        facts, candidates = _package_evidence(self.row, self.before, json.loads(self.row["generated_raw"]))
        self.assertFalse(facts)
        self.assertNotIn(self.joint, [item["url"] for item in candidates])
        self.assertIn(self.sku, [item["url"] for item in candidates])

    @patch("backend.writeback_repair._quantity_image", side_effect=lambda url, timeout: "pixels:" + url)
    def test_out_of_range_package_is_rebuilt_and_checked_with_image_evidence(self, fetch):
        app = Workbench.__new__(Workbench)
        app.mode, app.scope = "live", "test"
        app.store = Mock()
        app.store.guide_binding.return_value = None
        app._template_options = Mock(return_value={})
        app.catalog = Miaoshou.__new__(Miaoshou)
        app.catalog.unpublished = Mock()
        app.catalog.category_rules = Mock(return_value={"productAttributeRules": []})
        app.catalog.detail = Mock(return_value=self.before)
        app.catalog._call = Mock()
        app.repair_agent = WritebackRepairAgent(api_key="test", base_url="https://model.example/v1", model="test")
        app.repair_agent._call_llm = Mock(side_effect=[
            {"cannot_repair": True},
            {"patches": [dict(op="reestimate_package", sku_key=";a;", values=dict(length=65, width=40, height=16),
                              reason="模拟分段板件叠放估算")]},
        ])
        app._inspect_return(self.row, "attempt")
        report = app.store.finish_preflight.call_args.args[-1]
        self.assertEqual(report["status"], "passed", report)
        self.assertEqual(report["rounds"], 3)
        self.assertEqual([a["image_count"] for a in report["package_attempts"]], [4, 6])
        self.assertEqual(fetch.call_count, 6)
        call = app.repair_agent._call_llm.call_args
        self.assertEqual(call.args[0]["package_evidence"]["货源属性"]["安装方式"], "专业安装")
        self.assertEqual(call.kwargs["package_images"][:2], ["pixels:" + self.sku, "pixels:" + self.joint])
        self.assertNotIn("cdn.example", json.dumps(report))
        self.assertEqual(report["patches"][0]["previous"]["weight"], 8000)
        app.catalog._call.assert_not_called()
