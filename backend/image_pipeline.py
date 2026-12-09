"""Automated, zero-manual-review 5-image selector & Chinese-text cleaner.

Flow:
  1. Concurrent local download + dhash dedup + Apple Vision OCR -> Pool A (0 Chinese) / Pool B (Chinese)
  2. Concurrent REPAIR_AI vision screening on Pool A -> stop immediately if 5 clean originals pass
  3. On-demand concurrent AI Chinese removal via pluggable ImageEditProvider (OCR-guided prompt)
     + fresh-candidates-first waves + feedback-guided retry if still short of 5
  4. On-demand AI scene generation using full scene_limit budget with reference rotation
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
import logging
import re

from .cancellation import check_stop, current_token, stop_context
from .image_ocr import ImageCache
from .image_probe import probe, similar
from .image_provider import ImageProviderError, image_edit_concurrency
from .image_vision import ImageVisionError
from .results import MAIN_IMAGE_COUNT, _draft_image_sources, _list, _mapping, _original_url

DEFAULT_SETTINGS = {
    "mode": "smart",
    "review_limit": 15,
    "edit_limit": 12,
    "scene_limit": 4,
    "retries": 1,
    "auto_edit": True,
    "generate_scenes": True,
    "deduplicate": True,
}
_LEGACY_KEYS = {"translate_dimensions", "filter_ads"}
_LIMITS = {"review_limit": (1, 50), "edit_limit": (0, 50), "scene_limit": (0, 5), "retries": (0, 1)}
_LABELS = {"original": "原图通过", "edited": "去字通过", "generated": "AI 场景图", "adopted": "直接选用"}
_CHINESE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_PAREN_SAMPLE = re.compile(r"（[^）]{1,40}）|\([^)]{1,40}\)")

CLEAN_CHINESE_PROMPT = (
    "去除图片中所有中文汉字、中文标题、中文角标、中文促销贴纸、中文价格标签、中文尺寸单位和中文水印，"
    "如果中文位于彩色圆形/方形角标、徽章、促销贴纸或文字色块框内，必须将整个角标徽章图形连同内部文字一并彻底擦除，"
    "自然无缝还原被文字和角标遮挡的背景。严禁删除或改动商品本体、图案、挂绳、配件、连接绳、宠物、颜色、材质和整体构图。"
    "英文文字和数字可保留，不要添加任何新文字、符号或水印。"
)

_FALLBACK_SCENES = (
    "严格保持原图商品的摆放视角、位置与配件连接形态不变，仅将原背景替换为干净自然的浅色原木纹理表面，带柔和自然侧光投影",
    "严格保持原图商品的摆放视角、位置与配件连接形态不变，仅将原背景替换为质感细腻的浅灰色微水泥商业静物台面，光影通透自然",
    "严格保持原图商品的摆放视角、位置与配件连接形态不变，仅将原背景替换为温暖柔和的浅米色自然织物/哑光地面，突出商品主体",
    "严格保持原图商品的摆放视角、位置与配件连接形态不变，仅将原背景替换为柔和自然日光下的户外浅灰石材/草地边干净地面，自然虚化背景",
    "严格保持原图商品的摆放视角、位置与配件连接形态不变，仅将原背景替换为干净简约的柔光商业棚拍背景与真实柔和地面投影",
)

_REGION_LABELS = {
    ("top", "left"): "左上角",
    ("top", "center"): "顶部",
    ("top", "right"): "右上角",
    ("mid", "left"): "左侧",
    ("mid", "center"): "画面中部",
    ("mid", "right"): "右侧",
    ("bottom", "left"): "左下角",
    ("bottom", "center"): "底部",
    ("bottom", "right"): "右下角",
}


def _describe_chinese_regions(ocr_info):
    """Map Apple Vision normalized [x1,y1,x2,y2] (0..1000) Chinese boxes to spatial labels without leaking text."""
    if not isinstance(ocr_info, dict):
        return []
    regions = []
    for row in ocr_info.get("rows") or ():
        if not isinstance(row, dict):
            continue
        text = str(row.get("text") or "").strip()
        if not text or not _CHINESE.search(text):
            continue
        box = row.get("box")
        if isinstance(box, (list, tuple)) and len(box) == 4 and all(type(v) in (int, float) for v in box):
            cx = (box[0] + box[2]) / 2.0
            cy = (box[1] + box[3]) / 2.0
            v = "top" if cy < 333 else ("bottom" if cy > 667 else "mid")
            h = "left" if cx < 333 else ("right" if cx > 667 else "center")
            label = _REGION_LABELS[(v, h)]
            if label not in regions:
                regions.append(label)
        if len(regions) >= 6:
            break
    return regions


def _sanitize_feedback(feedback):
    """Strip parenthesized OCR residual text samples so garbled Chinese is never echoed into diffusion prompts."""
    text = _PAREN_SAMPLE.sub("", str(feedback or "")).strip()
    return text[:120]


def _is_low_confidence_residual(ocr_info):
    """True only when OCR reports 1-2 Chinese chars and EVERY Chinese row has explicit numeric confidence < 0.5."""
    if not isinstance(ocr_info, dict):
        return False
    cn = ocr_info.get("chinese_count", 0)
    if not (1 <= cn <= 2):
        return False
    cn_rows = [
        r for r in (ocr_info.get("rows") or ())
        if isinstance(r, dict) and _CHINESE.search(str(r.get("text") or ""))
    ]
    if not cn_rows:
        return False
    for row in cn_rows:
        conf = row.get("confidence")
        if type(conf) not in (int, float) or conf >= 0.5:
            return False
    return True


def clean_chinese_prompt(ocr_info=None, feedback="", *, relay=False):
    """Build a location-guided prompt without leaking raw Chinese strings into the diffusion model."""
    regions = _describe_chinese_regions(ocr_info)
    cn_count = int((ocr_info or {}).get("chinese_count") or 0) if isinstance(ocr_info, dict) else 0
    if relay:
        loc = f"（重点清理{'、'.join(regions)}）" if regions else ""
        return (
            f"这是一张已初步去字的图，请彻底清除画面中{loc}残留的少量模糊文字、残余笔画、中文角标与促销贴纸；"
            "如果残留中文位于彩色圆形/方形角标、徽章或贴纸内，请将整个角标图形连同内部文字一并彻底擦除，用周围底色或自然背景无缝填平。"
            "严格保持商品本体、图案、颜色、配件和整体构图完全不变，不要添加任何新文字、符号或水印。"
        )
    parts = []
    if regions:
        parts.append(f"请重点彻底清除画面{'、'.join(regions)}区域内的所有中文文字、标题、角标、促销贴纸和说明文案。")
    parts.append(CLEAN_CHINESE_PROMPT)
    if cn_count >= 18:
        parts.append("对于纯色块或空白区域上的密集小号中文说明段落，请整块彻底抹平为干净平滑的纯色背景，严禁留下模糊笔画、伪字乱码或文字排版痕迹。")
    clean_fb = _sanitize_feedback(feedback)
    if clean_fb:
        parts.append(f"特别注意上次未通过原因：{clean_fb}，本次务必修正且绝不删改商品本体和配件。")
    return "".join(parts)


def scene_prompt(title, index, feedback="", *, planned=None):
    clean_title = str(title or "").strip()[:120]
    parts = []
    has_preserve = False
    if isinstance(planned, dict) and planned.get("scene"):
        parts.append(str(planned["scene"]).strip() + "。")
        if planned.get("view") == "flat_lay":
            parts.append("严禁改变俯拍平铺视角，严禁让商品立起、悬浮或断开原有连接结构。")
        preserve = str(planned.get("subject_preserve") or "").strip()
        if preserve:
            has_preserve = True
            parts.append(f"必须完整原样保留：{preserve}，不得删减或改动。")
    else:
        theme = _FALLBACK_SCENES[(max(1, int(index)) - 1) % len(_FALLBACK_SCENES)]
        parts.append(theme + "。")
    parts.append(
        "不要保留原图的旧墙面、旧地面或纯白底背景，让新背景真实自然且与原图有明显变化。"
        "严格保持参考图商品的形状、正面图案、挂绳、连接绳、卡扣、结构、颜色、材质、配件数量和外观完全一致，不得删减或改动商品本体。"
        "画面中绝不能出现任何中文文字、角标、价格或水印。"
    )
    if clean_title and not has_preserve:
        parts.append(f"商品参考名称：{clean_title}。")
    clean_fb = _sanitize_feedback(feedback)
    if clean_fb:
        parts.append(f"特别注意修正上次问题：{clean_fb}。")
    return "".join(parts)


def validate_settings(settings):
    if not isinstance(settings, dict):
        raise ValueError("图片处理设置格式无效。")
    unknown = set(settings.keys()) - set(DEFAULT_SETTINGS.keys()) - _LEGACY_KEYS
    if unknown:
        raise ValueError("图片处理设置包含未知字段。")
    values = {**DEFAULT_SETTINGS, **{k: v for k, v in settings.items() if k in DEFAULT_SETTINGS}}
    if values["mode"] not in ("stable", "smart"):
        raise ValueError("图片处理模式设置无效。")
    values["mode"] = "smart"
    for key, (low, high) in _LIMITS.items():
        if type(values[key]) is not int or not low <= values[key] <= high:
            raise ValueError(f"图片设置 {key} 应为 {low} 至 {high} 的整数。")
    for key, default in DEFAULT_SETTINGS.items():
        if type(default) is bool and type(values[key]) is not bool:
            raise ValueError(f"图片设置 {key} 应为开关。")
    return values


def _new_item(items, source, role, *, scene=False):
    return dict(
        id=f"img-{len(items) + 1}",
        original=source,
        url=source,
        role=role,
        generated=scene,
        status="pending",
        kind="未审核",
        category="other",
        reason="",
        score=0,
        can_approve=False,
        verified=False,
    )


def _reject(item, reason):
    item.pop("manual_adopted", None)
    item.update(status="rejected", kind="已淘汰", reason=str(reason or "未通过自动审核。")[:400],
                verified=False, can_approve=False)


def _approve(item, *, url, kind_key, category, score, reason, fingerprint, automatic=True):
    item.pop("failed_candidate", None)
    item.pop("manual_adopted", None)
    item.update(
        status="approved",
        kind=_LABELS[kind_key],
        url=url,
        category=category if category in ("product", "scene", "detail") else ("scene" if kind_key == "generated" else "product"),
        score=int(score) if type(score) in (int, float) and 0 <= score <= 100 else 80,
        reason=str(reason or "自动审核通过")[:400],
        verified=True,
        can_approve=False,
        fingerprint=fingerprint,
        automatic=automatic,
    )
    if kind_key == "generated":
        item["auto_verified"] = True


def _adopt(item, *, url, category, fingerprint):
    item.pop("failed_candidate", None)
    item.pop("auto_verified", None)
    item.pop("manual", None)
    item.update(
        status="approved",
        kind=_LABELS["adopted"],
        url=url,
        category="scene" if item.get("generated") else (
            category if category in ("product", "scene", "detail") else "product"
        ),
        score=0,
        reason="已手动直接加入主图。",
        verified=True,
        can_approve=False,
        fingerprint=fingerprint,
        automatic=False,
        manual_adopted=True,
    )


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


def _sample_candidates(items, review_limit):
    """Locally scan all unique draft images (up to 60+) at 0 AI token cost so clean photos are never missed."""
    budget = min(len(items), max(review_limit * 4, 60))
    if len(items) <= budget:
        return list(items)
    head = items[:MAIN_IMAGE_COUNT]
    rest = items[MAIN_IMAGE_COUNT:]
    need = budget - len(head)
    if need <= 0:
        return head
    if need >= len(rest):
        return head + rest
    positions = sorted({round(i * (len(rest) - 1) / max(1, need - 1)) for i in range(need)})
    return head + [rest[pos] for pos in positions]


def _order(items):
    """Pick up to 5 approved images, putting the best full product shot first."""
    pool = [item for item in items if item["status"] == "approved"]
    selected = []
    for category in ("product", "scene", "product", "detail", "product"):
        if not pool:
            break
        best = min(pool, key=lambda item: (item["category"] != category, item["generated"], -item.get("score", 0)))
        selected.append(best["id"])
        pool.remove(best)
    return selected


def _duplicate_of(item, approved_items, fp):
    for other in approved_items:
        if other["id"] == item["id"] or other.get("status") != "approved":
            continue
        other_fp = other.get("fingerprint")
        if other_fp and (fp == other_fp or similar(fp, other_fp)):
            return other
    return None


def _is_valid_approved(item):
    if not (
        isinstance(item, dict)
        and item.get("status") == "approved"
        and item.get("verified") is True
        and not item.get("manual")
        and item.get("category") in ("product", "scene", "detail")
        and item.get("kind") in _LABELS.values()
        and bool(_original_url(item.get("url")))
        and bool(_original_url(item.get("original")))
        and bool(item.get("fingerprint"))
    ):
        return False
    if item.get("manual_adopted") is True:
        return item.get("kind") == _LABELS["adopted"] and item.get("automatic") is False
    if item.get("kind") == _LABELS["adopted"]:
        return False
    return not item.get("generated") or item.get("auto_verified") is True


def reviewable_plan(plan):
    """Ensure only valid auto-approved items remain selectable without mutating stored data."""
    if not isinstance(plan, dict) or not isinstance(plan.get("items"), list):
        return plan
    bad_ids = [
        i.get("id") for i in plan["items"]
        if isinstance(i, dict) and i.get("status") in ("review", "approved") and not _is_valid_approved(i)
    ]
    if not bad_ids:
        return plan
    plan = deepcopy(plan)
    for item in plan["items"]:
        if isinstance(item, dict) and item.get("id") in bad_ids:
            _reject(item, item.get("reason") or "旧版记录未通过自动审核，已跳过。")
    if isinstance(plan.get("selected"), list):
        plan["selected"] = [uid for uid in plan["selected"] if uid not in bad_ids]
    plan["stats"] = {
        **_mapping(plan.get("stats")),
        "rejected": sum(_mapping(i).get("status") == "rejected" for i in plan["items"]),
    }
    return plan


def _selected(plan, *, check_live=False, live_fingerprints=None):
    if not isinstance(plan, dict) or not isinstance(plan.get("items"), list):
        raise ValueError("图片审核记录缺失，请重新处理图片。")
    ids = plan.get("selected")
    if (not isinstance(ids, list) or len(ids) > MAIN_IMAGE_COUNT
            or not all(type(i) is str for i in ids) or len(set(ids)) != len(ids)):
        raise ValueError("主图选择重复或数量无效。")
    items = {item["id"]: item for item in plan["items"] if isinstance(item, dict) and type(item.get("id")) is str}
    if len(items) != len(plan["items"]):
        raise ValueError("图片记录编号缺失或重复。")
    if check_live and len(ids) != MAIN_IMAGE_COUNT:
        raise ValueError(
            f"图片预检未通过，当前选中 {len(ids)} 张合格主图，还缺 {MAIN_IMAGE_COUNT - len(ids)} 张，已暂停回传。"
        )
    if live_fingerprints is None:
        live_fingerprints = {}
    checked = []
    for uid in ids:
        item = items.get(uid, {})
        if not _is_valid_approved(item):
            raise ValueError("选中的主图未通过自动审核。")
        url = _original_url(item.get("url"))
        exact_dup = any(img["url"] == url or img["fingerprint"] == item["fingerprint"] for img in checked)
        if exact_dup or (not item.get("manual_adopted")
                         and _duplicate_of(item, [img for img in checked if not img.get("manual_adopted")], item["fingerprint"])):
            raise ValueError("选中的主图存在重复画面，请更换。")
        if check_live:
            try:
                current = live_fingerprints.get(url)
                if current is None:
                    current = probe(url)
            except ValueError as exc:
                raise ValueError(f"第 {len(checked) + 1} 张主图无法访问（{exc}），已暂停回传。") from exc
            if current != item["fingerprint"]:
                raise ValueError(f"第 {len(checked) + 1} 张主图内容已变化，已暂停回传。")
            live_fingerprints[url] = current
        checked.append(item)
    return checked


def selected_gallery(plan, *, check_live=False, live_fingerprints=None):
    """Preview and draft writeback consume the exact same ordered selection."""
    plan = reviewable_plan(plan)
    return [
        dict(
            id=item["id"],
            url=item["url"],
            original=item["original"],
            kind=item["kind"],
            role=item["role"],
            sku="",
            status=item["kind"],
            label=item["role"] + " · " + item["kind"],
        )
        for item in _selected(plan, check_live=check_live, live_fingerprints=live_fingerprints)
    ]


def _run_in_pool(items, worker, *, max_workers):
    """Run worker(item) concurrently while propagating cancellation StopToken."""
    if not items:
        return []
    token = current_token()
    workers = max(1, min(max_workers, len(items)))
    if workers == 1:
        results = []
        for item in items:
            check_stop()
            results.append((item, worker(item)))
        return results

    def wrapped(target):
        with stop_context(token):
            check_stop()
            return worker(target)

    results = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(wrapped, item): idx for idx, item in enumerate(items)}
        for fut in as_completed(futures):
            idx = futures[fut]
            results[idx] = fut.result()
    return [(items[i], results[i]) for i in range(len(items))]


def _attempt_edit(item, mode, prompt, title, provider, cache, vision, *, source_url=None, orig_cn=0):
    """Single shared edit + download + OCR + vision final check (thread-safe, no shared state mutation)."""
    check_stop()
    input_url = source_url or item["original"]
    try:
        edited_url = provider.edit(input_url, prompt, mode=mode, title=title)
    except ImageProviderError as exc:
        return {"ok": False, "reason": str(exc), "retryable": False, "provider_error": True}
    check_stop()
    try:
        edited_bytes = cache.get_bytes(edited_url)
        edited_fp = cache.get_fingerprint(edited_url)
        ocr = cache.get_ocr(edited_url)
    except ValueError as exc:
        return {"ok": False, "url": edited_url, "reason": f"生成图无法读取：{exc}", "retryable": True}
    input_fp = cache.get_fingerprint(input_url) if source_url else item.get("source_fingerprint")
    if (edited_url == item["original"] or edited_url == input_url
            or edited_fp == item.get("source_fingerprint") or (input_fp and edited_fp == input_fp)):
        return {"ok": False, "url": edited_url, "reason": "生成图与原图相同，未完成处理。", "retryable": True}
    edited_cn = ocr["chinese_count"]
    if edited_cn > 0:
        sample = ocr["chinese"][:16]
        if vision is not None and _is_low_confidence_residual(ocr):
            try:
                check = vision.verify_edited(cache.get_bytes(item["original"]), edited_bytes, title, mode=mode)
            except ImageVisionError:
                check = None
            if check is not None:
                if check["passed"]:
                    category = "detail" if (mode == "clean" and item.get("category") == "detail") else check["category"]
                    return {
                        "ok": True,
                        "url": edited_url,
                        "fp": edited_fp,
                        "category": category,
                        "score": check["score"],
                        "reason": check["reason"],
                    }
                out = {
                    "ok": False,
                    "url": edited_url,
                    "reason": check["reason"] or f"去字后仍检出残留中文（{sample}）。",
                    "retryable": True,
                }
                if mode == "clean" and check["faithful"] and check["has_chinese"]:
                    out["relay_url"] = edited_url
                    out["relay_ocr"] = ocr
                return out
        out = {"ok": False, "url": edited_url, "reason": f"去字后仍检出残留中文（{sample}）。", "retryable": True}
        if mode == "clean" and orig_cn > 0 and edited_cn < orig_cn and edited_cn <= 10:
            out["relay_url"] = edited_url
            out["relay_ocr"] = ocr
        return out
    if vision is not None:
        try:
            check = vision.verify_edited(cache.get_bytes(item["original"]), edited_bytes, title, mode=mode)
        except ImageVisionError as exc:
            return {"ok": False, "url": edited_url, "reason": str(exc), "retryable": True}
        if not check["passed"]:
            out = {"ok": False, "url": edited_url, "reason": check["reason"] or "未通过视觉终检。", "retryable": True}
            if mode == "clean" and check["faithful"] and check["has_chinese"]:
                out["relay_url"] = edited_url
                out["relay_ocr"] = ocr
            return out
        category = "detail" if (mode == "clean" and item.get("category") == "detail") else check["category"]
        return {
            "ok": True,
            "url": edited_url,
            "fp": edited_fp,
            "category": category,
            "score": check["score"],
            "reason": check["reason"],
        }
    category = "scene" if mode == "scene" else (
        item.get("category") if item.get("category") in ("product", "scene", "detail") else "product"
    )
    return {
        "ok": True,
        "url": edited_url,
        "fp": edited_fp,
        "category": category,
        "score": max(item.get("score") or 0, 82),
        "reason": "AI 场景图无中文校验通过" if mode == "scene" else "AI 去中文校验通过",
    }


def _apply_edit_result(item, out, mode, approved_items, *, automatic=True):
    if out.get("url"):
        item["failed_candidate"] = out["url"]
    if not out["ok"]:
        _reject(item, out["reason"])
        return False, out["reason"]
    if _duplicate_of(item, approved_items, out["fp"]):
        _reject(item, "与已入选主图画面重复。")
        return False, "与已入选主图画面重复。"
    kind_key = "generated" if mode == "scene" else "edited"
    _approve(
        item,
        url=out["url"],
        kind_key=kind_key,
        category=out["category"],
        score=out["score"],
        reason=out["reason"],
        fingerprint=out["fp"],
        automatic=automatic,
    )
    return True, out["reason"]


def _edit_one(item, mode, title, provider, cache, vision, approved_items, *,
              ocr_info=None, retries=1, scene_index=1, planned_scene=None, automatic=True):
    last_reason = "图像编辑未通过终检。"
    feedback = ""
    relay_url = None
    relay_ocr = None
    orig_cn = int((ocr_info or {}).get("chinese_count") or 0) if isinstance(ocr_info, dict) else 0
    attempts = 1 + max(0, int(retries))
    for _ in range(attempts):
        if mode == "scene":
            prompt = scene_prompt(title, scene_index, feedback=feedback, planned=planned_scene)
            src_url = None
            cur_cn = 0
        elif relay_url:
            prompt = clean_chinese_prompt(relay_ocr, relay=True)
            src_url = relay_url
            cur_cn = int((relay_ocr or {}).get("chinese_count") or 0)
        else:
            prompt = clean_chinese_prompt(ocr_info, feedback=feedback)
            src_url = None
            cur_cn = orig_cn
        out = _attempt_edit(item, mode, prompt, title, provider, cache, vision, source_url=src_url, orig_cn=cur_cn)
        ok, reason = _apply_edit_result(item, out, mode, approved_items, automatic=automatic)
        if ok:
            return True, reason
        last_reason = reason
        if not out.get("retryable"):
            break
        relay_url = out.get("relay_url") if mode == "clean" else None
        relay_ocr = out.get("relay_ocr") if relay_url else None
        feedback = reason
    _reject(item, last_reason)
    return False, last_reason


def _plan_scenes_for_ref(vision, cache, ref, title, category, count):
    """Ask the vision model to inspect the reference photo and output perspective-locked scene briefs."""
    planner = getattr(vision, "plan_scenes", None)
    if not callable(planner):
        return None
    try:
        return planner(cache.get_bytes(ref["url"]), title, category=category, count=count)
    except (ImageVisionError, ValueError) as exc:
        logging.warning("Scene planning fell back to default surfaces: %s", exc)
        return None


def _reusable(old, source_fp, cache):
    if (not _is_valid_approved(old) or old.get("generated") or not old.get("automatic")
            or old.get("source_fingerprint") != source_fp):
        return False
    try:
        if old["url"] != old["original"] and cache.get_fingerprint(old["url"]) != old["fingerprint"]:
            return False
    except ValueError:
        return False
    return True


def _batch(raw, before, settings, provider, vision, title, previous, cache):
    items = _sources(raw, before)
    stats = dict(reviewed=0, edited=0, generated=0, rejected=0, cached=0)
    key = [5, str(before.get("shopId") or ""), str(before.get("detailId") or ""), title]
    plan = {"items": items, "selected": [], "stats": stats, "settings": settings, "cache_key": key}

    cached_prev = {}
    if all(key[1:3]) and previous.get("cache_key") == key:
        cached_prev = {
            old["original"]: old for old in _list(previous.get("items"))
            if isinstance(old, dict) and old.get("automatic") and old.get("original")
        }

    candidates = _sample_candidates(items, settings["review_limit"])

    # Phase 1: Concurrent download + fingerprint + local OCR.
    def local_prep(item):
        try:
            fp = cache.get_fingerprint(item["original"])
            ocr = cache.get_ocr(item["original"])
            return {"ok": True, "fp": fp, "ocr": ocr}
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

    prepped = _run_in_pool(candidates, local_prep, max_workers=6)

    approved_items = []
    seen_fps = []
    ocr_by_id = {}
    pool_a = []           # OCR: 0 Chinese
    pool_b_raw = []       # OCR: contains Chinese, not yet vision-screened
    pool_b_screened = []  # Already vision-screened usable Chinese candidates (e.g. demoted from Pool A)

    for item, info in prepped:
        if not info["ok"]:
            _reject(item, f"商品原图无法读取：{info['error']}")
            continue
        fp = info["fp"]
        ocr = info["ocr"]
        item["source_fingerprint"] = fp
        ocr_by_id[item["id"]] = ocr

        if settings["deduplicate"] and any(fp == other or similar(fp, other) for other in seen_fps):
            _reject(item, "与已有候选图画面重复。")
            continue
        seen_fps.append(fp)

        old = cached_prev.get(item["original"])
        if old and _reusable(old, fp, cache) and not _duplicate_of(item, approved_items, old["fingerprint"]):
            item.update({**old, "id": item["id"], "role": item["role"]})
            approved_items.append(item)
            stats["cached"] += 1
            continue

        if ocr["blocked_ad"]:
            _reject(item, "非商品图（发货须知、证书、招商或密集文字表）。")
            continue

        if ocr["chinese_count"] == 0 or (vision is not None and _is_low_confidence_residual(ocr)):
            pool_a.append(item)
        else:
            pool_b_raw.append(item)

    def screen_one(item):
        if vision is None:
            return {"ok": True, "usable": True, "has_chinese": False, "category": "product",
                    "score": 82, "reason": "本地 OCR 确认无中文"}
        try:
            return {"ok": True, **vision.screen_source(cache.get_bytes(item["original"]), title)}
        except ImageVisionError as exc:
            return {"ok": False, "error": str(exc)}

    # Phase 2: Concurrent REPAIR_AI vision screening on Pool A (0-Chinese originals).
    # Screen in waves until 5 approved or Pool A / review_budget is exhausted, approving ALL
    # passing items in each screened wave so _order() keeps the highest-scoring 5.
    review_budget = settings["review_limit"]
    a_pos = 0
    while len(approved_items) < MAIN_IMAGE_COUNT and a_pos < len(pool_a) and review_budget > 0:
        check_stop()
        needed_a = MAIN_IMAGE_COUNT - len(approved_items)
        wave_a_limit = min(len(pool_a) - a_pos, review_budget, max(needed_a + 3, 8))
        batch_a = pool_a[a_pos:a_pos + wave_a_limit]
        a_pos += wave_a_limit
        for item, res in _run_in_pool(batch_a, screen_one, max_workers=4):
            stats["reviewed"] += 1
            review_budget -= 1
            if not res["ok"]:
                _reject(item, res["error"])
                continue
            item["score"] = res["score"]
            item["category"] = res["category"]
            if not res["usable"]:
                _reject(item, res["reason"] or "非合格商品主图。")
                continue
            if res["has_chinese"]:
                # Already screened usable; move directly to screened Pool B without re-screening!
                pool_b_screened.append(item)
                continue
            if not _duplicate_of(item, approved_items, item["source_fingerprint"]):
                _approve(
                    item,
                    url=item["original"],
                    kind_key="original",
                    category=res["category"],
                    score=res["score"],
                    reason=res["reason"] or "原图无中文且商品清晰完整",
                    fingerprint=item["source_fingerprint"],
                )
                approved_items.append(item)

    # Phase 3: On-demand AI Chinese removal on Pool B.
    # Strategy: prioritize lightly-labeled / easiest-to-clean originals FIRST across waves;
    # only spend retries (relay-cleaning when pass 1 removed most text) if still < 5!
    if len(approved_items) < MAIN_IMAGE_COUNT and settings["auto_edit"] and settings["edit_limit"] > 0 and (pool_b_raw or pool_b_screened):
        role_rank = {"主图": 0, "详情图": 1, "款式图": 2, "SKU图": 3}

        def _cn_difficulty(it):
            info = ocr_by_id.get(it["id"], {})
            cn = info.get("chinese_count", 0)
            lines = info.get("line_count", 0)
            bucket = 0 if cn <= 6 else (1 if cn <= 20 else 2)
            return (bucket, cn, lines, role_rank.get(it["role"], 4))

        pool_b_raw.sort(key=_cn_difficulty)

        def rank_candidate(it):
            cn = ocr_by_id.get(it["id"], {}).get("chinese_count", 0)
            # Strongly favor cleaner/lightly-labeled images over dense 40-char posters.
            effective = it.get("score", 0) - min(25, cn // 2)
            return (-effective, cn, it.get("category") != "product")

        raw_pos = 0
        ready_queue = list(pool_b_screened)
        ready_queue.sort(key=rank_candidate)
        retry_queue = []  # (item, last_reason, relay_url, relay_ocr) for second attempt

        def refill_ready(min_ready=1):
            nonlocal raw_pos, review_budget
            while len(ready_queue) < min_ready and raw_pos < len(pool_b_raw):
                check_stop()
                needed_now = MAIN_IMAGE_COUNT - len(approved_items)
                if vision is None:
                    take = min(len(pool_b_raw) - raw_pos, max(needed_now + 2, settings["edit_limit"]))
                    ready_queue.extend(pool_b_raw[raw_pos:raw_pos + take])
                    raw_pos += take
                    break
                if review_budget <= 0:
                    break
                batch_size = min(len(pool_b_raw) - raw_pos, review_budget, max(needed_now + 4, 8))
                chunk = pool_b_raw[raw_pos:raw_pos + batch_size]
                raw_pos += batch_size
                for item, res in _run_in_pool(chunk, screen_one, max_workers=4):
                    stats["reviewed"] += 1
                    review_budget -= 1
                    if not res["ok"]:
                        _reject(item, res["error"])
                        continue
                    item["score"] = res["score"]
                    item["category"] = res["category"]
                    if not res["usable"]:
                        _reject(item, res["reason"] or "非合格商品图，跳过修图。")
                        continue
                    ready_queue.append(item)
                ready_queue.sort(key=rank_candidate)

        edit_workers = getattr(provider, "concurrency", None) or image_edit_concurrency()
        provider_failures = 0
        max_provider_failures = max(4, settings["edit_limit"])

        # Pass 3A: Fresh Pool B candidates first (screen next waves automatically if needed).
        while (len(approved_items) < MAIN_IMAGE_COUNT and stats["edited"] < settings["edit_limit"]
               and provider_failures < max_provider_failures):
            check_stop()
            needed = MAIN_IMAGE_COUNT - len(approved_items)
            if len(ready_queue) < min(needed, edit_workers):
                refill_ready(min_ready=min(needed, edit_workers))
            if not ready_queue:
                break
            remaining_edits = settings["edit_limit"] - stats["edited"]
            wave_size = min(needed, edit_workers, remaining_edits, len(ready_queue))
            wave = [ready_queue.pop(0) for _ in range(wave_size)]

            def run_fresh(item):
                ocr_info = ocr_by_id.get(item["id"])
                prompt = clean_chinese_prompt(ocr_info)
                orig_cn = int((ocr_info or {}).get("chinese_count") or 0)
                return _attempt_edit(item, "clean", prompt, title, provider, cache, vision, orig_cn=orig_cn)

            for item, out in _run_in_pool(wave, run_fresh, max_workers=wave_size):
                if out.get("provider_error"):
                    provider_failures += 1
                    _reject(item, out["reason"])
                    continue
                stats["edited"] += 1
                ok, reason = _apply_edit_result(item, out, "clean", approved_items)
                if ok:
                    approved_items.append(item)
                elif out.get("retryable"):
                    retry_queue.append((item, reason, out.get("relay_url"), out.get("relay_ocr")))

        # Pass 3B: If STILL < 5 and edit_limit allows and retries > 0, relay-clean or retry with feedback.
        if (len(approved_items) < MAIN_IMAGE_COUNT and settings["retries"] > 0
                and stats["edited"] < settings["edit_limit"] and provider_failures < max_provider_failures
                and retry_queue):
            # Prefer relay-eligible items (already mostly clean!) first, then by candidate rank.
            retry_queue.sort(key=lambda entry: (entry[2] is None, rank_candidate(entry[0])))
            r_idx = 0
            while (len(approved_items) < MAIN_IMAGE_COUNT and stats["edited"] < settings["edit_limit"]
                   and provider_failures < max_provider_failures and r_idx < len(retry_queue)):
                check_stop()
                needed = MAIN_IMAGE_COUNT - len(approved_items)
                remaining_edits = settings["edit_limit"] - stats["edited"]
                wave_size = min(needed, edit_workers, remaining_edits, len(retry_queue) - r_idx)
                wave_entries = retry_queue[r_idx:r_idx + wave_size]
                r_idx += wave_size

                def run_retry(entry):
                    item, prev_reason, relay_url, relay_ocr = entry
                    if relay_url:
                        prompt = clean_chinese_prompt(relay_ocr, relay=True)
                        cur_cn = int((relay_ocr or {}).get("chinese_count") or 0)
                        return _attempt_edit(
                            item, "clean", prompt, title, provider, cache, vision,
                            source_url=relay_url, orig_cn=cur_cn,
                        )
                    ocr_info = ocr_by_id.get(item["id"])
                    prompt = clean_chinese_prompt(ocr_info, feedback=prev_reason)
                    orig_cn = int((ocr_info or {}).get("chinese_count") or 0)
                    return _attempt_edit(item, "clean", prompt, title, provider, cache, vision, orig_cn=orig_cn)

                for entry, out in _run_in_pool(wave_entries, run_retry, max_workers=wave_size):
                    item = entry[0]
                    if out.get("provider_error"):
                        provider_failures += 1
                        _reject(item, out["reason"])
                        continue
                    stats["edited"] += 1
                    ok, _ = _apply_edit_result(item, out, "clean", approved_items)
                    if ok:
                        approved_items.append(item)

    # Phase 4: Last-resort AI scene generation ONLY when originals + Chinese removal still < 5.
    if len(approved_items) < MAIN_IMAGE_COUNT and settings["generate_scenes"] and settings["scene_limit"] > 0:
        refs = [i for i in approved_items if not i["generated"] and i["category"] in ("product", "scene")]
        refs.sort(key=lambda i: (bool(i.get("manual_adopted")), i["category"] != "product", i["url"] != i["original"], -i.get("score", 0)))
        if refs:
            category = str(before.get("categoryName") or before.get("category") or "")[:120]
            scene_plans = {}
            ref_cursors = {}
            for offset in range(settings["scene_limit"]):
                check_stop()
                if len(approved_items) >= MAIN_IMAGE_COUNT:
                    break
                ref = refs[offset % len(refs)]
                ref_id = ref["id"]
                if ref_id not in scene_plans:
                    # Plan enough distinct perspective-locked scenes for this reference photo once.
                    per_ref = max(1, (settings["scene_limit"] + len(refs) - 1) // len(refs))
                    scene_plans[ref_id] = _plan_scenes_for_ref(
                        vision, cache, ref, title, category, count=min(5, max(per_ref, 2)),
                    )
                    ref_cursors[ref_id] = 0
                planned_scene = None
                ref_plan = scene_plans[ref_id]
                if ref_plan and ref_plan.get("scenes"):
                    idx = ref_cursors[ref_id]
                    ref_cursors[ref_id] = idx + 1
                    planned_scene = {
                        "view": ref_plan["view"],
                        "subject_preserve": ref_plan["subject_preserve"],
                        "scene": ref_plan["scenes"][idx % len(ref_plan["scenes"])],
                    }
                scene_item = _new_item(items, ref["url"], "场景图", scene=True)
                scene_item["source_fingerprint"] = ref["fingerprint"]
                scene_item["reference_fingerprint"] = ref["fingerprint"]
                stats["generated"] += 1
                ok, _ = _edit_one(
                    scene_item, "scene", title, provider, cache, vision, approved_items,
                    retries=settings["retries"], scene_index=offset + 1, planned_scene=planned_scene,
                )
                items.append(scene_item)
                if ok:
                    approved_items.append(scene_item)

    stats["rejected"] = sum(i["status"] == "rejected" for i in items)
    plan["selected"] = _order(items)
    return plan


def _single(plan, action, settings, provider, vision, title, cache, *, category=""):
    name, uid = action.get("action"), action.get("id")
    items, selected = plan["items"], plan["selected"]
    old = next((item for item in items if item["id"] == uid), None)
    approved_items = [i for i in items if i.get("status") == "approved" and i["id"] != uid]

    if name == "select":
        plan["selected"] = action.get("ids")
        _selected(plan)
        return

    if name == "adopt":
        if not old:
            raise ValueError("找不到要加入主图的图片。")
        if uid in selected:
            raise ValueError("这张图片已在主图中。")
        if len(selected) >= MAIN_IMAGE_COUNT:
            raise ValueError(f"已选满 {MAIN_IMAGE_COUNT} 张主图，请先移出不需要的主图并保存后再添加。")
        if _is_valid_approved(old):
            selected.append(uid)
            _selected(plan)
            return
        if old.get("generated"):
            target_url = _original_url(old.get("failed_candidate"))
            if not target_url or target_url == _original_url(old.get("original")):
                raise ValueError("该图片无法直接加入主图。")
        else:
            target_url = _original_url(old.get("original"))
            if not target_url:
                raise ValueError("该图片缺少有效原图地址，无法直接加入主图。")
        try:
            fp = cache.get_fingerprint(target_url)
        except ValueError as exc:
            raise ValueError(f"图片无法读取：{exc}") from None
        selected_items = [i for i in items if i["id"] in selected]
        if any(_original_url(i.get("url")) == target_url or i.get("fingerprint") == fp for i in selected_items):
            raise ValueError("该图片与已选主图重复，请更换其他图片。")
        new = deepcopy(old)
        if not new.get("generated") and not new.get("source_fingerprint"):
            new["source_fingerprint"] = fp
        _adopt(new, url=target_url, category=old.get("category"), fingerprint=fp)
        items[items.index(old)] = new
        selected.append(uid)
        _selected(plan)
        return

    if name == "upload":
        url = _original_url(action.get("url"))
        if not url or any(i["original"] == url or i["url"] == url for i in items):
            raise ValueError("请使用有效且未添加过的商品图片地址。")
        new = _new_item(items, url, "上传图")
        try:
            fp = cache.get_fingerprint(url)
            ocr = cache.get_ocr(url)
        except ValueError as exc:
            raise ValueError(f"上传图片无法读取：{exc}") from None
        new["source_fingerprint"] = fp
        if _duplicate_of(new, approved_items, fp):
            _reject(new, "与已入选主图画面重复。")
        elif ocr["chinese_count"] == 0 or (vision is not None and _is_low_confidence_residual(ocr)):
            if vision is not None:
                res = vision.screen_source(cache.get_bytes(url), title)
                if not res["usable"]:
                    _reject(new, res["reason"] or "上传图片不符合主图要求。")
                elif res["has_chinese"] and settings["auto_edit"]:
                    plan["stats"]["edited"] = plan["stats"].get("edited", 0) + 1
                    _edit_one(new, "clean", title, provider, cache, vision, approved_items,
                              ocr_info=ocr, retries=settings["retries"], automatic=False)
                elif res["has_chinese"]:
                    _reject(new, "上传图片含中文，请开启自动去中文后重试。")
                else:
                    _approve(new, url=url, kind_key="original", category=res["category"],
                             score=res["score"], reason=res["reason"], fingerprint=fp, automatic=False)
            else:
                _approve(new, url=url, kind_key="original", category="product",
                         score=85, reason="上传图无中文校验通过", fingerprint=fp, automatic=False)
        elif settings["auto_edit"]:
            plan["stats"]["edited"] = plan["stats"].get("edited", 0) + 1
            _edit_one(new, "clean", title, provider, cache, vision, approved_items,
                      ocr_info=ocr, retries=settings["retries"], automatic=False)
        else:
            _reject(new, f"上传图片含中文（{ocr['chinese'][:16]}），请开启自动去中文。")
        items.append(new)
        if new["status"] == "approved" and len(selected) < MAIN_IMAGE_COUNT:
            selected.append(new["id"])
        return

    if name == "generate":
        refs = [i for i in items if i.get("status") == "approved" and not i.get("generated")
                and i.get("category") in ("product", "scene")]
        if not refs:
            raise ValueError("缺少合格实拍主图作为参考，暂时无法生成场景图。")
        refs.sort(key=lambda i: (bool(i.get("manual_adopted")), i["category"] != "product", i["url"] != i["original"], -i.get("score", 0)))
        gen_index = plan["stats"].get("generated", 0) + 1
        plan["stats"]["generated"] = gen_index
        ref = refs[(gen_index - 1) % len(refs)]
        ref_plan = _plan_scenes_for_ref(vision, cache, ref, title, category, count=min(5, max(3, gen_index)))
        planned_scene = None
        if ref_plan and ref_plan.get("scenes"):
            planned_scene = {
                "view": ref_plan["view"],
                "subject_preserve": ref_plan["subject_preserve"],
                "scene": ref_plan["scenes"][(gen_index - 1) % len(ref_plan["scenes"])],
            }
        new = _new_item(items, ref["url"], "场景图", scene=True)
        if old:
            new["id"] = old["id"]
        new["source_fingerprint"] = ref["fingerprint"]
        new["reference_fingerprint"] = ref["fingerprint"]
        _edit_one(new, "scene", title, provider, cache, vision, approved_items,
                  retries=settings["retries"], scene_index=gen_index, planned_scene=planned_scene, automatic=False)
    else:
        if not old or old.get("generated") or name not in ("review", "edit"):
            raise ValueError("请选择可操作的商品原图。")
        new = _new_item(items, old["original"], old["role"])
        new["id"] = uid
        try:
            fp = cache.get_fingerprint(old["original"])
            ocr = cache.get_ocr(old["original"])
        except ValueError as exc:
            _reject(new, f"商品原图无法读取：{exc}")
        else:
            new["source_fingerprint"] = fp
            if name == "edit":
                plan["stats"]["edited"] = plan["stats"].get("edited", 0) + 1
                _edit_one(new, "clean", title, provider, cache, vision, approved_items,
                          ocr_info=ocr, retries=settings["retries"], automatic=False)
            else:
                if ocr["chinese_count"] > 0:
                    _reject(new, f"原图含中文（{ocr['chinese'][:16]}），请使用 AI 去中文。")
                elif vision is not None:
                    try:
                        res = vision.screen_source(cache.get_bytes(old["original"]), title)
                    except ImageVisionError as exc:
                        _reject(new, str(exc))
                    else:
                        if not res["usable"]:
                            _reject(new, res["reason"] or "非合格商品主图。")
                        elif res["has_chinese"]:
                            _reject(new, "视觉检测含中文，请使用 AI 去中文。")
                        elif _duplicate_of(new, approved_items, fp):
                            _reject(new, "与已入选主图画面重复。")
                        else:
                            _approve(new, url=old["original"], kind_key="original", category=res["category"],
                                     score=res["score"], reason=res["reason"], fingerprint=fp, automatic=False)
                else:
                    _approve(new, url=old["original"], kind_key="original", category="product",
                             score=82, reason="无中文校验通过", fingerprint=fp, automatic=False)

    if old:
        if old.get("status") == "approved" and new["status"] != "approved":
            if name != "review":
                raise ValueError(new["reason"] + " 已保留上次通过的图片。")
            if uid in selected:
                selected.remove(uid)
        items[items.index(old)] = new
    else:
        items.append(new)
    if (new["status"] == "approved" and len(selected) < MAIN_IMAGE_COUNT and new["id"] not in selected
            and (not old or old.get("status") != "approved")):
        selected.append(new["id"])


def process_images(raw, before, settings, provider, *, vision=None, action=None, previous_plan=None, cache=None):
    """Run the automated 5-image pipeline or a single image command."""
    settings = validate_settings(settings)
    title = str(raw.get("source_title") or before.get("title") or "")[:250]
    cache = cache or ImageCache()
    if action is None or (isinstance(action, dict) and action.get("action") == "process"):
        plan = _batch(raw, before, settings, provider, vision, title,
                      _mapping(previous_plan) if action is None else {}, cache)
    else:
        if not isinstance(action, dict) or not isinstance(raw.get("image_plan"), dict):
            raise ValueError("请先处理这件商品的图片。")
        plan = reviewable_plan(deepcopy(raw["image_plan"]))
        _selected(plan)
        plan["stats"] = {"reviewed": 0, "edited": 0, "generated": 0, "rejected": 0, **_mapping(plan.get("stats"))}
        category = str(before.get("categoryName") or before.get("category") or "")[:120]
        _single(plan, action, settings, provider, vision, title, cache, category=category)
        plan["stats"]["rejected"] = sum(i.get("status") == "rejected" for i in plan["items"])
    return {**raw, "image_plan": plan}
