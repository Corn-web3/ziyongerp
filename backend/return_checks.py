"""Read-only checks shared by preflight and the final assembled shop draft."""
from . import rich_values
from .package_volume import package_problem
from .attributes import _active, _choices, _entry, _id, _ids, _parent_keys, _parent_values
from .sale_attributes import MAX_CUSTOM_SALE_VALUE_LEN, oversized_sale_values
from .sku_return import sku_repair_targets
from .writeback_repair import SAFE_SKU_FIELDS, _find_attr_rule, _sku_label, eligible_attribute


def _sku_problems(sku):
    """Check final values even when a legacy result has no quantity report."""
    packed = sku.get("individuallyPacked")
    if packed not in (None, "") and (type(packed) is not int or packed not in (0, 1)):
        yield "是否独立包装仅允许整数 0 或 1"
    kind = sku.get("skuClassification")
    if kind in (None, ""):
        return
    if type(kind) is not int or kind not in (1, 2, 3):
        yield "SKU 分类仅允许整数 1、2 或 3"
        return
    count = sku.get("numberOfPieces")
    if type(count) is not int or not 1 <= count <= 10_000_000_000:
        yield "已填写 SKU 分类，分类数量须为有效正整数"
    elif kind == 1 and count != 1:
        yield "单品的分类数量必须为 1"
    elif kind == 2 and count <= 1:
        yield "同款多件装的分类数量必须大于 1"
    total = sku.get("numberOfPiecesNew")
    if total not in (None, "") and (type(total) is not int or not 1 <= total <= 10_000_000_000):
        yield "共计内含数量须为有效正整数"
    if kind == 3:
        accessories = sku.get("productSkuAccessories")
        # The save API specifies presence but no individual accessory schema.
        if isinstance(accessories, dict):
            accessories = [accessories]
        if not (isinstance(accessories, list) and accessories
                and all(isinstance(item, dict) and item for item in accessories)):
            yield "混合套装缺少有效的配件信息，请在妙手核对"


def _check_attributes(draft, rules, targets, issues):
    attrs = draft.get("attributes")
    sales = draft.get("saleAttributes")
    if any(value is not None and not isinstance(value, list) for value in (attrs, sales, rules)):
        issues.append("妙手属性或类目规则结构异常，请重新检查。")
        return
    attrs = attrs or []
    entries = attrs + (sales or [])
    for rule in rules or []:
        if not isinstance(rule, dict) or not isinstance(rule.get("name") or "", str):
            issues.append("妙手属性规则格式异常，请重新检查。")
            continue
        if rule.get("isSale"):
            continue
        required = rule.get("required") is True
        # A repaired parent can invalidate a populated child even if that
        # child is optional. Unrelated optional fields are outside this check.
        if not required and not _parent_keys(rule):
            continue
        label = ("必填" if required else "") + f"属性「{rule.get('name') or '商品属性'}」"
        try:
            values = _entry(rule, attrs).get("values")
            if not required and not values:
                continue
            if not _active(rule, entries):
                if values and _parent_values(rule, entries):
                    raise ValueError("已有值与当前父属性的显示条件不匹配")
                continue
            if values is not None and not isinstance(values, list):
                raise ValueError("已有属性值结构异常")
            if not values:
                issues.append(f"{label}待补填。")
                pid, template = _id(rule.get("pid")), _id(rule.get("templatePid"))
                if (pid and template and _find_attr_rule(rules, pid, template) is rule
                        and eligible_attribute(rule, draft)):
                    targets[("set_attribute", pid, template)] = issues[-1]
            elif rule.get("valueType") == "SELECT":
                # Never equate a display name with a currently valid option.
                _choices(rule, _ids(values), entries)
            elif rich_values.measured_rule(rule) or rich_values.table_rule(rule):
                rich_values.validate_values(rule, values, _parent_values(rule, entries))
            elif not any(isinstance(v, dict) and (str(v.get("name") or "").strip()
                         or v.get("numberValue") not in (None, "")) for v in values):
                raise ValueError("缺少有效的属性值")
        except ValueError as exc:
            issues.append(f"{label}{exc}。")


def _check_sale_values(draft, targets, issues):
    for item in oversized_sale_values(draft):
        issue = (f"SKU 规格选项「{item['axis_name']}:{item['name']}」长度为 {item['length']} 字，"
                 f"超出妙手自定义值上限 {MAX_CUSTOM_SALE_VALUE_LEN} 字。")
        issues.append(issue)
        if item["repairable"] and item["suggested"]:
            targets[("trim_sale_value", item["axis_index"], item["sku_key"])] = issue


def return_gaps(draft, rules, result, *, assembled=True, package_estimates=None):
    """Return repairable targets and all blockers without editing the input.

    When quantity assembly stops on the first missing flag, only packaging
    gaps can be evaluated. Classification and attributes are still pending.
    """
    targets, issues = {}, []
    skus = draft.get("skuMap")
    if skus is not None and (not isinstance(skus, dict) or
                             not all(isinstance(sku, dict) for sku in skus.values())):
        issues.append("妙手 SKU 明细结构异常，请重新检查。")
    else:
        for key, field in sku_repair_targets(draft, result, include_units=assembled):
            label = _sku_label(key, draft, result)
            issues.append(f"SKU {label} 缺少{SAFE_SKU_FIELDS[field]}。")
            targets[("set_sku_field", key, field)] = issues[-1]
        if assembled:
            for key, sku in (skus or {}).items():
                for reason in _sku_problems(sku):
                    issues.append(f"SKU {_sku_label(key, draft, result)} {reason}。")
                problem = package_problem(sku, required="sku_packaging" in result)
                if problem:
                    issues.append(f"SKU {_sku_label(key, draft, result)} {problem}")
                    if (package_estimates or {}).get(key):
                        targets[("reestimate_package", key)] = issues[-1]
    if assembled:
        _check_sale_values(draft, targets, issues)
        if not isinstance(rules, dict):
            issues.append("妙手类目规则结构异常，请重新检查。")
        else:
            _check_attributes(draft, rules.get("productAttributeRules"), targets, issues)
    return targets, issues
