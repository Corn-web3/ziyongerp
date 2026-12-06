"""Classify photo text using Coze, then erase only the identified overlay pixels."""
from functools import lru_cache
from hashlib import sha256

from .coze import CozeError, image_audit_task
from .image_composition import same_composition
from .image_local import edit_overlays, has_diagonal_overlay, inspect_image
from .image_probe import download_image


def _skip(report, reason):
    return {**report, "verified": False, "auto_verified": False, "status": "rejected", "reason": reason}


def _partition(rows, report):
    """Only local OCR owns coordinates. Never paint a rectangle supplied by a model."""
    erase, printed = report.get("erase_ids"), report.get("print_ids")
    if (not isinstance(erase, list) or not isinstance(printed, list)
            or any(type(i) is not int for i in erase + printed)
            or sorted(erase + printed) != list(range(1, len(rows) + 1))):
        raise ValueError("文字分类不完整或位置冲突，已跳过。")
    return [rows[i-1] for i in erase], [rows[i-1] for i in printed]


def _outside_print(row, printed):
    # The protected pixels are unchanged. OCR may split one line in two on the second pass.
    x, y, right, bottom = row["box"]
    return not any(left-6 <= x and top-6 <= y and right <= r+6 and bottom <= b+6
                   for left, top, r, b in (p["box"] for p in printed))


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

    def _scene(self, payload):
        report = self.run("generate", payload)
        if not isinstance(report, dict) or report.get("status") != "approved":
            return report
        if (report.get("verified") is not True or report.get("auto_verified") is not True
                or report.get("kind") != "generated" or report.get("category") != "scene"
                or not isinstance(report.get("url"), str)):
            return _skip(report, "场景图未通过结构和残字校验。")
        try:
            info = self.inspect_source(report["url"])
            if not info["regions"] and has_diagonal_overlay(self._read(report["url"])):
                return _skip(report, "场景图疑似残留斜向浅色水印，已跳过。")
            if info["regions"]:
                # Scene changes can move real print. Classify against the new pixels, without editing.
                audit = self("process", dict(payload, mode="audit", allow_edit=False, source_image=report["url"]))
                if audit.get("status") != "approved" or audit.get("verified") is not True:
                    return _skip(report, "场景图含不可确认的文字，已跳过。")
        except (ValueError, CozeError):
            return _skip(report, "场景图文字校验失败，已跳过。")
        return report

    def __call__(self, kind, payload):
        if kind == "generate":
            return self._scene(payload)
        source = payload["source_image"]
        base = {"url": source, "category": "other"}
        try:
            info = self.inspect_source(source)
            rows = info["regions"]
            if len(rows) > 48:
                return _skip(base, "图片文字过密，已跳过。")
            data = self._read(source)
            if sha256(data).hexdigest() != info["digest"]:
                return _skip(base, "原图内容已变更，已跳过。")
        except ValueError as exc:
            return _skip(base, str(exc))
        ocr = [dict(id=i, text=row["text"][:180], box=row["box"]) for i, row in enumerate(rows, 1)]
        report = self.run(kind, image_audit_task(payload, ocr))
        if not isinstance(report, dict) or report.get("protocol") != 3 or report.get("url") != source:
            return _skip(base, "图片工作流版本或来源不符，已跳过。")
        if report.get("status") not in ("approved", "local_edit"):
            return report
        if report.get("category") not in ("product", "detail", "scene"):
            return _skip(report, "非商品图片，已跳过。")
        try:
            erase, printed = _partition(rows, report)
            if has_diagonal_overlay(data, printed):
                return _skip(report, "检测到普通文字定位未覆盖的斜向浅色水印，已跳过。")
            if report["status"] == "approved":
                if report.get("verified") is not True or erase:
                    return _skip(report, "存在未清理的叠字，已跳过。")
                return report
            if (payload["mode"] == "audit" or not payload["allow_edit"] or not payload["auto_edit"]
                    or not erase or report.get("operation") != "erase"):
                return _skip(report, "无法执行局部去字或已达到处理上限。")
            content = edit_overlays(data, info, erase, printed)
        except ValueError as exc:
            return _skip(report, str(exc))
        result = {**report, "kind": "edited", "edited": True}
        try:
            after = inspect_image(content)
            if (any(_outside_print(row, printed) for row in after["regions"])
                    or has_diagonal_overlay(content, printed)):
                return _skip(result, "实物印字以外仍有可辨文字，已跳过。")
            check = self.inspect_upload(content, payload["title"])
            if (isinstance(check, dict) and check.get("protocol") == 3
                    and isinstance(check.get("url"), str) and check["url"]):
                result["url"] = check["url"]
                if check.get("status") == "retry" and self.retries:
                    check = self.run("process", image_audit_task({
                        "mode": "candidate", "source_image": result["url"], "title": payload["title"]}, []))
            if (not isinstance(check, dict) or check.get("protocol") != 3
                    or result["url"] == source or check.get("url") != result["url"]):
                return _skip(result, "候选图复检版本或来源不符。")
            if (check.get("status") != "approved" or check.get("verified") is not True
                    or check.get("category") not in ("product", "detail", "scene")
                    or check.get("erase_ids") != [] or check.get("print_ids") != []):
                return _skip(result, check.get("reason") or "候选图未通过独立复检。")
            if self._read(check["url"]) != content:
                return _skip(result, "候选图回读与本地无损文件不符。")
        except CozeError as exc:
            return _skip(result, "扣子缺少文件上传权限，请检查 uploadFile。" if exc.coze_code == "4101"
                         else "候选图上传或复检未完成，已跳过。")
        except ValueError as exc:
            return _skip(result, str(exc))
        return {**result, "verified": True, "status": "approved", "category": check["category"],
                "reason": f"去除 {len(erase)} 处叠字，保护 {len(printed)} 处实物印字。"
                          + str(check.get("reason") or "独立复检通过。")}
