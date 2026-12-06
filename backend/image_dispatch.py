"""One product's OCR, lossless edits, and independent Coze reviews."""
from collections import Counter
from functools import lru_cache
import re

from .coze import CozeError
from .image_composition import same_composition
from .image_local import edit_image, inspect_image, same_measurements
from .image_probe import download_image


def _numbers(report):
    values = report.get("numbers")
    if not isinstance(values, list) or any(not isinstance(n, str) for n in values):
        return None
    return Counter(n.replace(",", ".") for n in values)


def _review(report, reason, **extra):
    return {**report, **extra, "verified": False, "status": "review", "reason": reason}


class ImageDispatch:
    """Bound caches belong to one operation, never to a later preflight or save."""
    def __init__(self, run, inspect_upload, *, retries=1):
        self.run = run
        self.inspect_upload = inspect_upload
        self.retries = retries
        self._read = lru_cache(maxsize=5)(download_image)
        read = self._read
        self.inspect_source = lru_cache(maxsize=50)(lambda url: inspect_image(read(url)))

    def same_composition(self, left, right):
        return same_composition(self._read(left), self._read(right))

    def __call__(self, kind, payload):
        report = self.run(kind, payload)
        if kind == "generate":
            return report
        source = payload["source_image"]
        if not isinstance(report, dict) or report.get("protocol") != 2 or report.get("url") != source:
            return _review({"url":source, "category":"other"}, "扣子图片版本或来源不符，请检查独立图片工作流。")
        if report.get("status") not in ("approved", "local_edit") or report.get("category") in ("ad", "other"):
            return report
        if report["status"] == "approved" and report.get("verified") is not True:
            return _review(report, "初审未确认通过，需人工核对。")
        try:
            info = self.inspect_source(source)
        except ValueError as exc:
            return _review(report, str(exc))
        if info["role"] == "other":
            return _review(report, info["reason"])
        if _numbers(info) != _numbers(report):
            return _review(report, "本地与扣子识别出的数字不一致，请核对尺寸或容量。")
        translate = info["translate"]
        if info["role"] == "dimensions":
            report = {**report, "category": "dimensions"}
            if not translate:
                # Existing English labels need no regeneration. Only accept a
                # model keep or an unnecessary unit-translation instruction.
                if report["status"] == "approved" or (report.get("operation") == "translate" and
                                                      not re.search(r"[\u3400-\u9fff]", report.get("text", ""))):
                    return {**report, "status":"approved", "verified":True, "reason":"已有英文单位，尺寸数字核对一致，沿用原图。"}
                return _review(report, "尺寸图有其他待核对内容，未改写原图。")
        elif report["status"] == "approved":
            if info["role"] == "overlay" and re.search(r"[\u3400-\u9fff]|[%￥¥$]|free shipping|hot sale|www\.|whatsapp", info["text"], re.I):
                return _review(report, "本地仍识别到疑似叠字，与扣子结论不一致，请核对。")
            return report
        if (payload["mode"] == "audit" or not payload["allow_edit"] or
                not payload["translate_dimensions" if translate else "auto_edit"]):
            return _review(report, "未启用对应修图或已达处理上限。")
        if not translate and (info["role"] != "overlay" or report.get("operation") != "erase"):
            return _review(report, "无法核实需替换的文字区域。")
        try:
            content = edit_image(self._read(source), info, translate=translate,
                                 targets=None if translate else report.get("regions"))
            after = inspect_image(content)
        except ValueError as exc:
            return _review(report, str(exc))
        result = {**report, "kind":"translated" if translate else "edited", "edited":True}
        if (after["role"] not in ("plain", "dimensions") or after["translate"]
                or _numbers(info) != _numbers(after) or not same_measurements(info, after)):
            return _review(result, "局部处理后仍有文字或数字无法核对，未上传候选图。")
        try:
            check = self.inspect_upload(content, payload["title"])
        except CozeError as exc:
            return _review(result, "扣子缺少文件上传权限，请检查 uploadFile。" if exc.coze_code == "4101"
                           else "候选图上传或复检未完成，请检查扣子运行记录。")
        if not isinstance(check, dict) or check.get("protocol") != 2 or not isinstance(check.get("url"), str):
            return _review(result, "未取得有效的候选图复检结果。")
        result["url"] = check["url"]
        if check.get("status") == "retry" and self.retries:
            # Re-read an incomplete audit only. Do not repeat the edit or
            # upload, or resubmit a negative visual verdict for a better score.
            try:
                check = self.run("process", {
                    "mode": "candidate", "source_image": result["url"], "title": payload["title"],
                    "required_output": {
                        "category": "product / dimensions / detail / scene / other / ad",
                        "action": "keep / review / reject", "score": "0-100 整数",
                        "reason": "具体画面判断", "clean": "boolean", "complete": "boolean",
                        "text": "string", "regions": [], "numbers": [],
                    },
                })
            except CozeError:
                return _review(result, "候选图复检未返回完整结果。")
            if (not isinstance(check, dict) or check.get("protocol") != 2 or
                    check.get("url") != result["url"]):
                return _review(result, "复检返回的候选图地址不一致。")
        if (check.get("status") != "approved" or check.get("verified") is not True or
                check.get("category") not in ("dimensions", "product", "detail", "scene")):
            return _review(result, str(check.get("reason") or "候选图未通过独立复检。"))
        if _numbers(check) != _numbers(info):
            return _review(result, "扣子复检读数与原图不一致，请核对尺寸或容量。")
        try:
            if self._read(check["url"]) != content:
                return _review(result, "候选图回读与本地无损文件不符。")
        except ValueError:
            return _review(result, "候选图上传后无法读取。")
        return {**result, "verified":True, "status":"approved",
                "reason":("本地原位替换单位，数字核对一致。" if translate else "本地局部去字，保留原图其余区域。")
                         + str(check.get("reason") or "独立复检通过。")}
