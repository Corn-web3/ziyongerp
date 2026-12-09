"""Validate local picture commands before any workflow or provider call is invoked."""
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
    elif action in ("review", "edit", "generate", "adopt"):
        if action == "generate" and not fields:
            return command
        if fields != {"id"} or not isinstance(command["id"], str) or not 0 < len(command["id"]) <= 256:
            raise ValueError("请选择要处理的图片。")
    elif action == "upload":
        if fields != {"url"}:
            raise ValueError("请提供可公开访问的 HTTPS 图片网址。")
        url = _url(command["url"])
        if not url.startswith("https://") or len(url) > 8192:
            raise ValueError("请提供有效的公开 HTTPS 图片网址。")
        return command
    elif action != "process" or fields:
        raise ValueError("图片操作参数有误。")
    return command
