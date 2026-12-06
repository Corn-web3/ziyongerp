"""Single-product calls to the published Coze workflow."""

import json
import logging
import math
import os
import re
import socket
import time
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from . import image_ids


def image_audit_task(payload, rows):
    """Explicit schema for the visual model, including the empty OCR case."""
    candidate = payload.get("mode") == "candidate"
    instructions = ("本次只检查成品，不能再修图。没有提供任何编号，两组 id 必须都是 []。"
                    "只有商品本身的印字可保留。没有后加文字且画面完整自然时必须 keep，"
                    "纯装饰的非文字符号不算字。"
                    if candidate else
                    "请将每个 OCR 编号准确对应到当前图片，不能引用格式示例里的数字。"
                    "中英标题及相邻的 01、02 等排版序号均为叠字。仅实体表面文字可进 print_ids。"
                    "没有实物印字就让 print_ids 为空，后加字的编号全部归入 erase_ids。")
    if not rows:
        instructions += "OCR 行数为零，erase_ids 和 print_ids 只能是 []，无叠字时 unlocated=false。"
    return {**payload, "ocr": rows, "ocr_count": len(rows), "classification_rules": instructions,
            "required_output": {"category": "product / detail / scene / ad / other",
                                "action": "keep / reject" if candidate else "keep / erase / reject",
                                "reason": "具体中文依据", "score": "0-100 整数",
                                "clean": "boolean", "complete": "boolean", "unlocated": "boolean",
                                "erase_ids": [], "print_ids": []}}


class CozeError(RuntimeError):
    """The request could not start or cannot be configured as requested."""
    def __init__(self, message, *, coze_code=None):
        super().__init__(message)
        self.coze_code = coze_code


class CozeUncertain(CozeError):
    """The workflow could have changed the remote draft. Do not replay it."""


def _retry_transient_enabled():
    return os.getenv("COZE_RETRY_5000", "1").strip().lower() not in ("0", "false", "no", "off")


def _retry_delay_seconds():
    raw = os.getenv("COZE_RETRY_DELAY", "8").strip()
    try:
        delay = float(raw)
        return delay if math.isfinite(delay) and 0 <= delay <= 120 else 8.0
    except ValueError:
        return 8.0


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _unpack(payload, *, size_estimates=False):
    # The endpoint serializes data; the end node may also serialize its output.
    for _ in range(10):
        if isinstance(payload, str):
            if size_estimates:
                fenced = re.fullmatch(r"\s*```(?:json)?\s*\n(.*?)\n\s*```\s*", payload, re.S | re.I)
                if fenced:
                    payload = fenced.group(1)
            try:
                payload = json.loads(payload)
            except ValueError:
                break
        elif isinstance(payload, dict):
            if "Output" in payload:
                payload = payload["Output"]
            elif "content_type" in payload and "type_for_model" in payload and "data" in payload:
                payload = payload["data"]
            elif len(payload) == 1 and next(iter(payload)) in ("output", "result", "data"):
                payload = next(iter(payload.values()))
            else:
                return payload
        else:
            break
    if size_estimates:
        # The estimator received a successful API envelope but no usable model cells.
        # Its caller will retry only the outstanding cells with explicit feedback.
        return {}
    raise CozeUncertain("扣子已接收请求，但结束节点没有返回可识别的商品 JSON。请核对本次运行记录。")


class Coze:
    def __init__(self):
        self.token = (os.getenv("COZE_API_TOKEN") or os.getenv("COZE_API_KEY") or "").strip()
        self.workflow_id = os.getenv("COZE_WORKFLOW_ID", "7715288855662985225").strip()
        self.writeback_id = os.getenv("COZE_WRITEBACK_WORKFLOW_ID", "").strip()
        self.size_chart_id = os.getenv("COZE_SIZE_CHART_WORKFLOW_ID", "7715794209534361640").strip()
        self.smart_id = os.getenv("COZE_SMART_WORKFLOW_ID", image_ids.COZE_SMART_WORKFLOW_ID).strip()
        self.image_ids = {
            "process": os.getenv("COZE_IMAGE_PROCESS_WORKFLOW_ID", image_ids.COZE_IMAGE_PROCESS_WORKFLOW_ID).strip(),
            "generate": os.getenv("COZE_IMAGE_GENERATE_WORKFLOW_ID", image_ids.COZE_IMAGE_GENERATE_WORKFLOW_ID).strip(),
        }
        self.opener = build_opener(_NoRedirect())

    @property
    def ready(self):
        return bool(self.token and self.workflow_id)

    def generate(self, product_input, on_started=None):
        asynchronous = os.getenv("COZE_ASYNC", "").strip() == "1"
        return self._run(self.workflow_id, product_input, asynchronous, on_started,
                         retry_on_5000=not asynchronous)

    def image_config_error(self):
        if not self.token:
            return "请先配置扣子令牌。"
        flows = [self.smart_id, *self.image_ids.values()]
        if any(not value.isascii() or not value.isdecimal() or value.startswith("0") for value in flows):
            return "请先配置新版商品、图片处理和场景图生成三个已发布的扣子工作流。"
        if len(set(flows)) != 3 or set(flows).intersection((self.workflow_id, self.writeback_id, self.size_chart_id)):
            return "新版工作流 ID 必须各自独立，不能与稳定版、尺码补齐或回传工作流重复。"
        return ""

    def generate_smart(self, product_input, on_started=None):
        problem = self.image_config_error()
        if problem:
            raise CozeError(problem)
        asynchronous = os.getenv("COZE_ASYNC", "").strip() == "1"
        return self._run(self.smart_id, product_input, asynchronous, on_started,
                         standalone=True, retry_on_5000=not asynchronous)

    def process_image(self, kind, payload):
        problem = self.image_config_error()
        if problem or kind not in self.image_ids:
            raise CozeError(problem or "未知图片操作。")
        # A lost edit/generation response must not replay a potentially paid call.
        try:
            return self._run(self.image_ids[kind], payload, standalone=True, source_image=payload["source_image"])
        except CozeUncertain as exc:
            raise CozeError("图片工作流未取得有效结果，请核对扣子运行记录。") from exc

    def _upload_file(self, content, mime):
        problem = self.image_config_error()
        if problem:
            raise CozeError(problem)
        boundary = uuid4().hex
        extension = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}[mime]
        data = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="product.{extension}"'
                f'\r\nContent-Type: {mime}\r\n\r\n').encode() + content + f'\r\n--{boundary}--\r\n'.encode()
        request = Request("https://api.coze.cn/v1/files/upload", data=data, headers={
            "Authorization": "Bearer " + self.token, "Content-Type": "multipart/form-data; boundary=" + boundary})
        uploaded = self._fetch(request).get("data")
        file_id = str(uploaded.get("id", "")) if isinstance(uploaded, dict) else ""
        if not file_id.isascii() or not file_id.isdecimal():
            raise CozeError("扣子未返回有效图片文件 ID，请检查令牌上传权限。")
        return json.dumps({"file_id": file_id})

    def inspect_candidate(self, content, title):
        """Have Coze inspect the actual lossless file, without showing it the source text."""
        file_ref = self._upload_file(content, "image/png")
        task = image_audit_task({"mode": "candidate", "title": title}, [])
        return self._run(self.image_ids["process"], task,
                         standalone=True, source_image=file_ref)

    def upload_image(self, content, mime):
        """Resolve a Coze file reference to an image URL via the upload-only branch."""
        file_ref = self._upload_file(content, mime)
        hosted = self._run(self.image_ids["process"], {"mode": "upload"}, standalone=True,
                           source_image=file_ref)
        if hosted.get("status") != "uploaded" or not isinstance(hosted.get("url"), str):
            raise CozeError("扣子未返回可用的图片链接，请重新上传或使用图片网址。")
        return hosted["url"]

    def estimate_size_cells(self, context):
        """Run only the independent text model for the selected template's missing cells."""
        if not context.get("missing"):
            return {"cells": []}
        if (not self.size_chart_id.isascii() or not self.size_chart_id.isdecimal()
                or self.size_chart_id in (self.workflow_id, self.writeback_id)):
            raise CozeError("尺码表自动补齐需要独立的已发布工作流，请检查 COZE_SIZE_CHART_WORKFLOW_ID。")
        try:
            output = self._run(self.size_chart_id, context, standalone=True, size_estimates=True, retry_on_5000=True)
        except CozeUncertain as exc:
            # This workflow only produces estimates. A lost response cannot change a draft.
            raise CozeError(f"独立尺码表补齐未取得可用结果。{exc}") from exc
        cells = output.get("cells")
        return {"cells": cells if isinstance(cells, list) else []}

    def _run(self, workflow_id, product_input, asynchronous=False, on_started=None, *,
             standalone=False, size_estimates=False, retry_on_5000=False, source_image=None):
        if not self.token:
            raise CozeError("尚未配置扣子令牌 COZE_API_TOKEN。")
        if not workflow_id:
            raise CozeError("尚未配置已发布的扣子工作流 ID。")
        body = {
            "workflow_id": workflow_id,
            "parameters": {"input": json.dumps(product_input, ensure_ascii=False, allow_nan=False)},
        }
        if source_image is not None:
            body["parameters"]["source_image"] = source_image
        if asynchronous:
            body["is_async"] = True
        # The independent size estimator is a library workflow without an app or bot.
        for name in (() if standalone else ("bot_id", "app_id")):
            value = os.getenv("COZE_" + name.upper(), "").strip()
            if value:
                body[name] = value
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Authorization": "Bearer " + self.token, "Content-Type": "application/json"}
        timeout = 95 if asynchronous or size_estimates else 660
        allow_retry = retry_on_5000 and _retry_transient_enabled()
        # A synchronous response includes the result of every image batch and retry.
        attempt = 0
        while True:
            request = Request("https://api.coze.cn/v1/workflow/run", data=encoded, headers=headers, method="POST")
            try:
                api = self._fetch(request, allow_execute_id=asynchronous, timeout=timeout)
                break
            except CozeError as exc:
                code = exc.coze_code
                max_retries = (2 if code == "4013" else 1 if code == "5000" else 0) if allow_retry else 0
                if attempt < max_retries:
                    attempt += 1
                    base = _retry_delay_seconds()
                    delay = base * (1.5 * attempt) if code == "4013" else base
                    logging.warning("Coze workflow %s returned %s; retrying (%d/%d) after %.1fs",
                                    workflow_id, code, attempt, max_retries, delay)
                    time.sleep(delay)
                    continue
                raise
        if asynchronous:
            execute_id = str(api.get("execute_id") or "")
            if not execute_id.isascii() or not execute_id.isdecimal():
                raise CozeUncertain("扣子已接收异步调用，但缺少有效的执行 ID。")
            if on_started is not None:
                on_started(execute_id)
            return self.resume(execute_id, workflow_id=workflow_id)
        if api.get("interrupt_data"):
            raise CozeUncertain("本次扣子运行正在等待交互，请在扣子运行记录中核对。")
        return _unpack(api.get("data"), size_estimates=size_estimates)

    def _fetch(self, request, allow_execute_id=False, timeout=95):
        try:
            with self.opener.open(request, timeout=timeout) as response:
                api = json.load(response)
        except HTTPError as exc:
            # Auth/validation/rate limiting rejects the call before execution.
            if exc.code in (400, 401, 403, 404, 405, 413, 415, 422, 429):
                raise CozeError(f"扣子拒绝调用（HTTP {exc.code}）。请检查令牌、工作流发布状态和调用额度。") from exc
            raise CozeUncertain(f"扣子返回 HTTP {exc.code}，执行结果待核对。") from exc
        except URLError as exc:
            if isinstance(exc.reason, (ConnectionRefusedError, socket.gaierror)):
                raise CozeError("未能连接扣子 API，请检查网络连接。") from exc
            raise CozeUncertain("扣子连接中断，无法确认工作流是否已执行。") from exc
        except (OSError, HTTPException, ValueError) as exc:
            raise CozeUncertain("扣子响应超时、不完整或无法解析，请核对远端运行结果。") from exc

        if not isinstance(api, dict) or (
            "code" not in api and not (allow_execute_id and api.get("execute_id"))
        ):
            raise CozeUncertain("扣子响应缺少执行状态，请核对远端运行记录。")
        if str(api.get("code", 0)) != "0":
            code = str(api["code"])[:15]
            message = str(api.get("msg") or "请查看扣子运行记录").replace(self.token, "＊＊＊")[:240]
            # Known preflight failures. Other node errors may follow a write.
            rejected = {"4000", "4006", "4008", "4009", "4015", "4026", "4100", "4101", "4102", "4200", "6003", "700012006"}
            cls = CozeError if code in rejected else CozeUncertain
            if code == "5000":
                hint = "（常见原因为扣子模型并发超限导致工作流节点异常，请稍候重跑或查看扣子日志）"
            elif code == "4013":
                hint = "（扣子模型并发或每分钟调用次数超限，已自动等待重试仍受限，请稍候重跑或升级套餐）"
            else:
                hint = ""
            raise cls(f"扣子返回 {code}，{message}{hint}", coze_code=code)
        return api

    def resume(self, execute_id, *, workflow_id=None):
        """Poll the original asynchronous execution, without submitting a POST."""
        workflow_id = self.workflow_id if workflow_id is None else workflow_id
        if (not self.token or not str(execute_id).isdecimal() or not isinstance(workflow_id, str)
                or not workflow_id.isascii() or not workflow_id.isdecimal()):
            raise CozeUncertain("请检查已保存的扣子执行 ID、工作流 ID 和查询令牌。")
        endpoint = f"https://api.coze.cn/v1/workflows/{workflow_id}/run_histories/{execute_id}"
        request = Request(endpoint, headers={"Authorization": "Bearer " + self.token})
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            try:
                data = self._fetch(request).get("data")
            except CozeError as exc:
                raise CozeUncertain(f"暂时无法查询原扣子任务 {execute_id}。{exc}") from exc
            if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
                raise CozeUncertain(f"扣子任务 {execute_id} 的查询结果不完整。")
            history = data[0]
            if str(history.get("execute_id", "")) != str(execute_id):
                raise CozeUncertain("查询返回的执行 ID 与已保存的任务不一致。")
            if history.get("is_output_trimmed") or history.get("interrupt_data"):
                raise CozeUncertain(f"扣子任务 {execute_id} 输出不完整或正在等待交互。")
            status = history.get("execute_status")
            if status == "Success":
                return _unpack(history.get("output"))
            if status != "Running":
                code = str(history.get("error_code") or status)[:32]
                raise CozeUncertain(f"扣子任务 {execute_id} 未成功（{code}），请核对远端运行记录。")
            time.sleep(3)
        raise CozeUncertain(f"扣子任务 {execute_id} 仍在执行，可再次查询原任务。")

    def retry_write(self, product_input, result, pending_changes):
        """Use only the dedicated writeback flow, with optimistic preconditions."""
        if not self.writeback_id or self.writeback_id == self.workflow_id:
            raise CozeError("生成结果已保留。请配置独立的 COZE_WRITEBACK_WORKFLOW_ID 以便只补写差异。")
        receipt = result.get("writeback") or {}
        if not pending_changes or any(change["verified"] for change in pending_changes):
            raise CozeError("没有可补写的未匹配字段。")
        changes = [
            {"path": change["path"], "expected": change["current"], "value": change["after"]}
            for change in pending_changes
        ]
        write_input = {"shop_id": receipt["shop_id"], "draft_id": receipt["draft_id"], "changes": changes}
        response = self._run(self.writeback_id, write_input)
        ack = response.get("writeback")
        if not isinstance(ack, dict) or any(
            str(ack.get(key, "")) != str(write_input[key]) for key in ("shop_id", "draft_id")
        ):
            raise CozeUncertain("补写已调用，返回的目标与本件草稿不符或缺少回执，请回读核对。")
        if ack.get("status") not in WRITEBACK_STATUSES:
            raise CozeUncertain("补写已调用，但回执缺少可识别的写回状态，请回读核对。")
        if "changes" in ack:
            expected = [{"path": c["path"], "value": c["value"]} for c in changes]
            acknowledged = ack["changes"]
            if not isinstance(acknowledged, list) or any(
                not isinstance(item, dict)
                or {"path": item.get("path"), "value": item.get("value")} not in expected
                for item in acknowledged
            ):
                raise CozeUncertain("补写回执含本次请求范围以外的字段或值，请核对工作流记录。")
        # Keep *all* original fields for final readback, including fields that
        # already matched before this repair. A repair may return a subset.
        return {**result, "writeback": {**receipt, "status": ack["status"]}}


WRITEBACK_STATUSES = ("applied", "unchanged", "partial", "failed", "unknown")
