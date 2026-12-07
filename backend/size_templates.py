"""Resolve a Miaoshou size template for one product, using its active column definitions."""
from decimal import Decimal
import re
import unicodedata


def _column_name(name):
    name = unicodedata.normalize("NFKC", str(name or "")).strip().lower()
    return {"长": "长度", "length": "长度", "宽": "宽度", "width": "宽度", "高": "高度",
            "height": "高度", "胸围全围": "胸围", "chest": "胸围", "领围": "颈围", "neck": "颈围",
            "back length": "背长", "net weight": "净重", "netweight": "净重", "商品净重": "净重",
            "产品净重": "净重", "净重量": "净重"}.get(name, name)


_MM_PER_UNIT = {"mm": 1, "毫米": 1, "cm": 10, "厘米": 10, "公分": 10, "m": 1000, "米": 1000,
                **dict.fromkeys(("in", "inch", "inches", "英寸"), Decimal("25.4"))}
_G_PER_UNIT = {"g": 1, "克": 1, "kg": 1000, "千克": 1000, "公斤": 1000}


def native_unit_factor(column):
    units = _G_PER_UNIT if _column_name(column["name"]) == "净重" else _MM_PER_UNIT
    return units.get(unicodedata.normalize("NFKC", str(column.get("unit", ""))).strip().lower())


def native_group_ids(definition):
    """Ordinary chart groups serialize as one placeholder per native group, in server order."""
    groups = (definition.get("sizeSpecMeta") or {}).get("groupList")
    group = definition.get("groupId")
    if groups == [] and group is None:
        return []
    if group == 1 and isinstance(groups, list) and all(isinstance(g, dict) for g in groups):
        ids = [g.get("id") for g in groups]
        supported = {1: "尺码", 101: "自定义尺码", 201: "无规格默认尺码"}
        if (ids and all(type(i) is int for i in ids) and len(set(ids)) == len(ids)
                and all(g["id"] in supported and supported[g["id"]] == g.get("name") for g in groups)):
            return ids
    raise ValueError("尺码模板含地区或其他换算分组，AI 数据缺少对应分组值。")


class NoSizeTemplateError(ValueError):
    """Miaoshou returned no size-chart templates for this category."""


class IncompatibleSizeTemplateError(ValueError):
    """Miaoshou returned templates for this category, but none are compatible with this product."""
    def __init__(self, message, *, compatible_columns=(), incompatible_columns=(),
                 recommended_columns=(), existing_templates=()):
        super().__init__(message)
        self.compatible_columns = list(compatible_columns)
        self.incompatible_columns = list(incompatible_columns)
        self.recommended_columns = list(recommended_columns)
        self.existing_templates = list(existing_templates)


class MalformedSizeTemplateError(ValueError):
    """Miaoshou returned malformed or inconsistent template definition data."""


class AmbiguousSizeTemplateError(ValueError):
    """Several equally ranked, compatible templates require a human decision."""
    def __init__(self, matches):
        self.choices = [{"sizeTemplateId": str(t["sizeTemplateId"]), "sizeTemplateSource": t["sizeTemplateSource"],
                         "name": str(t.get("name") or "")} for t, _, _ in matches]
        labels = "、".join(t["name"] or t["sizeTemplateId"] for t in self.choices)
        super().__init__("无法唯一确定适合本商品的妙手尺码模板，请选择一个模板：" + labels)


def _candidates(catalog, draft, report):
    templates = catalog.get("sizeTemplateList") if isinstance(catalog, dict) else None
    if not isinstance(templates, list):
        raise ValueError("妙手返回的尺码模板列表格式异常，请重新获取类目模板。")
    if not templates:
        raise NoSizeTemplateError("妙手未提供该类目的尺码模板，请在妙手产品模板中创建适用于该类目的尺码表模板后再回传。")
    if catalog.get("classType") != 0 or catalog.get("minSizeChartNum") not in (0, 1):
        raise ValueError("该类目使用多表或重点展示部件，请先确认对应的尺码表。")
    charts = draft.get("sizeCharts") or []
    if len(charts) > 1:
        raise ValueError("草稿已有多份尺码表，请先确认 AI 数据对应的模板。")
    current = charts[0] if charts else {}
    ids = {str(v) for v in (draft.get("sizeTemplateId"), current.get("sizeTemplateId"),
                            report.get("sizeTemplateId")) if v}
    sources = {v for v in (draft.get("sizeTemplateSource"), current.get("sizeTemplateSource"),
                           report.get("sizeTemplateSource")) if v}
    choices = {}
    for entry in templates:
        if not isinstance(entry, dict):
            continue
        source, tid = entry.get("sizeTemplateSource"), str(entry.get("sizeTemplateId", ""))
        if source in ("erp", "api") and re.fullmatch(r"[1-9][0-9]*", tid):
            if (not ids or ids == {tid}) and (not sources or sources == {source}):
                choices[(source, tid)] = entry
    if not choices:
        raise ValueError("草稿或本次生成指定的尺码模板与妙手当前类目模板不一致，请重新获取类目模板。")
    return list(choices.values())


def select_size_template(catalog, draft, report):
    """Select by existing bindings when called without a template-detail lookup."""
    choices = _candidates(catalog, draft, report)
    if len(choices) != 1:
        raise ValueError("无法唯一确定模板，需要核对各候选模板的有效列。")
    return choices[0]


def active_template_columns(template, definition):
    tid, source = str(template["sizeTemplateId"]), template["sizeTemplateSource"]
    if not isinstance(definition, dict) or str(definition.get("sizeTemplateId")) != tid:
        raise MalformedSizeTemplateError("尺码模板详情与妙手所选模板不一致，请重新核对模板。")
    chart = definition.get("sizeCharts") or {}
    if chart.get("manualEntryIds"):
        raise ValueError("尺码模板含自定义输入列，请先核对对应字段。")
    if (str(chart.get("sizeTemplateId") or tid) != tid
            or chart.get("sizeTemplateSource") not in (None, source)):
        raise MalformedSizeTemplateError("妙手返回的尺码模板来源或 ID 不一致。")
    ranges = chart.get("elementIdAndIsRangeMap") or {}
    elements = (definition.get("sizeSpecMeta") or {}).get("elementList") or []
    by_id = {}
    for col in elements:
        if (not isinstance(col, dict) or type(col.get("id")) is not int or col["id"] <= 0
                or col["id"] in by_id or not isinstance(col.get("name"), str) or not col["name"].strip()):
            raise MalformedSizeTemplateError("妙手尺码模板的列名或元素 ID 无法唯一对应。")
        by_id[col["id"]] = col
    selected = chart.get("elementIds")
    if selected is None:
        selected = [cid for cid in by_id if str(cid) in ranges]
    if not isinstance(selected, list) or any(type(i) is not int or i not in by_id for i in selected):
        raise MalformedSizeTemplateError("妙手尺码模板已选列和列定义不一致。")
    active = dict.fromkeys([*selected, *(i for i, col in by_id.items() if col.get("necessary"))])
    if not active:
        raise ValueError("妙手未返回该尺码模板的有效列。")
    return [{**{k: by_id[i].get(k) for k in ("id", "name", "unit", "necessary")},
             "isRange": ranges.get(str(i))} for i in active]


def _text(value):
    return unicodedata.normalize("NFKC", str(value or "")).strip().casefold()


def _pet_species(text):
    return {animal for animal, pattern in (("猫", "猫"), ("狗", "[狗犬]")) if re.search(pattern, text)}


def _name_match_rank(template, draft, report):
    name = _text(template.get("name")).rstrip("。. ")
    name = re.sub(r"(?:尺码表模板|尺码模板|尺码表|模板)$", "", name).rstrip("。. ")
    if len(name) < 2:
        return 0
    title = _text(draft.get("title"))
    if name in title:
        return 3
    # Titles often put the animal and the product type in separate phrases,
    # e.g. “狗狗床宠物沙发”. Require both, and an unambiguous animal in the title.
    pet = re.fullmatch(r"(狗狗?|犬|猫咪|猫猫?)(.+)", name)
    if pet and pet[2] in title and _pet_species(title) == _pet_species(pet[1]):
        return 2
    categories = (draft.get("categoryName"), draft.get("category"), report.get("category"))
    return int(any(name in _text(category) for category in categories))


def _measurement_subjects(name):
    # A template can give ordinary length columns a different meaning in its title.
    text = _text(name)
    qualifiers = {
        "body": ("人体", "净体", "身体", "body measurement"),
        "package": ("包装尺寸", "外箱尺寸", "箱规", "shipping dimensions"),
        "inside": ("内尺寸", "内部尺寸", "内径", "inner dimensions"),
        "outside": ("外尺寸", "外部尺寸", "外径", "outer dimensions"),
        "flat": ("平铺", "平量", "laid flat"),
        "stretched": ("拉伸", "拉长", "stretched"),
    }
    return tuple(label for label, markers in qualifiers.items() if any(m in text for m in markers))


def _template_column_hints(inspected):
    """Summarize Miaoshou's category elementList into recommended, compatible, and unsupported labels."""
    compatible, incompatible, recommended = [], [], []
    seen, rec_seen, names = set(), set(), []
    for template, definition in inspected:
        tname = str(template.get("name") or "").strip() if isinstance(template, dict) else ""
        if tname and tname not in names:
            names.append(tname)
        elements = (definition.get("sizeSpecMeta") or {}).get("elementList") if isinstance(definition, dict) else None
        if not isinstance(elements, list):
            continue
        chart = (definition.get("sizeCharts") or {}) if isinstance(definition, dict) else {}
        selected = chart.get("elementIds")
        if not isinstance(selected, list):
            ranges = chart.get("elementIdAndIsRangeMap") or {}
            selected = [col.get("id") for col in elements if isinstance(col, dict) and str(col.get("id")) in ranges]
        selected_set = {i for i in selected if type(i) is int}
        by_id = {}
        for col in elements:
            if (not isinstance(col, dict) or type(col.get("id")) is not int or col["id"] <= 0
                    or not isinstance(col.get("name"), str) or not col["name"].strip()):
                continue
            cid = col["id"]
            name = col["name"].strip()
            unit = str(col.get("unit") or "").strip()
            label = f"{name}({unit})" if unit else name
            if col.get("necessary"):
                label += "（必选）"
            is_ok = bool(native_unit_factor(col)) and "package" not in _measurement_subjects(name)
            by_id[cid] = (label, is_ok, bool(col.get("necessary")))
            if cid not in seen:
                seen.add(cid)
                (compatible if is_ok else incompatible).append(label)
        for cid in (*selected, *(i for i, (_, _, req) in by_id.items() if req)):
            entry = by_id.get(cid)
            if entry and entry[1] and cid not in rec_seen:
                rec_seen.add(cid)
                recommended.append(entry[0])
    return compatible, incompatible, recommended, names


def resolve_size_template(catalog, draft, report, load_definition, *, preferred_template=None, template_choice=None):
    choices = _candidates(catalog, draft, report)
    if template_choice is not None:
        # A manual decision is binding. Never fall back to a different template
        # when the chosen entry disappears, conflicts with the draft or fails validation.
        if (not isinstance(template_choice, dict) or not draft.get("cid")
                or template_choice.get("cid") != str(draft["cid"])):
            raise ValueError("商品类目与所选尺码模板不一致，请重新检查。")
        choices = [t for t in choices if template_choice.get("sizeTemplateSource") == t["sizeTemplateSource"]
                   and template_choice.get("sizeTemplateId") == str(t["sizeTemplateId"])]
        if not choices:
            raise ValueError("所选尺码模板已失效或与草稿绑定不一致，请重新检查。")
    existing_columns = {cid for chart in draft.get("sizeCharts") or [] for cid in chart.get("elementIds") or []}
    rows = report.get("size_rows") or report.get("rows") or []
    fields = {_column_name(c["field"]) for r in rows if isinstance(r, dict)
              for c in r.get("cells") or [] if isinstance(c, dict) and c.get("field")}
    scopes = {r.get("scope") for r in rows if isinstance(r, dict)}
    preferred = preferred_template or {}
    preferred_key = (preferred.get("sizeTemplateSource"), str(preferred.get("sizeTemplateId")))
    target_species = _pet_species(_text(draft.get("title")))

    def priority(t):
        if (t["sizeTemplateSource"], str(t["sizeTemplateId"])) == preferred_key:
            return 4
        return _name_match_rank(t, draft, report)

    # Avoid a detail request for every template when the established default or
    # a single product-specific name resolves the choice. Validate that one first.
    matches, rejected, inspected = [], [], []
    has_malformed = False
    best_rank = -1
    for template in sorted(choices, key=priority, reverse=True):
        rank = priority(template)
        if rank < best_rank:
            break
        species = _pet_species(_text(template.get("name")))
        if ((template_choice is not None or len(choices) > 1) and len(target_species) == 1
                and species and species.isdisjoint(target_species)):
            rejected.append("模板适用物种与商品标题不一致：" + str(template.get("name")))
            continue
        definition = load_definition(template)
        inspected.append((template, definition))
        try:
            columns = active_template_columns(template, definition)
            native_group_ids(definition)
            names = {_column_name(col["name"]) for col in columns}
            if len(names) != len(columns):
                raise ValueError("模板有无法唯一确定的同名测量列。")
            if not existing_columns.issubset(col["id"] for col in columns):
                raise ValueError("模板缺少妙手草稿尺码表已经使用的列。")
            if not fields.issubset(names):
                raise ValueError("模板未启用本商品的测量列：" + "、".join(sorted(fields - names)))
            for col in columns:
                if col["isRange"] is not False:
                    raise ValueError("模板要求填写范围，或缺少范围设置：" + col["name"])
                if not native_unit_factor(col):
                    raise ValueError("该测量列单位尚无法换算：" + col["name"] + " " + str(col["unit"]))
                subject = _measurement_subjects(str(template.get("name", "")) + " " + col["name"])
                if "package" in subject:
                    raise ValueError("商品尺码表不能使用包装尺寸模板。")
                body = "body" in subject
                if scopes and scopes != {"人体" if body else "商品"}:
                    raise ValueError("AI 的测量部位与尺码模板不符，请区分人体和商品成品尺寸：" + col["name"])
        except MalformedSizeTemplateError as exc:
            has_malformed = True
            rejected.append(str(exc))
            continue
        except ValueError as exc:
            rejected.append(str(exc))
            continue
        best_rank = rank
        matches.append((template, definition, columns))

    if len(matches) == 1:
        return matches[0]
    if not matches:
        message = "妙手模板与当前尺码表不兼容：" + "；".join(dict.fromkeys(rejected))
        if template_choice is None and not has_malformed:
            compatible, incompatible, recommended, existing_names = _template_column_hints(inspected)
            raise IncompatibleSizeTemplateError(
                message, compatible_columns=compatible, incompatible_columns=incompatible,
                recommended_columns=recommended, existing_templates=existing_names)
        raise ValueError(message)
    remaining = matches
    if fields:
        complete = [m for m in remaining if {_column_name(c["name"]) for c in m[2]} == fields]
        if len(complete) == 1:
            return complete[0]
        remaining = complete or remaining
    # Only the validated shape is reused. No sample SKU names or values are copied.
    def shape(match, *, required_only=False):
        template, definition, columns = match
        fields = sorted((col["id"], _column_name(col["name"]), _text(col["unit"]),
                         col["necessary"], col["isRange"]) for col in columns if not required_only or col["necessary"])
        return tuple(fields), tuple(native_group_ids(definition)), _measurement_subjects(template.get("name"))

    def stable_key(match):
        return len(match[2]), match[0]["sizeTemplateSource"], int(match[0]["sizeTemplateId"])

    if len({shape(match) for match in remaining}) == 1:
        return min(remaining, key=stable_key)
    # Optional fields may differ across templates for the same product. Use the
    # shortest compatible form after preserving any columns already in use.
    required_shapes = {shape(match, required_only=True) for match in remaining}
    species = set().union(*(_pet_species(_text(template.get("name"))) for template, _, _ in remaining))
    if (len(required_shapes) == 1 and any(col["necessary"] for col in remaining[0][2])
            and len(species) <= 1):
        return min(remaining, key=stable_key)
    raise AmbiguousSizeTemplateError(remaining)
