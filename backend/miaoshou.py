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
from pathlib import Path

from .attributes import generation_rules
from .draft_return import build_return_draft, inventory_consent_for
from .results import native_size_charts, populated_native_chart, required_chart_error
from .size_chart_return import coze_size_rows, mapped_size_chart
from .size_templates import resolve_size_template
from .sku_return import SAVED_PLATFORM_SKU

HOST = "openapi-erp.91miaoshou.com"
TEMU = "/open/v1/product/collect_box/pddkj/collect_box/"
LIST = TEMU + "search_collect_box_detail_list"
DETAIL = TEMU + "get_shop_collect_item_info"
SAVE = TEMU + "save_shop_collect_item_info"
RULES = TEMU + "get_category_attribute_rules"
SIZE_TEMPLATES = TEMU + "get_size_template_list"
SIZE_TEMPLATE_DETAIL = TEMU + "get_size_charts_by_size_template_id"
SOURCE = "/open/v1/product/common_collect_box/common_collect_box/get_common_collect_box_detail"
DEFAULT_SETTINGS = Path(__file__).resolve().parents[2] / "自用 ERP" / "data" / "settings.json"


class MiaoshouError(RuntimeError):
    """Message suitable for display in the workbench."""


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


class Miaoshou:
    def __init__(self):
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
                    raise MiaoshouError("无法读取妙手配置，请检查 MIAOSHOU_SETTINGS_PATH。") from None
        key = os.getenv("MIAOSHOU_APP_KEY") or settings.get("miaoshou_app_key") or ""
        secret = os.getenv("MIAOSHOU_APP_SECRET") or settings.get("miaoshou_app_secret") or ""
        if not isinstance(key, str) or not isinstance(secret, str):
            raise MiaoshouError("妙手应用 Key 与密钥应为文本。")
        self._key, self._secret = key.strip(), secret.strip()
        self._account = str(os.getenv("MIAOSHOU_SUB_ACCOUNT_ID", settings.get("miaoshou_sub_account_id") or "")).strip()
        try:
            self._interval = float(os.getenv("MIAOSHOU_REQUEST_INTERVAL", settings.get("request_interval", 1.0)))
            if not math.isfinite(self._interval) or self._interval < 0:
                raise ValueError
        except (TypeError, ValueError):
            raise MiaoshouError("妙手请求间隔必须是非负秒数。") from None
        self._lock = threading.Lock()
        self._last_call = 0.0

    @property
    def configured(self):
        return bool(self._key and self._secret)

    def scope(self):
        account = json.dumps([self._key, self._account], ensure_ascii=False)
        return hashlib.sha256(account.encode("utf-8")).hexdigest()

    def _call(self, path, payload):
        if not self.configured:
            raise MiaoshouError("缺少妙手配置，请设置 MIAOSHOU_APP_KEY 和 MIAOSHOU_APP_SECRET，或指定旧 ERP 的配置文件。")
        if path not in (LIST, DETAIL, RULES, SOURCE, SAVE, SIZE_TEMPLATES, SIZE_TEMPLATE_DETAIL):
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
            conn.request("POST", path, body.encode("utf-8"), headers)
            response = conn.getresponse()
            if not 200 <= response.status < 300 and path != SAVE:
                raise MiaoshouError(f"妙手接口返回 HTTP {response.status}。")
            raw = response.read()
            if path == SAVE:
                return self._save_response(response.status, raw, signature)
            data = json.loads(raw)
        except (http.client.HTTPException, OSError):
            if path == SAVE:
                raise MiaoshouWriteUncertain("回传时与妙手的连接中断，未取得保存回执。") from None
            raise MiaoshouError("无法连接妙手开放平台，请检查网络与接口配置。") from None
        except (UnicodeError, ValueError):
            raise MiaoshouError("妙手接口返回的内容无法解析。") from None
        finally:
            conn.close()
        if not isinstance(data, dict) or data.get("result") != "success":
            code = data.get("code") if isinstance(data, dict) else None
            if (path == SOURCE and code == "fail"
                    and data.get("message") == "找不到对应产品，请确认是否已经删除"):
                return {"editCommonCollectBoxDetail": {}}
            messages = {"ipNotInWhitelist": "请核对妙手应用的 IP 白名单。",
                        "appNoPermission": "当前应用缺少该妙手接口权限。",
                        "signInvalid": "请核对妙手应用 Key 与密钥。",
                        "signExpired": "请核对运行服务的系统时间。",
                        "appNotFound": "妙手应用 Key 无效。"}
            message = messages.get(code) if isinstance(code, str) else None
            raise MiaoshouError(message or "妙手未确认读取成功，请检查应用权限与调用额度。")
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
                raise MiaoshouError("妙手拒绝回传：" + (" ".join(message.split())[:600] or "接口未提供错误说明。"))
            if 200 <= status < 300 and result == "success":
                # Unlike the read endpoints, SAVE can confirm success with no data.
                return
        raise MiaoshouWriteUncertain(f"妙手没有返回明确的保存回执（HTTP {status}）。")

    def prepare_return(self, shop_id, draft_id, before, result, *, inventory_consent=None, approved_attribute_pids=(),
                       price_bases=None, preferred_template=None):
        shop_id, draft_id = _id(shop_id, "店铺"), _id(draft_id, "草稿")
        self.unpublished(shop_id, draft_id)
        current = self.detail(shop_id, draft_id)
        expected = inventory_consent_for(current)
        if expected != inventory_consent_for(before):
            raise MiaoshouError("该商品的 SKU 或库存已变化，请重新生成后再确认回传。")
        if expected is not None and inventory_consent != expected:
            raise MiaoshouError("妙手保存接口会清空这件商品的草稿库存，请先确认本次库存影响。")
        category_rules = self.category_rules(shop_id, current.get("cid"))
        rules = category_rules.get("productAttributeRules")
        try:
            chart = result.get("size_chart") or {}
            if not allow_estimated_net_weight() and any(
                    cell.get("basis") == "estimated" and ("g" in cell or cell.get("field") in ("净重", "净重量"))
                    for key in ("rows", "size_rows") for row in chart.get(key) or [] if isinstance(row, dict)
                    for cell in row.get("cells") or [] if isinstance(cell, dict)):
                raise ValueError("当前配置已关闭净重推断，请补充商品实际净重后再回传。")
            chart_rows = coze_size_rows(result)
            selected_template = None
            chart_rules = category_rules
            required = category_rules.get("requiredSizeChart") is True or chart.get("required") is True
            reuse = chart.get("status") == "沿用妙手已有尺码表" or native_size_charts(result)
            bound = current.get("sizeTemplateId") or any(
                table.get("sizeTemplateId") for table in current.get("sizeCharts") or [] if isinstance(table, dict))
            if chart_rows or (required and (category_rules.get("requiredSizeTemplate") or bound or chart and not reuse)):
                cid = int(_id(current.get("cid"), "类目"))
                template, definition, columns = self._size_template(
                    cid, current, chart, preferred_template=preferred_template)
                selected_template = {**template, "status": "selected", "columns": columns}
                chart_rules = {**category_rules, "sizeChartTemplate": selected_template,
                               "allowEstimatedNetWeight": allow_estimated_net_weight()}
            chart_error = required_chart_error(result, current, chart_rules)
            if chart_error:
                if selected_template and not native_size_charts(result):
                    if (str(current.get("cid")) != str(before.get("cid"))
                            or current.get("saleAttributes") != before.get("saleAttributes")
                            or current.get("sizeCharts") != before.get("sizeCharts")
                            or set(current.get("skuMap") or {}) != set(before.get("skuMap") or {})):
                        raise ValueError("生成后类目、销售规格或尺码表发生变化，请重新读取该商品后核对。")
                    raise SizeChartRepairNeeded(chart_error, current, chart_rules)
                raise ValueError(chart_error)
            payload = build_return_draft(shop_id, draft_id, before, current, result,
                                         attribute_rules=rules, approved_attribute_pids=approved_attribute_pids,
                                         price_bases=price_bases)
            if chart_rows:
                payload["sizeCharts"] = mapped_size_chart(
                    chart_rows, before, current, template, definition,
                    product_level=not result["size_chart"].get("rows"))
            if (category_rules.get("requiredSizeChart") is True
                    and not populated_native_chart(payload.get("sizeCharts"), template=selected_template)):
                raise ValueError("妙手要求尺码表，但待发送的草稿缺少完整尺码表，已停止回传。")
            # Clear only the per-variant platform code in the outgoing save request.
            for sku in (payload.get("skuMap") or {}).values():
                sku["itemNum"] = SAVED_PLATFORM_SKU
        except ValueError as exc:
            raise MiaoshouError(str(exc)) from exc
        except (KeyError, TypeError, AttributeError) as exc:
            raise MiaoshouError("生成结果或妙手草稿的字段格式不完整，无法组装回传数据。") from exc
        return {"detailId": int(draft_id), "shopId": int(shop_id), "shopCollectItemInfo": payload}

    def return_generated(self, shop_id, draft_id, before, result, *, inventory_consent=None, approved_attribute_pids=(),
                         price_bases=None, preferred_template=None):
        body = self.prepare_return(shop_id, draft_id, before, result,
                                   inventory_consent=inventory_consent, approved_attribute_pids=approved_attribute_pids,
                                   price_bases=price_bases, preferred_template=preferred_template)
        self._call(SAVE, body)
        tables = body["shopCollectItemInfo"].get("sizeCharts") or []
        row_count = sum(len(table.get("sizeItems") or []) for table in tables)
        if row_count:
            return f"妙手已确认保存当前商品草稿，本次提交尺码表共 {row_count} 行。"
        return "妙手已确认保存当前商品草稿。"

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

    def _size_template(self, cid, draft, report, *, preferred_template=None):
        catalog = self._call(SIZE_TEMPLATES, {"cid": int(cid), "isRsync": 0})

        def load(template):
            return self._call(SIZE_TEMPLATE_DETAIL, {
                "cid": int(cid), "sizeTemplateId": int(template["sizeTemplateId"]),
                "sizeTemplateSource": template["sizeTemplateSource"]})

        return resolve_size_template(catalog, draft, report, load, preferred_template=preferred_template)

    def _workflow_size_template(self, cid, draft, *, preferred_template=None):
        """Send the active columns to Coze without the template's sample measurements."""
        try:
            template, _, columns = self._size_template(cid, draft, {}, preferred_template=preferred_template)
            return {"status": "selected", "sizeTemplateId": str(template["sizeTemplateId"]),
                    "sizeTemplateSource": template["sizeTemplateSource"], "name": template.get("name", ""),
                    "selectedColumnsOnly": True, "columns": columns}
        except (ValueError, MiaoshouError) as exc:
            # Missing template metadata still allows the workflow to find and report product evidence.
            return {"status": "unavailable", "reason": str(exc)}
        except (AttributeError, TypeError, KeyError):
            return {"status": "unavailable", "reason": "妙手尺码模板格式异常。"}

    def workflow_input(self, shop_id, draft_id, detail, *, preferred_template=None):
        shop_id, draft_id = _id(shop_id, "店铺"), _id(draft_id, "草稿")
        if str(detail.get("shopId")) != shop_id or str(detail.get("detailId")) != draft_id:
            raise MiaoshouError("工作流输入与所选店铺草稿不一致。")
        listing = self.unpublished(shop_id, draft_id)
        cid = _id(detail.get("cid"), "类目")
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
        rules = self.category_rules(shop_id, cid)
        categories = source.get("cateList")
        category = detail.get("category") or detail.get("categoryName") or ""
        if not category and isinstance(categories, list) and categories and isinstance(categories[-1], str):
            category = categories[-1]
        context_rules = {k: rules[k] for k in ("requiredSizeChart", "requiredSizeTemplate") if k in rules}
        if (context_rules.get("requiredSizeChart") or context_rules.get("requiredSizeTemplate")
                or detail.get("sizeTemplateId") or detail.get("sizeCharts")):
            context_rules["sizeChartTemplate"] = self._workflow_size_template(cid, detail, preferred_template=preferred_template)
            context_rules["allowEstimatedNetWeight"] = allow_estimated_net_weight()
        if isinstance(rules.get("productAttributeRules"), list):
            context_rules["productAttributeRules"] = generation_rules(rules["productAttributeRules"])
        return {
            "detail": detail, "source": source, "common_id": common_id or None,
            "sku_mapping": _sku_mapping(detail, source),
            "rules": context_rules,
            "category": category, "image_mode": "edit", "image_limit": 5,
        }
