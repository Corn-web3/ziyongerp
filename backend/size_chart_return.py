"""Map SKU measurements and independent product size charts to Miaoshou's size template."""
from copy import deepcopy
from decimal import Decimal
import re
import time
import unicodedata

from .results import native_size_charts, positive_number
from .size_templates import (active_template_columns, _column_name, native_group_ids,
                             native_unit_factor, select_size_template)


def coze_size_rows(result):
    chart = result.get("size_chart")
    if not isinstance(chart, dict):
        return []
    if chart.get("ready_for_writeback") is False and chart.get("generation_complete") is not True:
        return []
    if native_size_charts(result):
        return []  # The native proposal is already handled by build_return_draft.
    return chart.get("rows") or chart.get("size_rows") or []


def _variant_labels(draft, axes):
    """Coze joins the active non-size option names in sale-attribute order."""
    keys = list(draft.get("skuMap") or {})
    active = [axis["values"] for axis in axes if axis.get("values")]
    if not active:
        return {keys[0]: "均码"} if len(keys) == 1 else {}
    labels = {}
    for key in keys:
        tokens = set(key.strip(";").split(";")) - {""}
        used, parts = set(), []
        for values in active:
            matches = [v for v in values if v.get("skuKey") in tokens]
            if len(matches) != 1 or not str(matches[0].get("name") or "").strip():
                return {}
            option = matches[0]
            used.add(option["skuKey"])
            parts.append(str(option["name"]).strip())
        if used != tokens or len(used) != len(parts):
            return {}
        labels[key] = " / ".join(parts)
    normalized = {unicodedata.normalize("NFKC", label).casefold() for label in labels.values()}
    return labels if len(normalized) == len(labels) else {}


def _sku_sizes(draft, *, optional=False, product_labels=()):
    axes = draft.get("saleAttributes") or []
    dimensions = [attr for attr in axes
                  if str(attr.get("name", "")).strip().lower() in ("尺码", "尺寸", "大小", "size")
                  or str(attr.get("feature", "")) == "2"]
    if not dimensions or len(dimensions) == 1 and not dimensions[0].get("values"):
        if optional and not product_labels:
            return {}
        variants = _variant_labels(draft, [a for a in axes if a not in dimensions])
        if optional:
            # A supplier chart may legitimately list S/M even if sale options only list colours.
            if not {_size_key(v) for v in product_labels if isinstance(v, str)}.intersection(
                    _size_key(v) for v in variants.values()):
                return {}
        elif not variants:
            raise ValueError("没有已选尺码，且无法用在售款式选项唯一对应每个 SKU。")
        return variants
    if len(dimensions) != 1:
        raise ValueError("无法从妙手销售规格中唯一确定尺码，请核对尺码选项。")
    names = {}
    for key in draft.get("skuMap") or {}:
        tokens = key.strip(";").split(";")
        matches = [v.get("name") for v in dimensions[0].get("values") or []
                   if v.get("skuKey") in tokens and isinstance(v.get("name"), str) and v["name"].strip()]
        if len(matches) != 1:
            raise ValueError("AI 尺码行无法对应到妙手的 SKU 尺码选项：" + key)
        names[key] = matches[0]
    return names


_SIZE_TOKEN = r"(?:(?:\d+X|X*)[LS]|M)"
_SIZE_KEY_RE = re.compile(
    rf"({_SIZE_TOKEN}(?:\s*/\s*{_SIZE_TOKEN})*)"
    rf"(?:\s*[码号].*|\s*[:|(\[【].*|\s*[\u4e00-\u9fff].*"
    rf"|\s+(?![/\-~—–+&]\s*{_SIZE_TOKEN}(?![A-Z0-9])).+)?"
)


def _size_key(name):
    text = unicodedata.normalize("NFKC", name).strip().upper()
    # Sellers often append dimensions/weight notes after colons, brackets, 码/号, or spaces.
    # Keep compound sizes such as S/M whole and never match a short size inside an English word.
    label = re.sub(r"^(?:尺码|尺寸|SIZE)\s*:?\s*(?=\S)", "", text)
    code = _SIZE_KEY_RE.fullmatch(label)
    if not code:
        return text
    parts = re.split(r"\s*/\s*", code[1])
    return "/".join(str(len(p) - 1) + p[-1] if re.fullmatch(r"X{2,}[LS]", p) else p for p in parts)


def _product_row_names(rows, names):
    expected = set(names.values())
    result = []
    by_key = {}
    for name in expected:
        by_key.setdefault(_size_key(name), []).append(name)
    for row in rows:
        label = row.get("size")
        if not isinstance(label, str) or not label.strip():
            raise ValueError("商品尺码表缺少尺码名称。")
        label = label.strip()
        if expected and label not in expected:
            matches = by_key.get(_size_key(label), [])
            if len(matches) != 1:
                raise ValueError("商品尺码无法与妙手在售尺码唯一对应：" + label)
            label = matches[0]
        result.append(label)
    if len(set(result)) != len(rows) or expected and set(result) != expected:
        raise ValueError("商品尺码行重复或与妙手在售尺码不一致，请核对尺码名称。")
    return result


def _measurement_value(col, cell, scope, template_name):
    """A gram is never interchangeable with a millimetre, including legacy AI cells."""
    target = f"{template_name} {col['name']}".lower()
    body_measurement = any(token in target for token in ("人体", "净体", "身体", "body measurement"))
    if (scope == "人体") != body_measurement:
        raise ValueError("AI 的测量部位与尺码模板不符，请区分人体和商品成品尺寸：" + col["name"])
    net_weight = _column_name(col["name"]) == "净重"
    field, other = ("g", "mm") if net_weight else ("mm", "g")
    value = positive_number(cell.get(field))
    factor = native_unit_factor(col)
    if value is None or cell.get(other) is not None or not factor:
        raise ValueError("尺码值无效或测量单位与妙手模板不一致：" + col["name"])
    if col.get("isRange") is not False:
        raise ValueError("尺码列要求填写范围或未返回范围规则：" + col["name"])
    return format((value / factor).normalize(), "f")


def _add_sku_net_weights(by_size, names, current, col, estimated_sizes):
    current_skus = current.get("skuMap") or {}
    grouped = {}
    for sku, name in names.items():
        grouped.setdefault(name, []).append(current_skus[sku])
    if not names and len(by_size) == 1:
        grouped[next(iter(by_size))] = list(current_skus.values())
    cid = col["id"]
    factor = native_unit_factor(col)
    if not factor or col.get("isRange") is not False:
        raise ValueError("净重列单位或范围规则无法核对。")
    for name, variants in grouped.items():
        weights = {positive_number(sku.get("netWeight")) for sku in variants}
        known = weights - {None}
        if len(known) > 1:
            raise ValueError("同一尺码的 SKU 净重不同，无法写成一个尺码值：" + name)
        cells = by_size[name]
        if known:
            weight = next(iter(known))
            if cid in cells and weight != Decimal(cells[cid]) * factor:
                raise ValueError("尺码表净重与妙手该尺码的 SKU 净重不一致：" + name)
            if None not in weights:
                cells[cid] = format((weight / factor).normalize(), "f")
        if cid in cells:
            gross = [positive_number(v.get("weight")) for v in variants]
            net_weight = Decimal(cells[cid]) * factor
            if any(v is not None and net_weight > v for v in gross):
                raise ValueError("尺码表净重大于该尺码 SKU 的毛重：" + name)
            if name in estimated_sizes and not known and net_weight in gross:
                raise ValueError("推断净重须低于同尺码 SKU 的毛重：" + name)


def mapped_size_chart(rows, before, current, template, detail, *, product_level=False):
    labels = [row.get("size") for row in rows if isinstance(row, dict)] if product_level and isinstance(rows, list) else []
    if (str(before.get("cid")) != str(current.get("cid"))
            or _sku_sizes(before, optional=product_level, product_labels=labels)
            != _sku_sizes(current, optional=product_level, product_labels=labels)):
        raise ValueError("商品类目或 SKU 尺码在生成后已修改，请重新生成后再回传。")
    active = active_template_columns(template, detail)
    group_ids = native_group_ids(detail)
    items = mapped_size_items(rows, current, template, active, group_ids, product_level=product_level)
    existing = current.get("sizeCharts") or []
    chart = deepcopy(existing[0]) if existing else {}
    chart.update(sizeTemplateId=str(template["sizeTemplateId"]), sizeTemplateSource=template["sizeTemplateSource"],
                 sizeTemplateUniqueId=chart.get("sizeTemplateUniqueId") or str(time.time_ns() // 1_000_000),
                 elementIds=[col["id"] for col in active], sizeItems=items)
    if existing != (before.get("sizeCharts") or []) and existing != [chart]:
        raise ValueError("妙手尺码表在生成后已修改，请重新生成后再回传。")
    return [chart]


def mapped_size_items(rows, current, template, active, group_ids=(), *, product_level):
    """Use the same row coverage, measurements and SKU evidence at generation and save time."""
    if not isinstance(rows, list) or not rows or not all(isinstance(row, dict) for row in rows):
        raise ValueError("AI 尺码表的行格式不完整。")
    labels = [row.get("size") for row in rows] if product_level else []
    names = _sku_sizes(current, optional=product_level, product_labels=labels)
    if product_level:
        row_names = _product_row_names(rows, names)
    else:
        if len(rows) != len(names) or {r.get("sku") for r in rows} != set(names):
            raise ValueError("AI 尺码表没有逐款覆盖当前 SKU，请核对缺失或重复的尺码行。")
        row_names = [names[r["sku"]] for r in rows]

    columns = {_column_name(col["name"]): col for col in active}
    if len(columns) != len(active):
        raise ValueError("妙手尺码模板的列名无法唯一对应。")
    existing = current.get("sizeCharts") or []
    chart = existing[0] if existing else {}
    if chart.get("manualEntryIds"):
        raise ValueError("尺码表含自定义输入列，请先核对。")
    if not set(chart.get("elementIds") or []).issubset(col["id"] for col in active):
        raise ValueError("已有尺码表的列与当前模板不一致，请先核对。")
    existing_items = chart.get("sizeItems") or []
    items = {item.get("sizeName"): deepcopy(item) for item in existing_items}
    if len(items) != len(existing_items) or not set(items).issubset(row_names):
        raise ValueError("已有尺码表与在售 SKU 的尺码名称不一致，请先核对。")
    by_size = {}
    estimated_net_sizes = set()
    if len({r.get("scope") for r in rows}) != 1:
        raise ValueError("AI 尺码表混用了不同测量部位，请核对商品或人体尺寸。")
    for row, size in zip(rows, row_names):
        if row.get("scope") not in ("商品", "人体") or not isinstance(row.get("cells"), list) or not row["cells"]:
            raise ValueError("AI 尺码表需要商品或人体测量值，无法使用包装长宽高。")
        cells = {}
        for cell in row["cells"]:
            if not isinstance(cell, dict):
                raise ValueError("AI 尺码行中缺少列名和测量值。")
            name = _column_name(cell.get("field"))
            col = columns.get(name)
            if not col:
                raise ValueError("尺码值或妙手模板对应列不明确：" + name)
            cid = col["id"]
            if cid in cells:
                raise ValueError("AI 尺码表的列重复：" + name)
            cells[cid] = _measurement_value(col, cell, row["scope"], template.get("name", ""))
            if name == "净重" and cell.get("basis") == "estimated":
                estimated_net_sizes.add(size)
        if size in by_size and by_size[size] != cells:
            raise ValueError("不同 SKU 对同一尺码给出了不同数值：" + size)
        by_size[size] = cells

    net = columns.get("净重")
    if net:
        _add_sku_net_weights(by_size, names, current, net, estimated_net_sizes)

    # The native editor starts with the template's selected elementIds and appends
    # all required columns. Never copy the template's example row measurements.
    ids = [col["id"] for col in active]
    output = []
    missing_by_field = {}
    for size, cells in by_size.items():
        item = items.get(size, {"sizeName": size, "groupValueList": [{"groupId": i} for i in group_ids],
                                "groupIdAndValueMap": {}})
        values = {v["elementId"]: v["elementValue"] for v in item.get("elementValueList") or []}
        if product_level and any(values.get(i) not in (None, "") and
                                 positive_number(values[i]) != positive_number(value) for i, value in cells.items()):
            raise ValueError("生成值与妙手尺码表现有数值不同，请先核对：" + size)
        values.update(cells)
        must_fill = [col for col in active if col.get("necessary")] or active
        for col in must_fill:
            if positive_number(values.get(col["id"])) is None:
                missing_by_field.setdefault(col["name"], []).append(size)
        if set(values) - set(ids):
            raise ValueError("已有尺码表含当前模板未选用的列，请先核对：" + size)
        item["elementValueList"] = [{"elementId": i, "elementValue": values.get(i, "")} for i in ids]
        output.append(item)
    if missing_by_field:
        gaps = "；".join(f"{field}（{'、'.join(sizes)}）" for field, sizes in missing_by_field.items())
        raise ValueError(f"尺码表缺少妙手模板必填值：{gaps}。请按当前模板重新执行后再回传。")
    return output
