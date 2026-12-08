"""Read and save Miaoshou Temu shop drafts through its signed OpenAPI."""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import math
import os
import re
import threading
import time
from collections import defaultdict
from copy import deepcopy
from pathlib import Path

from .attributes import generation_rules as attribute_generation_rules
from .draft_return import build_return_draft
from .guides import binding, guide_info, missing_message, platform_flag
from .return_checks import return_gaps
from .results import native_size_charts, populated_native_chart, required_chart_error
from .sale_attributes import (apply_autofilled_size_to_draft, inject_autofilled_size_axis,
                              inject_sale_size_notes, migrated_sku_key_map, plan_required_sale_size,
                              sync_size_chart_names)
from .size_chart_return import coze_size_rows, mapped_size_chart
from .size_templates import (AmbiguousSizeTemplateError, IncompatibleSizeTemplateError,
                             NoSizeTemplateError, resolve_size_template)
from .sku_return import SAVED_PLATFORM_SKU

HOST = "openapi-erp.91miaoshou.com"
TEMU = "/open/v1/product/collect_box/pddkj/collect_box/"
LIST = TEMU + "search_collect_box_detail_list"
DETAIL = TEMU + "get_shop_collect_item_info"
SAVE = TEMU + "save_shop_collect_item_info"
RULES = TEMU + "get_category_attribute_rules"
CATEGORY_TREE = TEMU + "get_category_tree_by_site"
SIZE_TEMPLATES = TEMU + "get_size_template_list"
SIZE_TEMPLATE_DETAIL = TEMU + "get_size_charts_by_size_template_id"
SOURCE = "/open/v1/product/common_collect_box/common_collect_box/get_common_collect_box_detail"
DEFAULT_SETTINGS = Path(__file__).resolve().parents[2] / "自用 ERP" / "data" / "settings.json"


class MiaoshouError(RuntimeError):
    """Message suitable for display in the workbench."""


class ReturnValidationError(MiaoshouError):
    """The current payload failed before SAVE could be dispatched."""


def validation_draft(payload, sku_key_map):
    """Check the final values using original SKU identities, also used by Coze and saved patches."""
    if not sku_key_map:
        return payload
    skus = payload.get("skuMap") or {}
    if len(sku_key_map) != len(skus) or set(sku_key_map.values()) != set(skus):
        raise ReturnValidationError("自动补尺码后的 SKU 无法一一对应，请重新预检。")
    return {**payload, "skuMap": {key: skus[new_key] for key, new_key in sku_key_map.items()}}


class MiaoshouGlobalError(MiaoshouError):
    """Account or service failures prevent continuing a batch of reads."""


class MiaoshouMissingTemplate(MiaoshouError):
    """A confirmed empty catalog prevented this draft from being saved."""
    def __init__(self, message, cid, required_template):
        super().__init__(message)
        self.cid = str(cid)
        self.required_template = required_template


class MiaoshouWriteUncertain(MiaoshouError):
    """The save was dispatched but the platform did not confirm its outcome."""


class SizeChartRepairNeeded(MiaoshouError):
    """A local validation failure, before any attempt to save this draft."""
    def __init__(self, message, draft, rules):
        super().__init__(message)
        self.draft = draft
        self.rules = rules


def _id(value, label):
    if isinstance(value, (str, int)) and re.fullmatch(r"[1-9][0-9]{0,99}", str(value)):
        return str(value)
    raise MiaoshouError(f"妙手返回的{label} ID 无效。")


def allow_estimated_net_weight():
    return os.getenv("MIAOSHOU_ESTIMATE_NET_WEIGHT", "1").strip().lower() in ("1", "true", "yes", "on")


def _global_error(code):
    if not isinstance(code, str):
        return None
    if code.endswith("RateLimit"):
        return "妙手接口调用频率或额度已超限，请稍后重试。"
    return {"ipNotInWhitelist": "请核对妙手应用的 IP 白名单。",
            "appNoPermission": "当前应用缺少该妙手接口权限。",
            "signMissing": "妙手请求缺少签名参数，请检查应用配置。",
            "signInvalid": "请核对妙手应用 Key 与密钥。",
            "signExpired": "请核对运行服务的系统时间。",
            "appNotFound": "妙手应用 Key 无效或应用已停用。"}.get(code)


def _selected_template_info(template):
    return {"status": "selected", "sizeTemplateId": str(template["sizeTemplateId"]),
            "sizeTemplateSource": template["sizeTemplateSource"], "name": template.get("name", "")}


def _sku_mapping(detail, source):
    """Coze accepts either a complete one-to-one SKU mapping or no mapping."""
    targets = detail.get("skuMap") or {}
    sources = source.get("skuMap") or {}
    if not isinstance(targets, dict) or not isinstance(sources, dict):
        raise MiaoshouError("商品 SKU 资料格式异常。")
    names = defaultdict(list)
    for attribute in detail.get("saleAttributes") or []:
        if isinstance(attribute, dict):
            for item in attribute.get("values") or []:
                if isinstance(item, dict) and item.get("name"):
                    names[item.get("skuKey")].append(item["name"])
    mapping = {}
    for key, sku in targets.items():
        if not isinstance(sku, dict):
            raise MiaoshouError("商品 SKU 资料格式异常。")
        pieces = [token for token in key.split(";") if token]
        exact_spec = set()
        if pieces and all(len(names[token]) == 1 for token in pieces):
            spec = [names[token][0] for token in pieces]
            exact_spec = {k for k in sources if [s for s in k.split(";") if s] == spec}
        code = sku.get("itemNum")
        exact_code = {k for k, v in sources.items()
                      if code and isinstance(v, dict) and v.get("itemNum") == code}
        matches = (exact_spec & exact_code) if exact_spec and exact_code else (exact_spec or exact_code)
        if len(matches) != 1:
            return {}
        mapping[key] = matches.pop()
    return mapping if len(set(mapping.values())) == len(mapping) else {}


def account_scope(app_key, sub_account_id=""):
    account = json.dumps([str(app_key or "").strip(), str(sub_account_id or "").strip()], ensure_ascii=False)
    return hashlib.sha256(account.encode("utf-8")).hexdigest()


def load_default_credentials():
    settings = {}
    use_env = any(os.getenv(key) for key in ("MIAOSHOU_APP_KEY", "MIAOSHOU_APP_SECRET"))
    if not use_env:
        path = Path(os.getenv("MIAOSHOU_SETTINGS_PATH") or DEFAULT_SETTINGS).expanduser()
        if path.is_file():
            try:
                settings = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(settings, dict):
                    raise ValueError
            except (OSError, ValueError):
                raise MiaoshouGlobalError("无法读取妙手配置，请检查 MIAOSHOU_SETTINGS_PATH。") from None
    key = os.getenv("MIAOSHOU_APP_KEY") or settings.get("miaoshou_app_key") or ""
    secret = os.getenv("MIAOSHOU_APP_SECRET") or settings.get("miaoshou_app_secret") or ""
    if not isinstance(key, str) or not isinstance(secret, str):
        raise MiaoshouGlobalError("妙手应用 Key 与密钥应为文本。")
    sub_account = str(os.getenv("MIAOSHOU_SUB_ACCOUNT_ID", settings.get("miaoshou_sub_account_id") or "")).strip()
    try:
        interval = float(os.getenv("MIAOSHOU_REQUEST_INTERVAL", settings.get("request_interval", 1.0)))
        if not math.isfinite(interval) or interval < 0:
            raise ValueError
    except (TypeError, ValueError):
        raise MiaoshouGlobalError("妙手请求间隔必须是非负秒数。") from None
    return dict(app_key=key.strip(), app_secret=secret.strip(), sub_account_id=sub_account, request_interval=interval)


def _default_request_interval():
    raw = os.getenv("MIAOSHOU_REQUEST_INTERVAL")
    if raw is None:
        path = Path(os.getenv("MIAOSHOU_SETTINGS_PATH") or DEFAULT_SETTINGS).expanduser()
        if path.is_file():
            try:
                settings = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(settings, dict) and "request_interval" in settings:
                    raw = settings["request_interval"]
            except (OSError, ValueError):
                raw = None
    try:
        interval = float(1.0 if raw is None else raw)
        if not math.isfinite(interval) or interval < 0:
            raise ValueError
        return interval
    except (TypeError, ValueError):
        return 1.0


class Miaoshou:
    def __init__(self, *, app_key=None, app_secret=None, sub_account_id=None, request_interval=None):
        if app_key is None and app_secret is None and sub_account_id is None:
            defaults = load_default_credentials()
            self._key = defaults["app_key"]
            self._secret = defaults["app_secret"]
            self._account = defaults["sub_account_id"]
            self._interval = defaults["request_interval"] if request_interval is None else float(request_interval)
        else:
            key = "" if app_key is None else app_key
            secret = "" if app_secret is None else app_secret
            if not isinstance(key, str) or not isinstance(secret, str):
                raise MiaoshouGlobalError("妙手应用 Key 与密钥应为文本。")
            self._key = key.strip()
            self._secret = secret.strip()
            self._account = "" if sub_account_id is None else str(sub_account_id).strip()
            interval = _default_request_interval() if request_interval is None else request_interval
            try:
                self._interval = float(interval)
                if not math.isfinite(self._interval) or self._interval < 0:
                    raise ValueError
            except (TypeError, ValueError):
                raise MiaoshouGlobalError("妙手请求间隔必须是非负秒数。") from None
        self._lock = threading.Lock()
        self._last_call = 0.0
        self._tree_lock = threading.Lock()
        self._tree = None

    @property
    def configured(self):
        return bool(self._key and self._secret)

    def scope(self):
        return account_scope(self._key, self._account)

    def test_connection(self):
        data = self._call(LIST, {"pageNo": 1, "pageSize": 1, "filter": {"status": "notPublished"}})
        total = data.get("total") if isinstance(data, dict) and isinstance(data.get("total"), int) else None
        return {"ok": True, "total": total}

    def _call(self, path, payload):
        if not self.configured:
            raise MiaoshouGlobalError("缺少妙手配置，请设置 MIAOSHOU_APP_KEY 和 MIAOSHOU_APP_SECRET，或指定旧 ERP 的配置文件。")
        if path not in (LIST, DETAIL, RULES, CATEGORY_TREE, SOURCE, SAVE, SIZE_TEMPLATES, SIZE_TEMPLATE_DETAIL):
            raise ValueError("未知的妙手接口")
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        with self._lock:
            delay = self._last_call + self._interval - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            self._last_call = time.monotonic()
            stamp = str(int(time.time()))
            signed = (self._secret + path + stamp + self._key + body + self._secret).encode("utf-8")
            signature = hmac.new(self._secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
        headers = {"Content-Type": "application/json", "x-timestamp": stamp,
                   "x-sign": signature, "x-app-key": self._key}
        if self._account:
            headers["x-sub-account-id"] = self._account
        conn = http.client.HTTPSConnection(HOST, timeout=30)
        try:
            try:
                conn.request("POST", path, body.encode("utf-8"), headers)
            except ValueError:
                raise MiaoshouGlobalError("妙手请求头无效，请核对应用凭证。") from None
            response = conn.getresponse()
            if response.status in (401, 403, 429) and path != SAVE:
                raise MiaoshouGlobalError(f"妙手接口返回 HTTP {response.status}，请检查应用凭证、权限与调用额度。")
            if response.status >= 500 and path != SAVE:
                raise MiaoshouGlobalError(f"妙手服务暂时不可用（HTTP {response.status}），请稍后重试。")
            raw = response.read()
            if path == SAVE:
                return self._save_response(response.status, raw, signature)
        except (http.client.HTTPException, OSError, ValueError):
            if path == SAVE:
                raise MiaoshouWriteUncertain("回传时与妙手的连接中断，未取得保存回执。") from None
            raise MiaoshouGlobalError("无法连接妙手开放平台，请检查网络与接口配置。") from None
        finally:
            conn.close()
        success = 200 <= response.status < 300
        try:
            data = json.loads(raw)
        except ValueError:
            if success:
                raise MiaoshouError("妙手接口返回的内容无法解析。") from None
            data = None
        if not success or not isinstance(data, dict) or data.get("result") != "success":
            code = data.get("code") if isinstance(data, dict) else None
            message = _global_error(code)
            if message:
                raise MiaoshouGlobalError(message)
            if not success:
                raise MiaoshouError(f"妙手接口返回 HTTP {response.status}。")
            if (path == SOURCE and code == "fail"
                    and data.get("message") == "找不到对应产品，请确认是否已经删除"):
                return {"editCommonCollectBoxDetail": {}}
            raise MiaoshouError("妙手未确认读取成功，请检查应用权限与调用额度。")
        if "data" not in data:
            raise MiaoshouError("妙手读取结果缺少商品数据。")
        return data["data"]

    def _save_response(self, status, raw, signature):
        try:
            envelope = json.loads(raw)
        except (ValueError, UnicodeError):
            envelope = None
        if isinstance(envelope, dict):
            result = envelope.get("result")
            if result in ("fail", "error", "failed") or (400 <= status < 500 and (envelope.get("reason") or envelope.get("message"))):
                parts = (envelope.get(k) for k in ("code", "reason", "message"))
                message = " ".join(dict.fromkeys(str(v) for v in parts if isinstance(v, (str, int)) and v != ""))
                for secret in (self._secret, self._key, signature):
                    if secret:
                        message = message.replace(secret, "＊＊＊")
                message = re.sub(r"https?://[^\s）】<>]+", "[链接]", message)
                message = re.sub(r"(?i)(bearer\s+|(?:token|secret|sign)\s*[=:]\s*)[^\s,，;；]+", r"\1＊＊＊", message)
                global_error = status in (401, 403, 429) or _global_error(envelope.get("code"))
                error = MiaoshouGlobalError if global_error else MiaoshouError
                raise error("妙手拒绝回传：" + (" ".join(message.split())[:600] or "接口未提供错误说明。"))
            if 200 <= status < 300 and result == "success":
                # Unlike the read endpoints, SAVE can confirm success with no data.
                return
        raise MiaoshouWriteUncertain(f"妙手没有返回明确的保存回执（HTTP {status}）。")

    def _prepare_return(self, shop_id, draft_id, before, result, *, approved_attribute_pids=(),
                        price_bases=None, preferred_template=None, template_choice=None, repair_patches=(),
                        context=None, guide_config=None, sale_size_choice=None, saved_sale_plan=None):
        shop_id, draft_id = _id(shop_id, "店铺"), _id(draft_id, "草稿")
        # Only dry runs can supply a per-task snapshot. A real save always
        # re-reads the live draft, rules and template independently.
        if context is None:
            context = {}
        if context.get("identity") != (shop_id, draft_id):
            context.clear()
            context["identity"] = (shop_id, draft_id)
        if "raw_current" not in context:
            self.unpublished(shop_id, draft_id)
            context["raw_current"] = self.detail(shop_id, draft_id)
            context["current"] = context["raw_current"]
        current = context["raw_current"]
        if str(current.get("cid")) != str(before.get("cid")):
            raise ReturnValidationError("妙手草稿类目已变化，请重新生成后再回传。")
        if template_choice is not None and (not isinstance(template_choice, dict)
                or template_choice.get("cid") != _id(current.get("cid"), "类目")):
            raise ReturnValidationError("草稿类目与本次手选尺码模板不一致，请重新生成。")
        if "rules" not in context:
            context["rules"] = self.category_rules(shop_id, current.get("cid"))
        category_rules = context["rules"]
        cid = str(current.get("cid"))
        flag = platform_flag(category_rules)
        guide = guide_info(shop_id, cid, guide_config or binding(cid), current, flag=flag)
        context["guide_snapshot"] = {"flag": flag, "productGuideFileName": guide["draft_name"],
                                     "productGuideFileUrl": guide["draft_url"]}
        if guide["missing"]:
            raise ReturnValidationError(missing_message(cid))
        rules = category_rules.get("productAttributeRules")
        template_unsupported = False
        receipt = {}
        autofilled_size = ""
        split_summary = ""
        try:
            sale_plan = plan_required_sale_size(current, category_rules, sale_size_choice=sale_size_choice)
            if sale_plan.get("status") == "blocked":
                raise ValueError(sale_plan.get("reason") or "妙手必填销售规格为空，请先在妙手补选后再回传。")
            is_split = sale_plan.get("status") == "split"
            if sale_plan.get("status") == "autofill":
                autofilled_size = str((sale_plan.get("option") or {}).get("name") or "")
            elif is_split:
                if (current.get("saleAttributes") != before.get("saleAttributes")
                        or set(current.get("skuMap") or {}) != set(before.get("skuMap") or {})):
                    raise ValueError("妙手商品的销售规格或 SKU 在生成后已修改，请重新生成后再回传。")
                split_summary = " / ".join(
                    str(opt.get("name") or "").strip() for opt in (sale_plan.get("size_options") or [])
                    if isinstance(opt, dict) and str(opt.get("name") or "").strip()
                )
            elif isinstance(saved_sale_plan, dict) and saved_sale_plan.get("status") == "split":
                expected = apply_autofilled_size_to_draft(before, saved_sale_plan)
                if set(current.get("skuMap") or {}) != set(expected.get("skuMap") or {}):
                    raise ValueError("妙手商品的销售规格或 SKU 已变化，请重新生成后再回传。")
            effective_current = apply_autofilled_size_to_draft(current, sale_plan)
            effective_before = apply_autofilled_size_to_draft(before, sale_plan)
            if is_split:
                context["current"] = effective_current
            elif isinstance(saved_sale_plan, dict) and saved_sale_plan.get("status") == "split":
                effective_before = apply_autofilled_size_to_draft(before, saved_sale_plan)
                context["current"] = current
            else:
                context["current"] = current
            chart = result.get("size_chart") or {}
            if not allow_estimated_net_weight() and any(
                    cell.get("basis") == "estimated" and ("g" in cell or cell.get("field") in ("净重", "净重量"))
                    for key in ("rows", "size_rows") for row in chart.get(key) or [] if isinstance(row, dict)
                    for cell in row.get("cells") or [] if isinstance(cell, dict)):
                raise ValueError("当前配置已关闭净重推断，请补充商品实际净重后再回传。")
            chart_rows = coze_size_rows(result)
            selected_template = None
            chart_rules = {**category_rules, **({"saleSizeAutofill": sale_plan} if (autofilled_size or is_split) else {})}
            required = category_rules.get("requiredSizeChart") is True or chart.get("required") is True
            template_required = category_rules.get("requiredSizeTemplate")
            if not isinstance(template_required, bool):
                template_required = None
            native_charts = native_size_charts(result)
            if template_choice is not None:
                keys = ("sizeTemplateId", "sizeTemplateSource")
                if (any(chart.get(k) and str(chart[k]) != template_choice.get(k) for k in keys)
                        or any(str(table.get(k)) != template_choice.get(k) for table in native_charts for k in keys)):
                    raise ValueError("扣子返回的尺码模板与本次手选模板不一致，请重新生成。")
            reuse = chart.get("status") == "沿用妙手已有尺码表" or bool(native_charts)
            bound = current.get("sizeTemplateId") or any(
                table.get("sizeTemplateId") for table in current.get("sizeCharts") or [] if isinstance(table, dict))
            # Categories with requiredSizeTemplate=False and an empty template list do not
            # support structured sizeCharts in Miaoshou (they only require a size image in imgUrls).
            allow_template_skip = (template_choice is None and template_required is False and not bound
                                   and not current.get("sizeCharts") and not native_charts)
            if (template_choice is not None or chart_rows
                    or (required and (template_required or bound or (chart and not reuse) or allow_template_skip))):
                cid = int(_id(current.get("cid"), "类目"))
                template_key = (cid, chart, preferred_template, template_choice)
                if context.get("template_key") != template_key:
                    try:
                        selected = self._size_template(
                            cid, effective_current, chart, preferred_template=preferred_template,
                            template_choice=template_choice)
                    except NoSizeTemplateError as exc:
                        selected = None
                        context["no_template_reason"] = str(exc)
                    context.update(template_key=deepcopy(template_key), template=selected)
                if context["template"] is None:
                    if not allow_template_skip:
                        raise MiaoshouMissingTemplate(context["no_template_reason"], cid, template_required)
                    template_unsupported = True
                    chart_rows = []
                    verified = {"status": "unsupported", "catalogEmpty": True}
                    chart_rules = {**chart_rules, "sizeChartTemplate": verified}
                else:
                    template, definition, columns = context["template"]
                    verified = _selected_template_info(template)
                    selected_template = {**template, "status": "selected", "columns": columns}
                    chart_rules = {**chart_rules, "sizeChartTemplate": selected_template,
                                   "allowEstimatedNetWeight": allow_estimated_net_weight()}
                receipt = {"cid": str(cid), "requiredSizeTemplate": template_required, "sizeChartTemplate": verified}
            chart_error = required_chart_error(result, effective_current, chart_rules)
            if chart_error:
                if selected_template and not native_charts:
                    if (current.get("saleAttributes") != before.get("saleAttributes")
                            or current.get("sizeCharts") != before.get("sizeCharts")
                            or set(current.get("skuMap") or {}) != set(before.get("skuMap") or {})):
                        raise ValueError("生成后类目、销售规格或尺码表发生变化，请重新读取该商品后核对。")
                    raise SizeChartRepairNeeded(chart_error, effective_current, chart_rules)
                raise ValueError(chart_error)
            context["package_estimates"] = {}
            draft_before = effective_before if (is_split or (isinstance(saved_sale_plan, dict) and saved_sale_plan.get("status") == "split")) else before
            draft_current = effective_current if is_split else current
            payload = build_return_draft(shop_id, draft_id, draft_before, draft_current, result,
                                         attribute_rules=rules, approved_attribute_pids=approved_attribute_pids,
                                         price_bases=price_bases, repair_patches=repair_patches,
                                         live_fingerprints=context.setdefault("image_fingerprints", {}),
                                         package_estimates=context["package_estimates"], guide=guide)
            sku_key_map = {}
            if autofilled_size:
                sku_key_map = migrated_sku_key_map(payload, sale_plan)
                payload = apply_autofilled_size_to_draft(payload, sale_plan)
            context["sku_key_map"] = sku_key_map
            if chart_rows:
                size_rows = result["size_chart"].get("size_rows")
                product_level = (not result["size_chart"].get("rows")) or (bool(autofilled_size or is_split) and bool(size_rows))
                payload["sizeCharts"] = mapped_size_chart(
                    size_rows if product_level and size_rows else chart_rows,
                    effective_before, effective_current, template, definition,
                    product_level=product_level)
                trim_patches = [p for p in (repair_patches or ()) if isinstance(p, dict) and p.get("op") == "trim_sale_value"]
                if trim_patches:
                    sync_size_chart_names(payload, effective_current, trim_patches)
            if (category_rules.get("requiredSizeChart") is True and not template_unsupported
                    and not populated_native_chart(payload.get("sizeCharts"), template=selected_template)):
                raise ValueError("妙手要求尺码表，但待发送的草稿缺少完整尺码表，已停止回传。")
            # Clear only the per-variant platform code in the outgoing save request.
            for sku in (payload.get("skuMap") or {}).values():
                sku["itemNum"] = SAVED_PLATFORM_SKU
        except ValueError as exc:
            raise ReturnValidationError(str(exc)) from exc
        except (KeyError, TypeError, AttributeError) as exc:
            raise ReturnValidationError("生成结果或妙手草稿的字段格式不完整，无法组装回传数据。") from exc
        autofill_axis = str(sale_plan.get("axis_name") or "尺码").strip() or "尺码"
        size_note_label = f"补填{autofill_axis}：{autofilled_size}" if autofilled_size else (f"拆分尺码：{split_summary}" if split_summary else "")
        return ({"detailId": int(draft_id), "shopId": int(shop_id), "shopCollectItemInfo": payload},
                receipt, category_rules.get("requiredSizeChart") is True, size_note_label, sku_key_map)

    def prepare_return(self, shop_id, draft_id, before, result, *, approved_attribute_pids=(),
                       price_bases=None, preferred_template=None, template_choice=None, repair_patches=(),
                       sale_size_choice=None, saved_sale_plan=None):
        return self.dry_run_return(shop_id, draft_id, before, result, approved_attribute_pids=approved_attribute_pids,
                                   price_bases=price_bases, preferred_template=preferred_template,
                                   template_choice=template_choice, repair_patches=repair_patches,
                                   sale_size_choice=sale_size_choice, saved_sale_plan=saved_sale_plan)

    def dry_run_return(self, shop_id, draft_id, before, result, *, approved_attribute_pids=(),
                       price_bases=None, preferred_template=None, template_choice=None, repair_patches=(),
                       context=None, guide_config=None, sale_size_choice=None, saved_sale_plan=None):
        """Build the complete outgoing request without dispatching a save.

        Pass the same empty dict across one repair loop to reuse its read-only
        inputs. The mutable payload itself is rebuilt on every attempt.
        """
        if context is None:
            context = {}
        try:
            body, _, _, _, _ = self._prepare_return(
                shop_id, draft_id, before, result, approved_attribute_pids=approved_attribute_pids,
                price_bases=price_bases, preferred_template=preferred_template, template_choice=template_choice,
                repair_patches=repair_patches, context=context, guide_config=guide_config,
                sale_size_choice=sale_size_choice, saved_sale_plan=saved_sale_plan)
        except MiaoshouError as exc:
            exc.repair_draft = context.get("current")
            exc.repair_rules = context.get("rules")
            raise
        return body

    def return_generated(self, shop_id, draft_id, before, result, *, approved_attribute_pids=(),
                         price_bases=None, preferred_template=None, template_receipt=None, template_choice=None,
                         repair_patches=(), guide_config=None, sale_size_choice=None, saved_sale_plan=None):
        # Never reuse a preflight snapshot for a real save.
        current = {}
        body, receipt, chart_required, size_note_label, sku_key_map = self._prepare_return(
            shop_id, draft_id, before, result,
            approved_attribute_pids=approved_attribute_pids,
            price_bases=price_bases, preferred_template=preferred_template, template_choice=template_choice,
            repair_patches=repair_patches, context=current, guide_config=guide_config,
            sale_size_choice=sale_size_choice, saved_sale_plan=saved_sale_plan)
        try:
            draft = validation_draft(body["shopCollectItemInfo"], sku_key_map)
            _, issues = return_gaps(draft, current["rules"], result, package_estimates=current["package_estimates"])
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise ReturnValidationError("无法验证最新商品数据，已停止保存，请重新预检。") from exc
        if issues:
            raise ReturnValidationError("最新草稿未通过校验，请重新预检。" + " ".join(issues[:5]))
        self._call(SAVE, body)
        if template_receipt is not None:
            template_receipt.clear()
            template_receipt.update(receipt)
            if sku_key_map:
                template_receipt["skuKeyMap"] = sku_key_map
        tables = body["shopCollectItemInfo"].get("sizeCharts") or []
        row_count = sum(len(table.get("sizeItems") or []) for table in tables)
        size_note = f"（已自动{size_note_label}）" if size_note_label else ""
        if row_count:
            return f"妙手已确认保存当前商品草稿{size_note}，本次提交尺码表共 {row_count} 行。"
        if receipt.get("sizeChartTemplate", {}).get("status") == "unsupported":
            suffix = "；发布前请确认轮播图包含尺寸图" if chart_required else ""
            return f"妙手已确认保存当前商品草稿{size_note}（该类目在妙手不支持尺码表模板，未写入尺码表{suffix}）。"
        return f"妙手已确认保存当前商品草稿{size_note}。"

    def _records(self):
        page, received, total = 1, 0, None
        seen = set()
        while True:
            data = self._call(LIST, {"pageNo": page, "pageSize": 100, "filter": {"status": "notPublished"}})
            single = isinstance(data, dict) and "collectBoxDetailId" in data
            if single:
                batch = [data]
            elif isinstance(data, list):
                batch = data
            elif isinstance(data, dict):
                keys = [key for key in ("detailList", "list", "records", "items", "collectBoxDetailList") if key in data]
                if len(keys) != 1 or not isinstance(data[keys[0]], list):
                    raise MiaoshouError("妙手采集箱列表结构无法识别。")
                batch = data[keys[0]]
                if data.get("total") is not None:
                    count = data["total"]
                    if type(count) is not int or count < 0 or total not in (None, count):
                        raise MiaoshouError("分页期间商品数量发生变化或总数无效，请刷新。")
                    total = count
            else:
                raise MiaoshouError("妙手采集箱列表结构无法识别。")
            for item in batch:
                if not isinstance(item, dict):
                    raise MiaoshouError("妙手采集箱记录格式异常。")
                draft_id = _id(item.get("collectBoxDetailId"), "草稿")
                shops = item.get("collectBoxDetailShopList")
                if not isinstance(shops, list) or not all(isinstance(s, dict) for s in shops):
                    raise MiaoshouError("妙手采集箱缺少预发布店铺列表。")
                identity = (draft_id, tuple(sorted(_id(s.get("shopId"), "店铺") for s in shops)))
                if identity in seen:
                    raise MiaoshouError("妙手分页重复返回了商品，请刷新后重试。")
                seen.add(identity)
                yield draft_id, shops, item
            received += len(batch)
            if total is not None:
                if received == total:
                    return
                if not batch or received > total:
                    raise MiaoshouError("妙手采集箱分页与总数不一致，请重新刷新。")
            elif not batch:
                return
            page += 1

    def list_products(self):
        products = {}
        for draft_id, shops, item in self._records():
            for shop in shops:
                shop_id = _id(shop.get("shopId"), "店铺")
                products[shop_id, draft_id] = {
                    "shop_id": shop_id, "draft_id": draft_id,
                    "shop_name": shop.get("shopName") or f"店铺 {shop_id}",
                    "title": item.get("title") or f"草稿 {draft_id}",
                    "image_url": item.get("thumbnail") or "",
                }
        return list(products.values())

    def detail(self, shop_id, draft_id):
        shop_id, draft_id = _id(shop_id, "店铺"), _id(draft_id, "草稿")
        data = self._call(DETAIL, {"detailId": int(draft_id), "shopId": int(shop_id)})
        draft = data.get("shopCollectItemInfo") if isinstance(data, dict) else None
        if (not isinstance(draft, dict) or str(draft.get("detailId")) != draft_id
                or str(draft.get("shopId")) != shop_id):
            raise MiaoshouError("妙手返回的草稿与所选店铺或商品 ID 不一致。")
        claimed = data.get("claimToShopIds")
        mode = data.get("editModel", draft.get("editModel"))
        if not isinstance(claimed, list) or shop_id not in {str(x) for x in claimed} or mode != "shop":
            raise MiaoshouError("请确认草稿已认领到所选店铺，并使用店铺编辑模式。")
        return {**draft, "detailId": draft_id, "shopId": shop_id, "editModel": mode}

    def unpublished(self, shop_id, draft_id):
        """Recheck eligibility immediately before generation or a write-only retry."""
        shop_id, draft_id = _id(shop_id, "店铺"), _id(draft_id, "草稿")
        listing = next((row for identity, shops, row in self._records()
                        if identity == draft_id and any(str(s["shopId"]) == shop_id for s in shops)), None)
        if listing is None:
            raise MiaoshouError("该商品已不在此店铺的未发布草稿中，请刷新商品列表。")
        return listing

    def category_rules(self, shop_id, cid):
        rules = self._call(RULES, {"cid": int(_id(cid, "类目")), "shopIds": [int(_id(shop_id, "店铺"))]})
        if not isinstance(rules, dict):
            raise MiaoshouError("妙手类目规则格式异常。")
        return rules

    def category_tree(self):
        # Reuse this account's tree across prompts, but retry a failed fetch.
        with self._tree_lock:
            if self._tree is None:
                data = self._call(CATEGORY_TREE, {})
                tree = data.get("cateTree") if isinstance(data, dict) else None
                if not isinstance(tree, dict):
                    raise MiaoshouError("妙手类目树格式异常。")
                self._tree = tree or None
            return self._tree or {}

    def size_templates(self, cid):
        return self._call(SIZE_TEMPLATES, {"cid": int(_id(cid, "类目")), "isRsync": 0})

    def _size_template(self, cid, draft, report, *, preferred_template=None, template_choice=None):
        catalog = self.size_templates(cid)

        def load(template):
            return self._call(SIZE_TEMPLATE_DETAIL, {
                "cid": int(cid), "sizeTemplateId": int(template["sizeTemplateId"]),
                "sizeTemplateSource": template["sizeTemplateSource"]})

        return resolve_size_template(catalog, draft, report, load, preferred_template=preferred_template,
                                     template_choice=template_choice)

    def _workflow_size_template(self, cid, draft, *, preferred_template=None, required_template=None,
                                template_choice=None):
        """Send the active columns to Coze without the template's sample measurements."""
        try:
            template, _, columns = self._size_template(cid, draft, {}, preferred_template=preferred_template,
                                                       template_choice=template_choice)
            return {**_selected_template_info(template), "selectedColumnsOnly": True, "columns": columns}
        except AmbiguousSizeTemplateError as exc:
            return {"status": "unavailable", "reason": str(exc), "choices": exc.choices}
        except NoSizeTemplateError as exc:
            if (template_choice is None and required_template is False
                    and not draft.get("sizeTemplateId") and not draft.get("sizeCharts")):
                return {"status": "unsupported", "catalogEmpty": True,
                        "reason": "该类目在妙手不支持尺码表模板，回传将跳过尺码表；发布前请确认轮播图包含尺寸图。"}
            return {"status": "unavailable", "reason": str(exc), "catalogEmpty": True}
        except IncompatibleSizeTemplateError as exc:
            info = {"status": "unavailable", "reason": str(exc), "incompatible": True}
            if exc.recommended_columns:
                info["recommendedColumns"] = exc.recommended_columns
            if exc.compatible_columns:
                info["compatibleColumns"] = exc.compatible_columns
            if exc.incompatible_columns:
                info["incompatibleColumns"] = exc.incompatible_columns
            if exc.existing_templates:
                info["existingTemplates"] = exc.existing_templates
            return info
        except (ValueError, MiaoshouError) as exc:
            # Missing template metadata still allows the workflow to find and report product evidence.
            return {"status": "unavailable", "reason": str(exc)}
        except (AttributeError, TypeError, KeyError):
            return {"status": "unavailable", "reason": "妙手尺码模板格式异常。"}

    def generation_rules(self, shop_id, detail, *, preferred_template=None, template_choice=None, sale_size_choice=None):
        """Check category requirements without fetching the source product or starting generation."""
        shop_id = _id(shop_id, "店铺")
        if str(detail.get("shopId")) != shop_id:
            raise MiaoshouError("商品与所选店铺不一致，请重新读取草稿。")
        cid = _id(detail.get("cid"), "类目")
        rules = self.category_rules(shop_id, cid)
        context_rules = {k: rules[k] for k in ("requiredSizeChart", "requiredSizeTemplate") if k in rules}
        if any(type(value) is not bool for value in context_rules.values()):
            raise MiaoshouError("妙手类目规则中的尺码表或模板必填标志格式异常，请重新检查后再生成。")
        sale_plan = plan_required_sale_size(detail, rules, sale_size_choice=sale_size_choice)
        if sale_plan.get("status") in ("autofill", "split", "blocked"):
            context_rules["saleSizeAutofill"] = sale_plan
        template_detail = apply_autofilled_size_to_draft(detail, sale_plan) if sale_plan.get("status") == "split" else detail
        if (context_rules.get("requiredSizeChart") or context_rules.get("requiredSizeTemplate")
                or detail.get("sizeTemplateId") or detail.get("sizeCharts") or template_choice is not None):
            template = self._workflow_size_template(
                cid, template_detail, preferred_template=preferred_template, template_choice=template_choice,
                required_template=context_rules.get("requiredSizeTemplate"))
            if template_choice is not None and template["status"] == "selected":
                template["_userSelected"] = True
            context_rules["sizeChartTemplate"] = template
            context_rules["allowEstimatedNetWeight"] = allow_estimated_net_weight()
        if isinstance(rules.get("productAttributeRules"), list):
            context_rules["productAttributeRules"] = attribute_generation_rules(rules["productAttributeRules"])
        return context_rules

    def workflow_input(self, shop_id, draft_id, detail, *, preferred_template=None, prepared_rules=None, sale_size_choice=None):
        shop_id, draft_id = _id(shop_id, "店铺"), _id(draft_id, "草稿")
        if str(detail.get("shopId")) != shop_id or str(detail.get("detailId")) != draft_id:
            raise MiaoshouError("工作流输入与所选店铺草稿不一致。")
        listing = self.unpublished(shop_id, draft_id)
        _id(detail.get("cid"), "类目")
        common_id = listing.get("commonCollectBoxDetailId")
        linked = detail.get("commonCollectBoxDetailId")
        if linked not in (None, "", 0, "0") and str(linked) != str(common_id):
            raise MiaoshouError("妙手列表和草稿返回的来源商品 ID 不一致，请重新读取。")
        source = {}
        if common_id not in (None, "", 0, "0"):
            common_id = _id(common_id, "公用采集箱")
            data = self._call(SOURCE, {"commonCollectBoxDetailId": int(common_id)})
            source = data.get("editCommonCollectBoxDetail") if isinstance(data, dict) else None
            if not isinstance(source, dict) or (source and str(source.get("commonCollectBoxDetailId")) != common_id):
                raise MiaoshouError("关联来源商品 ID 与所选草稿不一致。")
            if source:
                source = {**source, "commonCollectBoxDetailId": common_id}
        context_rules = (prepared_rules if prepared_rules is not None else
                         self.generation_rules(shop_id, detail, preferred_template=preferred_template,
                                               sale_size_choice=sale_size_choice))
        sale_plan = context_rules.get("saleSizeAutofill") or {}
        raw_sku_map = _sku_mapping(detail, source)
        if sale_plan.get("status") == "split":
            coze_detail = apply_autofilled_size_to_draft(detail, sale_plan)
            source = inject_sale_size_notes(source, sale_plan)
            key_map = sale_plan.get("sku_key_map") or {}
            sku_map = {key_map.get(k, k): v for k, v in raw_sku_map.items()}
        elif sale_plan.get("status") == "autofill":
            coze_detail = inject_autofilled_size_axis(detail, sale_plan)
            sku_map = raw_sku_map
        else:
            coze_detail = detail
            sku_map = raw_sku_map
        categories = source.get("cateList")
        category = detail.get("category") or detail.get("categoryName") or ""
        if not category and isinstance(categories, list) and categories and isinstance(categories[-1], str):
            category = categories[-1]
        return {
            "detail": coze_detail, "source": source, "common_id": common_id or None,
            "sku_mapping": sku_map,
            "rules": context_rules,
            "category": category, "image_mode": "edit", "image_limit": 5,
        }
