"""Validate SKU packages and bind re-estimates to unchanged draft data."""
from decimal import Decimal, localcontext

from .results import PACKAGING_FIELDS, _number, positive_number

# Inclusive general limits from Miaoshou Temu get_item_options.packageLimitConfig,
# verified 2026-12-06. Use the same offline snapshot for preflight and final save.
PACKAGE_LIMITS = {
    "length": (Decimal("1"), Decimal("299.9")),
    "width": (Decimal("0.5"), Decimal("299.9")),
    "height": (Decimal("0.2"), Decimal("299.9")),
    "weight": (Decimal("2"), Decimal("99999")),
}


def _amount(value):
    number = positive_number(value)
    # Reject extreme exponents from untrusted inputs before arithmetic or formatting.
    if number is None or not -30 <= number.adjusted() <= 30 or len(number.as_tuple().digits) > 30:
        return None
    return number


def package_problem(sku, *, required=True):
    """Return a blocking explanation and whether a complete package failed the volume test."""
    if not required and any(sku.get(k) in (None, "") for k in PACKAGING_FIELDS):
        # Legacy results without a packaging report may have no logistics data.
        return "", False
    fields = {k: _amount(sku.get(k)) for k in PACKAGING_FIELDS}
    invalid = [label for k, label in PACKAGING_FIELDS.items() if fields[k] is None]
    if invalid:
        return f"包装{'、'.join(invalid)}缺失或无效，无法校验材积重量，请在妙手核实。", False
    for field, (low, high) in PACKAGE_LIMITS.items():
        if not low <= fields[field] <= high:
            unit = "g" if field == "weight" else "cm"
            return (f"包装{PACKAGING_FIELDS[field]} {fields[field]} {unit} 超出妙手允许范围 "
                    f"{low}–{high} {unit}，请核实。"), False
    length, width, height, weight = (fields[k] for k in ("length", "width", "height", "weight"))
    if weight != weight.to_integral_value():
        return "包装毛重须为整数克，无法校验材积重量，请在妙手核实。", False
    net = _amount(sku.get("netWeight"))
    if net is not None and weight <= net:
        return f"包装毛重 {weight} g 须高于净重 {net} g。", False
    with localcontext() as ctx:
        ctx.prec = 96
        volume = length * width * height
        if volume < weight * 6:
            return "", False
        grams = format(volume / 6, ".3f").rstrip("0").rstrip(".")
        return (f"包装 {length} × {width} × {height} cm，材积重量约 {grams} g，"
                f"须严格小于毛重 {weight} g。"), True


def package_snapshot(sku):
    return {k: sku.get(k) for k in (*PACKAGING_FIELDS, "netWeight")}


def authorize_package_estimates(payload, before, current, estimates, *, has_report):
    """Allow missing dimensions or corrections to a complete failing package."""
    originals = before.get("skuMap") or {}
    live = current.get("skuMap") or {}
    for key, sku in (payload.get("skuMap") or {}).items():
        original = originals.get(key)
        if not isinstance(original, dict) or not isinstance(sku, dict) or not isinstance(live.get(key), dict):
            continue
        problem, oversized = package_problem(sku, required=has_report)
        if not problem or sku.get("weight") in (None, ""):
            estimates.pop(key, None)
            continue
        if has_report:
            # Imported drafts also use zero as an empty dimension. Only fill
            # unchanged gaps, never replace a known value or undo a seller edit.
            missing = [k for k in ("length", "width", "height")
                       if sku.get(k) in (None, "") or _number(sku.get(k)) == 0]
            if missing:
                if all(live[key].get(k) == original.get(k) for k in missing):
                    estimates[key] = missing
                else:
                    estimates.pop(key, None)
                continue
        # Never reinterpret a newer seller edit as an original, even when it
        # happens to match a generated estimate. Keep the old volume-only
        # fallback for fields actually filled alongside such an edit.
        if package_snapshot(live[key]) != package_snapshot(original):
            if not oversized:
                estimates.pop(key, None)
            continue
        estimates[key] = list(PACKAGING_FIELDS)


def checked_estimate(candidate, sku, allowed):
    """Validate one atomic proposal. No rounding or calculated replacement values."""
    values = candidate.get("values")
    if not allowed or not isinstance(values, dict) or not values or not set(values) <= set(allowed):
        return None
    if not package_problem(sku)[0]:
        return None
    clean = {}
    for field, value in values.items():
        number = _amount(value)
        if number is None or field not in PACKAGING_FIELDS:
            return None
        low, high = PACKAGE_LIMITS[field]
        if not low <= number <= high:
            return None
        if number == _amount(sku.get(field)):
            continue
        if field == "weight":
            net = _amount(sku.get("netWeight"))
            if number != number.to_integral_value() or (net is not None and number <= net):
                return None
            clean[field] = int(number)
        else:
            clean[field] = format(number, "f")
    return clean


def apply_package_repairs(payload, patches, estimates):
    """Re-authorize persisted suggestions against a freshly assembled store draft."""
    for patch in patches:
        if not isinstance(patch, dict) or patch.get("op") != "reestimate_package":
            continue
        key = patch.get("sku_key")
        sku = (payload.get("skuMap") or {}).get(key)
        if not sku or not package_problem(sku)[0]:
            # A newer seller edit may already have resolved this issue.
            continue
        values = checked_estimate(patch, sku, estimates.get(key))
        if (not values or patch.get("previous") != package_snapshot(sku)
                or package_problem({**sku, **values})[0]):
            raise ValueError("SKU 包装参数与预检建议不符，请重新预检并核实材积重量。")
        sku.update(values)
