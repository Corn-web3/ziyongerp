"""Normalize percentage-composition tables and measured attributes against Miaoshou rules."""
import re
from decimal import Decimal, InvalidOperation, ROUND_DOWN


def number(value):
    if type(value) not in (int, float, str) or len(str(value)) > 64:
        raise ValueError("数值格式无效")
    try:
        value = Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError("数值格式无效") from None
    if not value.is_finite() or abs(value.adjusted()) > 30:
        raise ValueError("数值超出支持范围")
    return value


def _precision(rule):
    p = rule.get("valuePrecision")
    if type(p) is int and (0 <= p <= 12 or p == 255):
        return p
    raise ValueError("妙手未提供可识别的数值精度")


def _as_json(value):
    return int(value) if value == value.to_integral_value() else float(value)


def _bounded(rule, value):
    value = number(value)
    if not number(rule.get("minValue")) <= value <= number(rule.get("maxValue")):
        raise ValueError("数值不在妙手允许范围内")
    p = _precision(rule)
    if p != 255 and value != value.quantize(Decimal(1).scaleb(-p)):
        raise ValueError("数值超出妙手允许的小数位数")
    return value


def table_rule(rule):
    return (rule.get("valueType") == "TABLE" and rule.get("valueUnit") == ["%"]
            and str(rule.get("valueInputSum")) in ("100", "100.0"))


def measured_rule(rule):
    units = rule.get("valueUnit")
    return (rule.get("valueType") == "STRING" and isinstance(units, list)
            and any(isinstance(u, str) and u.strip() for u in units)
            and rule.get("valueRule") == 2 and rule.get("propertyValueType") == 1)


def allowed_components(rule, parent_vids):
    options = {}
    duplicate = set()
    for option in rule.get("values") or []:
        if not isinstance(option, dict):
            continue
        vid = str(option.get("vid"))
        if not re.fullmatch(r"[1-9][0-9]*", vid):
            continue
        if vid in options:
            duplicate.add(vid)
        options[vid] = option
    return {vid: opt["name"] for vid, opt in options.items()
            if vid not in duplicate and isinstance(opt.get("name"), str) and opt["name"].strip()
            and (not opt.get("parentVidList") or any(str(v) in parent_vids for v in opt["parentVidList"]))}


def validate_values(rule, values, parent_vids):
    """Return canonical native draft rows; accept semantically equivalent native numeric strings."""
    if not isinstance(values, list) or not values or not all(isinstance(v, dict) for v in values):
        raise ValueError("缺少有效的属性值")
    if measured_rule(rule):
        if len(values) != 1:
            raise ValueError("数值属性只允许一个值")
        value = values[0]
        unit = value.get("valueUnit")
        if not unit or unit not in rule["valueUnit"]:
            raise ValueError("数值属性单位不属于当前规则")
        v = _bounded(rule, value.get("name"))
        if rule.get("name", "").startswith(("海绵厚度", "海绵密度")) and v <= 0:
            raise ValueError("海绵制品的厚度和密度必须大于零")
        return [{"vid": 0, "name": format(v.normalize(), "f"), "valueUnit": unit}]
    if not table_rule(rule):
        raise ValueError("妙手属性格式无法识别")
    options = allowed_components(rule, parent_vids)
    limit = rule.get("chooseMaxNum")
    if type(limit) is not int or not 1 <= len(values) <= limit:
        raise ValueError("成分数量超过妙手上限")
    result, seen, total = [], set(), Decimal(0)
    for value in values:
        vid = str(value.get("vid"))
        if vid in seen or vid not in options or value.get("name") != options[vid]:
            raise ValueError("成分项重复或不属于当前属性")
        if value.get("valueUnit") not in (None, "", "%"):
            raise ValueError("成分比例单位需为百分比")
        percent = _bounded(rule, value.get("numberValue"))
        if percent <= 0:
            raise ValueError("成分占比必须大于零")
        result.append({"vid": int(vid), "name": options[vid], "numberValue": _as_json(percent), "valueUnit": "%"})
        total += percent
        seen.add(vid)
    if total != 100:
        raise ValueError("该成分表的比例合计必须为 100%")
    return result


def composition(rule, components, parent_vids):
    """Ignore invalid options and prorate relative model weights to exactly 100% at rule precision."""
    options = allowed_components(rule, parent_vids)
    limit = rule.get("chooseMaxNum")
    if type(limit) is not int or limit < 1 or not options:
        raise ValueError("当前成分表没有合法的可选项")
    weights = {}
    for c in components if isinstance(components, list) else []:
        if not isinstance(c, dict):
            continue
        vid = str(c.get("vid"))
        if vid not in options or vid in weights or len(weights) >= limit:
            continue
        try:
            v = number(c.get("percent"))
        except ValueError:
            continue
        if v > 0:
            weights[vid] = v
    repaired = False
    if not weights:
        raise ValueError("缺少有效的成分和占比")
    p = _precision(rule)
    p = min(p, 6)
    total = sum(weights.values())
    if total == 100:
        rows = [{"vid": int(k), "name": options[k], "numberValue": _as_json(v)} for k, v in weights.items()]
        try:
            return validate_values(rule, rows, parent_vids), repaired
        except ValueError:
            pass
    # Largest-remainder rounding conserves the exact sum, independently for each template.
    ticks = 100 * 10**p
    shares = {k: v * ticks / total for k, v in weights.items()}
    counts = {k: int(v.to_integral_value(rounding=ROUND_DOWN)) for k, v in shares.items()}
    for k in sorted(shares, key=lambda k: shares[k] - counts[k], reverse=True)[:ticks - sum(counts.values())]:
        counts[k] += 1
    rows = [{"vid": int(k), "name": options[k], "numberValue": _as_json(Decimal(n).scaleb(-p))}
            for k, n in counts.items() if n]
    return validate_values(rule, rows, parent_vids), True
