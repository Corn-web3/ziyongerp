import subprocess
import unittest
from unittest.mock import call, patch

from backend.miaoshou import CATEGORY_TREE, SIZE_TEMPLATES, Miaoshou
from backend.template_editor import open_template_editor


class TemplateEditorTests(unittest.TestCase):
    def test_signed_client_read_payloads(self):
        with patch.object(Miaoshou, "_call", side_effect=[{"cateTree": {}}, {"sizeTemplateList": []}]) as request:
            client = Miaoshou()
            self.assertEqual(client.category_tree(), {})
            self.assertEqual(client.size_templates("40284"), {"sizeTemplateList": []})
            self.assertEqual(request.call_args_list, [call(CATEGORY_TREE, {}),
                                                      call(SIZE_TEMPLATES, {"cid": 40284, "isRsync": 0})])

    @patch("backend.template_editor.subprocess.run")
    def test_browser_receipts_and_timeout(self, run):
        for stdout, stderr, selected in (("", "editor:selected\n", True), ("editor:open\n", "", False)):
            run.return_value = subprocess.CompletedProcess([], 0, stdout, stderr)
            self.assertEqual(open_template_editor("宠物用品 > 猫项链"), {"opened": True, "selected": selected})
        run.return_value.stdout = ""
        with self.assertRaises(OSError):
            open_template_editor("")
        run.side_effect = subprocess.TimeoutExpired("ego-browser", 45)
        with self.assertRaises(OSError):
            open_template_editor("宠物用品")
