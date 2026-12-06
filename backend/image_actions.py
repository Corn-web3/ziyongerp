"""Validate local picture commands before any workflow or upload is invoked."""
import base64
import binascii

from .image_probe import fingerprint
from .results import _url


def image_action(body):
    if not isinstance(body, dict) or not isinstance(body.get("generation_id"), str) or not body["generation_id"]:
        raise ValueError("请从当前生成结果操作图片。")
    command = {k: v for k, v in body.items() if k != "generation_id"}
    action = command.get("action")
    fields = set(command) - {"action"}
    if action == "select":
        ids = command.get("ids")
        if (fields != {"ids"} or not isinstance(ids, list) or len(ids) > 5
                or any(not isinstance(k, str) or not 0 < len(k) <= 256 for k in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError("请按顺序选择最多 5 张不同的图片。")
    elif action in ("review", "edit", "approve", "reject", "generate"):
        if action == "generate" and not fields:
            return command
        if fields != {"id"} or not isinstance(command["id"], str) or not 0 < len(command["id"]) <= 256:
            raise ValueError("请选择要处理的图片。")
    elif action == "upload":
        if fields == {"url"}:
            url = _url(command["url"])
            if not url.startswith("https://") or len(url) > 8192:
                raise ValueError("请提供有效的公开 HTTPS 图片网址。")
            return command
        if fields != {"file"} or not isinstance(command["file"], str):
            raise ValueError("请上传图片或提供图片网址。")
        header, _, encoded = command.pop("file").partition(",")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("图片编码无效。") from exc
        if not 0 < len(data) <= 5 * 1024 * 1024:
            raise ValueError("请上传 5 MB 以内的图片。")
        signatures = {"image/jpeg": data.startswith(b"\xff\xd8\xff"),
                      "image/png": data.startswith(b"\x89PNG\r\n\x1a\n"),
                      "image/webp": data[:4] == b"RIFF" and data[8:12] == b"WEBP"}
        mime = next((m for m, ok in signatures.items() if ok and header == f"data:{m};base64"), None)
        if not mime:
            raise ValueError("请上传有效的 JPEG、PNG 或 WebP 图片。")
        # Validate the bytes and pixel budget before sending anything to Coze.
        fingerprint(data)
        command["file"] = (data, mime)
    elif action != "process" or fields:
        raise ValueError("图片操作参数有误。")
    return command
