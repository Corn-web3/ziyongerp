"""Open a fresh, unsaved Miaoshou form in the operator's local Ego browser."""
import json
import shutil
import subprocess
from pathlib import Path

from .miaoshou import MiaoshouError


def category_path(catalog, cid):
    """Use only the server's category tree to select a missing template's category."""
    def find(nodes, parents=()):
        for node in nodes.values():
            if not isinstance(node, dict):
                continue
            name = node.get("nameChinese") or node.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            path = (*parents, name.strip())
            if str(node.get("cid")) == cid:
                return path
            children = node.get("children")
            if isinstance(children, dict):
                match = find(children, path)
                if match:
                    return match
        return ()

    try:
        return find(catalog.category_tree())
    except MiaoshouError:
        # The operator can still choose the category in the editor.
        return ()


def open_template_editor(category_path):
    binary = shutil.which("ego-browser") or str(Path.home() / ".local/bin/ego-browser")
    script = Path(__file__).with_name("template_editor.js").read_text(encoding="utf-8")
    # Only the server's category-tree label enters the script, encoded as a JS string.
    source = "const category = " + json.dumps(category_path) + ";\n" + script
    try:
        result = subprocess.run([binary, "nodejs", "-e", source], timeout=45,
                                capture_output=True, text=True, check=True)
    except subprocess.SubprocessError as exc:
        raise OSError("Browser did not open the template editor") from exc
    # Ego Lite sends console.log receipts to stderr on macOS.
    lines = result.stdout.splitlines() + result.stderr.splitlines()
    if "editor:selected" in lines:
        return {"opened": True, "selected": True}
    if "editor:open" in lines:
        return {"opened": True, "selected": False}
    raise OSError("No editor confirmation")
