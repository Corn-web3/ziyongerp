"""Detect missing required Miaoshou sale attributes and safely autofill one-size defaults."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import re
import unicodedata


_SIZE_AXIS_NAMES = frozenset({"尺码", "尺寸", "大小", "size"})
_ONE_SIZE_CANONICAL = frozenset({
    "均码", "通码", "onesize", "one-size", "one size", "freesize", "free-size", "free size",
})
_GARMENT_PATTERN = re.compile(
    r"礼服|婚纱|燕尾服|犬衣|猫衣|狗衣|狗狗?衣服|猫咪?衣服|宠物衣服?|狗狗?服装|猫咪?服装|宠物服装?"
    r"|宠物服(?!务)|狗服饰|猫服饰|宠物服饰|变装|狗西装|猫西装|宠物西装"
    r"|(?:春|夏|秋|冬|秋冬|春夏|新年|圣诞|唐|亲子)装(?![饰扮备配箱包袋])"
    r"|棉衣|冲锋衣|卫衣|毛衣|雨衣|雨披|救生衣|游泳衣|睡衣|防晒衣|外套|夹克|马甲"
    r"|四脚衣|两脚衣|连衣裙|连体裙|胸背|背心",
    re.IGNORECASE,
)
_ALPHA_SIZE_RE = re.compile(r"(?<![A-Za-z0-9])([2-6]XL|X{1,3}L|X{1,2}S|[SML])(?![A-Za-z0-9])", re.IGNORECASE)
_CN_TIER_RE = re.compile(r"(特小号|小号|中号|大号|加大号|特大号|迷你码|小码|中码|大码|加大码)")
_CM_DIM_RE = re.compile(r"(\d+(?:\.\d+)?(?:\s*[*×xX]\s*\d+(?:\.\d+)?)*)\s*(?:cm|mm|厘米|毫米)", re.IGNORECASE)


def _norm(value) -> str:
    return unicodedata.normalize("NFKC", str(value or "")).strip().lower()


def _is_size_axis(item: dict) -> bool:
    if not isinstance(item, dict):
        return False
    if item.get("parentSpecId") == 3001 or item.get("pid") == 14 or str(item.get("feature", "")) == "2":
        return True
    return _norm(item.get("name")) in _SIZE_AXIS_NAMES


def _rule_matches_axis(rule: dict, axis: dict) -> bool:
    if not isinstance(rule, dict) or not isinstance(axis, dict):
        return False
    if rule.get("templatePid") is not None and axis.get("templatePid") is not None:
        return str(rule["templatePid"]) == str(axis["templatePid"])
    if rule.get("pid") is not None and axis.get("pid") is not None:
        if str(rule["pid"]) != str(axis["pid"]):
            return False
        if rule.get("refPid") is not None and axis.get("refPid") is not None:
            return str(rule["refPid"]) == str(axis["refPid"])
        return True
    if rule.get("parentSpecId") is not None and axis.get("parentSpecId") is not None:
        return str(rule["parentSpecId"]) == str(axis["parentSpecId"])
    return bool(_norm(rule.get("name")) and _norm(rule.get("name")) == _norm(axis.get("name")))


def _populated_values(axis: dict) -> list[dict]:
    return [
        v for v in (axis.get("values") or [])
        if isinstance(v, dict) and str(v.get("name") or "").strip() and str(v.get("skuKey") or "").strip()
    ]


def _extract_size_tokens(names: list[str]) -> list[str]:
    found = []
    seen = set()

    def add(token: str):
        key = token.upper()
        if key not in seen:
            seen.add(key)
            found.append(token)

    for raw in names:
        text = unicodedata.normalize("NFKC", str(raw or "")).strip()
        if not text:
            continue
        for match in _ALPHA_SIZE_RE.finditer(text):
            code = match.group(1).upper()
            if re.fullmatch(r"X{2,}L", code):
                code = f"{len(code) - 1}XL"
            elif re.fullmatch(r"X{2,}S", code):
                code = f"{len(code) - 1}XS"
            add(code)
        for match in _CN_TIER_RE.finditer(text):
            add(match.group(1))
        for match in _CM_DIM_RE.finditer(text):
            add(re.sub(r"\s+", "", match.group(0).lower()))
    return found


def _canonical_one_size_key(name: str) -> str:
    compact = re.sub(r"\s+", " ", _norm(name))
    return compact


def _find_one_size_option(values: list) -> dict | None:
    candidates = []
    for entry in values or []:
        if not isinstance(entry, dict):
            continue
        vid = entry.get("vid")
        name = entry.get("name")
        if type(vid) is not int or vid <= 0 or not isinstance(name, str) or not name.strip():
            continue
        key = _canonical_one_size_key(name)
        if key in _ONE_SIZE_CANONICAL or key.replace("-", "") in _ONE_SIZE_CANONICAL:
            candidates.append((0 if key in ("均码", "one-size") else 1, entry))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def _generate_sku_key(name: str, vid: int, used_keys: set[str]) -> str:
    # Miaoshou OpenAPI specifies skuKey = md5(name)[:8].
    primary = hashlib.md5(name.encode("utf-8")).hexdigest()[:8]
    if primary not in used_keys:
        return primary
    for salt in range(1, 100):
        candidate = hashlib.md5(f"{name}:{vid}:{salt}".encode("utf-8")).hexdigest()[:8]
        if candidate not in used_keys:
            return candidate
    raise ValueError("无法为自动补填尺码生成唯一的 skuKey。")


def _existing_sku_keys(draft: dict) -> set[str]:
    keys = set()
    for axis in draft.get("saleAttributes") or []:
        if not isinstance(axis, dict):
            continue
        for value in axis.get("values") or []:
            if isinstance(value, dict) and value.get("skuKey"):
                keys.add(str(value["skuKey"]))
    for sku_key in (draft.get("skuMap") or {}):
        for token in str(sku_key).split(";"):
            if token:
                keys.add(token)
    return keys


def plan_required_sale_size(draft: dict, category_rules: dict | None) -> dict:
    """Inspect required saleAttributeRules vs draft saleAttributes.

    Returns one of:
    - {"status": "ok"}
    - {"status": "autofill", "axis_name": ..., "axis_index": ..., "axis_exists": ...,
       "axis_meta": ..., "option": {...}, "sku_count": ...}
    - {"status": "blocked", "reason": ...}
    """
    if not isinstance(draft, dict) or not isinstance(category_rules, dict):
        return {"status": "ok"}
    sale_rules = category_rules.get("saleAttributeRules")
    if not isinstance(sale_rules, list) or not sale_rules:
        return {"status": "ok"}

    axes = [a for a in (draft.get("saleAttributes") or []) if isinstance(a, dict)]
    missing = []
    for rule in sale_rules:
        if not isinstance(rule, dict) or rule.get("required") is not True:
            continue
        matches = [(idx, axis) for idx, axis in enumerate(axes) if _rule_matches_axis(rule, axis)]
        if len(matches) > 1:
            name = rule.get("name") or "销售规格"
            return {"status": "blocked", "reason": f"草稿存在多个重复的必填销售规格【{name}】，请先在妙手核对草稿规格。"}
        if matches and _populated_values(matches[0][1]):
            continue
        missing.append((rule, matches[0] if matches else None))

    if not missing:
        return {"status": "ok"}

    if len(missing) > 1 or not _is_size_axis(missing[0][0]):
        names = "、".join(str(r.get("name") or "销售规格") for r, _ in missing)
        return {
            "status": "blocked",
            "reason": f"生成前发现妙手必填销售规格【{names}】为空，无法自动补填。请先在妙手草稿中补选对应规格并保存后再执行。",
        }

    rule, matched = missing[0]
    axis_name = str((matched[1].get("name") if matched else None) or rule.get("name") or "尺码").strip()
    if rule.get("mainSale") is True:
        return {
            "status": "blocked",
            "reason": f"生成前发现主销售规格【{axis_name}】为空，请先在妙手草稿中补选规格并保存后再执行。",
        }
    if rule.get("valueType") != "SELECT":
        return {
            "status": "blocked",
            "reason": f"生成前发现必填销售规格【{axis_name}】为空（非枚举选项），请先在妙手草稿中补填并保存后再执行。",
        }
    choose_max = rule.get("chooseMaxNum")
    if isinstance(choose_max, int) and choose_max < 1:
        return {
            "status": "blocked",
            "reason": f"妙手类目规则未开放销售规格【{axis_name}】的可选数量，请在妙手核对类目规格。",
        }

    sku_map = draft.get("skuMap")
    if not isinstance(sku_map, dict) or not sku_map:
        return {
            "status": "blocked",
            "reason": f"草稿缺少有效 SKU，无法自动补填必填销售规格【{axis_name}】。",
        }

    # Business safety guard: if existing colour/variant labels already carry multiple
    # distinct size tokens (e.g. 黑色S / 黑色M, 小号 / 大号), never stamp one-size onto them.
    other_names = [
        str(v.get("name") or "").strip()
        for idx, axis in enumerate(axes)
        if not (matched and idx == matched[0])
        for v in _populated_values(axis)
    ]
    embedded_sizes = _extract_size_tokens(other_names)
    if len(embedded_sizes) >= 2:
        sample = "、".join(embedded_sizes[:6])
        return {
            "status": "blocked",
            "reason": (
                f"生成前发现必填销售规格【{axis_name}】为空，且现有规格名称已包含多个尺码字样（{sample}），"
                f"不能自动补为均码。请先在妙手草稿中拆分并补选对应尺码后再执行。"
            ),
        }

    chosen = _find_one_size_option(rule.get("values") or [])
    if chosen is None:
        allowed = [
            str(v.get("name")).strip()
            for v in (rule.get("values") or [])
            if isinstance(v, dict) and isinstance(v.get("name"), str) and v["name"].strip()
        ]
        hint = f"（可选：{'、'.join(allowed[:8])}{' 等' if len(allowed) > 8 else ''}）" if allowed else ""
        return {
            "status": "blocked",
            "reason": (
                f"生成前发现妙手必填销售规格【{axis_name}】为空，且该类目不支持均码/one-size{hint}。"
                f"请先在妙手草稿中补选实际售卖尺码并保存后再执行。"
            ),
        }

    option_name = chosen["name"].strip()
    option_vid = int(chosen["vid"])
    sku_key = _generate_sku_key(option_name, option_vid, _existing_sku_keys(draft))

    existing_axis = matched[1] if matched else {}
    axis_meta = {
        "templatePid": existing_axis.get("templatePid") if existing_axis.get("templatePid") is not None else rule.get("templatePid"),
        "pid": existing_axis.get("pid") if existing_axis.get("pid") is not None else rule.get("pid"),
        "refPid": existing_axis.get("refPid") if existing_axis.get("refPid") is not None else rule.get("refPid"),
        "parentSpecId": existing_axis.get("parentSpecId") if existing_axis.get("parentSpecId") is not None else rule.get("parentSpecId"),
        "name": axis_name,
    }
    return {
        "status": "autofill",
        "axis_name": axis_name,
        "axis_index": matched[0] if matched else len(axes),
        "axis_exists": matched is not None,
        "axis_meta": axis_meta,
        "option": {
            "vid": option_vid,
            "skuKey": sku_key,
            "name": option_name,
            "imgUrls": None,
            "itemNum": None,
        },
        "sku_count": len(sku_map),
    }


def inject_autofilled_size_axis(draft: dict, plan: dict | None) -> dict:
    """Return a copy of draft with only saleAttributes populated (original skuMap keys preserved)."""
    if not isinstance(draft, dict) or not isinstance(plan, dict) or plan.get("status") != "autofill":
        return draft
    axes = deepcopy(draft.get("saleAttributes") or [])
    option = deepcopy(plan["option"])
    axis_meta = plan["axis_meta"]
    idx = plan.get("axis_index")
    if (plan.get("axis_exists") and isinstance(idx, int) and 0 <= idx < len(axes)
            and isinstance(axes[idx], dict)):
        target = axes[idx]
        if not _populated_values(target):
            for key in ("templatePid", "pid", "refPid", "parentSpecId", "name"):
                if target.get(key) is None and axis_meta.get(key) is not None:
                    target[key] = axis_meta[key]
            target["values"] = [option]
    else:
        axes.append({**deepcopy(axis_meta), "values": [option]})
    return {**draft, "saleAttributes": axes}


def migrated_sku_key_map(draft: dict, plan: dict | None) -> dict[str, str]:
    """Return {old_sku_key: new_sku_key} for applying plan to draft, or {} if no migration applies."""
    if not isinstance(draft, dict) or not isinstance(plan, dict) or plan.get("status") != "autofill":
        return {}
    raw_axes = draft.get("saleAttributes") or []
    idx = plan.get("axis_index")
    if plan.get("axis_exists"):
        if not (isinstance(idx, int) and 0 <= idx < len(raw_axes) and isinstance(raw_axes[idx], dict)):
            return {}
        if _populated_values(raw_axes[idx]):
            return {}
        axis_index = idx
    else:
        axis_index = len(raw_axes)

    new_token = str(plan["option"]["skuKey"])
    insert_pos = sum(
        1 for pos, axis in enumerate(raw_axes)
        if pos < axis_index and isinstance(axis, dict) and _populated_values(axis)
    )
    key_map = {}
    seen = set()
    for old_key in (draft.get("skuMap") or {}):
        tokens = [t for t in str(old_key).split(";") if t]
        if new_token in tokens:
            new_key = old_key
        else:
            pos = min(insert_pos, len(tokens))
            migrated = tokens[:pos] + [new_token] + tokens[pos:]
            new_key = ";" + ";".join(migrated) + ";"
        if new_key in seen:
            raise ValueError(f"自动补填尺码后 SKU 键冲突：{new_key}")
        seen.add(new_key)
        key_map[old_key] = new_key
    return key_map


def apply_autofilled_size_to_draft(draft: dict, plan: dict | None) -> dict:
    """Return a deep copy of draft with saleAttributes populated and skuMap/basePlateSkuKey migrated."""
    if not isinstance(draft, dict) or not isinstance(plan, dict) or plan.get("status") != "autofill":
        return draft
    key_map = migrated_sku_key_map(draft, plan)
    if not key_map:
        return draft
    updated = deepcopy(draft)
    updated = inject_autofilled_size_axis(updated, plan)
    old_sku_map = updated.get("skuMap") or {}
    updated["skuMap"] = {key_map[old_key]: sku_data for old_key, sku_data in old_sku_map.items()}
    base_plate = updated.get("basePlateSkuKey")
    if isinstance(base_plate, str) and base_plate in key_map:
        updated["basePlateSkuKey"] = key_map[base_plate]
    return updated


def detect_multi_size_warning(result: dict | None, before: dict | None, plan: dict | None) -> str:
    """Warn the reviewer if source observations or garment title suggest multiple sizes."""
    if not isinstance(plan, dict) or plan.get("status") != "autofill":
        return ""
    option_name = str((plan.get("option") or {}).get("name") or "均码")
    observed_labels = []
    if isinstance(result, dict):
        chart = result.get("size_chart") or {}
        if isinstance(chart, dict):
            for obs in chart.get("observations") or []:
                if isinstance(obs, dict) and obs.get("size"):
                    observed_labels.append(str(obs["size"]))
    multi = [
        tok for tok in _extract_size_tokens(observed_labels)
        if _canonical_one_size_key(tok) not in _ONE_SIZE_CANONICAL
    ]
    if len(multi) >= 2:
        sample = "、".join(multi[:6])
        return (
            f"原资料中检测到多尺码信息（{sample}），但妙手草稿未设置尺码规格；"
            f"回传将按「{option_name}」提交，请确认本品是否确实按均码售卖。"
        )
    title = ""
    category = ""
    if isinstance(before, dict):
        title = str(before.get("title") or "")
    if isinstance(result, dict):
        title = title or str(result.get("source_title") or "")
        category = str(result.get("category") or "")
    if _GARMENT_PATTERN.search(category + " " + title):
        return f"该商品疑似服饰/穿戴类，回传将按「{option_name}」提交，请确认无需按 S/M/L 分码售卖。"
    return ""


def public_autofill_notice(plan: dict | None, result: dict | None = None, before: dict | None = None) -> dict | None:
    """Compact UI-friendly summary for the WritebackPanel."""
    if not isinstance(plan, dict) or plan.get("status") != "autofill":
        return None
    option = plan.get("option") or {}
    return {
        "axis_name": str(plan.get("axis_name") or "尺码"),
        "option_name": str(option.get("name") or ""),
        "sku_count": int(plan.get("sku_count") or 0),
        "warning": detect_multi_size_warning(result, before, plan),
    }
