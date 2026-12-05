"""Translate Coze's per-SKU millimetre measurements using Miaoshou's actual size template."""
from copy import deepcopy
from decimal import Decimal
import time

from .results import native_size_charts, positive_number


def coze_size_rows(result):
    chart = result.get("size_chart")
    if not isinstance(chart, dict) or not chart.get("rows"):
        return []
    if native_size_charts(result):
        return []  # The native proposal is already handled by build_return_draft.
    return chart["rows"]


def select_size_template(catalog, draft, report):
    templates = catalog.get("sizeTemplateList") if isinstance(catalog, dict) else None
    if not isinstance(templates, list) or not templates:
        raise ValueError("AI 已返回尺码数据，但妙手未提供该类目的尺码模板，请先在妙手维护模板。")
    if catalog.get("classType") != 0 or catalog.get("minSizeChartNum") not in (0, 1):
        raise ValueError("AI 返回了一份尺码表，无法核对该类目的多表或重点展示部件要求，请在妙手确认模板。")
    existing = draft.get("sizeCharts") or []
    if len(existing) > 1:
        raise ValueError("草稿已有多份尺码表，请先确认 AI 数据对应的模板。")
    current = existing[0] if existing else {}
    ids = {str(value) for value in (draft.get("sizeTemplateId"), current.get("sizeTemplateId"),
                                    report.get("sizeTemplateId")) if value}
    sources = {value for value in (current.get("sizeTemplateSource"), report.get("sizeTemplateSource")) if value}
    choices = [item for item in templates if isinstance(item, dict) and item.get("sizeTemplateSource") in ("erp", "api")
               and str(item.get("sizeTemplateId", "")).isdigit()
               and (not ids or ids == {str(item["sizeTemplateId"])})
               and (not sources or sources == {item["sizeTemplateSource"]})]
    if len(choices) != 1:
        raise ValueError("无法唯一确定 AI 尺码表对应的妙手模板，请在该草稿中选择尺码模板。")
    return choices[0]


def _sku_sizes(draft):
    dimensions = [attr for attr in draft.get("saleAttributes") or []
                  if str(attr.get("name", "")).strip().lower() in ("尺码", "尺寸", "大小", "size")]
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


def _column_name(name):
    name = str(name or "").strip().lower()
    return {"长": "长度", "length": "长度", "宽": "宽度", "width": "宽度", "高": "高度",
            "height": "高度", "胸围全围": "胸围"}.get(name, name)


def mapped_size_chart(rows, before, current, template, detail):
    tid = str(template["sizeTemplateId"])
    if not isinstance(detail, dict) or str(detail.get("sizeTemplateId")) != tid:
        raise ValueError("尺码模板详情与妙手所选模板不一致，请重新核对模板。")
    names = _sku_sizes(current)
    if str(before.get("cid")) != str(current.get("cid")) or _sku_sizes(before) != names:
        raise ValueError("商品类目或 SKU 尺码在生成后已修改，请重新生成后再回传。")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("AI 尺码表的行格式不完整。")
    if len(rows) != len(names) or {r.get("sku") for r in rows} != set(names):
        raise ValueError("AI 尺码表没有逐款覆盖当前 SKU，请核对缺失或重复的尺码行。")
    meta = detail.get("sizeSpecMeta") or {}
    raw = detail.get("sizeCharts") or {}
    if ((raw.get("sizeTemplateId") is not None and str(raw["sizeTemplateId"]) != tid)
            or raw.get("sizeTemplateSource") not in (None, template["sizeTemplateSource"])):
        raise ValueError("妙手返回的尺码模板来源或 ID 不一致，请重新核对。")
    group = detail.get("groupId")
    groups = meta.get("groupList")
    if not (groups == [] and group is None or group == 1 and isinstance(groups, list)
            and len(groups) == 1 and groups[0].get("id") == 1 and groups[0].get("name") == "尺码"):
        raise ValueError("尺码模板含地区或其他换算分组，AI 数据缺少对应分组值。")
    columns, seen_ids = {}, set()
    needed = set()
    for col in meta.get("elementList") or []:
        name = _column_name(col.get("name"))
        if not name or type(col.get("id")) is not int or col["id"] <= 0 or name in columns or col["id"] in seen_ids:
            raise ValueError("妙手尺码模板的列名或元素 ID 无法唯一对应。")
        columns[name] = col
        seen_ids.add(col["id"])
        if col.get("necessary"):
            needed.add(col["id"])
    ranges = raw.get("elementIdAndIsRangeMap") or {}
    mm_per_unit = {"mm": 1, "毫米": 1, "cm": 10, "厘米": 10, "m": 1000, "米": 1000,
                   "in": Decimal("25.4"), "inch": Decimal("25.4"), "英寸": Decimal("25.4")}
    existing = current.get("sizeCharts") or []
    chart = deepcopy(existing[0]) if existing else {}
    if chart.get("manualEntryIds") or not set(chart.get("elementIds") or []).issubset(seen_ids):
        raise ValueError("已有尺码表含自定义列或已变化的模板列，请先在妙手核对。")
    existing_items = chart.get("sizeItems") or []
    items = {item.get("sizeName"): item for item in existing_items}
    if len(items) != len(existing_items) or (items and set(items) != set(names.values())):
        raise ValueError("已有尺码表与在售 SKU 的尺码名称不一致，请先核对。")
    by_size = {}
    if len({r.get("scope") for r in rows}) != 1:
        raise ValueError("AI 尺码表混用了不同测量部位，请核对商品或人体尺寸。")
    for row in rows:
        if row.get("scope") not in ("商品", "人体") or not isinstance(row.get("cells"), list) or not row["cells"]:
            raise ValueError("AI 尺码表需要商品或人体测量值，无法使用包装长宽高。")
        cells = {}
        for cell in row["cells"]:
            if not isinstance(cell, dict):
                raise ValueError("AI 尺码行中缺少列名和测量值。")
            name = _column_name(cell.get("field"))
            col = columns.get(name)
            value = positive_number(cell.get("mm"))
            if not col or value is None:
                raise ValueError("尺码值或妙手模板对应列不明确：" + name)
            target = f"{template.get('name', '')} {col.get('name', '')}".lower()
            body_column = any(token in target for token in ("人体", "净体", "身体", "body measurement"))
            if (row["scope"] == "人体") != body_column:
                raise ValueError("AI 的测量部位与尺码模板不符，请区分人体和商品成品尺寸：" + name)
            cid = col["id"]
            unit = str(col.get("unit", "")).strip().lower()
            if (cid in cells or unit not in mm_per_unit or ranges.get(str(cid)) is not False):
                raise ValueError("尺码列重复、单位未知或要求填写范围：" + name)
            cells[cid] = format((value / mm_per_unit[unit]).normalize(), "f")
        size = names[row["sku"]]
        if size in by_size and by_size[size] != cells:
            raise ValueError("不同 SKU 对同一尺码给出了不同数值：" + size)
        by_size[size] = cells
    all_ids = set(next(iter(by_size.values())))
    if any(set(cells) != all_ids for cells in by_size.values()):
        raise ValueError("各尺码行的列不一致，请补齐缺少的数据。")
    ids = list(dict.fromkeys([*(chart.get("elementIds") or []),
                              *(col["id"] for col in columns.values() if col["id"] in all_ids)]))
    if not needed.issubset(ids):
        raise ValueError("AI 尺码数据未覆盖妙手模板的全部必填列。")
    output = []
    for size, cells in by_size.items():
        item = items.get(size, {"sizeName": size, "groupValueList": [{"groupId": 1}] if group else [],
                                "groupIdAndValueMap": {}})
        values = {v["elementId"]: v["elementValue"] for v in item.get("elementValueList") or []}
        values.update(cells)
        if set(ids) != set(values):
            raise ValueError("已有尺码表缺少对应数值，请先核对：" + size)
        item["elementValueList"] = [{"elementId": i, "elementValue": values[i]} for i in ids]
        output.append(item)
    chart.update(sizeTemplateId=tid, sizeTemplateSource=template["sizeTemplateSource"],
                 sizeTemplateUniqueId=chart.get("sizeTemplateUniqueId") or raw.get("sizeTemplateUniqueId")
                 or str(time.time_ns() // 1_000_000),
                 elementIds=ids, sizeItems=output)
    if existing != (before.get("sizeCharts") or []) and existing != [chart]:
        raise ValueError("妙手尺码表在生成后已修改，请重新生成后再回传。")
    return [chart]
