"""Present workflow suggestions and verify explicitly acknowledged writes."""

import json
import re
from decimal import Decimal, InvalidOperation
from unicodedata import normalize
from urllib.parse import urlparse

from .coze import WRITEBACK_STATUSES


TITLE_FIELDS = (
    ("zh_title", "中文标题", ["title"]),
    ("en_title", "英文标题", ["multiLanguageTitleMap", "en"]),
)
SKU_FIELDS = {
    "length": "包装长度（cm）", "width": "包装宽度（cm）", "height": "包装高度（cm）",
    "weight": "包装重量（g）", "netWeight": "净重（g）",
}
PACKAGING_FIELDS = {"length": "长度", "width": "宽度", "height": "高度", "weight": "毛重"}


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _text(value):
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _at(detail, path):
    for key in path:
        detail = _mapping(detail).get(key)
    return detail


def _url(value):
    if isinstance(value, str):
        try:
            parsed = urlparse(value)
            if (parsed.scheme in ("https", "http") and parsed.hostname and parsed.username is None
                    and (parsed.port is None or parsed.port > 0) and "\\" not in value
                    and not any(char.isspace() or ord(char) < 32 for char in value)):
                return value
        except ValueError:
            pass
    return ""


def _sku_names(result):
    names = {}
    for sku in _list(result.get("skus")):
        sku = _mapping(sku)
        if sku.get("id"):
            key = _text(sku["id"])
            names[key] = " / ".join(
                _text(v["value"]) for v in _list(sku.get("variants")) if isinstance(v, dict) and v.get("value")
            ) or key
    return names


ERASE_FAILED = "去字未通过"
MAIN_IMAGE_COUNT = 5


def _original_url(value):
    if isinstance(value, dict):
        value = value.get("imgUrl")
    if isinstance(value, str) and value.startswith("//"):
        value = "https:" + value
    return _url(value)


def image_selection(task):
    """Select a usable edit for both the gallery and draft writeback."""
    report = _mapping(task.get("image_report"))
    original = _original_url(task.get("source_url")) or _original_url(report.get("source_image"))
    if (ERASE_FAILED in (task.get("review_status"), report.get("review_status"))
            or _mapping(report.get("verification")).get("status") == "failed"):
        return original, "", ERASE_FAILED
    candidate = _url(report.get("candidate_image")) or _url(task.get("candidate_image"))
    return original, candidate, _text(task.get("review_status") or report.get("review_status"))


def _image_previews(result, sku_names):
    grouped = {}
    task_urls = set()
    represented_skus = set()

    def add(original, candidate, role, sku, status="", failure=None):
        if not original and not candidate and failure is None:
            return
        if candidate == original:
            candidate = ""
        tags = grouped.setdefault((original, candidate), {"original": original, "candidate": candidate,
                                                          "role": [], "sku": [], "status": []})
        if failure is not None:
            tags["erase_failure"] = failure
        for key, value in (("role", role), ("sku", sku), ("status", status)):
            if value and value not in tags[key]:
                tags[key].append(value)

    for task in _list(result.get("image_tasks")):
        task = _mapping(task)
        report = _mapping(task.get("image_report"))
        original, candidate, status = image_selection(task)
        failure = None
        if status == ERASE_FAILED:
            verification = _mapping(report.get("verification"))
            failure = {"image": _url(report.get("failed_candidate")), "reason": _text(verification.get("reason")),
                       "remaining_text": _text(verification.get("remaining_text"))}
        sku = _text(task.get("sku"))
        add(original, candidate, _text(task.get("role")), sku_names.get(sku, sku), status, failure)
        if original:
            task_urls.add(original)
            represented_skus.add((original, sku))

    for item in _list(result.get("skus")):
        item = _mapping(item)
        url, sku = _original_url(item.get("imgUrl")), _text(item.get("id"))
        if url and (url, sku) not in represented_skus:
            add(url, "", "SKU图", sku_names.get(sku, sku))
    for module in _list(_at(result, ("source_materials", "draft", "goodsLayerDecorationReqs"))):
        if _mapping(module).get("type") == "image":
            url = _original_url(_at(module, ("content", "imgUrl")))
            if url and url not in task_urls:
                add(url, "", "详情图", "")
    return [
        {**image, **{key: "、".join(image[key]) for key in ("role", "sku", "status")}}
        for image in grouped.values()
    ]


def _draft_image_sources(draft):
    for url in _list(draft.get("imgUrls")):
        yield url, "主图", ""
    for attr in _list(draft.get("saleAttributes")):
        for value in _list(_mapping(attr).get("values")):
            for url in _list(_mapping(value).get("imgUrls")):
                yield url, "款式图", _text(value.get("name"))
    for sku, item in _mapping(draft.get("skuMap")).items():
        yield _mapping(item).get("imgUrl"), "SKU图", _text(sku)
    for module in _list(draft.get("goodsLayerDecorationReqs")):
        if _mapping(module).get("type") == "image":
            yield _at(module, ("content", "imgUrl")), "详情图", ""


def result_image_gallery(result, before, *, previews=None):
    """Select the same five main images for the gallery and the Miaoshou draft."""
    if "image_plan" in result:
        from .image_pipeline import selected_gallery
        try:
            return selected_gallery(result["image_plan"])
        except ValueError:
            # A broken smart plan must never fall back to unreviewed originals.
            return []
    if previews is None:
        previews = _image_previews(result, _sku_names(result))
    selected = []
    used = set()
    originals = {}
    failed_sources = set()
    rejected = {image["erase_failure"]["image"] for image in previews if image.get("erase_failure")}

    def add(url, original, kind, role, sku, status):
        selected.append({"url": url, "original": original, "kind": kind, "role": role, "sku": sku,
                         "status": status, "label": " · ".join(filter(None, (role, kind)))})
        used.add(url)
        if original:
            used.add(original)

    # Prefer draft main pictures for supplements even if an older workflow omitted their image tasks.
    for draft in (_mapping(before), _mapping(_at(result, ("source_materials", "draft")))):
        for source, role, sku in _draft_image_sources(draft):
            original = _original_url(source)
            if original:
                originals.setdefault(original, (role, sku, ""))
    for image in previews:
        original, candidate = image["original"], image["candidate"]
        if original:
            originals.setdefault(original, (image["role"], image["sku"], image["status"]))
        if image.get("erase_failure"):
            failed_sources.add(original)
        elif candidate and candidate not in rejected and candidate not in used and (not original or original not in used):
            add(candidate, original, "候选图", image["role"], image["sku"], image["status"])
            if len(selected) == MAIN_IMAGE_COUNT:
                return selected
        elif candidate and candidate in used and original:
            # A repeated edit can identify another copy of its source.
            used.add(original)
    # Recover the original, never the rejected edit, as the last available supplement.
    for original in sorted(originals, key=failed_sources.__contains__):
        if original in used or original in rejected:
            continue
        role, sku, status = originals[original]
        add(original, original, "补充原图", role, sku, ERASE_FAILED if original in failed_sources else status)
        if len(selected) == MAIN_IMAGE_COUNT:
            break
    return selected


def native_size_charts(result):
    for change in _list(_at(result, ("writeback", "changes"))):
        change = _mapping(change)
        charts = _list(change.get("value"))
        if change.get("path") == ["sizeCharts"] and charts and all(isinstance(c, dict) for c in charts):
            return charts
    return []


def populated_native_chart(charts, *, template=None):
    """Miaoshou can return an empty template shell before the first size row is filled."""
    tables = _list(charts)
    template_cols = [col for col in _list(_mapping(template).get("columns"))
                     if isinstance(col, dict) and col.get("id")]
    required_ids = {str(col["id"]) for col in template_cols if col.get("necessary")}
    for chart in tables:
        chart = _mapping(chart)
        if template and any(chart.get(key) and str(chart[key]) != str(template[key])
                            for key in ("sizeTemplateId", "sizeTemplateSource") if key in template):
            return False
        rows = _list(chart.get("sizeItems"))
        if not rows:
            return False
        for row in rows:
            values = _list(_mapping(row).get("elementValueList"))
            if not isinstance(_mapping(row).get("sizeName"), str) or not row["sizeName"].strip() or not values:
                return False
            if required_ids:
                filled = {str(cell["elementId"]) for cell in values if isinstance(cell, dict)
                          and cell.get("elementId") and positive_number(cell.get("elementValue")) is not None}
                if not required_ids.issubset(filled):
                    return False
                continue
            for cell in values:
                value = _mapping(cell).get("elementValue")
                if not (_mapping(cell).get("elementId") and type(value) in (str, int, float) and str(value).strip()):
                    return False
    return bool(tables)


def valid_size_cell(cell):
    if not isinstance(cell, dict) or not isinstance(cell.get("field"), str) or not cell["field"].strip():
        return False
    # Reports store lengths in millimetres and net weight in grams, independent of template units.
    field = normalize("NFKC", cell["field"]).strip().lower()
    is_weight = field in ("净重", "净重量", "产品净重", "商品净重", "net weight", "netweight")
    unit, other = ("g", "mm") if is_weight else ("mm", "g")
    return cell.get(other) is None and positive_number(cell.get(unit)) is not None


def required_chart_error(result, before, rules=None):
    rules = _mapping(rules)
    chart = _mapping(_mapping(result).get("size_chart"))
    if rules.get("requiredSizeChart") is not True and chart.get("required") is not True:
        return ""
    snapshot = _mapping(rules.get("sizeChartTemplate"))
    selected = snapshot if snapshot.get("status") == "selected" else None
    native = native_size_charts(result)
    if (rules.get("requiredSizeTemplate") is False and snapshot.get("status") == "unsupported"
            and not native and not _mapping(before).get("sizeCharts") and not _mapping(before).get("sizeTemplateId")):
        return ""
    if "generation_complete" in chart and chart["generation_complete"] is not True:
        issues = [item for item in _list(chart.get("issues")) if isinstance(item, str) and item.strip()]
        if issues:
            return "必填尺码表尚未补齐。" + "；".join(issues[:3])
        return "扣子返回的必填尺码表尚未生成完整，请重新生成。"
    if native:
        return "" if populated_native_chart(native, template=selected) else "扣子拟回传的妙手尺码表缺少尺码行或模板必填值，请重新生成。"
    if chart.get("status") == "沿用妙手已有尺码表":
        if selected and not result.get("writeback"):
            # A filled row is not proof that every sale size is present. This
            # check uses only the draft, even when the active template has gaps.
            from .chart_repair import repair_required_chart
            checked = repair_required_chart(result, _mapping(before), rules)
            if checked is not result:
                issues = checked["size_chart"].get("issues") or []
                return issues[0] if issues else "妙手原尺码表有可从 SKU 资料补齐的必填项。"
        if populated_native_chart(_mapping(before).get("sizeCharts"), template=selected):
            return ""
        return "扣子标记沿用原表，但草稿尺码行或模板必填值不完整，请重新生成。"
    if rules.get("requiredSizeTemplate") is True and snapshot.get("status") == "unavailable":
        reason = snapshot.get("reason") or "未取得该类目的可用模板"
        return f"妙手要求尺码模板，本次未能核对模板必填列。{str(reason).rstrip('。')}。请确认模板后重新执行。"
    # Legacy completed results predate generation_complete. A partial preview is not a completed chart.
    if chart.get("generation_complete") is not True and chart.get("ready_for_writeback") is False:
        return "扣子只返回了待复核的尺码表，请重新生成必填尺码表。"
    if selected:
        # Reuse the save mapper with the draft and template columns captured for this generation.
        from .size_chart_return import mapped_size_items
        if any(chart.get(key) and str(chart[key]) != str(selected.get(key))
               for key in ("sizeTemplateId", "sizeTemplateSource")):
            return "扣子返回的尺码模板与本次妙手所选模板不一致，请重新执行。"
        rows = chart.get("rows")
        size_rows = chart.get("size_rows")
        autofill_active = _mapping(rules.get("saleSizeAutofill")).get("status") in ("autofill", "split")
        product_level = (not rows) or (autofill_active and bool(size_rows))
        try:
            mapped_size_items(size_rows if product_level and size_rows else rows, _mapping(before), selected,
                              selected["columns"], product_level=product_level)
        except ValueError as exc:
            return str(exc)
        except (AttributeError, KeyError, TypeError):
            return "尺码表或模板字段格式不完整，无法核对必填列，请重新执行。"
        return ""
    product_rows = _list(chart.get("size_rows"))
    rows = product_rows or _list(chart.get("rows"))
    label = "size" if product_rows else "sku"
    if rows and all(_mapping(row).get(label) and _list(row.get("cells")) and
                    all(valid_size_cell(cell) for cell in row["cells"]) for row in rows):
        return ""
    return "妙手要求填写尺码表，扣子未返回完整的尺码行和测量值，请重新生成。"


def _size_reference_images(result, main_images):
    main_urls = {url for entry in _list(main_images) for url in (entry.get("url"), entry.get("original")) if url}
    urls = []
    seen = set()

    def add(value):
        url = _original_url(value)
        if url and url not in seen:
            seen.add(url)
            urls.append({"url": url, "in_main_images": url in main_urls})

    for task in _list(_mapping(result).get("image_tasks")):
        task = _mapping(task)
        report = _mapping(task.get("image_report"))
        if report.get("kind") == "size_chart":
            add(task.get("source_url") or report.get("source_image"))
    for obs in _list(_at(result, ("size_chart", "observations"))):
        obs = _mapping(obs)
        if obs.get("source") == "image":
            add(obs.get("url"))
    return urls


def generation_preview(result, before):
    """Build display fields from a Coze output, without implying a remote write."""
    from .image_pipeline import reviewable_plan
    sku_names = _sku_names(result)
    generated = _mapping(result.get("titles"))
    titles = [
        {"label": label, "before": _at(before, path), "after": generated[key]}
        for key, label, path in TITLE_FIELDS if isinstance(generated.get(key), str) and generated[key]
    ]
    reviews = []
    for item in _list(result.get("review_questions")) + _list(result.get("conflicts")):
        if isinstance(item, dict):
            item = item.get("message") or item.get("reason") or item.get("description") or _text(item)
        # The product flow queues raw picture tasks before the separate image pass.
        # Its old counters are no longer work for the operator. Keep other conflicts.
        if ("image_plan" in result and isinstance(item, str) and re.fullmatch(
                r"(?:图片待逐张质检，共\s*\d+\s*项|本次最多审核\s*\d+\s*张，余下\s*\d+\s*项图片保留待办"
                r"|有\s*\d+\s*项图片需人工复核，详情见对应图片的\s*image_report)[。.]?", item.strip())):
            continue
        if isinstance(item, str) and item.strip() and item not in reviews:
            reviews.append(item)

    chart = _mapping(result.get("size_chart"))
    chart_rows = _list(chart.get("rows"))
    size_rows = _list(chart.get("size_rows"))
    chart_status = _text(chart.get("status"))
    if not chart_rows and not size_rows:
        native = native_size_charts(result)
        if native:
            chart_rows = [item for table in native for item in _list(table.get("sizeItems"))]
            chart_status = "按扣子返回的妙手尺码表回传"
        elif populated_native_chart(_mapping(before).get("sizeCharts")):
            chart_status = "沿用妙手已有尺码表"
            chart_rows = [item for table in before["sizeCharts"] for item in table["sizeItems"]]
    images = _image_previews(result, sku_names)
    main_images = result_image_gallery(result, before, previews=images)
    return {
        "outcome": "review", "message": "已生成建议，需复核", "changes": [], "titles": titles,
        "reviews": reviews, "images": images, "main_images": main_images,
        **({"image_plan": reviewable_plan(_mapping(result["image_plan"]))} if "image_plan" in result else {}),
        "measurements": _measurements(result, sku_names, before),
        "size_chart": {"status": chart_status, "rows": chart_rows, "size_rows": size_rows,
                       "issues": _list(chart.get("issues")),
                       "required": chart.get("required"),
                       "template_required": chart.get("template_required"),
                       "generation_complete": chart.get("generation_complete"),
                       "writeback_issues": _list(chart.get("writeback_issues")),
                       "ready_for_writeback": chart.get("ready_for_writeback"),
                       "reference_images": _size_reference_images(result, main_images)} if chart or chart_status else None,
    }


def positive_number(value):
    number = _number(value)
    return number if number is not None and number > 0 else None


def sku_packaging_values(result, before):
    """Bind each reported estimate to its actual store SKU and original draft field."""
    reports = {}
    for row in _list(_at(result, ("sku_packaging", "rows"))):
        key = _mapping(row).get("sku_key")
        if isinstance(key, str):
            # Ambiguous reports cannot supply an estimate for this SKU.
            reports[key] = row if key not in reports else {}
    for sku, original in _mapping(_mapping(before).get("skuMap")).items():
        row = reports.get(sku, {})
        sources = _mapping(row.get("sources"))
        for field in PACKAGING_FIELDS:
            value = _mapping(original).get(field)
            source = "original"
            if positive_number(value) is None:
                value, source = None, "missing"
                estimate = positive_number(row.get(field))
                if (sources.get(field) == "estimated" and estimate is not None
                        and (field != "weight" or estimate == estimate.to_integral_value())):
                    value, source = row[field], "estimated"
            yield sku, _text(row.get("name")), field, value, source


def _measurements(result, sku_names, before):
    rows = []
    has_packaging = "sku_packaging" in result
    if has_packaging:
        sources = {"original": "妙手原值", "estimated": "AI 估算", "missing": "待补充"}
        for sku, name, field, value, source in sku_packaging_values(result, before):
            rows.append({
                "sku": name or sku_names.get(sku, sku), "kind": "包装",
                "label": f"{PACKAGING_FIELDS[field]}（{sources[source]}）",
                "value": _text(value) if value is not None else "—",
                "unit": ("g" if field == "weight" else "cm") if value is not None else "",
            })
    for item in _list(result.get("measurements")):
        item = _mapping(item)
        raw = _mapping(item.get("raw"))
        scope = item.get("kind") or item.get("scope") or item.get("type") or raw.get("scope")
        kind = {"product": "商品尺寸", "商品": "商品尺寸",
                "package": "包装尺寸", "packaging": "包装尺寸", "包装": "包装尺寸"}.get(str(scope))
        if has_packaging and kind == "包装尺寸":
            continue
        value, unit = item.get("value", item.get("dimensions")), item.get("unit")
        if value is None:
            value, unit = raw.get("value"), raw.get("unit")
        if (value is None or not unit) and _number(item.get("mm")) is not None:
            value, unit = item["mm"], "mm"
        if not isinstance(value, (str, int, float)) or isinstance(value, bool) or value == "":
            continue
        key = _text(item.get("sku") or item.get("sku_id") or raw.get("sku"))
        row = {
            "sku": sku_names.get(key, key),
            "kind": kind or _text(scope) or "待核实",
            "label": _text(item.get("label") or item.get("field") or item.get("name") or raw.get("field") or "尺寸"),
            "value": _text(value),
            "unit": _text(unit) or "单位待核实",
        }
        if row not in rows:
            rows.append(row)
    common = _mapping(_at(result, ["verified_facts", "common_product_dimensions_mm"]))
    for field, value in common.items():
        if _number(value) is not None:
            label = {"length": "长", "width": "宽", "height": "高", "diameter": "直径"}.get(field, field)
            rows.append({"sku": "全部规格", "kind": "商品尺寸", "label": label, "value": _text(value), "unit": "mm"})
    units = _mapping(_at(result, ["source_materials", "weight_units"]))
    for sku in _list(result.get("skus")):
        sku = _mapping(sku)
        if not sku.get("id"):
            continue
        name = sku_names[_text(sku["id"])]
        for key, label in (("weight", "草稿包装毛重"), ("netWeight", "草稿商品净重")):
            if has_packaging and key == "weight":
                continue
            value, unit = sku.get(key), units.get("draft_" + key)
            if _number(value) is not None and isinstance(unit, str) and unit.strip():
                rows.append({"sku": name, "kind": "重量", "label": label, "value": _text(value), "unit": unit})
    return rows


def _number(value):
    if type(value) not in (int, float, str):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _field_label(path, value):
    for _, label, title_path in TITLE_FIELDS:
        if path == title_path and isinstance(value, str) and value.strip():
            return label
    if path == ["sizeCharts"] and isinstance(value, list) and value and all(isinstance(row, dict) for row in value):
        return "尺码表"
    if len(path) == 3 and path[0] == "skuMap" and path[2] in SKU_FIELDS:
        number = _number(value)
        if number is not None and number > 0:
            return f"{path[1]} · {SKU_FIELDS[path[2]]}"
    return None


def _equal(path, left, right):
    if len(path) == 3 and path[0] == "skuMap":
        number = _number(left)
        if number is not None:
            return number == _number(right)
    if isinstance(left, (dict, list)) or isinstance(right, (dict, list)):
        return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)
    return type(left) is type(right) and left == right


def _wrong_target(data, shop_key, draft_key, shop_id, draft_id):
    return any(
        data.get(key) is not None and str(data[key]) != str(expected)
        for key, expected in ((shop_key, shop_id), (draft_key, draft_id))
    )


def matches_product(result, before, shop_id, draft_id):
    """A single-product call may omit identity but cannot claim a different target."""
    if not isinstance(result, dict) or not result or result.get("error"):
        return False
    return not (
        _wrong_target(result, "shop_id", "draft_id", shop_id, draft_id)
        or _wrong_target(result, "shopId", "detailId", shop_id, draft_id)
        or _wrong_target(_mapping(result.get("source_meta")), "shop_id", "detail_id", shop_id, draft_id)
        or _wrong_target(_mapping(result.get("writeback")), "shop_id", "draft_id", shop_id, draft_id)
        or _wrong_target(_mapping(before), "shopId", "detailId", shop_id, draft_id)
    )


def _target_conflict():
    return {**generation_preview({}, {}), "outcome": "conflict",
            "message": "工作流结果或妙手回读属于另一件草稿，请核实店铺和草稿 ID。"}


def preview_result(raw, before, saved_view, shop_id, draft_id):
    """Refresh display data for older results while retaining recorded writeback evidence."""
    if not matches_product(raw, before, shop_id, draft_id):
        return _target_conflict()
    view = generation_preview(raw, before)
    previous = _mapping(saved_view)
    return {**view, **{key: previous[key] for key in ("outcome", "message", "changes") if key in previous}}


def verify_result(result, before, current, shop_id, draft_id):
    """Use the product-specific receipt and a fresh Miaoshou read as evidence.

    The tested legacy output has proposals only. It is useful for display, but
    cannot prove a write (even when the remote title happens to match).
    """
    if (not matches_product(result, before, shop_id, draft_id)
            or _wrong_target(_mapping(current), "shopId", "detailId", shop_id, draft_id)):
        return _target_conflict()

    receipt = _mapping(result.get("writeback"))
    view = generation_preview(result, before)
    if (str(receipt.get("shop_id")) != str(shop_id) or str(receipt.get("draft_id")) != str(draft_id)
            or receipt.get("status") not in WRITEBACK_STATUSES):
        view["message"] = "已生成建议，工作流未返回可核验的写回回执。"
        return view

    planned = receipt.get("changes")
    if not isinstance(planned, list) or not planned:
        return view
    fields = set()
    changes = []
    conflict = False
    for item in planned:
        item = _mapping(item)
        path = item.get("path")
        if not isinstance(path, list) or not path or not all(isinstance(part, str) and part for part in path):
            return {**view, "outcome": "conflict", "message": "写回回执缺少有效字段路径，请核对工作流。"}
        proposed = item.get("value")
        label = _field_label(path, proposed)
        if not label or tuple(path) in fields:
            return {**view, "outcome": "conflict", "message": "回执含超出生成范围、重复或无有效值的字段，请核对工作流。"}
        fields.add(tuple(path))
        if path[0] == "skuMap" and any(
            not isinstance(_at(detail, path[:2]), dict) for detail in (before, current)
        ):
            return {**view, "outcome": "conflict", "message": "回执中的 SKU 无法与妙手草稿对应。"}
        original, actual = _at(before, path), _at(current, path)
        verified = _equal(path, actual, proposed)
        if not verified and not _equal(path, original, actual):
            conflict = True
        changes.append({
            "field": ".".join(path), "path": path, "label": label, "before": original,
            "current": actual, "after": proposed, "verified": verified,
        })
    view["changes"] = changes
    if conflict:
        return {**view, "outcome": "conflict", "message": "妙手中的字段已发生其他变更，请核对后处理。"}
    if all(change["verified"] for change in changes):
        unchanged = all(_equal(c["path"], c["before"], c["after"]) for c in changes)
        return {**view, "outcome": "complete", "message": "无需更新" if unchanged else "已写回妙手并核对一致"}
    return {**view, "outcome": "pending", "message": "生成内容已保留，部分字段尚未写回。"}
