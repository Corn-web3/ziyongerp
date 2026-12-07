"""Pluggable image editing / scene generation provider layer.

Today: CozeImageEditProvider (3-node Doubao SeedEdit workflow).
Future: swap in any custom model via IMAGE_EDIT_PROVIDER=http or a new subclass.
"""
from contextlib import ExitStack
from http.client import HTTPException
import json
import logging
import math
import os
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .cancellation import check_stop, interruptible_sleep
from .coze import Coze, CozeError, _CozeHTTPSHandler
from . import image_ids


class ImageProviderError(Exception):
    """Raised when the configured image edit model fails to return an edited URL."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def image_edit_concurrency():
    raw = os.getenv("IMAGE_EDIT_CONCURRENCY", "2").strip()
    try:
        return max(1, min(5, int(raw)))
    except ValueError:
        return 2


def image_edit_cooldown():
    raw = os.getenv("IMAGE_EDIT_COOLDOWN_SECONDS", "1").strip()
    try:
        value = float(raw)
        return value if math.isfinite(value) and 0 <= value <= 30 else 1.0
    except ValueError:
        return 1.0


def _extract_image_url(payload):
    """Accept clean 3-node Coze output or generic custom model HTTP responses."""
    if isinstance(payload, str):
        text = payload.strip()
        if text.startswith(("http://", "https://")):
            return text
        try:
            payload = json.loads(text)
        except ValueError:
            return ""
    if not isinstance(payload, dict):
        return ""
    # Check explicit error code from Doubao plugin envelope.
    code = payload.get("code")
    if code not in (None, 0, "0", 10000, "10000"):
        return ""
    for key in ("image_url", "url"):
        val = payload.get(key)
        if isinstance(val, str) and val.startswith(("http://", "https://")):
            return val
    urls = payload.get("image_urls")
    if isinstance(urls, list):
        for val in urls:
            if isinstance(val, str) and val.startswith(("http://", "https://")):
                return val
    nested = payload.get("data")
    if isinstance(nested, list):
        for item in nested:
            found = _extract_image_url(item)
            if found:
                return found
    elif isinstance(nested, (dict, str)):
        found = _extract_image_url(nested)
        if found:
            return found
    return ""


def _extract_error_msg(payload):
    if not isinstance(payload, dict):
        return ""
    for key in ("msg", "message", "error"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip() and val.strip().lower() != "success":
            return val.strip()[:200]
    nested = payload.get("data")
    if isinstance(nested, dict):
        return _extract_error_msg(nested)
    return ""


class ImageEditProvider:
    """Minimal pluggable interface: swap models by implementing edit()."""

    name = "base"

    def ready_error(self):
        return ""

    def edit(self, image_url, prompt, *, mode="clean", title=""):
        raise NotImplementedError


class CozeImageEditProvider(ImageEditProvider):
    """Calls the simplified 3-node Coze workflow (source_image + prompt -> image URL)."""

    name = "coze"

    def __init__(self, workflow, *, workflow_id=None, concurrency=None, cooldown=None):
        self.workflow = workflow
        self.workflow_id = (
            workflow_id if workflow_id is not None
            else os.getenv("COZE_IMAGE_EDIT_WORKFLOW_ID", image_ids.COZE_IMAGE_EDIT_WORKFLOW_ID)
        ).strip()
        self.concurrency = max(1, int(concurrency)) if concurrency is not None else image_edit_concurrency()
        self.cooldown = float(cooldown) if cooldown is not None else image_edit_cooldown()
        self._slots = threading.Semaphore(self.concurrency)
        self._cooldown_lock = threading.Lock()
        self._last_started = 0.0

    def ready_error(self):
        if not isinstance(self.workflow, Coze):
            return "本地演示模式未连接扣子图像编辑工作流。"
        if not self.workflow.token:
            return "请先配置扣子令牌。"
        if not self.workflow_id or not self.workflow_id.isascii() or not self.workflow_id.isdecimal() or self.workflow_id.startswith("0"):
            return "请先配置已发布的扣子图像编辑工作流 ID（COZE_IMAGE_EDIT_WORKFLOW_ID）。"
        return ""

    def _acquire_slot(self):
        check_stop()
        while not self._slots.acquire(timeout=0.1):
            check_stop()
        if self.cooldown > 0:
            with self._cooldown_lock:
                wait = (self._last_started + self.cooldown) - time.monotonic()
                if wait > 0:
                    self._last_started += self.cooldown
                else:
                    self._last_started = time.monotonic()
                    wait = 0.0
            if wait > 0:
                try:
                    interruptible_sleep(wait)
                except BaseException:
                    self._slots.release()
                    raise

    def edit(self, image_url, prompt, *, mode="clean", title=""):
        problem = self.ready_error()
        if problem:
            raise ImageProviderError(problem)
        last_err = "图像编辑模型未返回有效图片链接。"
        for attempt in range(2):
            self._acquire_slot()
            try:
                check_stop()
                result = self.workflow.edit_image(image_url, prompt, workflow_id=self.workflow_id)
            except CozeError as exc:
                last_err = str(exc)
                if attempt == 0 and any(tok in last_err.lower() for tok in ("internal error", "timeout", "500", "502", "503")):
                    interruptible_sleep(2.0)
                    continue
                raise ImageProviderError(last_err) from None
            finally:
                self._slots.release()
            url = _extract_image_url(result)
            if url:
                return url
            detail = _extract_error_msg(result)
            last_err = detail or "图像编辑模型未返回有效图片链接。"
            if attempt == 0 and any(tok in last_err.lower() for tok in ("internal error", "timeout", "busy", "overloaded", "500", "502", "503")):
                interruptible_sleep(2.0)
                continue
            break
        raise ImageProviderError(last_err)


class CustomHttpImageEditProvider(ImageEditProvider):
    """Generic HTTP adapter for plugging in a custom image edit model later.

    Configure via:
      IMAGE_EDIT_PROVIDER=http
      IMAGE_EDIT_API_URL=https://your-endpoint/edit
      IMAGE_EDIT_API_KEY=...
      IMAGE_EDIT_MODEL=... (optional)
    """

    name = "http"

    def __init__(self, *, api_url="", api_key="", model="", timeout=120.0):
        self.api_url = (api_url or os.getenv("IMAGE_EDIT_API_URL", "")).strip()
        self.api_key = (api_key or os.getenv("IMAGE_EDIT_API_KEY", "")).strip()
        self.model = (model or os.getenv("IMAGE_EDIT_MODEL", "")).strip()
        self.timeout = timeout
        self.opener = build_opener(_NoRedirect(), _CozeHTTPSHandler())

    def ready_error(self):
        try:
            parsed = urlsplit(self.api_url)
            if parsed.scheme != "https" or not parsed.hostname:
                return "请配置有效的 HTTPS 自定义图像编辑接口（IMAGE_EDIT_API_URL）。"
        except ValueError:
            return "自定义图像编辑接口地址无效。"
        return ""

    def edit(self, image_url, prompt, *, mode="clean", title=""):
        problem = self.ready_error()
        if problem:
            raise ImageProviderError(problem)
        check_stop()
        body = {"image_url": image_url, "prompt": prompt, "mode": mode, "title": title}
        if self.model:
            body["model"] = self.model
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        request = Request(self.api_url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                          headers=headers, method="POST")
        try:
            with ExitStack() as stack:
                request._stop_stack = stack
                with self.opener.open(request, timeout=self.timeout) as resp:
                    check_stop()
                    data = json.load(resp)
        except (HTTPError, URLError, OSError, HTTPException, ValueError) as exc:
            check_stop()
            logging.warning("Custom image edit endpoint failed (%s)", type(exc).__name__)
            raise ImageProviderError(f"自定义图像编辑接口调用失败（{type(exc).__name__}）。") from None
        url = _extract_image_url(data)
        if not url:
            raise ImageProviderError(_extract_error_msg(data) or "自定义图像编辑接口未返回图片链接。")
        return url


def build_image_provider(workflow):
    kind = os.getenv("IMAGE_EDIT_PROVIDER", "coze").strip().lower()
    if kind == "http":
        return CustomHttpImageEditProvider()
    return CozeImageEditProvider(workflow)
