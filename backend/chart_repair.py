"""Repair only missing measurements in a required size chart, grouped by sale size."""
from collections import Counter
from copy import deepcopy

from .results import populated_native_chart, positive_number
from .size_chart_return import _size_key, _sku_sizes, mapped_size_items
from .size_templates import _column_name, _measurement_subjects, native_unit_factor


def _weight_bounds(draft, sku_sizes, sizes):
    variants = {size: [] for size in sizes}
    for sku, record in (draft.get("skuMap") or {}).items():
        size = sku_sizes.get(sku)
        if size is None and len(sizes) == 1:
            size = sizes[0]
        if size in variants:
            variants[size].append(record)
    bounds, measured = {}, {}
    for size, records in variants.items():
        gross = [v for row in records if (v := positive_number(row.get("weight"))) is not None]
        if gross:
            bounds[size] = min(gross)
        known = {v for row in records if (v := positive_number(row.get("netWeight"))) is not None}
        if len(known) > 1 or (known and gross and max(known) > min(gross)):
            raise ValueError("同尺码 SKU 的净重或毛重资料冲突：" + size)
        if known:
            measured[size] = known.pop()
    return bounds, measured


def _chart_inputs(chart, draft, template):
    """Merge repeated colours by sale size, keeping measurements with their provenance."""
    active = template["columns"]
    columns = {_column_name(col["name"]): col for col in active}
    if not columns or len(columns) != len(active) or any(
        not native_unit_factor(col) or col.get("isRange") is not False for col in active
    ):
        raise ValueError("模板包含无法唯一映射的测量列")
    scopes = {_measurement_subjects(template.get("name", "") + " " + col["name"]) for col in active}
    parts = {"人体" if "body" in subject else "商品" for subject in scopes}
    if len(parts) != 1 or any("package" in s for s in scopes):
        raise ValueError("模板测量部位不明确")
    scope = parts.pop()

    rows = chart.get("rows") or []
    product_rows = chart.get("size_rows") or []
    native = draft.get("sizeCharts") or []
    labels = [row["size"] for row in product_rows]
    if not labels and len(native) == 1:
        labels = [row["sizeName"] for row in native[0].get("sizeItems") or []]
    sku_sizes = _sku_sizes(draft, optional=not rows and bool(labels), product_labels=labels)
    sizes = list(dict.fromkeys(sku_sizes.values()))
    if not sizes:
        sizes = list(dict.fromkeys(row["size"] for row in product_rows))
    if not sizes or not all(isinstance(size, str) and size.strip() for size in sizes):
        raise ValueError("缺少可对应的商品尺码")
    bounds, measured = _weight_bounds(draft, sku_sizes, sizes)
    existing = {size: {} for size in sizes}

    def save(size, col, cell):
        name = _column_name(col["name"])
        unit = "g" if name == "净重" else "mm"
        value = positive_number(cell.get(unit))
        if value is None or cell.get("mm" if unit == "g" else "g") is not None:
            if cell.get("basis") == "reported":
                raise ValueError(f"{size} 的实测{col['name']}缺少有效的 {unit} 单位值")
            if col.get("necessary"):
                return  # Invalid measurement can be re-requested with the correct unit.
            raise ValueError("选填列有无效值")
        if unit == "g" and size in bounds and (value > bounds[size] or
                (cell.get("basis") == "estimated" and value == bounds[size])):
            if cell.get("basis") == "reported":
                raise ValueError(f"{size} 的实测净重大于该尺码毛重，请核实原始资料")
            return
        if name in existing[size]:
            previous = existing[size][name]
            if positive_number(previous[unit]) != value:
                if previous.get("basis") == "estimated" and cell.get("basis") == "reported":
                    existing[size][name] = cell
                    return
                if previous.get("basis") == "reported" and cell.get("basis") == "estimated":
                    return
                raise ValueError("同一尺码存在相互矛盾的测量值：" + size)
            if previous.get("basis") == "reported" or cell.get("basis") != "reported":
                return
        existing[size][name] = cell

    def add_row(size, row):
        if size not in existing or row.get("scope") != scope or not isinstance(row.get("cells"), list):
            raise ValueError("尺码行或测量部位与模板不匹配")
        seen = set()
        for cell in row["cells"]:
            name = _column_name(cell["field"])
            if name not in columns or name in seen:
                raise ValueError("未知或重复的尺码测量列：" + name)
            seen.add(name)
            save(size, columns[name], cell)

    seen_skus = set()
    for row in rows:
        sku = row["sku"]
        if sku not in sku_sizes or sku in seen_skus:
            raise ValueError("SKU 尺码标识不唯一")
        seen_skus.add(sku)
        add_row(sku_sizes[sku], row)
    seen_sizes = set()
    for row in product_rows:
        label = row["size"].strip()
        matches = [label] if label in existing else [s for s in sizes if _size_key(s) == _size_key(label)]
        if len(matches) != 1 or matches[0] in seen_sizes:
            raise ValueError("尺码无法唯一对应：" + label)
        seen_sizes.add(matches[0])
        add_row(matches[0], row)

    # An existing size table belongs to this product. Template example rows do not.
    if len(native) > 1:
        raise ValueError("草稿有多份尺码表")
    if native:
        table = native[0]
        if table.get("manualEntryIds") or any(table.get(key) and str(table[key]) != str(template.get(key))
                                               for key in ("sizeTemplateId", "sizeTemplateSource")):
            raise ValueError("草稿尺码表绑定或字段与模板不同")
        by_id = {col["id"]: col for col in active}
        if set(table.get("elementIds") or []) - by_id.keys():
            raise ValueError("草稿尺码表存在模板外字段")
        seen_sizes.clear()
        for row in table.get("sizeItems") or []:
            size = row["sizeName"]
            if size not in existing or size in seen_sizes:
                raise ValueError("草稿尺码名称与销售规格不符")
            seen_sizes.add(size)
            for original in row.get("elementValueList") or []:
                col = by_id[original["elementId"]]
                value = positive_number(original.get("elementValue"))
                if value is not None:
                    unit = "g" if _column_name(col["name"]) == "净重" else "mm"
                    save(size, col, {"field": col["name"], unit: str(value * native_unit_factor(col)),
                                     "basis": "reported", "reason": "妙手草稿尺码表现有测量值"})

    if "净重" in columns:
        for size, value in measured.items():
            save(size, columns["净重"], {"field": columns["净重"]["name"], "g": str(value),
                                        "basis": "reported", "reason": "妙手该尺码 SKU 已记录的净重"})
    return columns, scope, sku_sizes, bounds, existing


def _accept_estimates(report, pending, existing):
    candidates = report.get("cells") if isinstance(report, dict) else None
    errors = dict.fromkeys(pending, "没有返回此项，请按编号填写数值和推断依据")
    if not isinstance(candidates, list):
        return errors
    counts = Counter(c["id"] for c in candidates if isinstance(c, dict) and isinstance(c.get("id"), str))
    for item in candidates:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        task = pending.get(item["id"])
        if not task:
            continue
        if counts[item["id"]] != 1:
            errors[item["id"]] = "编号重复，请为该尺码仅返回一个值"
            continue
        unit = task["unit"]
        value = positive_number(item.get(unit))
        reason = item.get("reason")
        if (value is None or item.get("mm" if unit == "g" else "g") is not None
                or item.get("unit", unit) != unit):
            wrong = "mm" if unit == "g" else "g"
            errors[item["id"]] = f'请按 {unit} 使用字段名 "{unit}" 返回一个正数（不要使用 "{wrong}"）'
            continue
        if not isinstance(reason, str) or not reason.strip():
            errors[item["id"]] = "缺少估算依据"
            continue
        if unit == "g" and task.get("gross_upper_g") and value >= positive_number(task["gross_upper_g"]):
            errors[item["id"]] = f"净重估值须低于同尺码已知毛重 {task['gross_upper_g']} g"
            continue
        existing[task["size"]][_column_name(task["field"])] = {
            "field": task["field"], unit: item[unit], "basis": "estimated", "reason": reason.strip()[:400]}
        del pending[item["id"]]
        del errors[item["id"]]
    return errors


def _incomplete(result, chart, issue):
    return {**result, "size_chart": {**chart, "generation_complete": False, "ready_for_writeback": False,
                                    "status": "待核实", "issues": [issue]}}


def repair_required_chart(result, draft, rules, estimate=None):
    """Call estimate(context) for missing supported cells only. A result is ready only after mapping."""
    rules = rules or {}
    chart = result.get("size_chart") or {}
    template = rules.get("sizeChartTemplate") or {}
    if (not isinstance(chart, dict) or template.get("status") != "selected"
            or not (rules.get("requiredSizeChart") is True or chart.get("required") is True)
            or result.get("writeback")
            or any(chart.get(k) and str(chart[k]) != str(template.get(k))
                   for k in ("sizeTemplateId", "sizeTemplateSource"))):
        return result
    try:
        reuse = chart.get("status") == "沿用妙手已有尺码表"
        complete_native = False
        if reuse:
            # With an existing chart the source of truth is the current draft. Only
            # add missing values when every row can be tied to an actual sale size.
            native = draft.get("sizeCharts") or []
            labels = [row["sizeName"] for row in native[0].get("sizeItems") or []] if len(native) == 1 else []
            names = set(_sku_sizes(draft, optional=bool(labels), product_labels=labels).values())
            if len(native) == 1 and populated_native_chart(native, template=template):
                labels = [row["sizeName"] for row in native[0]["sizeItems"]]
                if not names:
                    return result
                complete_native = len(labels) == len(names) and names == set(labels)
            if not names:
                return _incomplete(result, chart, "草稿原表缺少必填值，无法与在售尺码唯一对应")
        autofill_active = isinstance(rules.get("saleSizeAutofill"), dict) and rules["saleSizeAutofill"].get("status") in ("autofill", "split")
        source_chart = {} if reuse else ({**chart, "rows": []} if autofill_active and chart.get("size_rows") else chart)
        columns, scope, sku_sizes, bounds, existing = _chart_inputs(source_chart, draft, template)
        if complete_native:
            return result
    except ValueError as exc:
        return _incomplete(result, chart, str(exc))
    except (AttributeError, KeyError, TypeError):
        return _incomplete(result, chart, "商品尺码、模板或测量行格式不完整，无法安全补齐")
    pending = {}
    issues = []
    required_columns = [key for key, col in columns.items() if col.get("necessary")]
    for size, cells in existing.items():
        # When a template marks every selected column optional (necessary=False),
        # Miaoshou SAVE still validates every selected elementValue as non-empty.
        needed = required_columns or list(columns)
        for key in needed:
            if key in cells:
                continue
            col = columns[key]
            unit = "g" if key == "净重" else "mm"
            if unit == "g" and rules.get("allowEstimatedNetWeight") is not True:
                issues.append(f"{size} {col['name']}（未启用净重估算）")
                continue
            task_id = f"c{len(pending) + 1}"
            task = {"id": task_id, "size": size, "field": col["name"], "unit": unit}
            if unit == "g" and size in bounds:
                task["gross_upper_g"] = str(bounds[size])
            pending[task_id] = task

    def size_rows():
        return [{"size": size, "scope": scope, "cells": list(cells.values())} for size, cells in existing.items()]

    attempts = 0
    errors = {}
    while pending and estimate and attempts < 2 and not issues:
        attempts += 1
        context = {"title": draft.get("title") or result.get("source_title", ""),
                   "category": result.get("category") or draft.get("categoryName", ""),
                   "template": template.get("name", ""), "known": size_rows(), "missing": list(pending.values())}
        if errors:
            context["previous_errors"] = errors
        errors = _accept_estimates(estimate(deepcopy(context)), pending, existing)

    gaps = issues + [f"{t['size']} {t['field']}" for t in pending.values()]
    proposed = size_rows()
    if not gaps:
        try:
            mapped_size_items(proposed, draft, template, template["columns"], product_level=True)
        except ValueError as exc:
            return _incomplete(result, chart, str(exc))
        except (AttributeError, TypeError, KeyError):
            return _incomplete(result, chart, "尺码表补齐后未通过妙手字段格式校验")
    # Keep non-chart results untouched. Rows for colours continue to reference their correct sale size.
    out = dict(chart)
    sources = Counter(cell.get("basis") for row in proposed for cell in row["cells"])
    stats = dict(chart["estimation"]) if isinstance(chart.get("estimation"), dict) else {}
    stats.update(estimated_cells=sources["estimated"], reported_cells=sources["reported"])
    if attempts:
        stats["repair_attempts"] = attempts
    out.update(size_rows=proposed,
               rows=[{"sku": sku, "scope": scope, "cells": list(existing[size].values())}
                     for sku, size in sku_sizes.items()] if chart.get("rows") else [],
               sizeTemplateId=template["sizeTemplateId"], sizeTemplateSource=template["sizeTemplateSource"],
               generation_complete=not gaps, ready_for_writeback=not gaps,
               status="待核实" if gaps else "可生成尺码表", estimation=stats,
               issues=["仍缺必填尺码值：" + "、".join(gaps)] if gaps else [], writeback_issues=[])
    if chart.get("issues"):
        previous = list(chart.get("discovery_issues") or [])
        out["discovery_issues"] = previous + [issue for issue in chart["issues"] if issue not in previous]
    repaired = {**result, "size_chart": out}
    if not gaps and isinstance(result.get("review_questions"), list) and chart.get("issues"):
        resolved = "尺码表：" + "；".join(item for item in chart["issues"][:6] if isinstance(item, str))
        repaired["review_questions"] = [item for item in result["review_questions"] if item != resolved]
    return repaired
