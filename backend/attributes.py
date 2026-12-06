"""Select required category rules and validate product-bound Coze suggestions."""
import re
import unicodedata
from copy import deepcopy

from .results import _url
from . import rich_values


REQUIRED_CHOICES_POLICY = "required_choices_v1"
RICH_CHOICES_POLICY = "required_choices_v2"


def _list(value):
    return value if isinstance(value, list) else []


def _id(value):
    text = str(value)
    return text if text.isascii() and text.isdecimal() and int(text) > 0 else ""


def _parent_keys(rule):
    keys = []
    if _id(rule.get("parentTemplatePid")):
        keys.append(("templatePid", _id(rule["parentTemplatePid"])))
    for condition in _list(rule.get("showCondition")):
        if isinstance(condition, dict) and _id(condition.get("parentRefPid")):
            keys.append(("refPid", _id(condition["parentRefPid"])))
    return keys


def resolve_parent_ids(attributes, rules):
    """Restore unambiguous legacy parent IDs on the outgoing copy before evaluating children."""
    products = [r for r in _list(rules) if isinstance(r, dict) and not r.get("isSale")]
    referenced = {key for child in products for key in _parent_keys(child)}
    if not referenced:
        return
    parents = {_id(rule.get("pid")) for rule in products
               if any((k, _id(rule.get(k))) in referenced for k in ("templatePid", "refPid"))}
    for attr in _list(attributes):
        if not isinstance(attr, dict) or _id(attr.get("pid")) not in parents:
            continue
        matches = [r for r in products if _id(r.get("pid")) == _id(attr.get("pid"))
                   and all(not _id(attr.get(k)) or _id(attr[k]) == _id(r.get(k))
                           for k in ("templatePid", "refPid"))]
        if len(matches) > 1 and attr.get("name"):
            matches = [r for r in matches if r.get("name") == attr["name"]]
        if len(matches) != 1:
            raise ValueError("旧草稿的父属性无法对应当前模板，请核对：" + str(attr.get("name") or attr.get("pid")))
        for key in ("templatePid", "refPid"):
            if not _id(attr.get(key)) and _id(matches[0].get(key)):
                attr[key] = str(matches[0][key])


def _ordered_rules(rules):
    # Parents have to be evaluated before the required children they activate.
    ordered, visiting, done = [], set(), set()

    def visit(rule):
        marker = id(rule)
        if marker in visiting or marker in done:
            return
        visiting.add(marker)
        keys = _parent_keys(rule)
        for parent in rules:
            if any(_id(parent.get(k)) == v for k, v in keys):
                visit(parent)
        visiting.remove(marker)
        done.add(marker)
        ordered.append(rule)

    for rule in rules:
        if rule.get("required") is True:
            visit(rule)
    return ordered


def generation_rules(rules):
    keys = ("pid", "name", "refPid", "templatePid", "required", "valueType", "chooseMaxNum",
            "parentTemplatePid", "showCondition", "templatePropertyValueParentList", "valueUnit",
            "minValue", "maxValue", "valuePrecision", "valueInputSum", "valueRule", "propertyValueType",
            "controlType", "numberInputTitle")
    output = []
    for rule in _ordered_rules([r for r in _list(rules) if isinstance(r, dict) and not r.get("isSale")]):
        item = {k: rule[k] for k in keys if k in rule and rule[k] is not None}
        item["values"] = [{k: v[k] for k in ("vid", "name", "lang2Value", "parentVidList") if k in v and v[k] is not None}
                          for v in _list(rule.get("values")) if isinstance(v, dict)]
        output.append(item)
    return output


def _entry(rule, entries):
    template = _id(rule.get("templatePid"))
    by_pid = [a for a in entries if isinstance(a, dict) and _id(a.get("pid")) == _id(rule.get("pid"))]
    matches = [a for a in by_pid if template and _id(a.get("templatePid")) == template]
    if not matches:
        matches = [a for a in by_pid if not _id(a.get("templatePid"))
                   and (not _id(a.get("refPid")) or _id(a["refPid"]) == _id(rule.get("refPid")))
                   and (not a.get("name") or a["name"] == rule.get("name"))]
        if rule.get("valueType") == "TABLE" and any(not _id(a.get("refPid")) and not a.get("name") for a in matches):
            raise ValueError("旧成分表缺少模板和字段标识，无法确定应更新的表格")
    if len(matches) > 1:
        raise ValueError("草稿含重复的属性 ID")
    return matches[0] if matches else {}


def _parent_values(rule, entries):
    matched = set()
    for key, identity in _parent_keys(rule):
        parents = [p for p in entries if isinstance(p, dict) and _id(p.get(key)) == identity]
        if len(parents) > 1:
            raise ValueError("父属性不唯一")
        for parent in parents:
            matched.update(_id(v.get("vid")) for v in _list(parent.get("values")) if isinstance(v, dict))
    return matched - {""}


def _active(rule, entries):
    conditions = _list(rule.get("showCondition"))
    groups = _list(rule.get("templatePropertyValueParentList"))
    if not (_parent_keys(rule) or conditions or groups):
        return True
    keys = list(dict.fromkeys(_parent_keys(rule)))
    if groups and conditions or not keys:
        raise ValueError("需在妙手核对联动条件")
    if len(keys) > 1:
        # A template ID and a reference ID can both identify the same parent.
        parents = [p for p in entries if isinstance(p, dict) and any(_id(p.get(k)) == v for k, v in keys)]
        if not parents:
            return False
        if len(parents) != 1 or not all(_id(parents[0].get(k)) == v for k, v in keys):
            raise ValueError("需在妙手核对联动条件")
    selections = _parent_values(rule, entries)
    if not selections:
        return False
    # Real shop rules can supply one group per permissible value of the
    # same parent. E.g. wood type activates for any of five main materials.
    clauses = conditions or groups
    if not clauses or len(conditions) > 1 or any(not isinstance(c, dict) for c in clauses):
        raise ValueError("父属性条件格式不完整")
    ids_key = "parentVids" if conditions else "parentVidList"
    allowed = [{_id(v) for v in _list(c.get(ids_key))} for c in clauses]
    if any(not group or "" in group for group in allowed):
        raise ValueError("父属性候选值不完整")
    return any(selections & group for group in allowed)


def draft_required_attributes(detail, rules):
    """Show the snapshot's original values when a generation predates attribute suggestions."""
    attributes = _list(detail.get("attributes"))
    entries = attributes + _list(detail.get("saleAttributes"))
    rows = []
    for rule in rules:
        if not isinstance(rule, dict) or rule.get("required") is not True or rule.get("isSale"):
            continue
        row = dict(pid=_id(rule.get("pid")), templatePid=_id(rule.get("templatePid")),
                   name=rule.get("name") or "商品属性", valueType=rule.get("valueType"),
                   required=True, status="review", current=[], selected=[], reason="")
        try:
            if not _active(rule, entries):
                continue
            values = _list(_entry(rule, attributes).get("values"))
            row["current"] = [v for v in values if isinstance(v, dict) and
                              (v.get("name") or v.get("numberValue") is not None)]
            if row["current"]:
                row.update(status="keep", selection_basis="existing")
        except ValueError as exc:
            row["reason"] = str(exc)
        rows.append(row)
    return rows


def _choice_limit(rule):
    units = [u for u in _list(rule.get("valueUnit")) if isinstance(u, str) and u.strip()]
    if rule.get("valueType") != "SELECT" or units:
        raise ValueError("此项需要自由输入、数值或单位，请人工核对")
    if not all(_id(rule.get(key)) for key in ("pid", "refPid", "templatePid")) or not rule.get("name"):
        raise ValueError("妙手属性标识不完整")
    limit = rule.get("chooseMaxNum")
    if type(limit) is not int or limit < 1:
        raise ValueError("妙手未提供有效的选择数量上限")
    return limit


def _choices(rule, ids, entries):
    limit = _choice_limit(rule)
    if not ids or len(ids) > limit:
        raise ValueError("选项数量不符合妙手规则")
    if len(set(ids)) != len(ids):
        raise ValueError("选项重复")
    selected = []
    for vid in ids:
        options = [v for v in _list(rule.get("values"))
                   if isinstance(v, dict) and _id(v.get("vid")) == vid and vid]
        if len(options) != 1 or not isinstance(options[0].get("name"), str) or not options[0]["name"].strip():
            raise ValueError("选项不属于此属性的当前可选值")
        option = options[0]
        parents = {_id(v) for v in _list(option.get("parentVidList"))}
        if parents and not (parents & _parent_values(rule, entries)):
            raise ValueError("选项与当前父属性不匹配")
        selected.append({"vid": int(vid), "name": option["name"]})
    return selected


def _set_values(rule, values, entries):
    entry = _entry(rule, entries)
    if not entry:
        entry = {k: str(rule[k]) for k in ("pid", "templatePid", "refPid")}
        entries.append(entry)
    elif rule.get("valueType") == "TABLE":
        for key in ("templatePid", "refPid"):
            if not _id(entry.get(key)) and _id(rule.get(key)):
                entry[key] = str(rule[key])
    entry.update(name=rule["name"], values=deepcopy(values))


def _evidence_text(payload):
    source = payload.get("source") or {}
    detail = payload.get("detail") or {}
    quotes = [detail.get("title"), source.get("title"), source.get("notesText"), payload.get("category")]
    for item in _list(source.get("sourceAttrs")):
        if isinstance(item, dict) and isinstance(item.get("value"), (str, int, float)):
            value = str(item["value"])
            quotes.extend([value, str(item.get("name", "")) + "：" + value])
    return [s.replace(":", "：") for s in quotes if isinstance(s, str) and s]


def _ids(values):
    return [_id(v.get("vid")) if isinstance(v, dict) else "" for v in _list(values)]


def _evidenced_vids(rule, quote):
    """Recognise an actual option in evidence, including official bilingual/parenthetical names."""
    def norm(s):
        return unicodedata.normalize("NFKC", s).casefold().strip()

    text = norm(quote)
    matches = []
    for item in _list(rule.get("values")):
        if not isinstance(item, dict):
            continue
        for key in ("name", "lang2Value"):
            if not isinstance(item.get(key), str):
                continue
            name = norm(item[key])
            names = [name]
            alias = re.fullmatch(r"([^()]+)\(([^()]+)\)", name)
            if alias:
                names.extend(s.strip() for s in alias.groups())
            for term in filter(None, names):
                # "钢" in "不锈钢" and "cat" in "category" cannot validate the simpler option.
                pattern = re.escape(term)
                if term.isascii() and any(char.isalnum() for char in term):
                    pattern = r"(?<![a-z0-9])" + pattern + r"(?![a-z0-9])"
                for m in re.finditer(pattern, text):
                    matches.append((m.start(), m.end(), _id(item.get("vid"))))
    return {vid for a, b, vid in matches
            if not any(x <= a and y >= b and (x < a or y > b) for x, y, _ in matches)}


def _image_quotes(payload, reports):
    detail, source = payload.get("detail") or {}, payload.get("source") or {}
    images = _list(detail.get("imgUrls")) + _list(source.get("imgUrls"))
    for module in _list(detail.get("goodsLayerDecorationReqs")):
        if isinstance(module, dict) and module.get("type") == "image" and isinstance(module.get("content"), dict):
            images.append(module["content"].get("imgUrl"))
    urls = {url for image in images if (url := _url(image))}
    quotes = {}
    for report in _list(reports):
        if not isinstance(report, dict):
            continue
        url, quote = _url(report.get("source_url")), report.get("quote")
        if url in urls and isinstance(quote, str) and quote.strip():
            quotes.setdefault(url, []).append(quote.replace(":", "："))
    return quotes


def _structured_choice(rule, quote, source_attrs, entries):
    # Resolve a quoted field/value pair to the category's ID before trusting an ID copied by the model.
    field, separator, value = quote.partition("：")
    names = {rule.get("name")}
    if names & {"目标物种", "适用对象"}:
        names.update(("目标物种", "适用对象"))
    if rule.get("chooseMaxNum") != 1 or not separator or field not in names or not value:
        return None
    pairs = {(a["name"], str(a["value"])) for a in source_attrs if isinstance(a, dict)
             and isinstance(a.get("name"), str) and a["name"] in names
             and type(a.get("value")) in (str, int, float)}
    if (field, value) not in pairs or len({v for _, v in pairs}) != 1:
        return None
    options = [v for v in _list(rule.get("values")) if isinstance(v, dict) and v.get("name") == value]
    if len(options) != 1:
        return None
    return _choices(rule, [_id(options[0].get("vid"))], entries)


def _suggested_choice(rule, entries, responses, text, images, allow_inference, source_attrs):
    if len(responses) != 1:
        raise ValueError("扣子未返回这一项的唯一判断")
    response = responses[0]
    reason = response.get("reason") if isinstance(response.get("reason"), str) else ""
    basis = response.get("basis", "evidence") if allow_inference else "evidence"
    evidence = response.get("evidence", "")
    evidence = evidence.strip() if isinstance(evidence, str) else ""
    quote = evidence.replace(":", "：")
    if allow_inference and basis == "evidence":
        exact = _structured_choice(rule, quote, source_attrs, entries)
        if exact:
            return dict(selected=exact, selection_basis="evidence", evidence=evidence,
                        reason="货源属性值与妙手选项名称完全一致，已按当前类目核对选项 ID。")
    vids = response.get("selected_vids")
    if not isinstance(vids, list) or not vids:
        raise ValueError(reason or "缺少可确定选项的商品资料")
    selected = _choices(rule, [_id(v) for v in vids], entries)
    if basis == "inferred":
        return dict(selected=selected, selection_basis=basis, evidence="",
                    reason=reason or "AI 根据商品资料和可选项推断。")
    if basis not in ("evidence", "image"):
        raise ValueError("没有可核对的属性依据")
    url = _url(response.get("source_url"))
    originals = images.get(url, ()) if basis == "image" else text
    if not quote or not any(quote in original for original in originals):
        raise ValueError("未在该商品的原始资料中找到引用依据")
    if not set(_ids(selected)).issubset(_evidenced_vids(rule, quote)):
        raise ValueError("原文未明确支持所选属性值，请核对后填写")
    decision = dict(selected=selected, selection_basis=basis, reason=reason, evidence=evidence)
    if basis == "image":
        decision["source_url"] = url
    return decision


def _required_choice(rule, entries, old, suggestion):
    # Prefer an existing valid choice over an inference or an arbitrary fallback.
    _choice_limit(rule)
    if old:
        try:
            current = _choices(rule, _ids(old), entries)
        except ValueError:
            pass
        else:
            return dict(selected=current, selection_basis="existing", evidence="", reason="保留妙手当前合法选项。")
    if suggestion:
        return suggestion
    options = [v for v in _list(rule.get("values")) if isinstance(v, dict)]
    generic = {"其他", "其它", "通用", "其他（请说明）", "other", "others", "general", "universal"}
    for option in sorted(options, key=lambda v: str(v.get("name", "")).strip().casefold() not in generic):
        try:
            selected = _choices(rule, [_id(option.get("vid"))], entries)
        except ValueError:
            continue
        return dict(selected=selected, selection_basis="fallback", evidence="",
                    reason="缺少可确定的商品依据，已从当前可选项中补齐。")
    raise ValueError("妙手在当前条件下没有可选择的合法选项")


_SPECIES_LABELS = {
    "猫": {"猫", "猫咪", "家猫", "宠物猫", "猫类", "cat", "cats", "feline"},
    "狗": {"狗", "犬", "狗狗", "家犬", "宠物狗", "宠物犬", "犬类", "狗类", "狗(犬)", "犬(狗)", "dog", "dogs", "canine"},
}


def _species_label(value):
    name = unicodedata.normalize("NFKC", str(value)).strip().casefold()
    return next((key for key, names in _SPECIES_LABELS.items() if name in names), None)


def _species_mentions(text, *, title=False):
    # Avoid treating a design motif, a different animal or a negative phrase as a target.
    text = re.sub(r"熊猫|龙猫|猫头鹰|招财猫", "", text)
    if re.search(r"不适|不宜|不能|不建议|并非|不是|仅供人|非[猫狗犬]|不含|禁止|除外|排除|勿用|别用|"
                 r"图案|花纹|印花|造型|图腾|仿[猫狗犬]|猫眼|猫耳|狗头|猫头|像[猫狗犬]|卡通|\bnot\b", text, re.I):
        return set()
    if re.search(r"猫[咪科类]?与?[狗犬]|[狗犬][狗类]?与?猫|cats?\s*(?:and|&)\s*dogs?|dogs?\s*(?:and|&)\s*cats?", text, re.I):
        return {"狗", "猫"}
    patterns = {"猫": r"猫|\b(?:cats?|kittens?|feline)\b", "狗": r"[狗犬]|\b(?:dogs?|pupp(?:y|ies)|canine)\b"}
    if title:
        # Titles can describe the appearance instead of the intended pet.
        product = r"(?=用|专用|窝|屋|碗|盆|爬架|抓|砂|粮|牵引|胸背|背带|绳|链|项圈|笼|垫|衣|服|玩具|床|包|用品|背心)"
        recipient = r"(?:幼|成|宠物|适合|适用|适用于|专为|用于|专用|家)"
        patterns["猫"] = recipient + r"猫|猫咪|逗猫|猫" + product + r"|\b(?:cat|kitten)\s+(?:tree|bed|bowl|toy|harness|litter)s?\b"
        patterns["狗"] = recipient + r"[狗犬]|型[狗犬]|狗狗|[狗犬]" + product + r"|\b(?:dog|puppy)\s+(?:harness|leash|collar|bed|bowl|toy)s?\b"
    return {key for key, pattern in patterns.items() if re.search(pattern, text, re.I)}


def _target_species(rule, entries, payload, old, proposal, images):
    _choice_limit(rule)
    options = {}
    for item in _list(rule.get("values")):
        if not isinstance(item, dict) or not _species_label(item.get("name")):
            continue
        try:
            vid = _id(item.get("vid"))
            options[vid] = _choices(rule, [vid], entries)[0]
        except ValueError:
            continue
    if not options:
        raise ValueError("当前类目及联动条件没有可选的猫或狗，请核对目标物种。")

    source = payload.get("source") or {}
    evidence = {}
    def record(value, citation, *, title=False, url=None):
        if isinstance(value, str):
            for species in _species_mentions(value, title=title):
                evidence.setdefault(species, (citation, url))

    for field in _list(source.get("sourceAttrs")):
        if isinstance(field, dict) and field.get("name") in (
                "目标物种", "适用对象", "适用物种", "适用宠物", "适用犬种", "适用猫种", "适合宠物类型", "适用宠物类型"):
            value = field.get("value")
            if isinstance(value, str):
                record(value, field["name"] + "：" + value)
    for title in ((payload.get("detail") or {}).get("title"), source.get("title")):
        record(title, title, title=True)
    category = payload.get("category")
    if isinstance(category, str):
        record(re.split(r"[/＞>»|]", category)[-1], category)
    url = _url(proposal.get("source_url"))
    quote = proposal.get("evidence")
    if proposal.get("basis") == "image" and isinstance(quote, str) and quote.strip():
        quote = quote.strip().replace(":", "：")
        if any(quote in original for original in images.get(url, ())):
            record(quote, quote, title=True, url=url)
    if len(evidence) == 1:
        species, (citation, url) = next(iter(evidence.items()))
        selected = next((v for v in options.values() if _species_label(v["name"]) == species), None)
        if selected is None:
            raise ValueError("商品资料指向" + species + "，但妙手在当前条件下没有对应选项，请核对类目。")
        return dict(selected=[selected], selection_basis="image" if url else "evidence", evidence=citation,
                    reason="已按商品资料匹配目标物种。", **({"source_url": url} if url else {}))

    vids = [_id(v) for v in _list(proposal.get("selected_vids"))]
    basis = proposal.get("basis")
    if len(vids) == 1 and vids[0] in options and basis in ("evidence", "image", "inferred"):
        return dict(selected=[options[vids[0]]], selection_basis="inferred", evidence="",
                    reason="AI 综合商品资料，在本类目的猫、狗选项中判断。")
    valid_old = _ids(old)
    if len(valid_old) == 1 and valid_old[0] in options:
        return dict(selected=[options[valid_old[0]]], selection_basis="existing", evidence="",
                    reason="资料未明确区分猫和狗，沿用当前猫狗选项。")
    return dict(selected=[next(iter(options.values()))], selection_basis="fallback", evidence="",
                reason="商品资料及模型未给出有效判断，按类目可选的猫狗选项补齐，请复核。")


def _multiselect(rule, entries, response, text, images, source_attrs):
    """Keep each supported option even when another selection or citation is wrong."""
    limit = _choice_limit(rule)
    if limit <= 1:
        return None
    sources = []
    fields = {rule["name"]}
    if rule["name"] in ("材质", "材料"):
        fields.update(("材质", "材料", "填充物", "表面材质", "主要材质", "填充材质"))
    for a in source_attrs:
        if isinstance(a, dict) and a.get("name") in fields and isinstance(a.get("value"), str):
            sources.append((a["name"] + "：" + a["value"], "", None))
    citations = [response] + _list(response.get("evidence_items"))
    for citation in citations:
        if not isinstance(citation, dict):
            continue
        quote = citation.get("evidence")
        if not isinstance(quote, str) or not quote.strip():
            continue
        quote = quote.strip().replace(":", "：")
        url = _url(citation.get("source_url")) or ""
        pool = images.get(url, ()) if url else text
        if any(quote in original for original in pool):
            vid = _id(citation.get("vid"))
            ids = [vid] if vid else [_id(i) for i in _list(response.get("selected_vids"))]
            sources.append((quote, url, set(ids)))
    selected, provenance = {}, []
    for quote, url, proposed in sources:
        parts = re.split(r"[；;，,、\r\n]+", quote)
        supported = set()
        for part in parts:
            if not re.search(r"不含|非此|并非|不是|不使用|不支持|未使用|不适用|没有|排除", part):
                supported.update(_evidenced_vids(rule, part))
        if proposed is not None:
            supported &= proposed
        for option in _list(rule.get("values")):
            vid = _id(option.get("vid")) if isinstance(option, dict) else ""
            if vid not in supported or vid in selected or len(selected) >= limit:
                continue
            try:
                selected[vid] = _choices(rule, [vid], entries)[0]
            except ValueError:
                continue
            provenance.append({"vid": int(vid), "evidence": quote, "source_url": url})
    if selected:
        image_only = all(c["source_url"] for c in provenance)
        decision = dict(selected=list(selected.values()), selection_basis="image" if image_only else "evidence",
                        evidence="；".join(dict.fromkeys(c["evidence"] for c in provenance)),
                        evidence_items=provenance, reason="已逐项核对选项与商品资料。")
        if image_only:
            decision["source_url"] = provenance[0]["source_url"]
        return decision
    return None


def _declared_measure(rule, parents, source_attrs):
    base = re.split(r"[（(]", rule["name"])[0].strip()
    matches = {}
    for attr in source_attrs:
        if not isinstance(attr, dict) or not isinstance(attr.get("name"), str):
            continue
        field = unicodedata.normalize("NFKC", attr["name"]).strip()
        for unit in rule["valueUnit"]:
            if field not in (base, base + "(" + unit + ")"):
                continue
            value = str(attr.get("value", "")).strip()
            pattern = r"([0-9]+(?:\.[0-9]+)?)\s*" + re.escape(unit)
            match = re.fullmatch(pattern, value, re.I)
            numeric = match.group(1) if match else value if field != base else None
            try:
                normalized = rich_values.validate_values(rule, [{"name": numeric, "valueUnit": unit}], parents)
            except ValueError:
                continue
            matches[(normalized[0]["name"], unit)] = (normalized, attr["name"] + "：" + value)
    if len(matches) == 1:
        selected, quote = next(iter(matches.values()))
        return dict(selected=selected, selection_basis="evidence", evidence=quote, reason="货源提供了该部件的数值与单位。")
    return None


def _rich_measure(rule, response, old, parents, text, images, source_attrs):
    """Distinguish reported measurements from inferred or normalized values."""
    try:
        existing = rich_values.validate_values(rule, old, parents)
    except ValueError:
        existing = None
    selected = None
    adjusted = False
    is_table = rich_values.table_rule(rule)
    if not is_table:
        measured = _declared_measure(rule, parents, source_attrs)
        if measured:
            return measured
    try:
        if is_table:
            selected, adjusted = rich_values.composition(rule, response.get("components"), parents)
        else:
            selected = rich_values.validate_values(rule, [{"name": response.get("number_value"),
                                                          "valueUnit": response.get("unit")}], parents)
    except ValueError:
        pass
    url = _url(response.get("source_url"))
    is_image = response.get("basis") == "image"
    quote = response.get("evidence") if isinstance(response.get("evidence"), str) else ""
    quote = quote.strip().replace(":", "：")
    if selected and quote and not adjusted and response.get("basis") in ("evidence", "image"):
        pool = images.get(url, ()) if is_image else text
        # A list of fabrics alone does not prove their percentages; an overall product
        # dimension does not prove foam thickness. Require the field and its actual values.
        field = re.split(r"[（(]", rule["name"])[0].strip()
        qualifiers = [field]
        if is_table and rule["name"].startswith("封面"):
            qualifiers.append("面料")
        if is_table and rule["name"].startswith("填充"):
            qualifiers.append("填充")
        supported = any(s in quote for s in qualifiers) and any(quote in original for original in pool)
        for v in selected:
            if is_table:
                value = str(v["numberValue"])
            else:
                value = v["name"]
            # Require an actual numeric token with the relevant unit.
            token = r"(?<![\d.])" + re.escape(value) + r"(?:\.0+)?\s*" + re.escape(v["valueUnit"])
            if is_table:
                # Match each percentage to its own fiber, never allow two percentages
                # anywhere in a quote to validate reversed proportions.
                names = [v["name"]] + re.findall(r"[^()（）/]+", v["name"])
                fiber = "(?:" + "|".join(re.escape(n.strip()) for n in names if n.strip()) + ")"
                sep = r"[\s：:=为占含量约]*"
                token = "(?:" + fiber + sep + token + "|" + token + sep + fiber + ")"
            if not re.search(token, quote, re.I):
                supported = False
        if supported:
            result = dict(selected=selected, selection_basis="image" if is_image else "evidence", evidence=quote,
                          reason="已按类目单位和范围核对原始资料。")
            if is_image:
                result["source_url"] = url
            return result
    if existing:
        return dict(selected=existing, selection_basis="existing", evidence="", reason="保留妙手已有的有效值。")
    if selected:
        reason = "比例为推断值，本表已单独核算至 100%。" if is_table else "依据商品用途估计数值，未经实测。"
        return dict(selected=selected, selection_basis="fallback" if response.get("basis") == "fallback" else "inferred",
                    evidence="", reason=reason)
    if is_table:
        options = rich_values.allowed_components(rule, parents)
        if options:
            vid = next(iter(options))
            selected, _ = rich_values.composition(rule, [{"vid": vid, "percent": 100}], parents)
            return dict(selected=selected, selection_basis="fallback", evidence="",
                        reason="模型未返回有效配比，已以合法成分估算至 100%。")
    # Used only when the model omits a requested foam estimate. Keep a distinct
    # fallback label so the operator can distinguish this default from model output.
    field = re.split(r"[（(]", rule["name"])[0].strip()
    default = {"海绵密度": ("25", "D"), "海绵厚度": ("3", "cm")}.get(field)
    if default:
        selected = rich_values.validate_values(rule, [{"name": default[0], "valueUnit": default[1]}], parents)
        return dict(selected=selected, selection_basis="fallback", evidence="", reason="模型未给出合法数值，采用海绵估算默认值，未经实测。")
    raise ValueError("缺少可用的数值或成分选项")


def review_attributes(payload, proposals, *, policy=None, image_evidence=None):
    """Produce exactly one local review row for each required rule and its product parents."""
    rules = (payload.get("rules") or {}).get("productAttributeRules") or []
    detail = payload.get("detail") or {}
    draft_attrs = deepcopy(_list(detail.get("attributes")))
    sale_attrs = _list(detail.get("saleAttributes"))
    evidence_text = _evidence_text(payload)
    source_attrs = _list((payload.get("source") or {}).get("sourceAttrs"))
    rich = policy == RICH_CHOICES_POLICY
    current_policy = rich or policy == REQUIRED_CHOICES_POLICY
    images = _image_quotes(payload, image_evidence) if current_policy else {}
    rows = []
    for rule in _ordered_rules([r for r in _list(rules) if isinstance(r, dict)]):
        pid = _id(rule.get("pid"))
        template = _id(rule.get("templatePid"))
        row = dict(pid=pid, name=rule.get("name") or "商品属性", required=bool(rule.get("required")),
                   current=[], selected=[], status="review", evidence="", reason="")
        rows.append(row)
        try:
            if rich:
                row.update(templatePid=template, refPid=_id(rule.get("refPid")), valueType=rule.get("valueType"))
                if not pid or not template or sum(_id(r.get("templatePid")) == template for r in rules) != 1:
                    raise ValueError("妙手未提供唯一的属性模板 ID")
                for attr in draft_attrs:
                    if isinstance(attr, dict) and _id(attr.get("pid")) == pid and not _id(attr.get("templatePid")):
                        matches = [r for r in rules if _id(r.get("pid")) == pid
                                   and (not _id(attr.get("refPid")) or _id(r.get("refPid")) == _id(attr["refPid"]))
                                   and (not attr.get("name") or attr["name"] == r.get("name"))]
                        if len(matches) > 1 and rule in matches:
                            raise ValueError("旧属性值缺少模板 ID，无法区分同号字段")
            elif not pid or sum(_id(r.get("pid")) == pid for r in rules) != 1:
                raise ValueError("妙手未提供唯一的属性 ID")
            old = _list(_entry(rule, draft_attrs).get("values"))
            measured = rich and (rich_values.table_rule(rule) or rich_values.measured_rule(rule))
            if measured:
                row["current"] = [dict(v) for v in old if isinstance(v, dict)]
            else:
                row["current"] = [{"vid": v.get("vid"), "name": v.get("name", "")} for v in old if isinstance(v, dict)]
            entries = draft_attrs + sale_attrs
            if not _active(rule, entries):
                row.update(status="inactive", reason="当前父属性未启用此项")
                continue
            found = [p for p in _list(proposals) if isinstance(p, dict) and _id(p.get("pid")) == pid
                     and (not rich or _id(p.get("templatePid")) == template)]
            if not current_policy and len(found) == 1 and isinstance(found[0].get("evidence"), str):
                row["evidence"] = found[0]["evidence"].strip()
            required = current_policy and rule.get("required") is True
            proposal = found[0] if len(found) == 1 else {}
            species = rich and rule.get("name") == "目标物种"
            try:
                decision = None
                if species:
                    decision = _target_species(rule, entries, payload, old, proposal, images)
                elif measured:
                    decision = _rich_measure(rule, proposal, old, _parent_values(rule, entries), evidence_text, images, source_attrs)
                elif rich and rule.get("valueType") == "SELECT" and rule.get("chooseMaxNum", 0) > 1:
                    decision = _multiselect(rule, entries, proposal, evidence_text, images, source_attrs)
                if not decision:
                    decision = _suggested_choice(rule, entries, found, evidence_text, images, current_policy, source_attrs)
            except ValueError:
                if measured or species:
                    raise
                if rich and old and not required:
                    selected = _choices(rule, _ids(old), entries)
                    decision = dict(selected=selected, selection_basis="existing", evidence="", reason="沿用已有父属性，核对关联必填项。")
                elif not required:
                    raise
                elif rich and proposal.get("basis") in ("image", "evidence") and rule.get("chooseMaxNum") == 1:
                    try:
                        inferred = _choices(rule, [_id(v) for v in _list(proposal.get("selected_vids"))], entries)
                    except ValueError:
                        decision = None
                    else:
                        decision = dict(selected=inferred, selection_basis="inferred", evidence="", reason="模型根据商品信息判断，原文未直接给出此选项。")
                else:
                    decision = None
            if not (measured or species) and required and (decision is None or decision["selection_basis"] == "inferred"):
                decision = _required_choice(rule, entries, old, decision)
            elif not (required or species) and decision["selection_basis"] == "inferred":
                raise ValueError("可选属性缺少确认依据")
            selected = decision["selected"]
            if not current_policy:
                decision.pop("selection_basis")
            row.update(decision)
            if measured:
                try:
                    prior = rich_values.validate_values(rule, old, _parent_values(rule, entries))
                    same = all(v in prior for v in selected) and len(prior) == len(selected)
                except ValueError:
                    same = False
            else:
                same = set(_ids(old)) == set(_ids(selected)) and len(old) == len(selected)
            if same:
                row.update(status="keep", selected=selected)
                continue
            row.update(status="conflict" if old else "fill", selected=selected)
            _set_values(rule, selected, draft_attrs)
        except ValueError as exc:
            row["reason"] = str(exc)
    return rows


def attribute_approval_key(row):
    template = _id(row.get("templatePid"))
    return "template:" + template if template else row["pid"]


def _write_values(rule, values, entries):
    if rule.get("valueType") in ("STRING", "TABLE"):
        return rich_values.validate_values(rule, values, _parent_values(rule, entries))
    return _choices(rule, _ids(values), entries)


def _same_values(rule, actual, desired, entries):
    try:
        current = _write_values(rule, actual, entries)
    except ValueError:
        return False
    # Percentages and free-input values may change even when their vids do not.
    return len(current) == len(desired) and all(v in desired for v in current)


def apply_attribute_review(payload, before, rows, rules, approved):
    """Apply validated empty fields and expressly approved replacements against fresh rules."""
    requested = [r for r in rows if r.get("status") == "fill" or
                 (r.get("status") == "conflict" and attribute_approval_key(r) in approved)]
    if not requested:
        return False
    if str(before.get("cid")) != str(payload.get("cid")):
        raise ValueError("妙手商品类目已变化，请重新生成后再回传")
    if not isinstance(rules, list):
        raise ValueError("无法重新核对妙手属性规则")
    attrs = payload.setdefault("attributes", [])
    if not isinstance(attrs, list):
        raise ValueError("妙手商品属性结构异常")
    # A parent correction may change the meaning/availability of an existing
    # child field, even when that child had no proposal in this generation.
    initial_entries = deepcopy(attrs) + _list(payload.get("saleAttributes"))
    changed_parent_keys = set()
    applicable = False
    for row in requested:
        pid = row["pid"]
        match = [r for r in rules if isinstance(r, dict) and not r.get("isSale") and _id(r.get("pid")) == pid]
        if row.get("templatePid"):
            match = [r for r in match if _id(r.get("templatePid")) == _id(row["templatePid"])
                     and _id(r.get("refPid")) == _id(row.get("refPid")) and r.get("valueType") == row.get("valueType")]
        if len(match) != 1 or match[0].get("name") != row["name"]:
            raise ValueError("妙手属性规则已变更，请重新生成：" + row["name"])
        rule = match[0]
        entries = attrs + _list(payload.get("saleAttributes"))
        if not _active(rule, entries):
            # A parent correction may have been left unapproved. Never write its disabled child.
            continue
        desired = _write_values(rule, row.get("selected"), entries)
        if rule.get("name") == "目标物种" and (len(desired) != 1 or not _species_label(desired[0]["name"])):
            raise ValueError("目标物种只能选择当前类目允许的猫或狗，请重新核对生成结果。")
        if desired != row["selected"]:
            raise ValueError("妙手选项名称已变化，请重新生成：" + row["name"])
        actual = _list(_entry(rule, attrs).get("values"))
        old = _list(_entry(rule, _list(before.get("attributes"))).get("values"))
        applicable = True
        if _same_values(rule, actual, desired, entries):
            continue
        if actual != old:
            raise ValueError("妙手属性在生成后已修改，请重新生成：" + row["name"])
        if old and attribute_approval_key(row) not in approved:
            raise ValueError("修改原有属性值需要确认：" + row["name"])
        _set_values(rule, desired, attrs)
        changed_parent_keys.update((k, _id(rule.get(k))) for k in ("templatePid", "refPid"))
    final_entries = attrs + _list(payload.get("saleAttributes"))
    for rule in rules:
        if not isinstance(rule, dict) or not changed_parent_keys.intersection(_parent_keys(rule)):
            continue
        values = _list(_entry(rule, attrs).get("values"))
        if values and _active(rule, initial_entries):
            if not _active(rule, final_entries):
                raise ValueError("父属性变更会使已有属性失效，请先核对：" + rule["name"])
            if any(option.get("parentVidList") for option in _list(rule.get("values")) if isinstance(option, dict)):
                _write_values(rule, values, final_entries)
    return applicable
