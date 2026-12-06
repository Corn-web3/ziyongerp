"""Read-only simulation, bounded proposal loop, and generation-scoped repair reports."""
from copy import deepcopy

from .package_volume import package_problem
from .return_checks import return_gaps
from .miaoshou import MiaoshouError, MiaoshouGlobalError, validation_draft
from .sku_return import MissingPacking
from .writeback_repair import (RepairAgentError, _patch_identity, apply_pre_sku_patches, packaging_fact,
                               public_repair_patches, validate_patch)

MAX_REPAIRS = 3


def public_preflight(report):
    if not report:
        return None
    return {**{k: report[k] for k in ("status", "message", "issues", "rounds", "updated_at",
                                      "preflight_id", "approved_attribute_pids") if k in report},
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


def simulate(dry_run, agent, result):
    """The caller supplies only a read-only builder. Never dispatch a save or retry one."""
    context, patches, history = {}, [], []
    feedback = {}
    model_note = ""
    rounds = 0

    def report(status, message, issues=(), *, verified=False):
        # The original generation may predate a manual packaging edit. Keep
        # observed flags for the local preview only, never as write instructions.
        flags = {key: sku["individuallyPacked"] for key, sku in
                 (context.get("current", {}).get("skuMap") or {}).items()
                 if isinstance(sku, dict) and type(sku.get("individuallyPacked")) is int
                 and sku["individuallyPacked"] in (0, 1)}
        return dict(status=status, rounds=rounds, message=message + model_note, issues=list(issues),
                    observed_flags=flags if verified else {}, patches=patches if verified else [])

    for rounds in range(1, MAX_REPAIRS + 2):
        try:
            body = dry_run(context=context, repair_patches=patches)
            draft = validation_draft(body["shopCollectItemInfo"], context.get("sku_key_map"))
            assembled = True
        except MiaoshouError as exc:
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
            return report("review", "仍有项目需要人工核对。", issues, verified=assembled)
        # Deterministic evidence has priority. The model never gets to override these keys.
        accepted = {}
        for identity in targets:
            if identity[0] == "set_sku_field":
                try:
                    patch = _rule_patch(identity, draft, result)
                except ValueError as exc:
                    return report("review", str(exc), issues, verified=assembled)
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
        if request and request not in history:
            if agent.ready and not model_note:
                try:
                    proposed = agent.propose(request, draft, result, rules=rules, previous_errors=history,
                                             package_estimates=package_targets)
                except RepairAgentError:
                    model_note = " 模型调用失败，仅使用可确定的规则和默认值。"
            elif not agent.ready:
                model_note = " 未配置可用模型，仅使用规则和默认值。"
            history.append(request)
        for candidate in proposed:
            patch = validate_patch(candidate, draft, rules=rules, result=result, package_estimates=package_targets)
            if patch and _patch_identity(patch) in pending:
                if patch["op"] == "reestimate_package":
                    problem, _ = package_problem({**patch["previous"], **patch["values"]})
                    if problem:
                        feedback[_patch_identity(patch)] = problem
                        continue
                accepted[_patch_identity(patch)] = patch
        for identity in pending:
            if identity[0] == "set_sku_field" and identity not in accepted:
                patch = _rule_patch(identity, draft, result, allow_default=True)
                if patch:
                    accepted[identity] = patch
        if (not accepted and not feedback) or any(_patch_identity(p) in targets for p in patches):
            patches = [p for p in patches if _patch_identity(p) not in targets]
            return report("review", "未获得可安全应用的修复建议，请核对。", issues, verified=assembled)
        patches.extend(accepted[key] for key in targets if key in accepted)
