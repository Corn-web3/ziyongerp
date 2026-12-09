"""Apply Coze's per-variant commercial results to a fresh Miaoshou draft."""
from decimal import Decimal, ROUND_HALF_UP, localcontext

from .results import _number, _original_url, image_selection


SAVED_PLATFORM_SKU = ""


def _currency(draft):
    value = draft.get("currency")
    return "CNY" if value is None else str(value).strip().upper()


def reusable_price_bases(draft, applied):
    """Only reuse the base for an unchanged, previously saved variant and currency."""
    if not applied or applied.get("currency") != _currency(draft):
        return {}
    bases = {}
    for key, sku in (draft.get("skuMap") or {}).items():
        old = applied["rows"].get(key)
        if (old and (sku.get("itemNum") or "") == (old["itemNum"] or "")
                and _number(sku.get("price")) == _number(old["saved_price"])):
            bases[key] = old["original_price"]
    return bases


def pricing_input(detail, bases):
    if not bases:
        return detail
    variants = {key: {**sku, "price": bases[key]} if key in bases else sku
                for key, sku in detail["skuMap"].items()}
    return {**detail, "skuMap": variants}


def input_price_bases(payload, before):
    # A resumed Coze run must use the exact bases in its persisted request.
    sent = ((payload or {}).get("detail") or {}).get("skuMap") or {}
    return {key: sent[key]["price"] for key, sku in (before.get("skuMap") or {}).items()
            if key in sent and _number(sent[key].get("price")) is not None
            and _number(sent[key]["price"]) != _number(sku.get("price"))}


def _expected_price(base, multiplier):
    with localcontext() as ctx:
        ctx.prec = 60
        return (base * multiplier).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _format_price(amount):
    return int(amount) if amount == amount.to_integral_value() else float(amount)


def normalize_sku_pricing(result):
    """Upgrade exact legacy 2x rows (>30 CNY) from older Coze workflows to the current 3x tier."""
    if not isinstance(result, dict) or not isinstance(result.get("sku_pricing"), dict):
        return result
    report = result["sku_pricing"]
    if str(report.get("currency") or "").strip().upper() != "CNY" or not isinstance(report.get("rows"), list):
        return result
    changed = False
    rows = []
    for row in report["rows"]:
        if (isinstance(row, dict) and row.get("status") == "priced"
                and type(row.get("multiplier")) is int and row["multiplier"] == 2):
            base = _number(row.get("original_price"))
            adjusted = _number(row.get("adjusted_price"))
            if (base is not None and 30 < base <= 2**53 and adjusted is not None
                    and adjusted == _expected_price(base, 2)):
                expected = _expected_price(base, 3)
                if expected * 100 <= 2**53 - 1:
                    row = {**row, "multiplier": 3, "adjusted_price": _format_price(expected)}
                    changed = True
        rows.append(row)
    if not changed:
        return result
    return {**result, "sku_pricing": {**report, "rows": rows}}


def applied_price_record(before, result, *, sku_key_map=None):
    """The save adapter has already validated the entire price report."""
    result = normalize_sku_pricing(result)
    report = result.get("sku_pricing")
    if report is None:
        return None
    key_map = sku_key_map if isinstance(sku_key_map, dict) else {}
    rows = {key_map.get(r["sku_key"], r["sku_key"]): {"original_price": r["original_price"],
                                                       "saved_price": r["adjusted_price"],
                                                       "itemNum": SAVED_PLATFORM_SKU}
            for r in report["rows"]}
    return {"currency": _currency(before), "rows": rows}


def _report_rows(report, skus, label, *, collect_quantities=False):
    rows = report.get("rows") if isinstance(report, dict) else None
    if not isinstance(rows, list):
        raise ValueError(f"扣子返回的 SKU {label}缺少明细。")
    seen = set()
    for row in rows:
        key = row.get("sku_key") if isinstance(row, dict) else None
        if not isinstance(key, str) or key not in skus or key in seen:
            raise ValueError(f"SKU {label}明细的规格不存在或重复：{key}。")
        seen.add(key)
        if not collect_quantities and row.get("status") == "needs_review":
            raise ValueError(f"SKU {row.get('name') or key} 的{label}待复核：{row.get('reason') or '未取得有效结果'}")
        yield key, row
    missing = skus.keys() - seen
    if collect_quantities:
        for key in skus:
            if key in missing:
                yield key, {"sku_key": key, "status": "needs_review"}
    elif missing:
        raise ValueError(f"扣子返回的{label}缺少 SKU：{'、'.join(sorted(missing))}。")


def _price(row, basis, original, current, label):
    base = _number(basis)
    adjusted = _number(row.get("adjusted_price"))
    if (row.get("status") != "priced" or base is None or not 0 <= base <= 2**53
            or _number(row.get("original_price")) != base or adjusted is None):
        raise ValueError(f"SKU {label} 的核价或原供货价与生成时的草稿不匹配。")
    multiplier = 4 if base < 10 else 3
    expected = _expected_price(base, multiplier)
    if expected * 100 > 2**53 - 1:
        raise ValueError(f"SKU {label} 返回的倍率或核算价与原供货价不一致。")
    valid_current = type(row.get("multiplier")) is int and row["multiplier"] == multiplier and adjusted == expected
    valid_legacy_two = (base > 30 and type(row.get("multiplier")) is int and row["multiplier"] == 2
                        and adjusted == _expected_price(base, 2))
    if not (valid_current or valid_legacy_two):
        raise ValueError(f"SKU {label} 返回的倍率或核算价与原供货价不一致。")
    if _number(current.get("price")) not in (_number(original.get("price")), expected):
        raise ValueError(f"SKU {label} 的妙手供货价已修改，请重新生成。")
    return _format_price(expected)


def sku_repair_targets(draft, result, *, include_units):
    """Collect every affected SKU even if the ordinary serializer stopped at the first one."""
    quantities = {r["sku_key"]: r["quantity"] for r in (result.get("sku_quantities") or {}).get("rows", [])
                  if isinstance(r, dict) and r.get("status") == "identified" and type(r.get("quantity")) is int
                  and isinstance(r.get("sku_key"), str)}
    for key, sku in (draft.get("skuMap") or {}).items():
        count = quantities.get(key)
        multi = count > 1 if count is not None else sku.get("skuClassification") in (2, 3)
        if multi and sku.get("individuallyPacked") in (None, ""):
            yield key, "individuallyPacked"
        # With an identified quantity the normal serializer already sets the units.
        if include_units and sku.get("skuClassification") in (1, 2) and all(
                sku.get(k) in (1, None, "") for k in ("pieceUnitCode", "pieceNewUnitCode")):
            for field, count_field in (("pieceUnitCode", "numberOfPieces"), ("pieceNewUnitCode", "numberOfPiecesNew")):
                if sku.get(field) in (None, "") and type(sku.get(count_field)) is int and sku[count_field] > 0:
                    yield key, field


class MissingPacking(ValueError):
    """A missing flag that can safely be proposed during a read-only preflight."""


class MissingQuantities(ValueError):
    """All incomplete rows in a structurally valid report, bound to the original SKU images."""

    def __init__(self, tasks):
        self.tasks = tasks
        first = tasks[0]
        super().__init__(f"SKU {first['name']} 的售卖件数待复核：{first['reason']}")


def _needs_quantity(row):
    return row.get("status") == "needs_review" or row.get("quantity") in (None, "")


def with_quantity_repairs(result, patches):
    """Overlay only missing rows. Normal SKU checks still validate the image and live fields."""
    repairs = [p for p in (patches or ()) if p.get("op") == "identify_quantity"]
    if not repairs:
        return result
    report = result.get("sku_quantities")
    if not isinstance(report, dict) or not isinstance(report.get("rows"), list):
        raise ValueError("售卖件数报告已变化，请重新预检。")
    rows = list(report["rows"])
    positions = {r["sku_key"]: i for i, r in enumerate(rows)}
    for patch in repairs:
        key = patch["sku_key"]
        idx = positions.get(key)
        row = rows[idx] if idx is not None else {"sku_key": key, "name": patch["sku_name"]}
        if (not _needs_quantity(row) or not patch.get("reason")
                or (row.get("image_url") and _original_url(row["image_url"]) != patch["image_url"])):
            raise ValueError("售卖件数或识别图片已变化，请重新预检。")
        updated = dict(row, status="identified", image_url=patch["image_url"],
                       quantity=patch["quantity"], reason=patch["reason"])
        if idx is None:
            positions[key] = len(rows)
            rows.append(updated)
        else:
            rows[idx] = updated
    return {**result, "sku_quantities": {**report, "rows": rows}}


def _quantity_rows(report, originals, targets):
    rows = list(_report_rows(report, originals, "售卖件数", collect_quantities=True))
    tasks = []
    for key, row in rows:
        if not _needs_quantity(row):
            continue
        image = _original_url(originals[key].get("imgUrl"))
        reason = row.get("reason") or "缺少有效的售卖件数。"
        if not image:
            reason = "缺少可用的 SKU 规格图。"
        elif (row.get("image_url") and _original_url(row["image_url"]) != image
              or _original_url(targets[key].get("imgUrl")) != image):
            image, reason = "", "规格图与生成时不一致，请重新生成。"
        tasks.append(dict(sku_key=key, name=row.get("name") or key, image_url=image, reason=reason))
    if tasks:
        raise MissingQuantities(tasks)
    return rows


def _apply_quantity(row, original, target, accepted_images, label):
    qty = row.get("quantity")
    if row.get("status") != "identified" or type(qty) is not int or not 1 <= qty <= 10_000_000_000:
        raise ValueError(f"SKU {label} 缺少有效的售卖件数。")
    image = _original_url(row.get("image_url"))
    if not image or image != _original_url(original.get("imgUrl")):
        raise ValueError(f"SKU {label} 的识别图片与生成时的规格图不匹配。")
    live_image = _original_url(target.get("imgUrl"))
    if live_image != image and (image, live_image) not in accepted_images:
        raise ValueError(f"SKU {label} 的妙手规格图已修改，请重新识别件数。")
    if (target.get("skuClassification") not in (None, "", 1, 2)
            or target.get("mixedType") not in (None, "")
            or target.get("productSkuAccessories") not in (None, "", [], {})):
        raise ValueError(f"SKU {label} 的套装分类或配件信息需要复核，仅凭件数无法覆盖。")
    for unit in ("pieceUnitCode", "pieceNewUnitCode"):
        if target.get(unit) not in (None, "", 1):
            raise ValueError(f"SKU {label} 当前使用其他计数单位，请核对后再回传。")
    if qty > 1 and (type(target.get("individuallyPacked")) is not int or target["individuallyPacked"] not in (0, 1)):
        raise MissingPacking(f"SKU {label} 有 {qty} 件，妙手还需填写是否独立包装，请补充后再回传。")
    values = {"skuClassification": 1 if qty == 1 else 2, "numberOfPieces": qty,
              "pieceUnitCode": 1, "numberOfPiecesNew": qty, "pieceNewUnitCode": 1}
    for field, value in values.items():
        actual = target.get(field)
        old = original.get(field)
        if actual not in (old, value) and not (old in (None, "") and actual in (None, "")):
            raise ValueError(f"SKU {label} 的妙手分类或件数已修改，请重新生成。")
    target.update(values)


def apply_sku_reports(result, before, payload, price_bases=None):
    """Apply each available report by store SKU key; fail before SAVE on ambiguous rows."""
    if not any(section in result for section in ("sku_pricing", "sku_quantities", "sku_packaging")):
        return
    originals = before.get("skuMap") or {}
    targets = payload.get("skuMap") or {}
    if (not isinstance(originals, dict) or not isinstance(targets, dict) or originals.keys() != targets.keys()
            or ("sku_packaging" in result and not originals)
            or not all(isinstance(originals[k], dict) and isinstance(targets[k], dict) for k in originals)):
        raise ValueError("妙手 SKU 明细与生成时不一致，请重新生成。")
    if "sku_pricing" in result:
        report = result["sku_pricing"]
        currencies = (report.get("currency") if isinstance(report, dict) else None, _currency(before), _currency(payload))
        if any(str(code).strip().upper() != "CNY" for code in currencies):
            raise ValueError("SKU 供货价仅支持人民币，请核对核价结果与妙手草稿的币种。")
        for key, row in _report_rows(report, originals, "供货价"):
            basis = (price_bases or {}).get(key, originals[key].get("price"))
            targets[key]["price"] = _price(row, basis, originals[key], targets[key], row.get("name") or key)
    if "sku_quantities" in result:
        accepted_images = set()
        for task in result.get("image_tasks") or []:
            if isinstance(task, dict):
                source, candidate, _ = image_selection(task)
                if source and candidate:
                    accepted_images.add((source, candidate))
        for key, row in _quantity_rows(result["sku_quantities"], originals, targets):
            _apply_quantity(row, originals[key], targets[key], accepted_images, row.get("name") or key)
