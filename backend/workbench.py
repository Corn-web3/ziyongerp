"""Generate product suggestions and submit selected results to shop drafts."""
import hashlib
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from uuid import uuid4

from .attributes import attribute_approval_key, draft_required_attributes, review_attributes
from .chart_repair import repair_required_chart
from .coze import CozeError, CozeUncertain
from .miaoshou import MiaoshouError, MiaoshouWriteUncertain, SizeChartRepairNeeded, inventory_consent_for
from .results import (_sku_names, generation_preview, matches_product, populated_native_chart, preview_result,
                      required_chart_error, verify_result)
from .sku_return import applied_price_record, apply_sku_reports, input_price_bases, pricing_input, reusable_price_bases
from .storage import encode, now


class RequestError(Exception):
    def __init__(self, message, status=400, writeback=None):
        super().__init__(message)
        self.status = status
        self.writeback = writeback


def inventory_warning(consent):
    if not consent:
        return None
    return {
        "sku_count": sum(value is not None for value in consent["stock"].values()),
        "signature": hashlib.sha256(encode(consent).encode("utf-8")).hexdigest(),
    }


def _sku_submission_preview(result, before, price_bases=None):
    if not ("sku_pricing" in result or "sku_quantities" in result):
        return None
    draft = {**before, "skuMap": deepcopy(before.get("skuMap") or {})}
    try:
        apply_sku_reports(result, before, draft, price_bases)
    except ValueError as exc:
        return {"error": str(exc)}
    names = _sku_names(result)
    rows = []
    for key, sku in draft["skuMap"].items():
        row = {"key": key, "name": names.get(key, key)}
        if "sku_pricing" in result:
            row.update(original_price=before["skuMap"][key].get("price"), price=sku["price"])
        if "sku_quantities" in result:
            row.update(classification=sku["skuClassification"], quantity=sku["numberOfPieces"],
                       total=sku["numberOfPiecesNew"])
        rows.append(row)
    return {"rows": rows}


class Workbench:
    def __init__(self, store, catalog, workflow, mode):
        self.store = store
        self.catalog = catalog
        self.workflow = workflow
        self.scope = catalog.scope()
        self.mode = mode
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="workbench")
        self.sync_lock = threading.Lock()
        self.sync_started = False
        self.syncing = False
        self.sync_error = ""
        self.store.recover(self.scope)

    def sync(self, initial=False):
        with self.sync_lock:
            if self.syncing or (initial and self.sync_started):
                return
            self.syncing = self.sync_started = True
            self.sync_error = ""
            self.pool.submit(self._sync)

    def _sync(self):
        try:
            rows = self.catalog.list_products()
            self.store.synchronize(self.scope, rows)
        except MiaoshouError as exc:
            self.sync_error = str(exc)
        except Exception as exc:
            logging.error("Catalog synchronization failed (%s)", type(exc).__name__)
            self.sync_error = "读取商品列表失败，请检查服务端配置并刷新"
        finally:
            with self.sync_lock:
                self.syncing = False

    def listing(self):
        self.sync(initial=True)
        with self.sync_lock:
            items, when = self.store.listing(self.scope)
            return dict(items=items, synced_at=when, syncing=self.syncing,
                        sync_error=self.sync_error, mode=self.mode, coze_ready=self.workflow.ready)

    def detail(self, uid):
        row = self.store.get(uid, self.scope)
        job_view = json.loads(row["view_json"] or "null")
        raw = json.loads(row["generated_raw"] or "null")
        result = job_view
        before = json.loads(row["generated_before"] or "{}")
        if raw is not None:
            result = preview_result(raw, before,
                                    json.loads(row["generated_verification"] or "null"),
                                    row["shop_id"], row["draft_id"])
            if row["attribute_review_json"] is not None:
                result["attribute_review"] = json.loads(row["attribute_review_json"])
            if matches_product(raw, before, row["shop_id"], row["draft_id"]):
                result["sku_submission"] = _sku_submission_preview(raw, before, json.loads(row["price_bases_json"] or "{}"))
        detail = {**self.store.public(row), "result": result, "raw_result": raw,
                  "generation_id": row["generation_id"], "writeback": row["writeback"],
                  "inventory_warning": inventory_warning(inventory_consent_for(before))}
        options = self._recovery_options(row, job_view)
        if options:
            detail["recovery_options"] = options
        return detail

    def writeback(self, uid, body):
        if not isinstance(body, dict) or set(body) - {"generation_id", "inventory_signature", "approved_attribute_pids"}:
            raise RequestError("回传参数有误，请从当前商品的生成结果提交。")
        generation = body.get("generation_id")
        if not isinstance(generation, str) or not generation:
            raise RequestError("请刷新生成结果后再回传。", 409)
        row = self.store.get(uid, self.scope)
        if generation != row["generation_id"]:
            raise RequestError("生成结果已更新，请重新查看后回传。", 409)
        attribute_review = json.loads(row["attribute_review_json"] or "null")
        allowed = {attribute_approval_key(a) for a in (attribute_review or []) if a["status"] == "conflict"}
        approvals = body.get("approved_attribute_pids", [])
        if (not isinstance(approvals, list) or not all(isinstance(pid, str) and pid in allowed for pid in approvals)
                or len(approvals) != len(set(approvals))):
            raise RequestError("只能勾选这次生成中需要纠正的属性。")
        before = json.loads(row["generated_before"] or "{}")
        consent = inventory_consent_for(before)
        warning = inventory_warning(consent)
        previous = row["writeback"]
        completed = previous and previous["status"] == "success"
        if not completed and warning and warning["signature"] != body.get("inventory_signature"):
            raise RequestError("请先确认本件商品的草稿库存可能被清空，再提交回传。", 409)
        try:
            attempt, row = self.store.claim_writeback(uid, self.scope, generation_id=generation, approved_attribute_pids=approvals)
        except ValueError as exc:
            raise RequestError(str(exc), 409) from exc
        if not attempt:
            receipt = row["writeback"]
            if receipt["status"] == "success":
                return {"writeback": receipt}
            raise RequestError(receipt["message"], 409, receipt)
        status = "success"
        applied_prices = None
        saved_template = None
        try:
            result = json.loads(row["generated_raw"])
            # Model-produced review rows cannot authorize changes. Use only the
            # server's rules and evidence check, persisted with this generation.
            result.pop("attribute_review", None)
            if attribute_review is not None:
                result["attribute_review"] = attribute_review
            bases = json.loads(row["price_bases_json"] or "{}")
            options = self._template_options(row["shop_id"], before)
            if bases:
                options["price_bases"] = bases
            def submit(proposal):
                return self.catalog.return_generated(row["shop_id"], row["draft_id"], before, proposal,
                                                     inventory_consent=consent, approved_attribute_pids=approvals,
                                                     **options)

            try:
                message = submit(result)
            except SizeChartRepairNeeded as gap:
                # Only this exception guarantees that SAVE has never been dispatched.
                result, problem = self._complete_chart(result, gap.draft, gap.rules)
                if problem:
                    raise MiaoshouError(problem) from gap
                self.store.record_repaired_chart(uid, generation, attempt, result["size_chart"])
                message = submit(result)  # Fetch current inventory, rules and template again before saving.
            applied_prices = applied_price_record(before, result)
            chart = result.get("size_chart") or {}
            if (self.mode == "live" and before.get("cid") and isinstance(chart, dict) and
                    chart.get("size_rows") and str(chart.get("sizeTemplateId", "")).isdigit() and
                    chart.get("sizeTemplateSource") in ("erp", "api") and not result.get("writeback")):
                saved_template = (str(before["cid"]), str(chart["sizeTemplateId"]), chart["sizeTemplateSource"])
        except MiaoshouWriteUncertain as exc:
            status, message = "unknown", str(exc)
        except MiaoshouError as exc:
            status, message = "failed", str(exc)
        except Exception as exc:
            logging.error("Manual draft submission raised %s", type(exc).__name__)
            status, message = "unknown", "未能确认妙手回传结果，请先核对妙手草稿。"
        receipt = self.store.finish_writeback(uid, attempt, status, message, applied_prices=applied_prices,
                                              saved_template=saved_template)
        if status != "success":
            raise RequestError(message, 502, receipt)
        return {"writeback": receipt}

    def _template_options(self, shop, draft):
        if self.mode == "live" and draft.get("cid"):
            preferred = self.store.preferred_size_template(self.scope, shop, str(draft["cid"]))
            if preferred:
                return {"preferred_template": preferred}
        return {}

    def _complete_chart(self, result, before, rules):
        problem = required_chart_error(result, before, rules)
        if not problem:
            return result, ""
        try:
            repaired = repair_required_chart(result, before, rules, getattr(self.workflow, "estimate_size_cells", None))
        except CozeError as exc:
            return result, f"尺码表自动补齐未完成。{exc}"
        if repaired is not result:
            repaired.setdefault("size_chart_before_repair", result.get("size_chart"))
        return repaired, required_chart_error(repaired, before, rules)

    def original(self, uid):
        row = self.store.get(uid, self.scope)
        try:
            draft = self.catalog.detail(row["shop_id"], row["draft_id"])
        except MiaoshouError as exc:
            raise RequestError(str(exc), 502) from exc
        return {"draft": draft}

    def attributes(self, uid):
        row = self.store.get(uid, self.scope)
        if not row["has_generation"]:
            raise RequestError("这件商品尚无生成结果。", 409)
        if row["attribute_review_json"] is not None:
            review = json.loads(row["attribute_review_json"])
            rows = [item for item in review if item.get("required") is True and item.get("status") != "inactive"]
            return {"rows": rows, "source": "generation", "generation_id": row["generation_id"]}
        before = json.loads(row["generated_before"] or "null")
        if not isinstance(before, dict) or not before.get("cid"):
            raise RequestError("这条生成记录缺少原草稿的类目，无法核对当时的必填属性。", 422)
        try:
            rules = self.catalog.category_rules(row["shop_id"], before.get("cid")).get("productAttributeRules")
        except MiaoshouError as exc:
            raise RequestError(str(exc), 502) from exc
        if not isinstance(rules, list):
            raise RequestError("妙手未返回该类目的商品属性规则，请重试。", 502)
        rows = draft_required_attributes(before, rules)
        return {"rows": rows, "source": "draft", "generation_id": row["generation_id"]}

    @staticmethod
    def _recovery_options(row, view):
        if row["status"] != "pending" or not row["listed"]:
            return []
        if row["action"] == "check" and row["raw_json"] is None:
            return ["no_write", "receipt"] if row["before_json"] else ["no_write"]
        if (row["action"] == "review" and not row["manual_receipt"]
                and isinstance(view, dict) and view.get("outcome") == "review"):
            return ["regenerate"]
        return []

    def resolve(self, uid, body):
        if not isinstance(body, dict):
            raise RequestError("请指定核对方式")
        resolution = body.get("resolution")
        if resolution not in ("receipt", "no_write", "regenerate"):
            raise RequestError("不支持此核对方式")
        expected_keys = {"resolution", "result"} if resolution == "receipt" else {"resolution"}
        if set(body) != expected_keys:
            raise RequestError("核对参数有误")
        row = self.store.get(uid, self.scope)
        view = json.loads(row["view_json"] or "null")
        if resolution not in self._recovery_options(row, view):
            raise RequestError("当前商品状态不支持此操作，请刷新详情", 409)

        if resolution == "regenerate":
            return self._start_regeneration(row, review_view=row["view_json"])
        fields = dict(error="", execute_id=None)
        if resolution == "no_write":
            fields.update(action="run", phase="", stage="已人工确认上次未写入，可重新执行",
                          before_json=None, input_json=None)
        else:
            result = body["result"]
            if not isinstance(result, dict):
                raise RequestError("请提交扣子结束节点的商品 JSON")
            try:
                serialized = json.dumps(result, ensure_ascii=False, allow_nan=False)
            except (ValueError, TypeError, RecursionError):
                raise RequestError("回执内容不是有效的 JSON 对象") from None
            before = json.loads(row["before_json"])
            validation = verify_result(result, before, before, row["shop_id"], row["draft_id"])
            if validation["outcome"] not in ("complete", "pending"):
                raise RequestError("回执须指向本店铺、本件草稿，并包含有效的拟写字段。")
            fields.update(job=uuid4().hex, status="running", action="check", phase="verify",
                          stage="核对人工提供的回执", raw_json=serialized, manual_receipt=1, view_json=None)
        return self._resolve_attempt(row, **fields)

    def rerun(self, uid, body):
        if (not isinstance(body, dict) or set(body) != {"last_run_at"}
                or (body["last_run_at"] is not None and not isinstance(body["last_run_at"], str))):
            raise RequestError("请从商品当前的执行记录重新执行。")
        row = self.store.get(uid, self.scope)
        if body["last_run_at"] != row["last_run_at"] or not self.store.can_rerun(row):
            raise RequestError("商品状态已更新或正在执行，请刷新后再试。", 409)
        return self._start_regeneration(row)

    def _start_regeneration(self, row, *, review_view=None):
        if not self.workflow.ready:
            raise RequestError("请先配置扣子令牌，再重新执行", 409)
        return self._resolve_attempt(row, error="", execute_id=None, job=uuid4().hex, status="running",
                                     action="run", phase="queued", stage="等候重新生成",
                                     last_run_at=now(timespec="microseconds"), before_json=None,
                                     input_json=None, raw_json=None, manual_receipt=0, view_json=review_view)

    def _resolve_attempt(self, row, **fields):
        updated = self.store.resolve(row, **fields)
        if updated is None:
            raise RequestError("商品状态已更新，请刷新详情", 409)
        if updated["job"]:
            self.pool.submit(self._work, updated, updated["job"])
        return self.detail(row["id"])

    def run(self, uid):
        state = self.store.get(uid, self.scope)
        if state["status"] in ("running", "completed") or state["action"] == "review":
            return self.detail(uid)
        if not self.workflow.ready and not state["raw_json"] and (state["action"] != "check" or state["execute_id"]):
            raise RequestError("请先在服务端配置 COZE_API_TOKEN，再执行商品工作流", 409)
        job = uuid4().hex
        row = self.store.claim(uid, self.scope, job, expected_action=state["action"])
        if row:
            self.pool.submit(self._work, row, job)
        return self.detail(uid)

    def _work(self, row, job):
        uid, shop, draft = row["id"], row["shop_id"], row["draft_id"]
        def save(**fields):
            self.store.update(uid, job, **fields)

        def end(action, message, error="", view=None):
            fields = dict(status="completed" if action == "details" else "pending", action=action,
                          stage=message, error=error, job=None, phase="")
            if view is not None:
                fields["view_json"] = encode(view)
            if view is not None and not row["manual_receipt"] and matches_product(raw, before, shop, draft):
                fields["generation_verification"] = view
            save(**fields)

        raw = json.loads(row["raw_json"] or "null")
        before = json.loads(row["before_json"] or "null")
        payload = json.loads(row["input_json"] or "null")
        try:
            new_response = raw is None
            if new_response:
                if row["action"] == "check" and row["execute_id"]:
                    save(stage="查询扣子运行结果", phase="dispatch")
                    raw = self.workflow.resume(row["execute_id"])
                elif row["action"] == "check":
                    save(stage="核对上次执行")
                    self.catalog.detail(shop, draft)
                    end("check", "缺少扣子执行回执", "上次调用的结果未知，请在扣子运行记录核对。为避免重复写入，本次只回读妙手。")
                    return
                else:
                    save(stage="读取妙手商品资料", phase="preparing", execute_id=None)
                    before = self.catalog.detail(shop, draft)
                    payload = self.catalog.workflow_input(shop, draft, before, **self._template_options(shop, before))
                    rules = payload.get("rules") or {}
                    template = rules.get("sizeChartTemplate") or {}
                    if (rules.get("requiredSizeTemplate") is True and template.get("status") == "unavailable"
                            and not populated_native_chart(before.get("sizeCharts"))):
                        raise MiaoshouError("生成前未能确定妙手必填尺码模板。" + str(template.get("reason") or "请核对类目模板。"))
                    bases = reusable_price_bases(before, json.loads(row["applied_prices_json"] or "null"))
                    if bases:
                        payload["detail"] = pricing_input(payload["detail"], bases)
                    save(stage="扣子正在处理商品", phase="dispatch", before_json=encode(before),
                         input_json=encode(payload))
                    raw = self.workflow.generate(payload, on_started=lambda eid: save(execute_id=eid))
            if not row["manual_receipt"] and matches_product(raw, before, shop, draft):
                original = raw
                raw, problem = self._complete_chart(raw, before, (payload or {}).get("rules") or {})
                if problem:
                    # Keep the failed attempt available without replacing a previous complete generation.
                    preview = generation_preview(raw, before)
                    preview["message"] = problem
                    save(raw_json=encode(raw), view_json=encode(preview), status="pending", action="review",
                         stage="必填尺码表未生成完整", error=problem, job=None, phase="")
                    return
                new_response = new_response or original is not raw
            if new_response:
                # Commit the response before read-back: retry never generates a second result.
                attributes = None
                if (isinstance(raw, dict) and isinstance(payload, dict)
                        and isinstance((payload.get("rules") or {}).get("productAttributeRules"), list)):
                    attributes = review_attributes(payload, raw.get("attribute_suggestions"),
                                                   policy=raw.get("attribute_selection_policy"),
                                                   image_evidence=raw.get("attribute_image_evidence"))
                self.store.received(uid, job, raw, before, shop, draft, attribute_review=attributes,
                                    price_bases=input_price_bases(payload, before))

            def read_result():
                save(stage="核对妙手草稿", phase="verify")
                current = self.catalog.detail(shop, draft)
                return verify_result(raw, before, current, shop, draft)

            view = read_result()
            if row["manual_receipt"] and view["outcome"] != "complete":
                message = "人工回执的字段尚未核对一致，可再次回读妙手。"
                end("check", message, view["message"], view)
                return
            if row["raw_json"] and row["action"] == "retry" and view["outcome"] == "pending":
                save(stage="补写未成功的字段", phase="writing", view_json=encode(view))
                self.catalog.unpublished(shop, draft)
                pending = [change for change in view["changes"] if not change["verified"]]
                raw = self.workflow.retry_write(payload, raw, pending)
                save(raw_json=encode(raw), phase="verify")
                view = read_result()

            action = {"complete": "details", "review": "review", "pending": "retry",
                      "conflict": "review"}[view["outcome"]]
            msg = view["message"]
            end(action, msg, msg if action != "details" else "", view)
        except Exception as exc:
            expected = isinstance(exc, (CozeError, MiaoshouError))
            if not expected:
                logging.error("Product worker failed (%s)", type(exc).__name__)
            message = str(exc) if expected else "任务处理异常，请检查服务端日志"
            latest = self.store.get(uid, self.scope)
            uncertain = isinstance(exc, CozeUncertain) or (not expected and latest["phase"] == "dispatch")
            if raw is not None:
                # A failed read must never turn an unverified proposal into a confirmed change.
                preview = json.loads(latest["view_json"] or "null")
                if preview is None:
                    try:
                        preview = verify_result(raw, before, {}, shop, draft)
                    except (AttributeError, KeyError, TypeError, ValueError):
                        preview = {"changes": [], "reviews": ["请核对扣子结束节点的输出格式。"]}
                    preview["message"] = "已收到生成结果，尚未完成妙手回读核对"
                    for change in preview.get("changes", []):
                        change["verified"] = None
                action = "retry" if latest["phase"] == "writing" and not uncertain else "check"
                end(action, "生成结果已保留", message, preview)
            else:
                end("check" if uncertain or row["action"] == "check" else "retry",
                    "执行结果待核对" if uncertain else "执行未完成", message)
