"""Validate SKU packages and bind re-estimates to unchanged draft data."""
from decimal import Decimal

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


def package_problem(sku, *, required=True) -> str:
    """Check package fields independently of the parcel's volumetric weight."""
    if not required and any(sku.get(k) in (None, "") for k in PACKAGING_FIELDS):
        # Legacy results without a packaging report may have no logistics data.
        return ""
    fields = {k: _amount(sku.get(k)) for k in PACKAGING_FIELDS}
    invalid = [label for k, label in PACKAGING_FIELDS.items() if fields[k] is None]
    if invalid:
        return f"包装{'、'.join(invalid)}缺失或无效，请在妙手核实。"
    for field, (low, high) in PACKAGE_LIMITS.items():
        if not low <= fields[field] <= high:
            unit = "g" if field == "weight" else "cm"
            return (f"包装{PACKAGING_FIELDS[field]} {fields[field]} {unit} 超出妙手允许范围 "
                    f"{low}–{high} {unit}，请核实。")
    weight = fields["weight"]
    if weight != weight.to_integral_value():
        return "包装毛重须为整数克，请在妙手核实。"
    net = _amount(sku.get("netWeight"))
    if net is not None and weight <= net:
        return f"包装毛重 {weight} g 须高于净重 {net} g。"
    return ""


def clamp_package_weight(sku, allowed):
    """Clamp an out-of-range positive weight into Miaoshou's 2–99999 g limit."""
    if not isinstance(sku, dict) or not allowed or "weight" not in allowed:
        return None
    weight = _amount(sku.get("weight"))
    if weight is None:
        return None
    low, high = PACKAGE_LIMITS["weight"]
    if low <= weight <= high:
        return None
    clamped = int(low if weight < low else high)
    if package_problem({**sku, "weight": clamped}):
        return None
    return clamped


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
        problem = package_problem(sku, required=has_report)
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
        # happens to match a generated estimate.
        if package_snapshot(live[key]) != package_snapshot(original):
            estimates.pop(key, None)
            continue
        estimates[key] = list(PACKAGING_FIELDS)


def checked_estimate(candidate, sku, allowed):
    """Validate one atomic proposal. No rounding or calculated replacement values."""
    values = candidate.get("values")
    if not allowed or not isinstance(values, dict) or not values or not set(values) <= set(allowed):
        return None
    if not package_problem(sku):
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
        if not sku or not package_problem(sku):
            # Ignore obsolete repairs, including those from previous validation rules.
            continue
        values = checked_estimate(patch, sku, estimates.get(key))
        if (not values or patch.get("previous") != package_snapshot(sku)
                or package_problem({**sku, **values})):
            raise ValueError("SKU 包装参数与预检建议不符，请重新预检并核实包装尺寸和毛重。")
        sku.update(values)
