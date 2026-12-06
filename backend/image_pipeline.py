"""Select product photographs using independent, single-image Coze calls.

Only this module creates a plan. The client may choose existing item IDs, but
cannot supply a verdict, a candidate URL for an existing item, or a fingerprint.
"""
from copy import deepcopy

from .image_probe import probe, similar
from .results import MAIN_IMAGE_COUNT, _draft_image_sources, _list, _mapping, _original_url

DEFAULT_SETTINGS = {
    "mode": "stable", "review_limit": 15, "edit_limit": 8, "scene_limit": 2, "retries": 1,
    "auto_edit": True, "translate_dimensions": False, "generate_scenes": True,
    "filter_ads": True, "deduplicate": True,
}
_LIMITS = {"review_limit": (1, 50), "edit_limit": (0, 50), "scene_limit": (0, 5), "retries": (0, 1)}
_LABELS = {"original": "原图通过", "edited": "去字通过", "generated": "AI 场景图"}
_CATEGORIES = ("product", "scene", "detail", "dimensions", "ad", "other")


def validate_settings(settings):
    if not isinstance(settings, dict) or settings.keys() - DEFAULT_SETTINGS.keys():
        raise ValueError("图片处理设置包含未知字段。")
    values = {**DEFAULT_SETTINGS, **settings}
    if values["mode"] not in ("stable", "smart"):
        raise ValueError("请选择稳定版或智能图片处理。")
    for key, (low, high) in _LIMITS.items():
        if type(values[key]) is not int or not low <= values[key] <= high:
            raise ValueError(f"图片设置 {key} 应为 {low} 至 {high} 的整数。")
    for key, default in DEFAULT_SETTINGS.items():
        if type(default) is bool and type(values[key]) is not bool:
            raise ValueError(f"图片设置 {key} 应为开关。")
    # Read old settings without reviving translation or approval of advertising.
    # Only product printing can remain. Other labels must be removed or skipped.
    values.update(translate_dimensions=False, filter_ads=True)
    return values


def _new_item(items, source, role, *, scene=False):
    return dict(id=f"img-{len(items) + 1}", original=source, url=source, role=role, generated=scene,
                status="pending", kind="未审核", category="other", reason="", score=0,
                can_approve=False, verified=False)


def _sources(raw, before):
    sources = {}
    materials = _mapping(raw.get("source_materials"))
    for draft in (before, materials.get("draft"), materials.get("supplier")):
        for value, role, _ in _draft_image_sources(_mapping(draft)):
            url = _original_url(value)
            if url:
                sources.setdefault(url, role)
    for task in _list(raw.get("image_tasks")) + _list(raw.get("skus")):
        task = _mapping(task)
        url = _original_url(task.get("source_url") or task.get("imgUrl"))
        if url:
            sources.setdefault(url, str(task.get("role") or "SKU图"))
    priority = {"主图": 0, "详情图": 1, "款式图": 2, "SKU图": 3}
    items = []
    for url, role in sorted(sources.items(), key=lambda entry: priority.get(entry[1], 4)):
        items.append(_new_item(items, url, role))
    return items


def _order(items):
    """Prefer a complete product for the cover, then vary the composition."""
    pool = [item for item in items if item["status"] == "approved"]
    selected = []
    for category in ("product", "scene", "product", "detail", "product"):
        if not pool:
            break
        best = min(pool, key=lambda item: (item["category"] != category, item["generated"],
                                          -item["score"]))
        selected.append(best["id"])
        pool.remove(best)
    return selected


def _reject(item, reason):
    if any(term in reason for term in ("人工", "请核对", "请对照", "请重新审核")):
        detail = reason.replace("，", "。").split("。")[0]
        reason = (detail + "，已跳过。" if detail and not any(t in detail for t in ("人工", "请"))
                  else "未通过自动校验，已跳过。")
    item.update(status="rejected", kind="已淘汰", reason=reason, verified=False, can_approve=False)


def _obsolete(item):
    # Old manual approvals and scene verdicts lack the current independent checks.
    return (item.get("status") == "review" or
            (item.get("status") == "approved" and (
                item.get("manual") or item.get("kind") in ("人工确认", "尺寸已处理")
                or item.get("category") == "dimensions"
                or (item.get("generated") and item.get("auto_verified") is not True))))


def reviewable_plan(plan):
    """Exclude legacy review items without modifying stored results."""
    obsolete = [i for i in _list(_mapping(plan).get("items")) if isinstance(i, dict) and _obsolete(i)]
    if not obsolete:
        return plan
    plan = deepcopy(plan)
    ids = [i.get("id") for i in obsolete]
    for item in plan["items"]:
        if isinstance(item, dict) and item.get("id") in ids:
            reason = item.get("reason") if item.get("status") == "review" and not item.get("generated") else None
            _reject(item, reason if isinstance(reason, str) and reason else "旧版记录未通过新版自动校验，已跳过。")
    if isinstance(plan.get("selected"), list):
        plan["selected"] = [uid for uid in plan["selected"] if uid not in ids]
    plan["stats"] = {**_mapping(plan.get("stats")), "rejected": sum(
        _mapping(item).get("status") == "rejected" for item in plan["items"])}
    return plan


def _source_role(item, call):
    if "source_role" not in item:
        inspect = getattr(call, "inspect_source", None)
        try:
            role = _mapping(inspect(item["original"])).get("role") if callable(inspect) else None
        except (OSError, ValueError, RuntimeError):
            role = None
        item["source_role"] = role if role in ("plain", "dimensions", "overlay") else "other"
    return item["source_role"]


def _source_duplicate(item, items, call, automatic):
    """Prefer unmarked originals over matching images with text overlays."""
    compare = getattr(call, "same_composition", None)
    source = item["source_fingerprint"]
    for other in items:
        if other["id"] == item["id"] or other["status"] != "approved" or other["generated"]:
            continue
        if source in (other["fingerprint"], other.get("source_fingerprint")):
            return other
        near = similar(source, other.get("source_fingerprint") or other["fingerprint"])
        if not near and not callable(compare):
            continue
        role, other_role = _source_role(item, call), _source_role(other, call)
        if role not in ("plain", "overlay") or other_role not in ("plain", "overlay"):
            continue
        same = None
        if callable(compare) and (near or role != other_role):
            try:
                same = compare(item["original"], other["original"])
            except (ValueError, RuntimeError, OSError):
                pass
        if same is True:
            if automatic and role == "plain" and other_role == "overlay":
                # Keep the existing accepted edit until the unmarked source passes its own audit.
                item["prefer_over"] = other["id"]
            else:
                return other
        elif near and role == other_role == "plain":
            if same is False:
                item["similar_to"] = other["fingerprint"]
            else:
                return other
    return None


def _duplicate(item, items, fingerprint):
    """Do not select identical files or near duplicates."""
    for other in items:
        if other["id"] == item["id"] or other["status"] != "approved":
            continue
        if fingerprint == other["fingerprint"]:
            return other
        if similar(fingerprint, other["fingerprint"]):
            return other
    return None


def _selected(plan, *, check_live=False, live_fingerprints=None):
    if not isinstance(plan, dict) or not isinstance(plan.get("items"), list):
        raise ValueError("图片审核记录缺失，请重新处理图片。")
    ids = plan.get("selected")
    if (not isinstance(ids, list) or len(ids) > MAIN_IMAGE_COUNT or not all(type(i) is str for i in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError("主图选择重复或数量无效。")
    items = {item["id"]: item for item in plan["items"] if isinstance(item, dict) and type(item.get("id")) is str}
    if len(items) != len(plan["items"]):
        raise ValueError("图片记录编号缺失或重复。")
    if check_live and len(ids) != MAIN_IMAGE_COUNT:
        raise ValueError(f"图片预检未通过，当前选中 {len(ids)} 张合格主图，"
                         f"还缺 {MAIN_IMAGE_COUNT - len(ids)} 张，已暂停回传。")
    checked = []
    if live_fingerprints is None:
        live_fingerprints = {}
    for i in ids:
        item = items.get(i, {})
        url = _original_url(item.get("url"))
        kind = item.get("kind")
        if (item.get("status") != "approved" or not url or not item.get("fingerprint")
                or not _original_url(item.get("original")) or not isinstance(item.get("role"), str)
                or item.get("category") not in ("product", "scene", "detail") or _obsolete(item)
                or item.get("verified") is not True or kind not in _LABELS.values()
                or (kind == "AI 场景图") != item.get("generated")
                or (kind == "原图通过") != (url == item.get("original"))):
            raise ValueError("选中的主图未通过自动审核。")
        if item.get("generated") and not _valid_reference(item, items.values()):
            raise ValueError("场景图的参考图已失效。")
        if any(image["url"] == url for image in checked) or _duplicate(item, checked, item["fingerprint"]):
            raise ValueError("选中的主图存在重复画面，请更换。")
        if check_live:
            # One preflight may assemble the same draft several times. Its
            # context belongs to that check alone. A real save starts fresh.
            checks = [(url, item["fingerprint"], "主图")]
            if item["generated"]:
                checks.append((item["original"], item["reference_fingerprint"], "主图的参考图"))
            for address, expected, label in checks:
                try:
                    current = live_fingerprints.get(address)
                    if current is None:
                        current = probe(address)
                except ValueError as exc:
                    raise ValueError(f"第 {len(checked) + 1} 张{label}无法访问，已暂停回传。") from exc
                if current != expected:
                    raise ValueError(f"第 {len(checked) + 1} 张{label}内容已变化，已暂停回传。")
                live_fingerprints[address] = current
        checked.append(item)
    return checked


def selected_gallery(plan, *, check_live=False, live_fingerprints=None):
    """Preview and draft assembly consume the exact same ordered selection."""
    plan = reviewable_plan(plan)
    return [dict(id=item["id"], url=item["url"], original=item["original"], kind=item["kind"],
                 role=item["role"], sku="", status=item["kind"], label=item["role"] + " · " + item["kind"])
            for item in _selected(plan, check_live=check_live, live_fingerprints=live_fingerprints)]


def _request(call, payload, retries):
    """Malformed audits get one re-read; a failed edit is retried against the original."""
    generating = payload["mode"] == "scene"
    edited = False
    rechecked = False
    while True:
        report = call("generate" if generating else "process", payload)
        report = _mapping(report)
        edited = edited or report.get("edited") is True or report.get("kind") in ("edited", "translated")
        status = report.get("status")
        kind = report.get("kind")
        if status in ("rejected", "review") or (
                status == "approved" and isinstance(kind, str) and (kind in _LABELS or kind == "translated")):
            return report, edited
        if generating:
            break
        if edited and retries and payload["allow_edit"]:
            payload = {**payload, "mode": "edit",
                       "feedback": str(report.get("feedback") or report.get("reason") or "请重新检查残字和商品保真。")[:600]}
            retries -= 1
        elif not edited and not rechecked:
            rechecked = True
        else:
            break
    return {**report, "status": "rejected",
            "reason": report.get("reason") or "未取得有效图片审核结果。"}, edited


def _reuse(item, plan, old):
    """Reuse an automatic approval only when the input and result are still identical."""
    if (not old or old.get("status") != "approved" or old.get("verified") is not True
            or old.get("generated") or not old.get("automatic")
            or old.get("source_fingerprint") != item["source_fingerprint"]):
        return False
    try:
        _selected({"items": [old], "selected": [old.get("id")]})
        if old["url"] != item["original"] and probe(old["url"]) != old["fingerprint"]:
            return False
    except ValueError:
        return False
    if _duplicate({**item, "category": old["category"]}, plan["items"], old["fingerprint"]):
        return False
    item.update({**old, "id": item["id"], "role": item["role"]})
    plan["stats"]["cached"] = plan["stats"].get("cached", 0) + 1
    return True


def _process_one(item, plan, settings, call, title, mode, *, allow_edit=False, automatic=False, cached=None):
    items, stats = plan["items"], plan["stats"]
    source, scene = item["original"], item["generated"]
    try:
        source_hash = probe(source)
    except ValueError:
        if item["role"] == "上传图":
            raise ValueError("上传图片无法读取，请使用可公开访问的商品图片。") from None
        _reject(item, "参考图或商品原图无法读取，请检查图片地址。")
        return
    if scene and item.get("reference_fingerprint") != source_hash:
        _reject(item, "参考图内容已发生变化，请重新审核原图。")
        return
    item["source_fingerprint"] = source_hash
    if not scene and settings["deduplicate"] and _source_duplicate(item, items, call, automatic):
        _reject(item, "与已合格的商品图画面重复。")
        item["duplicate_source"] = True
        return
    if not item.get("prefer_over") and not item.get("similar_to") and _reuse(item, plan, cached):
        return
    payload = dict(source_image=source, mode=mode, allow_edit=allow_edit,
                   auto_edit=mode == "edit" or settings["auto_edit"],
                   translate_dimensions=False, title=title,
                   scene_index=stats["generated"] + 1 if scene else 0)
    stats["generated" if scene else "reviewed"] += 1
    try:
        report, edited = _request(call, payload, settings["retries"])
    except (RuntimeError, OSError, ValueError):
        # A lost response may already have incurred an edit. Do not replay it.
        if allow_edit and not scene:
            stats["uncertain_edits"] = stats.get("uncertain_edits", 0) + 1
        _reject(item, "独立图片工作流调用失败，请检查配置或稍后单张重试。")
        return
    stats["edited"] += int(edited and not scene)
    category = report.get("category")
    kind = report.get("kind")
    candidate = _original_url(report.get("url"))
    reason = str(report.get("reason") or "")[:600]
    score = report.get("score")
    if type(score) in (float, int) and 0 <= score <= 100:
        item["score"] = score
    if category in _CATEGORIES:
        item["category"] = category
    if candidate and candidate != source:
        item["failed_candidate"] = candidate
    if category == "ad":
        _reject(item, reason or "广告或无关宣传图。")
        return
    if report.get("status") != "approved":
        _reject(item, reason or "图片未通过自动审核。")
        return
    if (report.get("verified") is not True or category not in ("product", "scene", "detail")
            or type(score) not in (int, float) or not 0 <= score <= 100
            or not isinstance(kind, str) or kind not in _LABELS or not candidate
            or (kind == "generated") != scene
            or report.get("requires_manual")
            or (scene and (category != "scene" or report.get("auto_verified") is not True))
            or (kind == "original") != (candidate == source)
            or (kind == "original" and (edited or mode == "edit"))
            or (kind == "edited" and (not allow_edit or (mode != "edit" and not settings["auto_edit"])))):
        _reject(item, "图片处理结果未通过自动校验。")
        return
    try:
        fingerprint = source_hash if candidate == source else probe(candidate)
    except ValueError:
        item.pop("failed_candidate", None)
        _reject(item, "修图或生成结果无法读取。")
        return
    if candidate != source and fingerprint == source_hash:
        _reject(item, "处理后图片与原图完全相同。")
        return
    preferred = next((i for i in items if i["id"] == item.get("prefer_over")), None)
    duplicate = _duplicate(item, items, fingerprint)
    if preferred and not duplicate and kind == "original":
        duplicate = preferred
    if duplicate:
        if kind == "original" and fingerprint != duplicate["fingerprint"] and item.get("similar_to") == duplicate["fingerprint"]:
            _reject(item, "画面过于相似，已跳过。")
            return
        if duplicate is preferred and kind == "original":
            _reject(duplicate, "已优先选用同一画面的无叠字原图。")
        elif (automatic and not scene and settings["deduplicate"]
                and item["score"] > duplicate["score"] and duplicate["generated"] is False):
            _reject(duplicate, "已选用更高分的同画面商品图。")
        else:
            _reject(item, "与已合格的商品图画面重复。")
            return
    item.pop("failed_candidate", None)
    item.update(status="approved", kind=_LABELS[kind], url=candidate, reason=reason, verified=True,
                fingerprint=fingerprint, automatic=automatic)
    if scene:
        item["auto_verified"] = True


def _scene(plan, settings, call, title, old=None):
    items = plan["items"]
    refs = [item for item in items if item["status"] == "approved" and item["verified"]
            and not item["generated"] and item["category"] in ("product", "scene")]
    if not refs:
        return None
    reference = min(refs, key=lambda item: (item["category"] != "product", -item["score"]))
    new = _new_item(items, reference["url"], "场景图", scene=True)
    new["reference_fingerprint"] = reference["fingerprint"]
    if old:
        new["id"] = old["id"]
    _process_one(new, plan, settings, call, title, "scene")
    return new


def _candidate_order(items, call, limit):
    """Keep the first five product photos, then sample across long detail/SKU runs.

    Only local OCR is used for lookahead. Inspection never implies approval and
    the review budget is still enforced by the caller, even with duplicates.
    """
    yield from items[:MAIN_IMAGE_COUNT]
    rest = items[MAIN_IMAGE_COUNT:]
    if limit <= MAIN_IMAGE_COUNT or len(items) <= limit or not callable(getattr(call, "inspect_source", None)):
        yield from rest
        return
    count = min(16, len(rest), max(2, 2 * (limit - MAIN_IMAGE_COUNT)))
    positions = [round(i * (len(rest) - 1) / (count - 1)) for i in range(count)]
    # Yield clean-looking images as soon as found. Avoid unnecessary network
    # reads once enough have passed the independent visual check.
    deferred = []
    for pos in positions:
        item = rest[pos]
        if _source_role(item, call) == "plain":
            yield item
        else:
            deferred.append(item)
    yield from sorted(deferred, key=lambda item: item["source_role"] != "overlay")
    yield from (item for pos, item in enumerate(rest) if pos not in positions)


def _batch(raw, before, settings, call, title, previous):
    items = _sources(raw, before)
    stats = dict(reviewed=0, edited=0, generated=0, rejected=0)
    key = [3, str(before.get("shopId") or ""), str(before.get("detailId") or ""), title]
    plan = {"items": items, "selected": [], "stats": stats, "settings": settings, "cache_key": key}
    cached = {}
    if (all(key[1:3]) and previous.get("cache_key") == key and previous.get("settings") == settings):
        cached = {old["original"]: old for old in _list(previous.get("items"))
                  if isinstance(old, dict) and old.get("automatic") and old.get("original")}
    remaining = settings["review_limit"]
    for item in _candidate_order(items, call, remaining):
        reserved = stats["edited"] + stats.get("uncertain_edits", 0)
        allow = settings["auto_edit"] and reserved < settings["edit_limit"]
        _process_one(item, plan, settings, call, title, "auto",
                     allow_edit=allow, automatic=True, cached=cached.get(item["original"]))
        if not item.get("duplicate_source"):
            remaining -= 1
        if not remaining or sum(row["status"] == "approved" for row in items) >= MAIN_IMAGE_COUNT:
            break
    if settings["generate_scenes"]:
        for _ in range(settings["scene_limit"]):
            if sum(row["status"] == "approved" for row in items) >= MAIN_IMAGE_COUNT:
                break
            scene = _scene(plan, settings, call, title)
            if not scene:
                break
            items.append(scene)
    plan["selected"] = _order(items)
    return plan


def _valid_reference(scene, items):
    reference = scene.get("reference_fingerprint")
    return (scene.get("category") == "scene" and reference and reference == scene.get("source_fingerprint")
            and reference != scene.get("fingerprint") and not scene.get("failed_candidate")
            and any(i.get("status") == "approved" and not i.get("generated") and i.get("verified") is True
                    and i.get("url") == scene.get("original") and i.get("fingerprint") == reference
                    and i.get("category") in ("product", "scene") and not _obsolete(i) for i in items))


def _reaudit_edit(old, plan, settings, call, title):
    """Audit the currently displayed edit. Never substitute its unedited source."""
    item = _new_item(plan["items"], old["url"], old["role"])
    item["id"] = old["id"]
    _process_one(item, plan, settings, call, title, "audit")
    if item.get("source_fingerprint") != old["fingerprint"]:
        raise ValueError("修图无法读取或内容已改变，请重新修图。")
    if item["status"] == "approved":
        return {**old, "reason": item["reason"], "score": item["score"], "automatic": False}
    item.update(original=old["original"], source_fingerprint=old["source_fingerprint"],
                failed_candidate=old["url"], can_approve=False)
    return item


def _single(plan, action, settings, call, title):
    name, uid = action.get("action"), action.get("id")
    items, selected = plan["items"], plan["selected"]
    old = next((item for item in items if item["id"] == uid), None)
    if name == "select":
        plan["selected"] = action.get("ids")
        _selected(plan)
        return
    if name == "upload":
        url = _original_url(action.get("url"))
        if not url or any(item["original"] == url or item["url"] == url for item in items):
            raise ValueError("请使用有效且未添加过的商品图片地址。")
        new = _new_item(items, url, "上传图")
        _process_one(new, plan, settings, call, title, "auto",
                     allow_edit=settings["auto_edit"])
    elif name == "generate":
        if uid is not None and (not old or not old["generated"]):
            raise ValueError("只能重新生成已有的 AI 场景图。")
        new = _scene(plan, settings, call, title, old)
        if not new:
            raise ValueError("缺少审核通过的真实商品主图或场景图，暂时无法生成场景图。")
    elif (old and name == "review" and not old["generated"] and old["status"] == "approved"
          and old["original"] != old["url"]):
        new = _reaudit_edit(old, plan, settings, call, title)
    else:
        if not old or old["generated"] or name not in ("review", "edit"):
            raise ValueError("请选择可操作的原图。")
        new = _new_item(items, old["original"], old["role"])
        new["id"] = uid
        _process_one(new, plan, settings, call, title, "audit" if name == "review" else "edit",
                     allow_edit=name == "edit")
    if old:
        if old["status"] == "approved" and new["status"] != "approved":
            # A failed attempt to replace a good edit leaves the old edit intact.
            # A new negative verdict on the selected original must take effect.
            if name != "review":
                raise ValueError(new["reason"] + " 已保留上次审核通过的图片。")
            if uid in selected:
                selected.remove(uid)
        items[items.index(old)] = new
    else:
        items.append(new)
    if (new["status"] == "approved" and len(selected) < MAIN_IMAGE_COUNT and new["id"] not in selected
            and (not old or old["status"] != "approved")):
        selected.append(new["id"])


def process_images(raw, before, settings, call, *, action=None, previous_plan=None):
    """Return a new result, preserving all non-image sections and the caller's snapshot."""
    settings = validate_settings(settings)
    title = str(raw.get("source_title") or before.get("title") or "")[:250]
    if action is None or (isinstance(action, dict) and action.get("action") == "process"):
        plan = _batch(raw, before, settings, call, title, _mapping(previous_plan) if action is None else {})
    else:
        if not isinstance(action, dict) or not isinstance(raw.get("image_plan"), dict):
            raise ValueError("请先处理这件商品的图片。")
        plan = reviewable_plan(deepcopy(raw["image_plan"]))
        _selected(plan)
        plan["stats"] = {"reviewed": 0, "edited": 0, "generated": 0, **_mapping(plan.get("stats"))}
        _single(plan, action, settings, call, title)
    # Replacing or disqualifying an original invalidates any derived scenes.
    for item in plan["items"]:
        if item["generated"] and item["status"] == "approved" and not _valid_reference(item, plan["items"]):
            _reject(item, "场景图参考图已失效，已跳过。")
            if item["id"] in plan["selected"]:
                plan["selected"].remove(item["id"])
    plan["stats"]["rejected"] = sum(item["status"] == "rejected" for item in plan["items"])
    return {**raw, "image_plan": plan}
