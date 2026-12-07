"""Map a saved Coze output onto the writable Temu shop draft model."""
from copy import deepcopy
from decimal import Decimal

from .attributes import _entry, apply_attribute_review, resolve_parent_ids
from .guides import binding, guide_info, missing_message
from .package_volume import apply_package_repairs, authorize_package_estimates
from .sku_return import apply_sku_reports, sku_repair_targets, with_quantity_repairs
from .results import (MAIN_IMAGE_COUNT, TITLE_FIELDS, _equal, _field_label, _number, _original_url, image_selection,
                      matches_product, result_image_gallery, sku_packaging_values)
from .sale_attributes import sync_size_chart_names
from .writeback_repair import (_find_attr_rule, apply_post_draft_patches, apply_pre_sku_patches,
                               apply_sale_value_repairs, packaging_fact, validate_patch)


# save_shop_collect_item_info uses a full editable draft, as in the ERP adapter.
WRITABLE_FIELDS = frozenset("""
detailId cid shopId title itemNum imgUrls goodsLayerDecorationReqs productOriginCountry
productOriginProvince productOriginCertFiles currency mainImgVideoUrl productGuideFileUrl
productGuideFileName outerPackageShape outerPackageType outerPackageImgUrls site editModel
brandId multiLanguageTitleMap isBasePlate basePlateSkuKey sizeCharts vehicleLibraryRelationList
translateLanguages goodsModelReqs attributes saleAttributes skuMap manufacturingLocationRegionShortNameList
""".split())
READ_ONLY_FIELDS = {"mainImgAppVideoId", "outerGoodsUrl", "collectShowSizeTemplateIds", "sizeTemplateId",
                    "commonCollectBoxDetailId", "category", "categoryName"}

# 妙手产地选项使用平台自己的省份编码。
ZHEJIANG_PROVINCE_CODE = "43000000000031"

# “自用 ERP”固定资料中的长方体硬包装及已上传的包装照片。
OUTER_PACKAGE_SHAPE = 1
OUTER_PACKAGE_TYPE = 0
OUTER_PACKAGE_IMAGE = (
    "https://earth-rt.chengji-inc.com/picture/14984419/2026-11-09/"
    "1b785e63-df18-4378-85b1-81c6a8d12af6.jpeg"
)


def return_main_images(before, current, result, *, live_fingerprints=None):
    if "image_plan" in result:
        from .image_pipeline import selected_gallery
        gallery = selected_gallery(result["image_plan"], check_live=True, live_fingerprints=live_fingerprints)
        urls = [image["url"] for image in gallery]
    else:
        urls = [image["url"] for image in result_image_gallery(result, before)]
    if len(urls) != MAIN_IMAGE_COUNT:
        raise ValueError(f"当前只有 {len(urls)} 张不重复的商品图片，还缺 {MAIN_IMAGE_COUNT - len(urls)} 张，"
                         f"请补足 {MAIN_IMAGE_COUNT} 张主图后再回传。")
    current_urls = current.get("imgUrls") or []
    if current_urls != urls and current_urls != (before.get("imgUrls") or []):
        raise ValueError("妙手中的商品主图已修改，请重新生成后再回传。")
    return urls


def _secondary_image_locations(draft):
    for i, attribute in enumerate(draft.get("saleAttributes") or []):
        for j, value in enumerate(attribute.get("values") or []):
            for k, url in enumerate(value.get("imgUrls") or []):
                yield ("saleAttributes", i, "values", j, "imgUrls", k), url
    for sku, data in (draft.get("skuMap") or {}).items():
        yield ("skuMap", sku, "imgUrl"), data.get("imgUrl")


def _generated_fields(before, result):
    fields = {}

    def propose(path, value):
        if path in fields and not _equal(path, fields[path], value):
            raise ValueError("扣子返回的同一字段有不同结果，请核对后再回传：" + ".".join(map(str, path)))
        fields[path] = value

    for key, _, path in TITLE_FIELDS:
        title = (result.get("titles") or {}).get(key)
        if isinstance(title, str) and title.strip():
            propose(tuple(path), title)

    replacements = {}
    # The independent plan only manages the main gallery. Legacy task candidates
    # must not leak into SKU/variant slots when reprocessing an older product.
    for task in ([] if "image_plan" in result else result.get("image_tasks") or []):
        source, candidate, _ = image_selection(task)
        if source and candidate and source != candidate:
            if source in replacements and replacements[source] != candidate:
                raise ValueError("同一张商品原图对应了多张不同候选图，请核对后再回传。")
            replacements[source] = candidate
    for path, original in _secondary_image_locations(before):
        candidate = replacements.get(_original_url(original))
        if candidate:
            propose((*path, "imgUrl") if isinstance(original, dict) else path, candidate)

    skus = before.get("skuMap") or {}
    has_packaging = "sku_packaging" in result
    if not has_packaging:
        dimension_keys = {"长度": "length", "宽度": "width", "高度": "height"}
        for measure in result.get("measurements") or []:
            sku, key = measure.get("sku"), dimension_keys.get(measure.get("field"))
            mm = _number(measure.get("mm"))
            if sku in skus and key and measure.get("scope") == "包装" and not measure.get("errors") and mm and mm > 0:
                propose(("skuMap", sku, key), format((mm / Decimal(10)).normalize(), "f"))

        units = (result.get("source_materials") or {}).get("weight_units") or {}
        for sku in result.get("skus") or []:
            for key in ("weight", "netWeight"):
                value = _number(sku.get(key))
                if (sku.get("id") in skus and units.get("draft_" + key) == "g"
                        and value and value > 0 and value == value.to_integral_value()):
                    propose(("skuMap", sku["id"], key), int(value))

    # The workflow can also provide exact destination paths in its receipt. A
    # size-chart preview alone has no template/element IDs and cannot be saved.
    for item in (result.get("writeback") or {}).get("changes") or []:
        path, value = item.get("path"), item.get("value")
        if isinstance(path, list) and all(isinstance(key, str) for key in path) and _field_label(path, value):
            if has_packaging and path[0] == "skuMap":
                # Legacy receipt values may include source-package readings or net weight.
                continue
            if path[0] == "skuMap" and path[1] not in skus:
                raise ValueError("生成结果中的 SKU 与商品草稿不匹配。")
            propose(tuple(path), value)
    return fields


def _parent(draft, path):
    obj = draft
    for key in path[:-1]:
        obj = obj[key]
    return obj


def _apply_sku_repairs(patches, payload, result):
    """Only fill gaps that still apply to this SKU's actual sale quantity."""
    targets = set(sku_repair_targets(payload, result, include_units=True))
    for patch in patches:
        if not isinstance(patch, dict) or patch.get("op") != "set_sku_field":
            continue
        checked = validate_patch(patch, payload, result=result)
        if checked and (checked["sku_key"], checked["field"]) in targets:
            if checked["field"] == "individuallyPacked":
                fact = packaging_fact(checked["sku_key"], payload, result)
                if fact is not None and fact != checked["value"]:
                    raise ValueError("当前 SKU 包装说明与预检建议不一致，请重新预检。")
            apply_pre_sku_patches(payload, [checked])


def _apply_attribute_repairs(patches, payload, result, rules):
    """Never submit a stale option or undo a selection made since preflight."""
    for patch in patches:
        if not isinstance(patch, dict) or patch.get("op") != "set_attribute":
            continue
        rule = _find_attr_rule(rules, patch.get("pid"), patch.get("template_pid"))
        if rule and _entry(rule, payload.get("attributes") or []).get("values"):
            continue
        checked = validate_patch(patch, payload, rules=rules, result=result)
        if not checked or (patch.get("ref_pid") and patch["ref_pid"] != checked["ref_pid"]):
            raise ValueError("妙手属性规则或选项已变化，请重新预检：" + str(patch.get("attr_name") or patch.get("pid")))
        apply_post_draft_patches(payload, [checked], rules=rules)


def build_return_draft(shop, draft_id, before, current, result, *, attribute_rules=None, approved_attribute_pids=(),
                       price_bases=None, repair_patches=(), package_estimates=None, live_fingerprints=None, guide=None):
    for draft in (before, current):
        if (not isinstance(draft, dict) or str(draft.get("detailId")) != str(draft_id)
                or str(draft.get("shopId")) != str(shop)):
            raise ValueError("生成结果与所选店铺草稿不匹配。")
    if not matches_product(result, before, shop, draft_id):
        raise ValueError("生成结果与所选店铺草稿不匹配。")
    if str(current.get("cid")) != str(before.get("cid")):
        raise ValueError("妙手商品类目已变化，请重新生成后再回传。")
    unknown = [k for k, v in current.items() if k not in WRITABLE_FIELDS and k not in READ_ONLY_FIELDS
               and v not in (None, "", [], {})]
    if unknown:
        raise ValueError("妙手草稿包含保存接口尚未识别的字段，无法保证完整保存：" + "、".join(sorted(unknown)))
    payload = {k: deepcopy(v) for k, v in current.items() if k in WRITABLE_FIELDS}
    payload.update(shopId=int(shop), detailId=int(draft_id))
    if payload.get("productOriginCountry") == "CN":
        payload["productOriginProvince"] = ZHEJIANG_PROVINCE_CODE
        # The manufacturing selector uses country codes; the province belongs to the origin selector.
        if "manufacturingLocationRegionShortNameList" in payload:
            locations = payload["manufacturingLocationRegionShortNameList"] or []
            if isinstance(locations, list) and "CN" not in locations:
                payload["manufacturingLocationRegionShortNameList"] = [*locations, "CN"]
    payload["outerPackageShape"] = OUTER_PACKAGE_SHAPE
    payload["outerPackageType"] = OUTER_PACKAGE_TYPE
    payload["outerPackageImgUrls"] = [OUTER_PACKAGE_IMAGE]
    cid = str(current.get("cid"))
    if guide is None:
        guide = guide_info(str(shop), cid, binding(cid), current)
    if guide["missing"]:
        raise ValueError(missing_message(cid))
    if guide["source"] == "configured":
        payload["productGuideFileName"] = guide["name"]
        payload["productGuideFileUrl"] = guide["url"]
    payload["imgUrls"] = return_main_images(before, current, result, live_fingerprints=live_fingerprints)
    if repair_patches:
        result = with_quantity_repairs(result, repair_patches)
        _apply_sku_repairs(repair_patches, payload, result)
    apply_sku_reports(result, before, payload, price_bases)
    # Track actual fills separately from original values and later shop edits.
    if package_estimates is None:
        package_estimates = {}
    if "sku_packaging" in result:
        for sku, _, field, value, source in sku_packaging_values(result, before):
            target = (payload.get("skuMap") or {}).get(sku)
            if source != "estimated" or not isinstance(target, dict):
                continue
            existing = target.get(field)
            # Zero is the empty placeholder used by some imported drafts.
            # A malformed original is reviewed separately during preflight.
            if existing not in (None, "") and _number(existing) != 0:
                continue
            if field == "weight" and _number(value).adjusted() > 30:
                raise ValueError("包装毛重估值无效，请核实后再回传。")
            target[field] = int(_number(value)) if field == "weight" else str(value).strip()
            package_estimates.setdefault(sku, []).append(field)
    fields = _generated_fields(before, result)
    resolve_parent_ids(payload.get("attributes"), attribute_rules)
    apply_attribute_review(payload, before, result.get("attribute_review") or [],
                           attribute_rules, set(approved_attribute_pids))
    for path, value in fields.items():
        label = ".".join(map(str, path))
        if path == ("multiLanguageTitleMap", "en"):
            if payload.get(path[0]) is None:
                payload[path[0]] = {}
            old = (before.get(path[0]) or {}).get("en")
        else:
            try:
                original = _parent(before, path)
                old = original[path[-1]] if isinstance(original, list) else original.get(path[-1])
            except (KeyError, IndexError, TypeError, AttributeError):
                raise ValueError("生成时缺少对应的草稿字段：" + label) from None
        try:
            target = _parent(payload, path)
            actual = target[path[-1]] if isinstance(target, list) else target.get(path[-1])
        except (KeyError, IndexError, TypeError, AttributeError):
            raise ValueError("妙手中的草稿结构已变化，请重新生成：" + label) from None
        if _equal(path, actual, value):
            continue
        # A copy of the original value (e.g. a title/measurement Coze kept)
        # is not a new suggestion and must never revert a newer shop edit.
        if _equal(path, old, value):
            continue
        if not _equal(path, old, actual):
            raise ValueError("妙手中的字段已修改，请重新生成后再回传：" + label)
        target[path[-1]] = value
    # Also check complete packages in older generations without a package report.
    authorize_package_estimates(payload, before, current, package_estimates, has_report="sku_packaging" in result)
    if repair_patches:
        apply_package_repairs(payload, repair_patches, package_estimates)
        # Existing and explicitly approved attributes take precedence over
        # the agent's suggestions. Re-check against the assembled selection.
        _apply_attribute_repairs(repair_patches, payload, result, attribute_rules)
        trimmed = apply_sale_value_repairs(payload, repair_patches)
        if trimmed:
            sync_size_chart_names(payload, current, trimmed)
    payload["goodsLayerDecorationReqs"] = []
    return payload
