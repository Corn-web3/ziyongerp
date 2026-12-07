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
    "scene_limit": 2,
    "retries": 1,
    "auto_edit": True,
    "generate_scenes": True,
    "deduplicate": True,
}
_LEGACY_KEYS = {"translate_dimensions", "filter_ads"}
_LIMITS = {"review_limit": (1, 50), "edit_limit": (0, 50), "scene_limit": (0, 5), "retries": (0, 1)}
_LABELS = {"original": "原图通过", "edited": "去字通过", "generated": "AI 场景图"}
_CHINESE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")

CLEAN_CHINESE_PROMPT = (
    "去除图片中所有中文汉字、中文标题、中文角标、中文促销贴纸、中文价格标签、中文尺寸单位和中文水印，"
    "自然无缝还原被文字遮挡的背景。严禁删除或改动商品本体、图案、挂绳、配件、宠物、颜色、材质和整体构图。"
    "英文文字和数字可保留，不要添加任何新文字、符号或水印。"
)

_SCENE_THEMES = (
    "自然侧光、简洁明亮的现代客厅居家使用环境",
    "温暖柔和的木质地板与浅色沙发室内生活场景",
    "干净通透的自然日光窗边真实生活方式摄影环境",
    "温馨真实的现代卧室或书房角落，背景自然虚化突出商品",
    "柔和暖光下的北欧风真实家居空间，构图简洁高级",
)


def clean_chinese_prompt(ocr_info=None, feedback=""):
    """Build an OCR-guided prompt so the image edit model knows exact Chinese overlays to remove."""
    snippets = []
    if isinstance(ocr_info, dict):
        for row in ocr_info.get("rows") or ():
            text = str(row.get("text") or "").strip() if isinstance(row, dict) else ""
            if text and _CHINESE.search(text) and text not in snippets:
                snippets.append(text[:30])
            if len(snippets) >= 6:
                break
        if not snippets and ocr_info.get("chinese"):
            snippets.append(str(ocr_info["chinese"])[:40])
    parts = []
    if snippets:
        joined = "、".join(snippets)[:110]
        parts.append(f"请重点彻底清除图片中这些中文文案：「{joined}」。")
    parts.append(CLEAN_CHINESE_PROMPT)
    if feedback:
        parts.append(f"特别注意上次未通过原因：{str(feedback)[:120]}，本次务必修正且绝不删改商品本体和配件。")
    return "".join(parts)


def scene_prompt(title, index, feedback=""):
    theme = _SCENE_THEMES[(max(1, int(index)) - 1) % len(_SCENE_THEMES)]
    clean_title = str(title or "").strip()[:120]
    prompt = (
        f"请彻底替换原始背景，将参考图中的商品自然放入全新的{theme}中，"
        "不要保留原图的旧墙面、旧地面或纯白底背景，让新场景真实自然且与原图有明显环境变化。"
        "严格保持参考图商品的形状、正面图案、挂绳、结构、颜色、材质、配件数量和外观完全一致，不得删减或改动商品本体。"
        "画面中绝不能出现任何中文文字、角标、价格或水印。"
        + (f"商品参考名称：{clean_title}。" if clean_title else "")
    )
    if feedback:
        prompt += f"特别注意修正上次问题：{str(feedback)[:120]}。"
    return prompt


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
    item.update(status="rejected", kind="已淘汰", reason=str(reason or "未通过自动审核。")[:400],
                verified=False, can_approve=False)


def _approve(item, *, url, kind_key, category, score, reason, fingerprint, automatic=True):
    item.pop("failed_candidate", None)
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
    """Keep all lead product images, then evenly sample long detail/SKU lists."""
    budget = min(len(items), max(review_limit * 2, 20))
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
    return (
        isinstance(item, dict)
        and item.get("status") == "approved"
        and item.get("verified") is True
        and not item.get("manual")
        and item.get("category") in ("product", "scene", "detail")
        and item.get("kind") in _LABELS.values()
        and bool(_original_url(item.get("url")))
        and bool(_original_url(item.get("original")))
        and bool(item.get("fingerprint"))
        and (not item.get("generated") or item.get("auto_verified") is True)
    )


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
        if any(img["url"] == url for img in checked) or _duplicate_of(item, checked, item["fingerprint"]):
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


def _attempt_edit(item, mode, prompt, title, provider, cache, vision):
    """Single shared edit + download + OCR + vision final check (thread-safe, no shared state mutation)."""
    check_stop()
    try:
        edited_url = provider.edit(item["original"], prompt, mode=mode, title=title)
    except ImageProviderError as exc:
        return {"ok": False, "reason": str(exc), "retryable": False, "provider_error": True}
    check_stop()
    try:
        edited_bytes = cache.get_bytes(edited_url)
        edited_fp = cache.get_fingerprint(edited_url)
        ocr = cache.get_ocr(edited_url)
    except ValueError as exc:
        return {"ok": False, "url": edited_url, "reason": f"生成图无法读取：{exc}", "retryable": True}
    if edited_url == item["original"] or edited_fp == item.get("source_fingerprint"):
        return {"ok": False, "url": edited_url, "reason": "生成图与原图相同，未完成处理。", "retryable": True}
    if ocr["chinese_count"] > 0:
        sample = ocr["chinese"][:16]
        return {"ok": False, "url": edited_url, "reason": f"去字后仍检出残留中文（{sample}）。", "retryable": True}
    if vision is not None:
        try:
            check = vision.verify_edited(cache.get_bytes(item["original"]), edited_bytes, title, mode=mode)
        except ImageVisionError as exc:
            return {"ok": False, "url": edited_url, "reason": str(exc), "retryable": True}
        if not check["passed"]:
            return {"ok": False, "url": edited_url, "reason": check["reason"] or "未通过视觉终检。", "retryable": True}
        return {
            "ok": True,
            "url": edited_url,
            "fp": edited_fp,
            "category": check["category"],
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
              ocr_info=None, retries=1, scene_index=1, automatic=True):
    last_reason = "图像编辑未通过终检。"
    feedback = ""
    attempts = 1 + max(0, int(retries))
    for _ in range(attempts):
        prompt = (
            scene_prompt(title, scene_index, feedback=feedback)
            if mode == "scene"
            else clean_chinese_prompt(ocr_info, feedback=feedback)
        )
        out = _attempt_edit(item, mode, prompt, title, provider, cache, vision)
        ok, reason = _apply_edit_result(item, out, mode, approved_items, automatic=automatic)
        if ok:
            return True, reason
        last_reason = reason
        if not out.get("retryable"):
            break
        feedback = reason
    _reject(item, last_reason)
    return False, last_reason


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

        if ocr["chinese_count"] == 0:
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
    # Strategy: try fresh high-score candidates FIRST across waves; only spend retries if still < 5!
    if len(approved_items) < MAIN_IMAGE_COUNT and settings["auto_edit"] and settings["edit_limit"] > 0 and (pool_b_raw or pool_b_screened):
        role_rank = {"主图": 0, "详情图": 1, "款式图": 2, "SKU图": 3}
        pool_b_raw.sort(key=lambda it: (
            role_rank.get(it["role"], 4),
            ocr_by_id.get(it["id"], {}).get("chinese_count", 0),
            ocr_by_id.get(it["id"], {}).get("line_count", 0),
        ))

        def rank_candidate(it):
            cn = ocr_by_id.get(it["id"], {}).get("chinese_count", 0)
            # Prefer high visual score and cleaner overlays; don't bury 85-pt scenes under 82-pt dense posters.
            effective = it.get("score", 0) - min(12, cn // 3)
            return (-effective, it.get("category") != "product", cn)

        raw_pos = 0
        ready_queue = list(pool_b_screened)
        ready_queue.sort(key=rank_candidate)
        retry_queue = []  # (item, last_reason) for optional second attempt with corrective feedback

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
                prompt = clean_chinese_prompt(ocr_by_id.get(item["id"]))
                return _attempt_edit(item, "clean", prompt, title, provider, cache, vision)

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
                    retry_queue.append((item, reason))

        # Pass 3B: If STILL < 5 and edit_limit allows and retries > 0, retry failed items with feedback.
        if (len(approved_items) < MAIN_IMAGE_COUNT and settings["retries"] > 0
                and stats["edited"] < settings["edit_limit"] and provider_failures < max_provider_failures
                and retry_queue):
            retry_queue.sort(key=lambda pair: rank_candidate(pair[0]))
            r_idx = 0
            while (len(approved_items) < MAIN_IMAGE_COUNT and stats["edited"] < settings["edit_limit"]
                   and provider_failures < max_provider_failures and r_idx < len(retry_queue)):
                check_stop()
                needed = MAIN_IMAGE_COUNT - len(approved_items)
                remaining_edits = settings["edit_limit"] - stats["edited"]
                wave_size = min(needed, edit_workers, remaining_edits, len(retry_queue) - r_idx)
                wave_pairs = retry_queue[r_idx:r_idx + wave_size]
                r_idx += wave_size

                def run_retry(pair):
                    item, prev_reason = pair
                    prompt = clean_chinese_prompt(ocr_by_id.get(item["id"]), feedback=prev_reason)
                    return _attempt_edit(item, "clean", prompt, title, provider, cache, vision)

                for (item, _), out in _run_in_pool(wave_pairs, run_retry, max_workers=wave_size):
                    if out.get("provider_error"):
                        provider_failures += 1
                        _reject(item, out["reason"])
                        continue
                    stats["edited"] += 1
                    ok, _ = _apply_edit_result(item, out, "clean", approved_items)
                    if ok:
                        approved_items.append(item)

    # Phase 4: On-demand AI scene generation using FULL scene_limit budget + rotating real references!
    if len(approved_items) < MAIN_IMAGE_COUNT and settings["generate_scenes"] and settings["scene_limit"] > 0:
        refs = [i for i in approved_items if not i["generated"] and i["category"] in ("product", "scene")]
        refs.sort(key=lambda i: (i["category"] != "product", -i.get("score", 0)))
        if refs:
            for offset in range(settings["scene_limit"]):
                check_stop()
                if len(approved_items) >= MAIN_IMAGE_COUNT:
                    break
                ref = refs[offset % len(refs)]
                scene_item = _new_item(items, ref["url"], "场景图", scene=True)
                scene_item["source_fingerprint"] = ref["fingerprint"]
                scene_item["reference_fingerprint"] = ref["fingerprint"]
                stats["generated"] += 1
                ok, _ = _edit_one(
                    scene_item, "scene", title, provider, cache, vision, approved_items,
                    retries=settings["retries"], scene_index=offset + 1,
                )
                items.append(scene_item)
                if ok:
                    approved_items.append(scene_item)

    stats["rejected"] = sum(i["status"] == "rejected" for i in items)
    plan["selected"] = _order(items)
    return plan


def _single(plan, action, settings, provider, vision, title, cache):
    name, uid = action.get("action"), action.get("id")
    items, selected = plan["items"], plan["selected"]
    old = next((item for item in items if item["id"] == uid), None)
    approved_items = [i for i in items if i.get("status") == "approved" and i["id"] != uid]

    if name == "select":
        plan["selected"] = action.get("ids")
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
        elif ocr["chinese_count"] == 0:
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
        refs.sort(key=lambda i: (i["category"] != "product", -i.get("score", 0)))
        gen_index = plan["stats"].get("generated", 0) + 1
        plan["stats"]["generated"] = gen_index
        ref = refs[(gen_index - 1) % len(refs)]
        new = _new_item(items, ref["url"], "场景图", scene=True)
        if old:
            new["id"] = old["id"]
        new["source_fingerprint"] = ref["fingerprint"]
        new["reference_fingerprint"] = ref["fingerprint"]
        _edit_one(new, "scene", title, provider, cache, vision, approved_items,
                  retries=settings["retries"], scene_index=gen_index, automatic=False)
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
        _single(plan, action, settings, provider, vision, title, cache)
        plan["stats"]["rejected"] = sum(i.get("status") == "rejected" for i in plan["items"])
    return {**raw, "image_plan": plan}
