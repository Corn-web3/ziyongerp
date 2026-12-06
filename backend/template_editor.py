"""Open a fresh, unsaved Miaoshou form in the operator's local Ego browser."""
import json
import shutil
import subprocess
from pathlib import Path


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
