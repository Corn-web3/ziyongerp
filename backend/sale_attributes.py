"""Detect missing required Miaoshou sale attributes and safely autofill one-size defaults."""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
import hashlib
import re
import unicodedata


MAX_CUSTOM_SALE_VALUE_LEN = 40
_CLOSING_TO_OPENING = {"】": "【", "）": "（", ")": "(", "]": "["}
_TRIM_TRAILING_CHARS = " \t\r\n([【（-_/、，,:：+·"
_SIZE_AXIS_NAMES = frozenset({"尺码", "尺寸", "大小", "size"})
_COLOR_AXIS_NAMES = frozenset({"颜色", "color"})
_DEFAULT_EMPTY_SALE_VALUE = "主图款"
_DEFAULT_EMPTY_SIZE_VALUE = "均码"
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
_CM_DIM_RE = re.compile(r"(\d+(?:\.\d+)?(?:\s*[-~—–*×xX]\s*\d+(?:\.\d+)?)*)\s*(?:cm|mm|厘米|毫米)", re.IGNORECASE)
_SIZE_NOTE_BRACKET_RE = re.compile(
    r"(?:【[^】]*】|\([^)]*\)|（[^）]*）|\[[^\]]*\])"
)
_SIZE_NOTE_KEYWORD_RE = re.compile(
    r"(?:cm|mm|厘米|毫米|斤|kg|千克|克|脖围|颈围|胸围|背长|腰围|腿围|头围|直径|尺码|尺寸|适合|适用|建议|体重|参考)",
    re.IGNORECASE,
)


def _canonical_alpha_size(token: str) -> str:
    code = unicodedata.normalize("NFKC", str(token or "")).strip().upper()
    if re.fullmatch(r"X{2,}L", code):
        return f"{len(code) - 1}XL"
    if re.fullmatch(r"X{2,}S", code):
        return f"{len(code) - 1}XS"
    return code


def _official_size_lookup(values: list) -> tuple[dict[int, dict], dict[str, dict], list[dict]]:
    """Return (by_vid, by_canonical_key, ordered_options) for valid SELECT size values."""
    by_vid = {}
    by_key = {}
    ordered = []
    for entry in values or []:
        if not isinstance(entry, dict):
            continue
        vid = entry.get("vid")
        name = entry.get("name")
        if type(vid) is not int or vid <= 0 or not isinstance(name, str) or not name.strip():
            continue
        clean = name.strip()
        opt = {"vid": vid, "name": clean}
        by_vid[vid] = opt
        ordered.append(opt)
        norm = _norm(clean)
        by_key.setdefault(norm, opt)
        alpha = _canonical_alpha_size(clean)
        if re.fullmatch(r"(?:[2-6]XL|[2-3]XS|XS|S|M|L|XL)", alpha):
            by_key.setdefault(alpha, opt)
    return by_vid, by_key, ordered


def _strip_size_text(raw: str, matched_spans: list[tuple[int, int]]) -> str:
    """Remove matched size tokens and measurement/advice bracket notes, preserving color/style text."""
    text = unicodedata.normalize("NFKC", str(raw or "")).strip()
    # First remove matched alpha size tokens (and optional trailing 码/号) from right to left.
    for start, end in sorted(matched_spans, reverse=True):
        after = text[end:]
        suffix = re.match(r"\s*[码号]", after)
        cut_end = end + (suffix.end() if suffix else 0)
        text = text[:start] + " " + text[cut_end:]

    # Remove bracket clauses that only carry dimensions / fit advice or became empty.
    def _drop_size_bracket(match):
        chunk = match.group(0)
        inner = chunk[1:-1].strip()
        if not inner or _SIZE_NOTE_KEYWORD_RE.search(inner):
            return " "
        if not re.sub(r"[\s\-~—–_/、，,:：+·]+", "", inner):
            return " "
        return chunk

    text = _SIZE_NOTE_BRACKET_RE.sub(_drop_size_bracket, text)
    text = _CM_DIM_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = text.strip(_TRIM_TRAILING_CHARS + "】）)]")
    return text.strip()


def _parse_variant_size(raw: str, by_key: dict[str, dict]) -> tuple[dict | None, str]:
    """Extract an unambiguous official size option and cleaned color/style remainder from a variant label."""
    text = unicodedata.normalize("NFKC", str(raw or "")).strip()
    if not text:
        return None, ""
    matched_opts = {}
    spans = []
    for match in _ALPHA_SIZE_RE.finditer(text):
        canon = _canonical_alpha_size(match.group(1))
        opt = by_key.get(canon)
        if opt is not None:
            matched_opts[opt["vid"]] = opt
            spans.append(match.span())
    if len(matched_opts) == 1:
        opt = next(iter(matched_opts.values()))
        return opt, _strip_size_text(text, spans)
    if len(matched_opts) > 1:
        return None, ""
    # Fall back to exact canonical match (e.g. if category rule uses 小号/中号/大号 directly).
    cn_opts = {}
    cn_spans = []
    for match in _CN_TIER_RE.finditer(text):
        opt = by_key.get(_norm(match.group(1)))
        if opt is not None:
            cn_opts[opt["vid"]] = opt
            cn_spans.append(match.span())
    if len(cn_opts) == 1:
        opt = next(iter(cn_opts.values()))
        return opt, _strip_size_text(text, cn_spans)
    return None, _strip_size_text(text, [])


def _infer_shared_style_name(draft: dict, original_names_by_key: dict[str, str]) -> str:
    """Infer a common style/color name from SKU itemNum prefixes when variants are pure sizes."""
    shared = None
    for sku_key, sku in (draft.get("skuMap") or {}).items():
        if not isinstance(sku, dict):
            return "主图款"
        item_num = str(sku.get("itemNum") or "").strip()
        if "_" not in item_num:
            return "主图款"
        orig = original_names_by_key.get(sku_key, "")
        parts = [
            p.strip() for p in item_num.split("_")
            if p.strip() and not p.strip().isdigit() and p.strip() != orig
        ]
        if len(parts) != 1 or sale_value_char_len(parts[0]) > 20:
            return "主图款"
        if shared is None:
            shared = parts[0]
        elif shared != parts[0]:
            return "主图款"
    return shared or "主图款"


def _sku_axis_tokens(draft: dict, axes: list[dict], size_axis_idx: int | None) -> tuple[list[int], dict[int, dict[str, dict]]]:
    """Return populated non-size axis indices and per-axis {skuKey: value_dict} maps."""
    populated = []
    by_axis = {}
    for idx, axis in enumerate(axes):
        if size_axis_idx is not None and idx == size_axis_idx:
            continue
        vals = _populated_values(axis)
        if vals:
            populated.append(idx)
            by_axis[idx] = {str(v["skuKey"]): v for v in vals}
    return populated, by_axis


def _pick_color_axis(populated_other: list[int], by_axis: dict[int, dict[str, dict]], embedded_only: bool) -> int | None:
    if not populated_other:
        return None
    if len(populated_other) == 1:
        return populated_other[0]
    if embedded_only:
        with_sizes = [
            idx for idx in populated_other
            if _extract_size_tokens([str(v.get("name") or "") for v in by_axis[idx].values()])
        ]
        if len(with_sizes) == 1:
            return with_sizes[0]
    return populated_other[0]


def _sku_display_name(sku_key: str, axes: list[dict], by_axis: dict[int, dict[str, dict]],
                      populated_other: list[int]) -> str:
    tokens = [t for t in str(sku_key).split(";") if t]
    parts = []
    for idx in populated_other:
        matched = [str(by_axis[idx][t].get("name") or "").strip() for t in tokens if t in by_axis[idx]]
        if matched:
            parts.append(matched[0])
    return " / ".join(parts) if parts else str(sku_key)


def _build_split_plan(
    draft: dict,
    rule: dict,
    matched: tuple[int, dict] | None,
    axes: list[dict],
    axis_name: str,
    color_axis_index: int | None,
    row_assignments: list[dict],
    *,
    source: str,
    choice: dict | None = None,
) -> dict | None:
    """Build a collision-free split plan with migrated saleAttributes and skuMap key bijection."""
    sku_map = draft.get("skuMap") or {}
    if len(row_assignments) != len(sku_map):
        return None
    choose_max = rule.get("chooseMaxNum")
    distinct_sizes = {}
    for item in row_assignments:
        opt = item["size_opt"]
        distinct_sizes.setdefault(opt["vid"], opt)
    if not distinct_sizes or (isinstance(choose_max, int) and len(distinct_sizes) > choose_max):
        return None

    size_axis_idx = matched[0] if matched else len(axes)
    existing_axis = matched[1] if matched else {}
    axis_meta = {
        "templatePid": existing_axis.get("templatePid") if existing_axis.get("templatePid") is not None else rule.get("templatePid"),
        "pid": existing_axis.get("pid") if existing_axis.get("pid") is not None else rule.get("pid"),
        "refPid": existing_axis.get("refPid") if existing_axis.get("refPid") is not None else rule.get("refPid"),
        "parentSpecId": existing_axis.get("parentSpecId") if existing_axis.get("parentSpecId") is not None else rule.get("parentSpecId"),
        "name": axis_name,
    }

    # Build preserved/rewritten color options if a color axis is being rewritten.
    rewrite_color = color_axis_index is not None and any(item.get("color_changed") for item in row_assignments)
    orig_color_by_key = {}
    orig_color_by_name = {}
    if color_axis_index is not None and 0 <= color_axis_index < len(axes):
        for val in _populated_values(axes[color_axis_index]):
            orig_color_by_key[str(val["skuKey"])] = val
            orig_color_by_name.setdefault(_norm(val["name"]), val)

    # Reserve tokens of untouched axes so newly generated skuKeys never collide with them.
    used_keys = set()
    for idx, axis in enumerate(axes):
        if matched and idx == matched[0]:
            continue
        if rewrite_color and idx == color_axis_index:
            continue
        for val in _populated_values(axis):
            used_keys.add(str(val["skuKey"]))

    color_options = []
    color_key_by_norm = {}
    if rewrite_color:
        for item in row_assignments:
            cname = str(item.get("color") or "").strip()
            if not cname or sale_value_char_len(cname) > MAX_CUSTOM_SALE_VALUE_LEN:
                return None
            cnorm = _norm(cname)
            if cnorm in color_key_by_norm:
                continue
            orig_val = orig_color_by_key.get(str(item.get("orig_color_key") or ""))
            reuse = orig_color_by_name.get(cnorm)
            if reuse and str(reuse["skuKey"]) not in used_keys:
                ckey = str(reuse["skuKey"])
                used_keys.add(ckey)
                color_options.append(deepcopy(reuse))
            else:
                ckey = _generate_sku_key(cname, 0, used_keys)
                used_keys.add(ckey)
                img_urls = deepcopy(orig_val.get("imgUrls")) if isinstance(orig_val, dict) and orig_val.get("imgUrls") else None
                color_options.append({
                    "vid": 0,
                    "skuKey": ckey,
                    "name": cname,
                    "imgUrls": img_urls,
                    "itemNum": None,
                })
            color_key_by_norm[cnorm] = ckey

    size_options = []
    size_key_by_vid = {}
    for vid, opt in distinct_sizes.items():
        skey = _generate_sku_key(opt["name"], vid, used_keys)
        used_keys.add(skey)
        size_key_by_vid[vid] = skey
        size_options.append({
            "vid": vid,
            "skuKey": skey,
            "name": opt["name"],
            "imgUrls": None,
            "itemNum": None,
        })

    # Compute insert position of size axis among populated axes.
    insert_pos = sum(
        1 for pos, axis in enumerate(axes)
        if pos < size_axis_idx and isinstance(axis, dict) and _populated_values(axis)
    )
    color_populated_pos = None
    if rewrite_color and color_axis_index is not None:
        color_populated_pos = sum(
            1 for pos, axis in enumerate(axes)
            if pos < color_axis_index and isinstance(axis, dict) and _populated_values(axis)
        )

    sku_key_map = {}
    seen_new_keys = set()
    original_labels = []
    for item in row_assignments:
        old_key = item["sku_key"]
        if old_key not in sku_map:
            return None
        tokens = [t for t in str(old_key).split(";") if t]
        if rewrite_color and color_populated_pos is not None:
            new_ckey = color_key_by_norm[_norm(item["color"])]
            orig_ckey = str(item.get("orig_color_key") or "")
            if orig_ckey and orig_ckey in tokens:
                tokens = [new_ckey if t == orig_ckey else t for t in tokens]
            elif color_populated_pos < len(tokens):
                tokens[color_populated_pos] = new_ckey
            else:
                tokens.append(new_ckey)
        skey = size_key_by_vid[item["size_opt"]["vid"]]
        pos = min(insert_pos, len(tokens))
        migrated = tokens[:pos] + [skey] + tokens[pos:]
        new_key = ";" + ";".join(migrated) + ";"
        if new_key in seen_new_keys:
            return None
        seen_new_keys.add(new_key)
        sku_key_map[old_key] = new_key
        original_labels.append({
            "size": item["size_opt"]["name"],
            "color": item.get("color") or "",
            "original": item.get("original_name") or "",
        })

    plan = {
        "status": "split",
        "source": source,
        "axis_name": axis_name,
        "axis_index": size_axis_idx,
        "axis_exists": matched is not None,
        "axis_meta": axis_meta,
        "size_options": size_options,
        "color_axis_index": color_axis_index if rewrite_color else None,
        "color_options": color_options if rewrite_color else [],
        "sku_key_map": sku_key_map,
        "original_labels": original_labels,
        "sku_count": len(sku_map),
    }
    if choice is not None:
        plan["choice"] = deepcopy(choice)
    return plan


def _norm(value) -> str:
    return unicodedata.normalize("NFKC", str(value or "")).strip().lower()


def _is_size_axis(item: dict) -> bool:
    if not isinstance(item, dict):
        return False
    if item.get("parentSpecId") == 3001 or item.get("pid") == 14 or str(item.get("feature", "")) == "2":
        return True
    return _norm(item.get("name")) in _SIZE_AXIS_NAMES


def _is_color_axis(item: dict) -> bool:
    if not isinstance(item, dict):
        return False
    if item.get("parentSpecId") == 1001 or item.get("pid") == 13:
        return True
    return _norm(item.get("name")) in _COLOR_AXIS_NAMES


def _is_empty_single_sku(draft: dict, axes: list[dict]) -> bool:
    if any(_populated_values(a) for a in axes):
        return False
    sku_map = draft.get("skuMap")
    if not isinstance(sku_map, dict) or len(sku_map) != 1:
        return False
    return not any(tok for key in sku_map for tok in str(key).split(";") if tok)


def _plan_empty_sale_attributes(draft: dict, axes: list[dict], sale_rules: list) -> dict:
    """Autofill one safe default sale option when a single-SKU draft has no sale spec names at all."""
    if not _is_empty_single_sku(draft, axes):
        return {"status": "ok"}

    valid_rules = [
        rule for rule in (sale_rules or [])
        if isinstance(rule, dict) and not (isinstance(rule.get("chooseMaxNum"), int) and rule["chooseMaxNum"] < 1)
    ]

    def _matched_axis(rule: dict):
        matches = [(idx, axis) for idx, axis in enumerate(axes) if _rule_matches_axis(rule, axis)]
        return matches[0] if len(matches) == 1 else None

    def _make_autofill(axis_meta: dict, matched, option_name: str, option_vid: int) -> dict:
        sku_key = _generate_sku_key(option_name, option_vid, _existing_sku_keys(draft))
        return {
            "status": "autofill",
            "axis_name": axis_meta["name"],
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
            "sku_count": 1,
        }

    string_candidates = []
    for order, rule in enumerate(valid_rules):
        if rule.get("valueType") == "STRING" or (rule.get("valueType") != "SELECT" and not (rule.get("values") or [])):
            matched = _matched_axis(rule)
            is_size = _is_size_axis(rule)
            if matched is not None and not is_size:
                rank = 0
            elif _is_color_axis(rule):
                rank = 1
            elif not is_size:
                rank = 2
            elif matched is not None:
                rank = 3
            else:
                rank = 4
            string_candidates.append((rank, order, rule, matched))

    if string_candidates:
        string_candidates.sort(key=lambda item: (item[0], item[1]))
        _, _, rule, matched = string_candidates[0]
        existing = matched[1] if matched else {}
        axis_name = str(existing.get("name") or rule.get("name") or "颜色").strip() or "颜色"
        axis_meta = {
            "templatePid": existing.get("templatePid") if existing.get("templatePid") is not None else rule.get("templatePid"),
            "pid": existing.get("pid") if existing.get("pid") is not None else rule.get("pid"),
            "refPid": existing.get("refPid") if existing.get("refPid") is not None else rule.get("refPid"),
            "parentSpecId": existing.get("parentSpecId") if existing.get("parentSpecId") is not None else rule.get("parentSpecId"),
            "name": axis_name,
        }
        option_name = _DEFAULT_EMPTY_SIZE_VALUE if _is_size_axis(rule) else _DEFAULT_EMPTY_SALE_VALUE
        return _make_autofill(axis_meta, matched, option_name, 0)

    for rule in valid_rules:
        if rule.get("valueType") != "SELECT":
            continue
        chosen = _find_one_size_option(rule.get("values") or [])
        if chosen is not None:
            matched = _matched_axis(rule)
            existing = matched[1] if matched else {}
            axis_name = str(existing.get("name") or rule.get("name") or "尺码").strip() or "尺码"
            axis_meta = {
                "templatePid": existing.get("templatePid") if existing.get("templatePid") is not None else rule.get("templatePid"),
                "pid": existing.get("pid") if existing.get("pid") is not None else rule.get("pid"),
                "refPid": existing.get("refPid") if existing.get("refPid") is not None else rule.get("refPid"),
                "parentSpecId": existing.get("parentSpecId") if existing.get("parentSpecId") is not None else rule.get("parentSpecId"),
                "name": axis_name,
            }
            return _make_autofill(axis_meta, matched, chosen["name"].strip(), int(chosen["vid"]))

    if valid_rules:
        names = "、".join(str(r.get("name") or "销售规格") for r in valid_rules[:3])
        return {
            "status": "blocked",
            "kind": "other",
            "axis_name": names,
            "reason": f"草稿没有任何销售规格（商品规格名称为空），且当前类目不支持自定义规格或均码，请先在妙手草稿中补选规格（{names}）并保存后再试。",
        }

    if axes:
        existing = axes[0]
        axis_name = str(existing.get("name") or "颜色").strip() or "颜色"
        axis_meta = {
            "templatePid": existing.get("templatePid"),
            "pid": existing.get("pid"),
            "refPid": existing.get("refPid"),
            "parentSpecId": existing.get("parentSpecId") if existing.get("parentSpecId") is not None else 1001,
            "name": axis_name,
        }
        option_name = _DEFAULT_EMPTY_SIZE_VALUE if _is_size_axis(existing) else _DEFAULT_EMPTY_SALE_VALUE
        return _make_autofill(axis_meta, (0, existing), option_name, 0)

    axis_meta = {
        "templatePid": None,
        "pid": None,
        "refPid": None,
        "parentSpecId": 1001,
        "name": "颜色",
    }
    return _make_autofill(axis_meta, None, _DEFAULT_EMPTY_SALE_VALUE, 0)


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


def plan_required_sale_size(draft: dict, category_rules: dict | None, *, sale_size_choice: dict | None = None) -> dict:
    """Inspect required saleAttributeRules vs draft saleAttributes.

    Returns one of:
    - {"status": "ok"}
    - {"status": "autofill", "axis_name": ..., "axis_index": ..., "axis_exists": ...,
       "axis_meta": ..., "option": {...}, "sku_count": ...}
    - {"status": "split", "source": "auto"|"manual", "axis_name": ..., "size_options": [...],
       "color_axis_index": ..., "color_options": [...], "sku_key_map": {...}, ...}
    - {"status": "blocked", "reason": ..., ...}
    """
    if not isinstance(draft, dict) or not isinstance(category_rules, dict):
        return {"status": "ok"}
    axes = [a for a in (draft.get("saleAttributes") or []) if isinstance(a, dict)]
    sale_rules = category_rules.get("saleAttributeRules")
    if not isinstance(sale_rules, list) or not sale_rules:
        if sale_size_choice is not None:
            return {"status": "ok"}
        return _plan_empty_sale_attributes(draft, axes, [])

    missing = []
    for rule in sale_rules:
        if not isinstance(rule, dict) or rule.get("required") is not True:
            continue
        matches = [(idx, axis) for idx, axis in enumerate(axes) if _rule_matches_axis(rule, axis)]
        if len(matches) > 1:
            name = rule.get("name") or "销售规格"
            return {
                "status": "blocked",
                "kind": "other",
                "axis_name": str(name).strip(),
                "reason": f"草稿存在多个重复的必填销售规格【{name}】，请先在妙手核对草稿规格。",
            }
        if matches and _populated_values(matches[0][1]):
            continue
        missing.append((rule, matches[0] if matches else None))

    if not missing:
        if sale_size_choice is not None:
            raise ValueError("妙手草稿必填尺码已存在，无需套用旧的尺码拆分方案，请重新检查。")
        return _plan_empty_sale_attributes(draft, axes, sale_rules)

    if len(missing) > 1 or not _is_size_axis(missing[0][0]):
        names = "、".join(str(r.get("name") or "销售规格") for r, _ in missing)
        return {
            "status": "blocked",
            "kind": "other",
            "axis_name": names,
            "reason": f"生成前发现妙手必填销售规格【{names}】为空，无法自动补填。请先在妙手草稿中补选对应规格并保存后再执行。",
        }

    rule, matched = missing[0]
    axis_name = str((matched[1].get("name") if matched else None) or rule.get("name") or "尺码").strip()
    if rule.get("mainSale") is True:
        return {
            "status": "blocked",
            "kind": "other",
            "axis_name": axis_name,
            "reason": f"生成前发现主销售规格【{axis_name}】为空，请先在妙手草稿中补选规格并保存后再执行。",
        }
    if rule.get("valueType") != "SELECT":
        return {
            "status": "blocked",
            "kind": "other",
            "axis_name": axis_name,
            "reason": f"生成前发现必填销售规格【{axis_name}】为空（非枚举选项），请先在妙手草稿中补填并保存后再执行。",
        }
    choose_max = rule.get("chooseMaxNum")
    if isinstance(choose_max, int) and choose_max < 1:
        return {
            "status": "blocked",
            "kind": "other",
            "axis_name": axis_name,
            "reason": f"妙手类目规则未开放销售规格【{axis_name}】的可选数量，请在妙手核对类目规格。",
        }

    sku_map = draft.get("skuMap")
    if not isinstance(sku_map, dict) or not sku_map:
        return {
            "status": "blocked",
            "kind": "other",
            "axis_name": axis_name,
            "reason": f"草稿缺少有效 SKU，无法自动补填必填销售规格【{axis_name}】。",
        }

    by_vid, by_key, ordered_opts = _official_size_lookup(rule.get("values") or [])
    allowed = [opt["name"] for opt in ordered_opts]
    size_axis_idx = matched[0] if matched else None
    populated_other, by_axis = _sku_axis_tokens(draft, axes, size_axis_idx)

    other_names = [
        str(v.get("name") or "").strip()
        for idx in populated_other
        for v in by_axis[idx].values()
    ]
    embedded_sizes = _extract_size_tokens(other_names)
    color_axis_index = _pick_color_axis(populated_other, by_axis, embedded_only=bool(embedded_sizes))
    color_axis_name = str(axes[color_axis_index].get("name") or "颜色").strip() if color_axis_index is not None else ""

    def _sku_color_info(sku_key: str) -> tuple[str, str]:
        if color_axis_index is None:
            return "", ""
        tokens = [t for t in str(sku_key).split(";") if t]
        for tok in tokens:
            if tok in by_axis[color_axis_index]:
                return tok, str(by_axis[color_axis_index][tok].get("name") or "").strip()
        return "", ""

    # User-confirmed mapping from the workbench modal.
    if sale_size_choice is not None:
        if not isinstance(sale_size_choice, dict) or str(sale_size_choice.get("cid") or "") != str(draft.get("cid") or ""):
            raise ValueError("尺码拆分方案与当前商品类目不一致，请重新确认。")
        choice_rows = sale_size_choice.get("rows")
        if not isinstance(choice_rows, list) or len(choice_rows) != len(sku_map):
            raise ValueError("尺码拆分方案与当前草稿的 SKU 数量不一致，请刷新后重新确认。")
        seen_keys = set()
        assignments = []
        distinct_vids = set()
        for entry in choice_rows:
            if not isinstance(entry, dict):
                raise ValueError("尺码拆分方案格式有误。")
            skey = entry.get("sku_key")
            svid = entry.get("size_vid")
            if not isinstance(skey, str) or skey not in sku_map or skey in seen_keys:
                raise ValueError("尺码拆分方案中的 SKU 与当前草稿不匹配，请重新确认。")
            if type(svid) is not int or svid not in by_vid:
                raise ValueError("所选尺码不在妙手当前类目允许的选项内，请重新选择。")
            seen_keys.add(skey)
            distinct_vids.add(svid)
            orig_ckey, orig_cname = _sku_color_info(skey)
            raw_color = entry.get("color")
            if color_axis_index is not None:
                cname = orig_cname if raw_color is None else str(raw_color).strip()
                if not cname:
                    raise ValueError(f"请为 SKU「{_sku_display_name(skey, axes, by_axis, populated_other)}」填写有效的{color_axis_name}名称。")
                if sale_value_char_len(cname) > MAX_CUSTOM_SALE_VALUE_LEN:
                    raise ValueError(f"{color_axis_name}名称「{cname}」超过 {MAX_CUSTOM_SALE_VALUE_LEN} 字上限，请缩短后再试。")
                color_changed = cname != orig_cname
            else:
                cname, color_changed = "", False
            assignments.append({
                "sku_key": skey,
                "size_opt": by_vid[svid],
                "color": cname,
                "orig_color_key": orig_ckey,
                "color_changed": color_changed,
                "original_name": _sku_display_name(skey, axes, by_axis, populated_other),
            })
        if isinstance(choose_max, int) and len(distinct_vids) > choose_max:
            raise ValueError(f"当前类目【{axis_name}】最多只能选择 {choose_max} 个尺码，请精简后再试。")
        plan = _build_split_plan(
            draft, rule, matched, axes, axis_name, color_axis_index, assignments,
            source="manual", choice=sale_size_choice,
        )
        if plan is None:
            raise ValueError(f"拆分后存在重复的「{color_axis_name or '规格'} + {axis_name}」组合，请调整后再提交。")
        return plan

    chosen_one_size = _find_one_size_option(rule.get("values") or [])
    should_try_split = len(embedded_sizes) >= 2 or (chosen_one_size is None and len(embedded_sizes) >= 1)

    def _modal_rows(parsed_by_key: dict[str, tuple[dict | None, str]]) -> list[dict]:
        rows_out = []
        all_empty_stripped = bool(parsed_by_key) and all(not col for _, col in parsed_by_key.values())
        orig_names = {k: _sku_color_info(k)[1] for k in sku_map}
        fallback_color = _infer_shared_style_name(draft, orig_names) if all_empty_stripped else ""
        for skey, sku in sku_map.items():
            orig_ckey, orig_cname = _sku_color_info(skey)
            disp = _sku_display_name(skey, axes, by_axis, populated_other)
            opt, stripped = parsed_by_key.get(skey, (None, orig_cname))
            suggested_color = stripped or fallback_color or orig_cname
            rows_out.append({
                "sku_key": skey,
                "original_name": disp,
                "price": sku.get("price") if isinstance(sku, dict) else None,
                "suggested_color": suggested_color,
                "suggested_size_vid": opt["vid"] if opt else None,
            })
        return rows_out

    if should_try_split and ordered_opts:
        parsed_by_key = {}
        orig_names = {}
        can_auto = color_axis_index is not None
        for skey in sku_map:
            orig_ckey, orig_cname = _sku_color_info(skey)
            orig_names[skey] = orig_cname
            opt, stripped = _parse_variant_size(orig_cname, by_key)
            parsed_by_key[skey] = (opt, stripped)
            if opt is None:
                can_auto = False
        if can_auto:
            all_empty = all(not col for _, col in parsed_by_key.values())
            shared_style = _infer_shared_style_name(draft, orig_names) if all_empty else "主图款"
            assignments = []
            for skey in sku_map:
                orig_ckey, orig_cname = _sku_color_info(skey)
                opt, stripped = parsed_by_key[skey]
                cname = stripped if stripped else shared_style
                assignments.append({
                    "sku_key": skey,
                    "size_opt": opt,
                    "color": cname,
                    "orig_color_key": orig_ckey,
                    "color_changed": cname != orig_cname,
                    "original_name": _sku_display_name(skey, axes, by_axis, populated_other),
                })
            auto_plan = _build_split_plan(
                draft, rule, matched, axes, axis_name, color_axis_index, assignments,
                source="auto",
            )
            if auto_plan is not None:
                return auto_plan

        sample = "、".join(embedded_sizes[:6])
        return {
            "status": "blocked",
            "kind": "embedded_sizes",
            "axis_name": axis_name,
            "embedded_sizes": embedded_sizes[:12],
            "existing_variants": [n for n in other_names if n][:12],
            "allowed_options": allowed[:20],
            "can_configure": bool(ordered_opts),
            "choose_max": choose_max if isinstance(choose_max, int) else None,
            "color_axis_name": color_axis_name,
            "editable_color": color_axis_index is not None,
            "allowed_size_options": ordered_opts[:50],
            "sku_rows": _modal_rows(parsed_by_key),
            "reason": (
                f"生成前发现必填销售规格【{axis_name}】为空，且现有规格名称包含多个尺码字样（{sample}），"
                f"无法全自动唯一拆分。请在弹窗中确认各 SKU 对应的尺码后直接生成。"
            ),
        }

    if chosen_one_size is None:
        hint = f"（可选：{'、'.join(allowed[:8])}{' 等' if len(allowed) > 8 else ''}）" if allowed else ""
        return {
            "status": "blocked",
            "kind": "no_one_size",
            "axis_name": axis_name,
            "existing_variants": [n for n in other_names if n][:12],
            "allowed_options": allowed[:20],
            "can_configure": bool(ordered_opts),
            "choose_max": choose_max if isinstance(choose_max, int) else None,
            "color_axis_name": color_axis_name,
            "editable_color": color_axis_index is not None,
            "allowed_size_options": ordered_opts[:50],
            "sku_rows": _modal_rows({}),
            "reason": (
                f"生成前发现妙手必填销售规格【{axis_name}】为空，且该类目不支持均码/one-size{hint}。"
                f"请在弹窗中为各 SKU 选择实际售卖尺码后直接生成。"
            ),
        }

    option_name = chosen_one_size["name"].strip()
    option_vid = int(chosen_one_size["vid"])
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
    """Return a copy of draft with saleAttributes updated for autofill or split."""
    if not isinstance(draft, dict) or not isinstance(plan, dict) or plan.get("status") not in ("autofill", "split"):
        return draft
    axes = deepcopy(draft.get("saleAttributes") or [])
    axis_meta = plan["axis_meta"]
    idx = plan.get("axis_index")
    new_size_values = [deepcopy(plan["option"])] if plan.get("status") == "autofill" else deepcopy(plan.get("size_options") or [])
    if (plan.get("axis_exists") and isinstance(idx, int) and 0 <= idx < len(axes)
            and isinstance(axes[idx], dict)):
        target = axes[idx]
        if not _populated_values(target):
            for key in ("templatePid", "pid", "refPid", "parentSpecId", "name"):
                if target.get(key) is None and axis_meta.get(key) is not None:
                    target[key] = axis_meta[key]
            target["values"] = new_size_values
    else:
        axes.append({**deepcopy(axis_meta), "values": new_size_values})
    if plan.get("status") == "split" and plan.get("color_axis_index") is not None:
        cidx = plan["color_axis_index"]
        if isinstance(cidx, int) and 0 <= cidx < len(axes) and isinstance(axes[cidx], dict):
            axes[cidx]["values"] = deepcopy(plan.get("color_options") or [])
    return {**draft, "saleAttributes": axes}


def migrated_sku_key_map(draft: dict, plan: dict | None) -> dict[str, str]:
    """Return {old_sku_key: new_sku_key} for applying plan to draft, or {} if no migration applies."""
    if not isinstance(draft, dict) or not isinstance(plan, dict) or plan.get("status") not in ("autofill", "split"):
        return {}
    if plan.get("status") == "split":
        mapping = plan.get("sku_key_map") or {}
        sku_keys = set(draft.get("skuMap") or {})
        if not mapping or set(mapping) != sku_keys:
            return {}
        return dict(mapping)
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
    if not isinstance(draft, dict) or not isinstance(plan, dict) or plan.get("status") not in ("autofill", "split"):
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


def inject_sale_size_notes(source: dict | None, plan: dict | None) -> dict:
    """Preserve original embedded size descriptions in source.notesText when splitting SKU labels."""
    base = dict(source) if isinstance(source, dict) else {}
    if not isinstance(plan, dict) or plan.get("status") != "split":
        return base
    entries = []
    seen = set()
    for item in plan.get("original_labels") or []:
        if not isinstance(item, dict):
            continue
        size = str(item.get("size") or "").strip()
        color = str(item.get("color") or "").strip()
        original = str(item.get("original") or "").strip()
        if not size or not original or original == size:
            continue
        line = f"{size}（{color}）：{original}" if color else f"{size}：{original}"
        if line not in seen:
            seen.add(line)
            entries.append(line)
    if not entries:
        return base
    note = "原SKU规格说明：" + "；".join(entries)
    existing = str(base.get("notesText") or "").strip()
    if note not in existing:
        base["notesText"] = (existing + "\n" + note).strip() if existing else note
    return base


def detect_multi_size_warning(result: dict | None, before: dict | None, plan: dict | None) -> str:
    """Warn the reviewer if source observations or garment title suggest multiple sizes."""
    if not isinstance(plan, dict) or plan.get("status") != "autofill":
        return ""
    if not _is_size_axis(plan.get("axis_meta") or {"name": plan.get("axis_name")}):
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
    if not isinstance(plan, dict) or plan.get("status") not in ("autofill", "split"):
        return None
    if plan.get("status") == "split":
        sizes = [str(opt.get("name") or "").strip() for opt in (plan.get("size_options") or [])
                 if isinstance(opt, dict) and str(opt.get("name") or "").strip()]
        colors = [str(opt.get("name") or "").strip() for opt in (plan.get("color_options") or [])
                  if isinstance(opt, dict) and str(opt.get("name") or "").strip()]
        return {
            "mode": "split",
            "source": str(plan.get("source") or "auto"),
            "axis_name": str(plan.get("axis_name") or "尺码"),
            "option_name": " / ".join(sizes),
            "sizes": sizes,
            "colors": colors,
            "sku_count": int(plan.get("sku_count") or 0),
            "warning": "",
        }
    option = plan.get("option") or {}
    return {
        "mode": "autofill",
        "axis_name": str(plan.get("axis_name") or "尺码"),
        "option_name": str(option.get("name") or ""),
        "sku_count": int(plan.get("sku_count") or 0),
        "warning": detect_multi_size_warning(result, before, plan),
    }


def sale_value_char_len(text: str) -> int:
    """UTF-16 code-unit length matching Miaoshou/Java string length checks."""
    return len(str(text or "").encode("utf-16-le")) // 2


def is_custom_sale_value(value) -> bool:
    if not isinstance(value, dict):
        return False
    vid = value.get("vid")
    return type(vid) is not bool and vid in (None, "", 0, "0")


def _take_by_char_len(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    total = 0
    chars = []
    for ch in text:
        width = len(ch.encode("utf-16-le")) // 2
        if total + width > limit:
            break
        chars.append(ch)
        total += width
    return "".join(chars)


def shorten_sale_value_name(name: str, *, used=None, max_len: int = MAX_CUSTOM_SALE_VALUE_LEN) -> str:
    """Deterministically shorten an oversized custom sale-attribute value to <= max_len without sibling collisions."""
    used_keys = {_norm(u) for u in (used or ()) if _norm(u)}
    raw = str(name or "")
    text = re.sub(r"\s+", " ", raw).strip()
    if not text:
        return ""

    if sale_value_char_len(text) <= max_len:
        candidate = text
    else:
        closer = text[-1] if text[-1] in _CLOSING_TO_OPENING else ""
        candidate = ""
        if closer:
            opener = _CLOSING_TO_OPENING[closer]
            cut = _take_by_char_len(text, max_len)
            open_idx = cut.rfind(opener)
            # Only balance when the cut splits the final bracket pair itself.
            if open_idx >= 0 and cut.rfind(closer) < open_idx and text.find(closer, open_idx + 1) == len(text) - 1:
                cut_for_close = _take_by_char_len(text, max_len - sale_value_char_len(closer))
                if open_idx < len(cut_for_close):
                    inside = cut_for_close[open_idx + 1:]
                    sep_matches = [m for m in re.finditer(r"[\s,，、/+|·;；-]+", inside) if inside[:m.start()].strip()]
                    if sep_matches:
                        trimmed_inside = inside[:sep_matches[-1].start()].rstrip()
                        candidate = cut_for_close[:open_idx + 1] + trimmed_inside + closer
                    elif inside.rstrip():
                        candidate = cut_for_close[:open_idx + 1] + inside.rstrip() + closer
                    else:
                        candidate = cut_for_close[:open_idx].rstrip(_TRIM_TRAILING_CHARS)
                else:
                    candidate = cut[:open_idx].rstrip(_TRIM_TRAILING_CHARS)
        if not candidate:
            candidate = _take_by_char_len(text, max_len).rstrip(_TRIM_TRAILING_CHARS)
        if not candidate:
            candidate = _take_by_char_len(text, max_len).strip() or _take_by_char_len(raw, max_len)

    if candidate and _norm(candidate) not in used_keys:
        return candidate
    raw_cut = _take_by_char_len(text, max_len).strip()
    if raw_cut and _norm(raw_cut) not in used_keys:
        return raw_cut
    for index in range(2, 10000):
        suffix = f"-{index}"
        stem_limit = max_len - sale_value_char_len(suffix)
        stem = _take_by_char_len(text, stem_limit).rstrip(_TRIM_TRAILING_CHARS) or _take_by_char_len(text, stem_limit).strip()
        unique = f"{stem}{suffix}"
        if _norm(unique) not in used_keys:
            return unique
    return _take_by_char_len(text, max_len)


def oversized_sale_values(draft: dict, *, max_len: int = MAX_CUSTOM_SALE_VALUE_LEN) -> list[dict]:
    """Return all custom saleAttributes values whose length exceeds max_len, with collision-safe suggestions."""
    if not isinstance(draft, dict):
        return []
    found = []
    for axis_index, axis in enumerate(draft.get("saleAttributes") or []):
        if not isinstance(axis, dict):
            continue
        values = axis.get("values") or []
        if not isinstance(values, list):
            continue
        axis_name = str(axis.get("name") or "销售规格").strip() or "销售规格"
        key_counts = Counter(
            str(v.get("skuKey") or "").strip()
            for v in values
            if isinstance(v, dict) and str(v.get("skuKey") or "").strip()
        )
        used = {
            _norm(v["name"])
            for v in values
            if isinstance(v, dict) and isinstance(v.get("name"), str)
            and not (is_custom_sale_value(v) and sale_value_char_len(v["name"]) > max_len)
            and _norm(v["name"])
        }
        for value in values:
            if not (is_custom_sale_value(value) and isinstance(value.get("name"), str)):
                continue
            length = sale_value_char_len(value["name"])
            if length <= max_len:
                continue
            sku_key = str(value.get("skuKey") or "").strip()
            repairable = bool(sku_key and key_counts[sku_key] == 1)
            suggested = ""
            if repairable:
                suggested = shorten_sale_value_name(value["name"], used=used, max_len=max_len)
                if suggested:
                    used.add(_norm(suggested))
            found.append({
                "axis_index": axis_index,
                "axis_name": axis_name,
                "sku_key": sku_key,
                "name": value["name"],
                "length": length,
                "suggested": suggested,
                "repairable": repairable,
            })
    return found


def sync_size_chart_names(payload: dict, before_trim_draft: dict, trimmed_patches: list[dict]) -> None:
    """Keep sizeCharts sizeName entries aligned when a custom sale-attribute option was trimmed."""
    charts = payload.get("sizeCharts")
    if not isinstance(charts, list) or not charts or not trimmed_patches:
        return
    direct = {}
    ambiguous = set()
    for patch in trimmed_patches:
        old, new = patch.get("previous"), patch.get("value")
        if not isinstance(old, str) or not isinstance(new, str) or old == new:
            continue
        if old in direct and direct[old] != new:
            ambiguous.add(old)
        else:
            direct[old] = new
    for old in ambiguous:
        direct.pop(old, None)

    def _sku_label_map(draft: dict) -> dict[str, str]:
        axes = [a for a in (draft.get("saleAttributes") or []) if isinstance(a, dict)]
        size_axes = [a for a in axes if _is_size_axis(a)]
        if len(size_axes) == 1 and _populated_values(size_axes[0]):
            active = [_populated_values(size_axes[0])]
        else:
            active = [_populated_values(a) for a in axes if a not in size_axes and _populated_values(a)]
        if not active:
            return {}
        out = {}
        for sku_key in (draft.get("skuMap") or {}):
            tokens = set(str(sku_key).strip(";").split(";")) - {""}
            parts = []
            for vals in active:
                matches = [v for v in vals if str(v.get("skuKey") or "") in tokens and str(v.get("name") or "").strip()]
                if len(matches) != 1:
                    parts = []
                    break
                parts.append(str(matches[0]["name"]).strip())
            if parts:
                out[sku_key] = " / ".join(parts)
        return out

    old_labels = _sku_label_map(before_trim_draft)
    new_labels = _sku_label_map(payload)
    mapping = dict(direct)
    for sku_key, old_label in old_labels.items():
        new_label = new_labels.get(sku_key)
        if new_label and old_label != new_label:
            mapping[old_label] = new_label

    if not mapping:
        return
    for table in charts:
        if not isinstance(table, dict):
            continue
        items = table.get("sizeItems") or []
        if not isinstance(items, list):
            continue
        renamed = [mapping.get(item.get("sizeName"), item.get("sizeName")) if isinstance(item, dict) else None for item in items]
        names = [n for n in renamed if isinstance(n, str)]
        if len(names) != len(set(names)):
            continue
        for item, new_name in zip(items, renamed):
            if isinstance(item, dict) and isinstance(new_name, str) and item.get("sizeName") != new_name:
                item["sizeName"] = new_name
