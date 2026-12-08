"""Read-only simulation, bounded proposal loop, and generation-scoped repair reports."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from time import monotonic

from .package_volume import PACKAGE_LIMITS, clamp_package_weight, package_problem
from .return_checks import return_gaps
from .miaoshou import MiaoshouError, MiaoshouGlobalError, validation_draft
from .sale_attributes import MAX_CUSTOM_SALE_VALUE_LEN, oversized_sale_values, sale_value_char_len
from .sku_return import MissingPacking, MissingQuantities, with_quantity_repairs
from .storage import PREFLIGHT_TIMEOUT
from .writeback_repair import (RepairAgentError, _patch_identity, _sku_label, apply_pre_sku_patches, packaging_fact,
                               public_repair_patches, validate_patch)

MAX_REPAIRS = 3


def public_preflight(report):
    if not report:
        return None
    message = report.get("message")
    if isinstance(message, str) and message.startswith("图片预检未通过"):
        report = {**report, "message": message.replace("请逐张审核或补充图片。", "已暂停回传。")}
    return {**{k: report[k] for k in ("status", "message", "issues", "rounds", "updated_at",
                                      "preflight_id", "approved_attribute_pids", "package_attempts") if k in report},
            "patches": public_repair_patches(report.get("patches"))}


def _rule_patch(identity, draft, result, *, allow_default=False):
    _, key, field = identity
    if field == "individuallyPacked":
        value = packaging_fact(key, draft, result)
        if value is None:
            if not allow_default:
                return None
            value, source, reason = 0, "default", "未明确逐件分装，按店铺偏好默认填否"
        else:
            source = "rule"
            reason = "规格标明独立分装" if value else "规格标明裸装或非独立包装"
    else:
        value, source, reason = 1, "rule", "已记录售卖件数，补齐计数单位「件」"
    return validate_patch(dict(op="set_sku_field", sku_key=key, field=field, value=value, reason=reason),
                          draft, result=result, source=source)


def _weight_clamp_patch(key, draft, result, package_estimates):
    sku = (draft.get("skuMap") or {}).get(key)
    clamped = clamp_package_weight(sku, (package_estimates or {}).get(key))
    if clamped is None:
        return None
    low, high = PACKAGE_LIMITS["weight"]
    reason = f"包装毛重 {sku.get('weight')} g 超出妙手允许范围 {low}–{high} g，已自动收敛至 {clamped} g"
    return validate_patch(dict(op="reestimate_package", sku_key=key, values={"weight": clamped}, reason=reason),
                          draft, result=result, source="rule", package_estimates=package_estimates)


def _identify_missing(tasks, draft, result, agent, deadline, previous):
    """Keep each image paired with its own variant, even when several share a URL."""
    prior = {p["sku_key"]: p for p in previous if p.get("op") == "identify_quantity"}

    def identify(task):
        key = task["sku_key"]
        name = _sku_label(key, draft, result)
        image = task["image_url"]
        if not image:
            return None, task["reason"]
        saved = prior.get(key)
        if saved and saved.get("image_url") == image and saved.get("sku_name") == name:
            return saved, None
        if not agent.ready:
            return None, "未配置可用的识图模型。"
        if monotonic() >= deadline:
            return None, "本轮预检时间不足，请重新检查。"
        try:
            answer = agent.identify_quantity(title=draft.get("title") or "", name=name, image_url=image)
        except RepairAgentError:
            return None, "读取规格图或调用识图模型失败，请重新检查。"
        count = answer.get("quantity") if isinstance(answer, dict) else None
        if isinstance(answer, dict) and count is None and isinstance(answer.get("reason"), str) and answer["reason"].strip():
            return None, "重新识图仍无法确认。" + answer["reason"].strip()[:160]
        if (type(count) is not int or not 1 <= count <= 10_000_000_000
                or not isinstance(answer.get("reason"), str) or not answer["reason"].strip()):
            return None, "重新识图后仍无法确认售卖件数。"
        return dict(op="identify_quantity", sku_key=key, sku_name=name, image_url=image,
                    quantity=count, reason=answer["reason"].strip()[:160], source="ai"), None

    patches, issues = [], []
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="sku-vision") as pool:
        for task, (patch, error) in zip(tasks, pool.map(identify, tasks)):
            if patch:
                patches.append(patch)
            else:
                issues.append(f"SKU {task['name']} 的售卖件数待复核：{error}")
    return patches, issues


def _package_attempt(number, targets, accepted, feedback, cache):
    """Retry only unresolved packages. Persist counts and safe diagnostics, never image data."""
    missing = [("reestimate_package", key) for key in targets if ("reestimate_package", key) not in accepted]
    fallback = cache.get("last_reason") or "未收到该款可用的包装估值或判断依据。"
    for identity in missing:
        feedback.setdefault(identity, fallback)
    reason = feedback[missing[0]][:160] if missing else ""
    return dict(attempt=number, image_count=cache.get("image_count", 0),
                requested=len(targets), accepted=len(targets) - len(missing), reason=reason)


def simulate(dry_run, agent, result, *, previous=(), package_evidence=None):
    """The caller supplies only a read-only builder. Never dispatch a save or retry one."""
    context, patches, history = {}, [], []
    feedback = {}
    model_note = ""
    rounds = 0
    deadline = monotonic() + PREFLIGHT_TIMEOUT
    quantity_issues = []
    package_cache = {"evidence": package_evidence}
    package_attempts = []

    def report(status, message, issues=(), *, verified=False):
        # The original generation may predate a manual packaging edit. Keep
        # observed flags for the local preview only, never as write instructions.
        flags = {key: sku["individuallyPacked"] for key, sku in
                 (context.get("current", {}).get("skuMap") or {}).items()
                 if isinstance(sku, dict) and type(sku.get("individuallyPacked")) is int
                 and sku["individuallyPacked"] in (0, 1)}
        summary = dict(status=status, rounds=rounds, message=message + model_note, issues=list(issues),
                       observed_flags=flags if verified else {}, patches=patches if verified else [])
        if "guide_snapshot" in context:
            summary["guide_snapshot"] = context["guide_snapshot"]
        if package_attempts:
            summary["package_attempts"] = package_attempts
        return summary

    for rounds in range(1, MAX_REPAIRS + 2):
        try:
            body = dry_run(context=context, repair_patches=patches)
            draft = validation_draft(body["shopCollectItemInfo"], context.get("sku_key_map"))
            assembled = True
        except MiaoshouError as exc:
            if isinstance(exc.__cause__, MissingQuantities) and context.get("current"):
                if quantity_issues or rounds > MAX_REPAIRS:
                    return report("review", str(exc) if not quantity_issues else "部分 SKU 的售卖件数仍待核对。",
                                  quantity_issues, verified=bool(quantity_issues))
                additions, quantity_issues = _identify_missing(
                    exc.__cause__.tasks, context["current"], result, agent, deadline, previous)
                if not additions:
                    return report("review", "未能确认缺失的售卖件数。", quantity_issues)
                patches.extend(additions)
                # The builder replays the patches from the original result. Rules below
                # also need the new quantities to detect multipacks and estimate packaging.
                result = with_quantity_repairs(result, additions)
                continue
            if not isinstance(exc.__cause__, MissingPacking) or not context.get("current"):
                status = "failed" if isinstance(exc, MiaoshouGlobalError) or "rules" not in context else "review"
                return report(status, str(exc))
            draft = deepcopy(context["current"])
            apply_pre_sku_patches(draft, patches)
            assembled = False
            blocking = str(exc)
        rules = context["rules"]
        estimates = context.get("package_estimates", {})
        targets, issues = return_gaps(draft, rules, result, assembled=assembled, package_estimates=estimates)
        if not assembled and not issues:
            return report("review", blocking)
        if not issues:
            message = f"已修复 {len(patches)} 项，本地模拟回传通过。" if patches else "本地模拟回传通过，无需补填。"
            return report("passed", message, verified=True)
        if not targets or rounds > MAX_REPAIRS:
            patches = [p for p in patches if _patch_identity(p) not in targets]
            message = "仍有项目需要人工核对。"
            if package_attempts and any(key in feedback for key in targets):
                message = f"已尝试重估包装 {len(package_attempts)} 次，仍需核对。{package_attempts[-1]['reason']}"
            return report("review", message, issues, verified=assembled)
        # Deterministic evidence has priority. The model never gets to override these keys.
        accepted = {}
        oversized = None
        for identity in targets:
            if identity[0] == "set_sku_field":
                try:
                    patch = _rule_patch(identity, draft, result)
                except ValueError as exc:
                    return report("review", str(exc), issues, verified=assembled)
                if patch:
                    accepted[identity] = patch
            elif identity[0] == "trim_sale_value":
                if oversized is None:
                    oversized = {(item["axis_index"], item["sku_key"]): item
                                 for item in oversized_sale_values(draft) if item["repairable"]}
                item = oversized.get((identity[1], identity[2]))
                if item and item["suggested"]:
                    new_len = sale_value_char_len(item["suggested"])
                    reason = (f"原长度 {item['length']} 字超出 {MAX_CUSTOM_SALE_VALUE_LEN} 字上限，"
                              f"已自动删减至 {new_len} 字")
                    patch = validate_patch(dict(
                        op="trim_sale_value",
                        axis_index=item["axis_index"],
                        axis_name=item["axis_name"],
                        sku_key=item["sku_key"],
                        previous=item["name"],
                        value=item["suggested"],
                        reason=reason,
                    ), draft, source="rule")
                    if patch:
                        accepted[identity] = patch
        pending = {k: v for k, v in targets.items() if k not in accepted}
        package_targets = {k[1]: estimates[k[1]] for k in pending if k[0] == "reestimate_package"}
        for identity, error in feedback.items():
            if identity in pending:
                pending[identity] += " 上次重估仍不合格：" + error
        feedback = {}
        request = "\n".join(pending.values())
        proposed = []
        package_options = {}
        # Packaging may get more evidence on a later attempt even for an identical request.
        if request and (package_targets or request not in history):
            if agent.ready and not model_note:
                if package_targets:
                    package_cache.pop("last_reason", None)
                    package_cache.pop("image_count", None)
                    package_options = dict(package_attempt=len(package_attempts) + 1, package_cache=package_cache)
                try:
                    proposed = agent.propose(request, draft, result, rules=rules, previous_errors=history,
                                             package_estimates=package_targets, **package_options)
                except RepairAgentError:
                    if package_targets:
                        package_cache["last_reason"] = "包装重估模型调用失败，未取得有效建议。"
                    else:
                        model_note = " 模型调用失败，仅使用可确定的规则和默认值。"
            elif not agent.ready:
                model_note = " 未配置可用模型，仅使用规则和默认值。"
            history.append(request)
        for candidate in proposed:
            patch = validate_patch(candidate, draft, rules=rules, result=result, package_estimates=package_targets)
            if patch and _patch_identity(patch) in pending:
                if patch["op"] == "reestimate_package":
                    problem = package_problem({**patch["previous"], **patch["values"]})
                    if problem:
                        feedback[_patch_identity(patch)] = problem
                        continue
                accepted[_patch_identity(patch)] = patch
        if package_options:
            package_attempts.append(_package_attempt(len(package_attempts) + 1, package_targets, accepted,
                                                     feedback, package_cache))
        allow_weight_clamp = rounds == MAX_REPAIRS or not agent.ready or bool(model_note)
        for identity in pending:
            if identity[0] == "set_sku_field" and identity not in accepted:
                patch = _rule_patch(identity, draft, result, allow_default=True)
                if patch:
                    accepted[identity] = patch
            elif allow_weight_clamp and identity[0] == "reestimate_package" and identity not in accepted:
                patch = _weight_clamp_patch(identity[1], draft, result, package_targets)
                if patch:
                    accepted[identity] = patch
                    feedback.pop(identity, None)
        if (not accepted and not feedback) or any(_patch_identity(p) in targets for p in patches):
            patches = [p for p in patches if _patch_identity(p) not in targets]
            return report("review", "未获得可安全应用的修复建议，请核对。", issues, verified=assembled)
        patches.extend(accepted[key] for key in targets if key in accepted)
