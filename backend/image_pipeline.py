"""Select product photographs using independent, single-image Coze calls.

Only this module creates a plan. The client may choose existing item IDs, but
cannot supply a verdict, a candidate URL for an existing item, or a fingerprint.
"""
from copy import deepcopy

from .image_probe import probe, similar
from .results import MAIN_IMAGE_COUNT, _draft_image_sources, _list, _mapping, _original_url

DEFAULT_SETTINGS = {
    "mode": "stable", "review_limit": 15, "edit_limit": 8, "scene_limit": 2, "retries": 1,
    "auto_edit": True, "translate_dimensions": True, "generate_scenes": True,
    "filter_ads": True, "deduplicate": True,
}
_LIMITS = {"review_limit": (1, 50), "edit_limit": (0, 50), "scene_limit": (0, 5), "retries": (0, 1)}
_LABELS = {"original": "原图通过", "edited": "去字通过", "translated": "尺寸已处理", "generated": "AI 场景图"}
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
    for category in ("product", "scene", "product", "detail", "dimensions"):
        if not pool:
            break
        best = min(pool, key=lambda item: (item["category"] != category, item["generated"],
                                          item["category"] == "dimensions", -item["score"]))
        selected.append(best["id"])
        pool.remove(best)
    return selected


def _reject(item, reason, *, review=False, manual=False):
    item.update(status="review" if review else "rejected", kind="待人工复核" if review else "已淘汰",
                reason=reason, verified=False, can_approve=review and manual and not item["generated"])


def _await_scene_review(item):
    item.update(status="review", kind="待人工复核", can_approve=True,
                reason="请对照参考图确认商品轮廓、底座、开孔、配件、颜色和印字均未改变。")


def reviewable_plan(plan):
    """Display earlier automatic scene approvals as unconfirmed without editing stored history."""
    unconfirmed = [i for i in _list(_mapping(plan).get("items"))
                   if isinstance(i, dict) and i.get("generated") and i.get("status") == "approved"
                   and i.get("manual") is not True]
    if not unconfirmed:
        return plan
    plan = deepcopy(plan)
    ids = [i.get("id") for i in unconfirmed]
    for item in plan["items"]:
        if isinstance(item, dict) and item.get("id") in ids:
            _await_scene_review(item)
    if isinstance(plan.get("selected"), list):
        plan["selected"] = [uid for uid in plan["selected"] if uid not in ids]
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
    """Recognize alternate crops without eliminating useful annotated diagrams."""
    compare = getattr(call, "same_composition", None)
    source = item["source_fingerprint"]
    for other in items:
        if other["id"] == item["id"] or other["status"] != "approved" or other["generated"]:
            continue
        if source in (other["fingerprint"], other.get("source_fingerprint")):
            return other
        if other["category"] == "dimensions":
            continue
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
    """Identical files cannot be waived, including after manual review."""
    for other in items:
        if other["id"] == item["id"] or other["status"] != "approved":
            continue
        if fingerprint == other["fingerprint"]:
            return other
        if (item["category"] == "dimensions") != (other["category"] == "dimensions"):
            continue
        if ((item.get("manual") and item.get("distinct_from") == other["fingerprint"])
                or (other.get("manual") and other.get("distinct_from") == fingerprint)):
            continue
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
                         f"还缺 {MAIN_IMAGE_COUNT - len(ids)} 张。请逐张审核或补充图片。")
    checked = []
    for i in ids:
        item = items.get(i, {})
        url = _original_url(item.get("url"))
        kind = item.get("kind")
        if item.get("generated") and (item.get("manual") is not True or item.get("category") != "scene"):
            raise ValueError("AI 场景图需要对照参考图人工确认后才能选用。")
        manual = kind == "人工确认" and item.get("manual") is True
        if (item.get("status") != "approved" or not url or not item.get("fingerprint")
                or not _original_url(item.get("original")) or not isinstance(item.get("role"), str)
                or item.get("category") not in _CATEGORIES or item["category"] == "ad"
                or (not manual and (item.get("verified") is not True or kind not in _LABELS.values()))
                or (kind == "AI 场景图") != item.get("generated")
                or (kind in ("原图通过", "人工确认")) != (url == item.get("original"))):
            raise ValueError("选中的主图未审核通过，请检查图片处理结果。")
        if any(image["url"] == url for image in checked) or _duplicate(item, checked, item["fingerprint"]):
            raise ValueError("选中的主图存在重复画面，请更换。")
        if check_live:
            # One preflight may assemble the same draft several times. Its
            # context belongs to that check alone. A real save starts fresh.
            try:
                current = live_fingerprints.get(url) if live_fingerprints is not None else None
                if current is None:
                    current = probe(url)
            except ValueError as exc:
                raise ValueError(f"第 {len(checked) + 1} 张主图无法访问，请重新处理或更换。") from exc
            if current != item["fingerprint"]:
                raise ValueError(f"第 {len(checked) + 1} 张主图内容已变化，请重新审核。")
            if live_fingerprints is not None:
                live_fingerprints[url] = current
        checked.append(item)
    return checked


def selected_gallery(plan, *, check_live=False, live_fingerprints=None):
    """Preview and draft assembly consume the exact same ordered selection."""
    if not check_live:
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
                status == "approved" and isinstance(kind, str) and kind in _LABELS):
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
    return {**report, "status": "rejected" if edited or generating else "review",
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
        _reject(item, "参考图或商品原图无法读取，请检查图片地址。", review=True)
        return
    if scene and item.get("reference_fingerprint") != source_hash:
        _reject(item, "参考图内容已发生变化，请重新审核原图。", review=True)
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
                   translate_dimensions=settings["translate_dimensions"], title=title,
                   scene_index=stats["generated"] + 1 if scene else 0)
    stats["generated" if scene else "reviewed"] += 1
    try:
        report, edited = _request(call, payload, settings["retries"])
    except (RuntimeError, OSError, ValueError):
        # A lost response may already have incurred an edit. Do not replay it.
        if allow_edit and not scene:
            stats["uncertain_edits"] = stats.get("uncertain_edits", 0) + 1
        _reject(item, "独立图片工作流调用失败，请检查配置或稍后单张重试。", review=True)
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
        _reject(item, reason or "广告或无关宣传图。", review=not settings["filter_ads"])
        return
    if report.get("status") != "approved":
        _reject(item, reason or "图片未通过审核。", review=report.get("status") == "review",
                manual=not edited and not item.get("failed_candidate"))
        return
    if (report.get("verified") is not True or category not in _CATEGORIES or category == "other"
            or type(score) not in (int, float) or not 0 <= score <= 100
            or not isinstance(kind, str) or kind not in _LABELS or not candidate
            or (kind == "generated") != scene or (scene and category != "scene")
            or (kind == "original") != (candidate == source)
            or (kind == "original" and (edited or mode == "edit"))
            or (kind in ("edited", "translated") and not allow_edit)
            or (kind == "edited" and mode != "edit" and not settings["auto_edit"])
            or (kind == "translated" and (category != "dimensions" or not settings["translate_dimensions"]))):
        _reject(item, "图片处理结果与审核要求不符，请重新审核。", review=True)
        return
    try:
        fingerprint = source_hash if candidate == source else probe(candidate)
    except ValueError:
        item.pop("failed_candidate", None)
        _reject(item, "修图或生成结果无法读取。", review=True)
        return
    if candidate != source and fingerprint == source_hash:
        _reject(item, "处理后图片与原图完全相同。")
        return
    preferred = next((i for i in items if i["id"] == item.get("prefer_over")), None)
    duplicate = _duplicate(item, items, fingerprint)
    if preferred and not duplicate and kind == "original" and category != "dimensions":
        duplicate = preferred
    if duplicate:
        if kind == "original" and fingerprint != duplicate["fingerprint"] and item.get("similar_to") == duplicate["fingerprint"]:
            _reject(item, "构图相近但局部有差异，请核对标识、配件和颜色，确认确有区别再选用。", review=True, manual=True)
            return
        if duplicate is preferred and kind == "original" and category != "dimensions":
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
        _await_scene_review(item)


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


def _batch(raw, before, settings, call, title, previous):
    items = _sources(raw, before)
    stats = dict(reviewed=0, edited=0, generated=0, rejected=0)
    key = [2, str(before.get("shopId") or ""), str(before.get("detailId") or ""), title]
    plan = {"items": items, "selected": [], "stats": stats, "settings": settings, "cache_key": key}
    cached = {}
    if (all(key[1:3]) and previous.get("cache_key") == key and previous.get("settings") == settings):
        cached = {old["original"]: old for old in _list(previous.get("items"))
                  if isinstance(old, dict) and old.get("automatic") and old.get("original")}
    remaining = settings["review_limit"]
    for item in items:
        reserved = stats["edited"] + stats.get("uncertain_edits", 0)
        allow = (settings["auto_edit"] or settings["translate_dimensions"]) and reserved < settings["edit_limit"]
        _process_one(item, plan, settings, call, title, "auto",
                     allow_edit=allow, automatic=True, cached=cached.get(item["original"]))
        if not item.get("duplicate_source"):
            remaining -= 1
        if not remaining or sum(row["status"] == "approved" for row in items) >= MAIN_IMAGE_COUNT:
            break
    if settings["generate_scenes"]:
        for _ in range(settings["scene_limit"]):
            if sum(row["status"] == "approved" or (row["generated"] and row["can_approve"])
                   for row in items) >= MAIN_IMAGE_COUNT:
                break
            scene = _scene(plan, settings, call, title)
            if not scene:
                break
            items.append(scene)
    plan["selected"] = _order(items)
    return plan


def _confirm_scene(old, items, approve):
    if old["status"] != "review" or old.get("can_approve") is not True:
        raise ValueError("只能确认或淘汰待人工复核的场景图。")
    new = dict(old)
    if not approve:
        _reject(new, "人工核对后淘汰场景图。")
        return new
    source = _original_url(old.get("original"))
    candidate = _original_url(old.get("url"))
    reference = old.get("reference_fingerprint")
    if (old.get("verified") is not True or old.get("category") != "scene" or not source
            or not candidate or candidate == source or not reference or old.get("failed_candidate")
            or reference != old.get("source_fingerprint") or reference == old.get("fingerprint")
            or not any(i.get("status") == "approved" and not i.get("generated") and i.get("verified")
                       and i.get("url") == source and i.get("fingerprint") == reference
                       and i.get("category") in ("product", "scene") for i in items)):
        raise ValueError("场景图或参考图未通过审核，请重新生成。")
    if (probe(source) != reference or probe(candidate) != old.get("fingerprint")
            or _duplicate(old, items, old["fingerprint"])):
        raise ValueError("场景图或参考图已改变，或与其他图片重复，请重新生成。")
    new.update(status="approved", kind="AI 场景图", manual=True, can_approve=False,
               reason="已人工对照参考图确认商品结构与外观。")
    return new


def _reaudit_edit(old, plan, settings, call, title):
    """Audit the currently displayed edit. Never substitute its unedited source."""
    item = _new_item(plan["items"], old["url"], old["role"])
    item["id"] = old["id"]
    _process_one(item, plan, settings, call, title, "audit")
    if item.get("source_fingerprint") != old["fingerprint"]:
        raise ValueError("修图无法读取或内容已改变，请重新修图。")
    if item["status"] == "approved":
        return {**old, "reason": item["reason"], "score": item["score"], "automatic": False}
    if item["status"] == "review" and not item.get("can_approve"):
        raise ValueError(item["reason"] + " 已保留上次审核通过的图片。")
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
                     allow_edit=settings["auto_edit"] or settings["translate_dimensions"])
    elif name == "generate":
        if uid is not None and (not old or not old["generated"]):
            raise ValueError("只能重新生成已有的 AI 场景图。")
        # A new candidate still needs comparison. A confirmed prior scene stays usable.
        confirmed = old and old["status"] == "approved"
        new = _scene(plan, settings, call, title, None if confirmed else old)
        if not new:
            raise ValueError("缺少审核通过的真实商品主图或场景图，暂时无法生成场景图。")
        if confirmed:
            if not new["can_approve"]:
                raise ValueError(new["reason"] + " 已保留上次审核通过的图片。")
            old = None
    elif old and old["generated"] and name in ("approve", "reject"):
        new = _confirm_scene(old, items, name == "approve")
    elif (old and name == "review" and not old["generated"] and old["status"] == "approved"
          and old["original"] != old["url"]):
        new = _reaudit_edit(old, plan, settings, call, title)
    else:
        if not old or old["generated"] or name not in ("approve", "review", "edit"):
            raise ValueError("请选择可操作的原图。")
        new = _new_item(items, old["original"], old["role"])
        new["id"] = uid
        if name == "approve":
            if old["status"] != "review" or not old.get("can_approve") or old["category"] == "ad":
                raise ValueError("只能人工确认待复核的原图。")
            fingerprint = probe(old["original"])
            new.update(status="approved", manual=True, kind="人工确认", category=old["category"],
                       fingerprint=fingerprint, score=old["score"], reason="人工确认使用原图。")
            if old.get("similar_to"):
                new["distinct_from"] = old["similar_to"]
            if fingerprint != old.get("source_fingerprint") or _duplicate(new, items, fingerprint):
                raise ValueError("图片已发生变化或画面重复，请重新审核。")
        else:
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
    plan["stats"]["rejected"] = sum(item["status"] == "rejected" for item in plan["items"])
    return {**raw, "image_plan": plan}
