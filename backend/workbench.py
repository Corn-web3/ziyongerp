"""Generate product suggestions and submit selected results to shop drafts."""
import json
import logging
import math
import os
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from uuid import uuid4

from .attributes import attribute_approval_key, draft_required_attributes, review_attributes
from .cancellation import StopToken, Stopped, check_stop, current_token, interruptible_sleep, stop_context
from .chart_repair import repair_required_chart
from .coze import Coze, CozeError, CozeUncertain
from .guides import guide_info, validate_setting
from .image_actions import image_action
from .image_pipeline import process_images, validate_settings
from .image_provider import ImageProviderError, build_image_provider
from .image_vision import ImageVisionClient, ImageVisionError
from .miaoshou import (Miaoshou, MiaoshouError, MiaoshouMissingTemplate, MiaoshouWriteUncertain,
                       ReturnValidationError, SizeChartRepairNeeded, account_scope)
from .miaoshou_accounts import _validate_ascii_token
from .package_evidence import collect_package_evidence
from .preflight import public_preflight, simulate
from .writeback_repair import apply_pre_sku_patches
from .results import (_original_url, _sku_names, generation_preview, matches_product, populated_native_chart, preview_result,
                      required_chart_error, verify_result)
from .sale_attributes import apply_autofilled_size_to_draft, public_autofill_notice
from .sku_return import (applied_price_record, apply_sku_reports, input_price_bases, normalize_sku_pricing,
                         pricing_input, reusable_price_bases, with_quantity_repairs)
from .storage import encode, now
from .template_editor import category_path, open_template_editor


class RequestError(Exception):
    def __init__(self, message, status=400, writeback=None, *, code=None, template=None):
        super().__init__(message)
        self.status = status
        self.writeback = writeback
        self.code = code
        self.template = template


def _conflict_attribute_keys(row):
    review = json.loads(row["attribute_review_json"] or "null")
    return sorted({attribute_approval_key(a) for a in (review or []) if a.get("status") == "conflict"})


def _approved_attributes(row, body):
    allowed = _conflict_attribute_keys(row)
    if "approved_attribute_pids" in body:
        approvals = body["approved_attribute_pids"]
        if (not isinstance(approvals, list) or not all(isinstance(pid, str) and pid in allowed for pid in approvals)
                or len(approvals) != len(set(approvals))):
            raise RequestError("属性纠正参数有误，请刷新后重试。")
    return allowed


def _template_choice(body):
    if "template_choice" not in body:
        return None
    choice = body["template_choice"]
    if (not isinstance(choice, dict) or set(choice) != {"cid", "sizeTemplateId", "sizeTemplateSource"}
            or choice["sizeTemplateSource"] not in ("erp", "api")
            or any(not isinstance(v, str) or not v.isascii() or not v.isdigit() or v.startswith("0") or len(v) > 100
                   for v in (choice["cid"], choice["sizeTemplateId"]))):
        raise RequestError("请选择当前类目的有效尺码模板。")
    return choice


def _sale_size_choice(body):
    if "sale_size_choice" not in body:
        return None
    choice = body["sale_size_choice"]
    if not isinstance(choice, dict) or set(choice) - {"cid", "axis_name", "rows"}:
        raise RequestError("尺码拆分参数有误。")
    cid = choice.get("cid")
    if not isinstance(cid, str) or not cid.isascii() or not cid.isdigit() or cid.startswith("0") or len(cid) > 100:
        raise RequestError("尺码拆分参数缺少有效的类目 ID。")
    rows = choice.get("rows")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 500:
        raise RequestError("请为所有 SKU 指定有效尺码。")
    cleaned_rows = []
    for item in rows:
        if not isinstance(item, dict) or set(item) - {"sku_key", "size_vid", "color"}:
            raise RequestError("尺码拆分行参数有误。")
        sku_key, size_vid = item.get("sku_key"), item.get("size_vid")
        if not isinstance(sku_key, str) or not sku_key or len(sku_key) > 200:
            raise RequestError("尺码拆分行缺少有效的 SKU 键。")
        if type(size_vid) is not int or size_vid <= 0:
            raise RequestError("请为每个 SKU 选择有效的尺码选项。")
        cleaned = {"sku_key": sku_key, "size_vid": size_vid}
        if "color" in item and item["color"] is not None:
            if not isinstance(item["color"], str) or len(item["color"].strip()) > 200:
                raise RequestError("颜色/款式名称无效或过长。")
            cleaned["color"] = item["color"].strip()
        cleaned_rows.append(cleaned)
    axis_name = choice.get("axis_name")
    if axis_name is not None and (not isinstance(axis_name, str) or len(axis_name.strip()) > 40):
        raise RequestError("尺码规格名称无效。")
    return {"cid": cid, "axis_name": (axis_name or "尺码").strip(), "rows": cleaned_rows}


def _package_evidence(row, before, result):
    # A failed regeneration can leave newer supplier input beside an older successful result.
    payload = {}
    if row.get("input_json") and row.get("raw_json") == row.get("generated_raw"):
        payload = json.loads(row["input_json"])
    facts, candidates = collect_package_evidence(before, result, payload)
    for key, sku in (before.get("skuMap") or {}).items():
        url = _original_url(sku.get("imgUrl")) if isinstance(sku, dict) else None
        if url:
            candidates.append(dict(url=url, label="规格原图", sku_key=key))
    return facts, candidates


def _sku_submission_preview(result, before, price_bases=None, preflight=None):
    if not ("sku_pricing" in result or "sku_quantities" in result):
        return None
    draft = {**before, "skuMap": deepcopy(before.get("skuMap") or {})}
    for key, flag in (preflight or {}).get("observed_flags", {}).items():
        if isinstance(draft["skuMap"].get(key), dict):
            draft["skuMap"][key]["individuallyPacked"] = flag
    apply_pre_sku_patches(draft, (preflight or {}).get("patches"))
    try:
        result = with_quantity_repairs(result, (preflight or {}).get("patches"))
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


def _coze_max_concurrency():
    raw = os.getenv("COZE_MAX_CONCURRENCY", "1").strip()
    try:
        limit = int(raw)
        return limit if limit >= 1 else 1
    except ValueError:
        return 1


def _coze_cooldown_seconds(workflow):
    raw = os.getenv("COZE_COOLDOWN_SECONDS")
    if raw is None or not raw.strip():
        return 8.0 if isinstance(workflow, Coze) else 0.0
    try:
        delay = float(raw.strip())
        return delay if math.isfinite(delay) and 0 <= delay <= 120 else 8.0
    except ValueError:
        return 8.0 if isinstance(workflow, Coze) else 0.0


def _needs_generation_slot(row):
    return row["raw_json"] is None and row["action"] != "check"


class Workbench:
    def __init__(self, store, catalog, workflow, mode, *, repair_agent=None,
                 image_provider=None, image_vision=None, accounts=None, catalog_factory=None):
        self.store = store
        self.catalog = catalog
        self.workflow = workflow
        self.accounts = accounts
        self._catalog_factory = catalog_factory or (Miaoshou if mode == "live" else None)
        self.scope = catalog.scope()
        self._guide_names = {}
        self.mode = mode
        self.repair_agent = repair_agent
        self.image_provider = image_provider if image_provider is not None else build_image_provider(workflow)
        self.image_vision = (
            image_vision if image_vision is not None
            else (ImageVisionClient.from_config() if mode == "live" else None)
        )
        self._unfinished_checks = set()
        self._unfinished_lock = threading.Lock()
        self.repair_pool = (ThreadPoolExecutor(max_workers=1, thread_name_prefix="preflight")
                            if mode == "live" and repair_agent is not None and repair_agent.enabled else None)
        self._gen_limit = _coze_max_concurrency()
        self.pool = ThreadPoolExecutor(max_workers=max(4, self._gen_limit + 2), thread_name_prefix="workbench")
        self._coze_slots = threading.Semaphore(self._gen_limit)
        self._coze_cooldown_lock = threading.Lock()
        self._last_coze_finished = 0.0
        self._account_lock = threading.RLock()
        self._gen_lock = threading.RLock()
        self._batch = StopToken()
        self._coze_jobs = set()
        self._chart_jobs = set()
        self._gen_queue = deque()
        self._gen_active = set()
        self._gen_starting = set()
        self._preflighting = set()
        self.sync_lock = threading.Lock()
        configured = getattr(self.catalog, "configured", True)
        self.sync_started = (not configured) or store.has_synced(self.scope)
        self.syncing = False
        self.sync_error = ""
        # Only a live generation check may authorize a template editor for a draft.
        self._editor_targets = {}
        self._editor_lock = threading.Lock()
        self.store.recover(self.scope)

    def stop_all(self):
        """Cut off the current batch, leaving new submissions and Miaoshou saves independent."""
        with self._gen_lock:
            stopped, queued, unconfirmed = self.store.stop_coze_jobs(self.scope, self._coze_jobs)
            stopped += len(self._preflighting) + len(self._chart_jobs)
            unconfirmed += len(self._chart_jobs)
            self._batch.cancel()
            self._batch = StopToken()
            self._coze_jobs.clear()
            self._chart_jobs.clear()
            self._preflighting.clear()
            self._gen_queue.clear()
            self._gen_active.clear()
            self._gen_starting.clear()
            # A canceled worker may still be unwinding its old semaphore.
            self._coze_slots = threading.Semaphore(self._gen_limit)
        message = f"已停止本地任务 {stopped} 个，其中排队 {queued} 个。" if stopped else "当前没有可停止的扣子任务。"
        if unconfirmed:
            message += f"有 {unconfirmed} 个任务无法确认远端已停止，扣子仍可能运行和计费，请先核对运行记录。"
        return dict(stopped=stopped, queued=queued, unconfirmed=unconfirmed, message=message)

    @contextmanager
    def _chart_workflow(self, batch):
        """Only the Coze repair step of a preflight or manual return is cancellable."""
        key = object()
        with self._gen_lock:
            if batch is not self._batch:
                raise Stopped()
            self._chart_jobs.add(key)
        try:
            with stop_context(batch):
                check_stop()
                yield
                check_stop()
        finally:
            with self._gen_lock:
                self._chart_jobs.discard(key)

    def _queue_snapshot(self):
        with self._gen_lock:
            positions = {row["id"]: index for index, (row, _job) in enumerate(self._gen_queue, 1)}
            starting = set(self._gen_starting)
        return positions, starting

    def _apply_queue_state(self, items):
        positions, starting = self._queue_snapshot()
        for item in items:
            if item["job_status"] != "running":
                item["run_state"] = None
                item["queue_position"] = None
                continue
            uid = item["id"]
            if uid in positions:
                item["run_state"] = "queued"
                item["queue_position"] = positions[uid]
            elif uid in starting:
                item["run_state"] = "generating"
                item["queue_position"] = None
            elif item.get("phase") == "queued":
                item["run_state"] = "queued"
                item["queue_position"] = None
            else:
                item["run_state"] = "generating"
                item["queue_position"] = None
        return items

    def _submit_work(self, row, job):
        uid = row["id"]
        if row["manual_receipt"] or (row["action"] == "check" and not row["execute_id"] and not row["raw_json"]):
            # A manual receipt / read-only verification cannot trigger a workflow.
            self.pool.submit(self._work, row, job)
            return
        row["_batch"] = self._batch
        self._coze_jobs.add(job)
        if _needs_generation_slot(row):
            # Freeze the policy at enqueue time so a later edit cannot change a queued job.
            state = self.image_settings()
            row["_image_settings"] = state["settings"]
            row["_smart_images"] = self._use_smart_images(state)
            start_now = False
            with self._gen_lock:
                if len(self._gen_active) < self._gen_limit:
                    self._gen_active.add(uid)
                    self._gen_starting.add(uid)
                    start_now = True
                else:
                    row["_waited_in_queue"] = True
                    self._gen_queue.append((row, job))
            if start_now:
                try:
                    self.pool.submit(self._run_generation, row, job)
                except RuntimeError:
                    with self._gen_lock:
                        self._gen_active.discard(uid)
                        self._gen_starting.discard(uid)
        else:
            with self._gen_lock:
                self._gen_starting.add(uid)
            try:
                self.pool.submit(self._run_direct, row, job)
            except RuntimeError:
                with self._gen_lock:
                    self._gen_starting.discard(uid)

    def _run_generation(self, row, job):
        self._run_worker(row, job, generation=True)

    def _run_direct(self, row, job):
        self._run_worker(row, job, generation=False)

    def _run_worker(self, row, job, *, generation):
        batch = row["_batch"]
        try:
            with stop_context(batch):
                check_stop()
                self._work(row, job)
        except Stopped:
            pass  # stop_all already revoked the job and recorded the correct recovery action.
        finally:
            with self._gen_lock:
                self._coze_jobs.discard(job)
                if batch is self._batch:
                    if generation:
                        self._finish_generation(row["id"])
                    else:
                        self._gen_starting.discard(row["id"])

    def _finish_generation(self, uid):
        with self._gen_lock:
            self._gen_active.discard(uid)
            self._gen_starting.discard(uid)
            if self._gen_queue and len(self._gen_active) < self._gen_limit:
                row, job = self._gen_queue.popleft()
                next_uid = row["id"]
                self._gen_active.add(next_uid)
                self._gen_starting.add(next_uid)
                try:
                    self.pool.submit(self._run_generation, row, job)
                except RuntimeError:
                    self._gen_active.discard(next_uid)
                    self._gen_starting.discard(next_uid)

    @contextmanager
    def _coze_slot(self, on_cooldown=None, on_wait=None):
        slots = self._coze_slots
        check_stop()
        acquired = slots.acquire(blocking=False)
        if not acquired:
            if on_wait is not None:
                on_wait()
            while not slots.acquire(timeout=0.1):
                check_stop()
        try:
            check_stop()
            cooldown = _coze_cooldown_seconds(self.workflow)
            if cooldown > 0:
                with self._coze_cooldown_lock:
                    last = self._last_coze_finished
                wait = (last + cooldown - time.monotonic()) if last > 0 else 0.0
                if wait > 0:
                    if on_cooldown is not None:
                        on_cooldown()
                    interruptible_sleep(wait)
            check_stop()
            try:
                yield
                check_stop()
            finally:
                with self._coze_cooldown_lock:
                    self._last_coze_finished = time.monotonic()
        finally:
            slots.release()

    def sync(self, initial=False):
        with self.sync_lock:
            if initial and self.sync_started:
                return
            if self.mode == "live" and not getattr(self.catalog, "configured", True):
                if initial:
                    return
                raise RequestError("请先在左侧配置并选择妙手账号（AppKey 与 AppSecret）。", 409)
            if self.syncing:
                raise RequestError("正在刷新商品，请稍后再试。", 409)
            self.syncing = self.sync_started = True
            self.sync_error = ""
            catalog, scope = self.catalog, self.scope
            self.pool.submit(self._sync, catalog, scope)

    def _sync(self, catalog=None, scope=None):
        catalog = self.catalog if catalog is None else catalog
        scope = self.scope if scope is None else scope
        rows = None
        error = ""
        try:
            products = catalog.list_products()
            self.store.synchronize(scope, products)
            rows = products
        except MiaoshouError as exc:
            error = str(exc)
        except Exception as exc:
            logging.error("Catalog synchronization failed (%s)", type(exc).__name__)
            error = "读取商品列表失败，请检查服务端配置并刷新"
        finally:
            with self.sync_lock:
                self.syncing = False
                if scope == self.scope:
                    self.sync_error = error
                    if rows is not None and self._editor_targets:
                        listed = {(item["shop_id"], item["draft_id"]) for item in rows}
                        self._editor_targets = {key: target for key, target in self._editor_targets.items()
                                                if key in listed}

    def _require_live_accounts(self):
        if self.mode != "live" or self.accounts is None:
            raise RequestError("当前模式不支持管理妙手账号。", 409)

    def _switch_busy_reason_locked(self):
        if self.syncing:
            return "正在同步当前账号商品，请稍后再切换。"
        if (self._coze_jobs or self._chart_jobs or self._preflighting
                or self._gen_queue or self._gen_active or self._gen_starting):
            return "当前账号有进行中的生成、预检或图片任务，请等待完成或先点击「全部停止」后再切换。"
        counts = self.store.active_work_counts(self.scope)
        if counts["running_writebacks"] > 0:
            return "当前账号有商品正在回传妙手，请等待回传完成后再切换。"
        if counts["running_preflights"] > 0:
            return "当前账号有商品正在回传预检，请等待预检完成后再切换。"
        if counts["running_products"] > 0:
            return "当前账号仍有进行中的任务，请等待完成或先点击「全部停止」后再切换。"
        return ""

    def _apply_account_locked(self, account):
        factory = self._catalog_factory or Miaoshou
        if account is None:
            new_catalog = factory(app_key="", app_secret="", sub_account_id="")
        else:
            new_catalog = factory(
                app_key=account["app_key"],
                app_secret=account["app_secret"],
                sub_account_id=account["sub_account_id"],
            )
        new_scope = new_catalog.scope()
        self.catalog = new_catalog
        self.scope = new_scope
        self._guide_names = {}
        self._editor_targets = {}
        self.sync_error = ""
        configured = getattr(new_catalog, "configured", True)
        self.sync_started = (not configured) or self.store.has_synced(new_scope)
        self.store.recover(new_scope)
        return configured and not self.sync_started

    def miaoshou_accounts_state(self):
        if self.mode != "live" or self.accounts is None:
            return None
        active_id, items = self.accounts.list_public()
        summaries = self.store.scope_summaries([item["scope"] for item in items])
        default_stats = {"total": 0, "completed": 0, "running": 0, "pending": 0,
                         "archived_generated": 0, "synced_at": None, "shops": []}
        enriched = [{**item, "stats": summaries.get(item["scope"], default_stats)} for item in items]
        with self.sync_lock:
            with self._gen_lock:
                busy_reason = self._switch_busy_reason_locked()
                configured = bool(getattr(self.catalog, "configured", False))
                current_scope = self.scope
        return {
            "active_id": active_id,
            "configured": configured,
            "scope": current_scope,
            "can_switch": not busy_reason,
            "busy_reason": busy_reason,
            "accounts": enriched,
        }

    def create_miaoshou_account(self, body):
        self._require_live_accounts()
        if not isinstance(body, dict) or set(body) - {"name", "app_key", "app_secret", "sub_account_id", "activate"}:
            raise RequestError("妙手账号配置参数有误。")
        activate = body.get("activate", True)
        if not isinstance(activate, bool):
            raise RequestError("activate 参数应为布尔值。")
        should_sync = False
        with self._account_lock:
            will_activate = activate or self.accounts.active_account() is None
            if will_activate:
                with self.sync_lock:
                    with self._gen_lock:
                        busy = self._switch_busy_reason_locked()
                        if busy:
                            raise RequestError(busy, 409)
                        try:
                            account = self.accounts.create(
                                name=body.get("name"),
                                app_key=body.get("app_key"),
                                app_secret=body.get("app_secret"),
                                sub_account_id=body.get("sub_account_id", ""),
                                activate=True,
                            )
                        except ValueError as exc:
                            raise RequestError(str(exc), 400) from exc
                        except LookupError as exc:
                            raise RequestError(str(exc), 409) from exc
                        except OSError as exc:
                            raise RequestError(str(exc), 500) from exc
                        should_sync = self._apply_account_locked(account)
            else:
                try:
                    self.accounts.create(
                        name=body.get("name"),
                        app_key=body.get("app_key"),
                        app_secret=body.get("app_secret"),
                        sub_account_id=body.get("sub_account_id", ""),
                        activate=False,
                    )
                except ValueError as exc:
                    raise RequestError(str(exc), 400) from exc
                except LookupError as exc:
                    raise RequestError(str(exc), 409) from exc
                except OSError as exc:
                    raise RequestError(str(exc), 500) from exc
        if should_sync:
            self.sync(initial=True)
        return self.miaoshou_accounts_state()

    def update_miaoshou_account(self, account_id, body):
        self._require_live_accounts()
        if not isinstance(body, dict) or set(body) - {"name", "app_key", "app_secret", "sub_account_id", "activate"}:
            raise RequestError("妙手账号配置参数有误。")
        activate = body.get("activate", False)
        if not isinstance(activate, bool):
            raise RequestError("activate 参数应为布尔值。")
        should_sync = False
        with self._account_lock:
            existing = self.accounts.get_secret_account(account_id)
            if existing is None:
                raise RequestError("未找到该妙手账号配置。", 404)
            active = self.accounts.active_account()
            is_active = active is not None and active["id"] == account_id
            next_key = (body.get("app_key") or "").strip() if isinstance(body.get("app_key"), str) else ""
            next_secret = (body.get("app_secret") or "").strip() if isinstance(body.get("app_secret"), str) else ""
            sub_changed = "sub_account_id" in body and str(body.get("sub_account_id") or "").strip() != existing["sub_account_id"]
            creds_changed = (
                (bool(next_key) and next_key != existing["app_key"])
                or (bool(next_secret) and next_secret != existing["app_secret"])
                or sub_changed
            )
            affects_live = (is_active and creds_changed) or (activate and not is_active)
            if affects_live:
                with self.sync_lock:
                    with self._gen_lock:
                        busy = self._switch_busy_reason_locked()
                        if busy:
                            raise RequestError(busy, 409)
                        try:
                            updated = self.accounts.update(
                                account_id,
                                name=body.get("name"),
                                app_key=body.get("app_key"),
                                app_secret=body.get("app_secret"),
                                sub_account_id=body["sub_account_id"] if "sub_account_id" in body else None,
                                activate=activate,
                            )
                        except KeyError as exc:
                            raise RequestError(str(exc), 404) from exc
                        except ValueError as exc:
                            raise RequestError(str(exc), 400) from exc
                        except LookupError as exc:
                            raise RequestError(str(exc), 409) from exc
                        except OSError as exc:
                            raise RequestError(str(exc), 500) from exc
                        should_sync = self._apply_account_locked(updated)
            else:
                try:
                    self.accounts.update(
                        account_id,
                        name=body.get("name"),
                        app_key=body.get("app_key"),
                        app_secret=body.get("app_secret"),
                        sub_account_id=body["sub_account_id"] if "sub_account_id" in body else None,
                        activate=activate,
                    )
                except KeyError as exc:
                    raise RequestError(str(exc), 404) from exc
                except ValueError as exc:
                    raise RequestError(str(exc), 400) from exc
                except LookupError as exc:
                    raise RequestError(str(exc), 409) from exc
                except OSError as exc:
                    raise RequestError(str(exc), 500) from exc
        if should_sync:
            self.sync(initial=True)
        return self.miaoshou_accounts_state()

    def activate_miaoshou_account(self, account_id):
        self._require_live_accounts()
        should_sync = False
        with self._account_lock:
            target = self.accounts.get_secret_account(account_id)
            if target is None:
                raise RequestError("未找到该妙手账号配置。", 404)
            active = self.accounts.active_account()
            target_scope = account_scope(target["app_key"], target["sub_account_id"])
            if active is not None and active["id"] == account_id and self.scope == target_scope:
                return self.miaoshou_accounts_state()
            with self.sync_lock:
                with self._gen_lock:
                    busy = self._switch_busy_reason_locked()
                    if busy:
                        raise RequestError(busy, 409)
                    try:
                        activated = self.accounts.activate(account_id)
                    except KeyError as exc:
                        raise RequestError(str(exc), 404) from exc
                    except OSError as exc:
                        raise RequestError(str(exc), 500) from exc
                    should_sync = self._apply_account_locked(activated)
        if should_sync:
            self.sync(initial=True)
        return self.miaoshou_accounts_state()

    def delete_miaoshou_account(self, account_id):
        self._require_live_accounts()
        should_sync = False
        with self._account_lock:
            target = self.accounts.get_secret_account(account_id)
            if target is None:
                raise RequestError("未找到该妙手账号配置。", 404)
            active = self.accounts.active_account()
            is_active = active is not None and active["id"] == account_id
            if is_active:
                with self.sync_lock:
                    with self._gen_lock:
                        busy = self._switch_busy_reason_locked()
                        if busy:
                            raise RequestError(busy, 409)
                        try:
                            _, next_active = self.accounts.delete(account_id)
                        except KeyError as exc:
                            raise RequestError(str(exc), 404) from exc
                        except OSError as exc:
                            raise RequestError(str(exc), 500) from exc
                        should_sync = self._apply_account_locked(next_active)
            else:
                try:
                    self.accounts.delete(account_id)
                except KeyError as exc:
                    raise RequestError(str(exc), 404) from exc
                except OSError as exc:
                    raise RequestError(str(exc), 500) from exc
        if should_sync:
            self.sync(initial=True)
        return self.miaoshou_accounts_state()

    def test_miaoshou_account(self, body):
        self._require_live_accounts()
        if not isinstance(body, dict) or set(body) - {"account_id", "app_key", "app_secret", "sub_account_id"}:
            raise RequestError("连接测试参数有误。")
        account_id = body.get("account_id")
        existing = None
        if account_id is not None:
            if not isinstance(account_id, str) or not account_id:
                raise RequestError("账号标识无效。")
            existing = self.accounts.get_secret_account(account_id)
            if existing is None:
                raise RequestError("未找到该妙手账号配置。", 404)
        try:
            raw_key = body.get("app_key")
            raw_secret = body.get("app_secret")
            if existing is not None and (raw_key is None or (isinstance(raw_key, str) and not raw_key.strip())):
                app_key = existing["app_key"]
            else:
                app_key = _validate_ascii_token(raw_key, "妙手 AppKey", max_len=256, required=True)
            if existing is not None and (raw_secret is None or (isinstance(raw_secret, str) and not raw_secret.strip())):
                app_secret = existing["app_secret"]
            else:
                app_secret = _validate_ascii_token(raw_secret, "妙手 AppSecret", max_len=512, required=True)
            if "sub_account_id" in body:
                sub_account_id = _validate_ascii_token(body.get("sub_account_id"), "子账号 ID", max_len=100, required=False)
            elif existing is not None:
                sub_account_id = existing["sub_account_id"]
            else:
                sub_account_id = ""
        except ValueError as exc:
            raise RequestError(str(exc), 400) from exc
        factory = self._catalog_factory or Miaoshou
        try:
            client = factory(app_key=app_key, app_secret=app_secret, sub_account_id=sub_account_id)
            probe = client.test_connection()
        except MiaoshouError as exc:
            raise RequestError(str(exc), 502) from exc
        total = probe.get("total") if isinstance(probe, dict) else None
        message = (f"连接成功，采集箱当前共有 {total} 件未发布草稿。"
                   if isinstance(total, int) else "连接成功，妙手接口鉴权正常。")
        return {"ok": True, "total": total, "message": message}

    def _template_available(self, cid):
        # A template found for this category also resolves prompts for other drafts.
        with self.sync_lock:
            self._editor_targets = {key: target for key, target in self._editor_targets.items()
                                    if target[0] != str(cid)}

    def open_editor(self, body):
        if not isinstance(body, dict) or set(body) != {"cid"} or not isinstance(body["cid"], str):
            raise RequestError("请选择要创建尺码模板的类目。")
        with self.sync_lock:
            # A later draft may have resolved the path after a failed tree lookup.
            # An empty path allows manual selection. None means no confirmed gap.
            paths = (path for cid, path in self._editor_targets.values() if cid == body["cid"])
            path = max(paths, key=bool, default=None)
            if self.mode != "live" or self.syncing or path is None:
                raise RequestError("请先在商品上重新执行，确认该类目需要创建尺码模板。", 409)
        if not self._editor_lock.acquire(blocking=False):
            raise RequestError("正在打开妙手，请稍后再试。", 409)
        try:
            return open_template_editor(path)
        except OSError:
            raise RequestError("无法自动打开妙手创建窗口，请手动前往尺码表模板页。", 502,
                               code="template_editor_unavailable") from None
        finally:
            self._editor_lock.release()

    def guide_settings(self):
        shops, categories = self.store.guide_catalog(self.scope)
        # Only consult the tree when opening settings, never on product list polls.
        # Source/AI labels may name a different category from the shop's actual cid.
        if self.mode == "live" and not self._guide_names and getattr(self.catalog, "category_tree", None):
            try:
                tree = self.catalog.category_tree()
            except MiaoshouError:
                tree = {}
            stack = [tree]
            names = {}
            while stack:
                nodes = stack.pop()
                if not isinstance(nodes, dict):
                    continue
                for node in nodes.values():
                    if isinstance(node, dict):
                        label = node.get("nameChinese") or node.get("name")
                        if node.get("cid") and isinstance(label, str):
                            names[str(node["cid"])] = label
                        stack.append(node.get("children"))
            self._guide_names = names
        rows = []
        for shop, cid, label, config in categories:
            info = guide_info(shop, cid, config, {}, shop_name=shops[shop],
                              category=self._guide_names.get(cid) or label)
            rows.append({k: v for k, v in info.items()
                         if k not in ("draft_name", "draft_url", "source", "file_name", "missing")})
        return dict(shops=[dict(shop_id=k, shop_name=v) for k, v in shops.items()], categories=rows)

    def configure_guide(self, body):
        try:
            shop, cid, setting = validate_setting(body)
            self.store.save_guide(self.scope, shop, cid, setting)
        except ValueError as exc:
            raise RequestError(str(exc)) from exc
        return self.guide_settings()

    def image_settings(self):
        check = getattr(self.workflow, "image_config_error", None)
        problem = check() if check else "本地演示模式未连接扣子图片工作流。"
        if not problem and self.image_provider is not None:
            problem = self.image_provider.ready_error()
        if not problem and self.mode == "live" and (self.image_vision is None or not self.image_vision.ready):
            problem = "请先配置多模态视觉审核模型（REPAIR_AI），用于原图初筛与去字终检。"
        if not problem:
            try:
                from PIL import Image
                Image.Resampling.LANCZOS
            except (ImportError, AttributeError):
                problem = "图片处理依赖 Pillow，请在工作台环境安装 requirements.txt 后重启。"
        return dict(settings=validate_settings(self.store.image_settings(self.scope)),
                    ready=not problem, reason=problem)

    def _use_smart_images(self, state=None):
        """Always run the automated Chinese-removal pipeline on live Coze workflows or whenever ready."""
        if type(self.workflow) is Coze:
            return True
        if state is None:
            state = self.image_settings()
        return bool(state["ready"])

    def configure_images(self, body):
        state = self.image_settings()
        try:
            settings = validate_settings({**state["settings"], **body} if isinstance(body, dict) else body)
        except ValueError as exc:
            raise RequestError(str(exc)) from exc
        self.store.save_image_settings(self.scope, settings)
        return {**state, "settings": settings}

    def change_images(self, uid, body):
        try:
            action = image_action(body)
        except ValueError as exc:
            raise RequestError(str(exc)) from exc
        state = self.image_settings()
        if not state["ready"]:
            raise RequestError(state["reason"] or "请先配置图片处理工作流与视觉模型。", 409)
        job = uuid4().hex
        try:
            with self._gen_lock:
                row = self.store.claim_image_action(uid, self.scope, body["generation_id"], job)
                batch = self._batch if action["action"] not in ("select", "adopt") else None
                if batch:
                    self._coze_jobs.add(job)
        except ValueError as exc:
            raise RequestError(str(exc), 409) from exc
        try:
            with stop_context(batch):
                check_stop()
                return self._process_image_action(uid, state, action, row, job)
        except Stopped:
            raise RequestError("已停止图片处理，原有图片已保留。", 409) from None
        finally:
            with self._gen_lock:
                self._coze_jobs.discard(job)

    def _process_image_action(self, uid, state, action, row, job):
        committed = False
        try:
            raw = json.loads(row["generated_raw"])
            before = json.loads(row["generated_before"] or "{}")
            if not matches_product(raw, before, row["shop_id"], row["draft_id"]):
                raise RequestError("当前生成结果与商品不符，请刷新后重新生成。", 409)
            if action["action"] != "process" and not isinstance(raw.get("image_plan"), dict):
                raise RequestError("请先处理这件商品的图片。", 409)
            updated = process_images(
                raw, before, state["settings"], self.image_provider,
                vision=self.image_vision, action=action,
            )
            check_stop()
            committed = self.store.finish_image_action(row, job, updated)
            if not committed:
                raise RequestError("图片已更新，请刷新后重试。", 409)
        except ValueError as exc:
            raise RequestError(str(exc)) from exc
        except (CozeError, ImageProviderError, ImageVisionError) as exc:
            raise RequestError(str(exc), 502) from exc
        finally:
            if not committed:
                self.store.finish_image_action(row, job)
        if self.repair_pool is not None:
            self._auto_preflight(uid, job)
        return self.detail(uid)

    def _auto_preflight(self, uid, generation):
        # Scheduling problems must never turn a committed proposal into a paid retry.
        try:
            self.preflight(uid, {"generation_id": generation})
        except RequestError as exc:
            logging.info("Automatic preflight skipped (%s)", exc.status)
        except Exception as exc:
            logging.error("Automatic preflight could not start (%s)", type(exc).__name__)

    def listing(self):
        self._recover_failed_checks()
        self.sync(initial=True)
        with self.sync_lock:
            items, when = self.store.listing(self.scope)
            result = dict(items=items, synced_at=when, syncing=self.syncing,
                          sync_error=self.sync_error, mode=self.mode, coze_ready=self.workflow.ready)
        if self.repair_pool is None:
            for item in result["items"]:
                item.update(preflight_status="", preflight_id=None)
        self._apply_queue_state(result["items"])
        with self._gen_lock:
            result["coze_active"] = len(self._coze_jobs) + len(self._preflighting) + len(self._chart_jobs)
        result["image_settings"] = self.image_settings()
        miaoshou = self.miaoshou_accounts_state()
        if miaoshou is not None:
            result["miaoshou"] = miaoshou
        return result

    def detail(self, uid):
        self._recover_failed_checks()
        row = self.store.get(uid, self.scope)
        job_view = json.loads(row["view_json"] or "null")
        raw = json.loads(row["generated_raw"] or "null")
        result = job_view
        before = json.loads(row["generated_before"] or "{}")
        report = row.get("preflight") if self.repair_pool else None
        if raw is not None:
            saved_rules = {}
            if row.get("input_json") and row.get("raw_json") == row.get("generated_raw"):
                saved_rules = (json.loads(row["input_json"]) or {}).get("rules") or {}
            saved_sale_plan = json.loads(row.get("sale_size_plan_json") or "null") or saved_rules.get("saleSizeAutofill")
            preview_before = (apply_autofilled_size_to_draft(before, saved_sale_plan)
                              if isinstance(saved_sale_plan, dict) and saved_sale_plan.get("status") == "split" else before)
            preview = {**raw, "size_chart": report["repaired_chart"]} if report and report.get("repaired_chart") else raw
            result = preview_result(preview, preview_before,
                                    json.loads(row["generated_verification"] or "null"),
                                    row["shop_id"], row["draft_id"])
            if row["attribute_review_json"] is not None:
                result["attribute_review"] = json.loads(row["attribute_review_json"])
            if matches_product(raw, preview_before, row["shop_id"], row["draft_id"]):
                result["sku_submission"] = _sku_submission_preview(
                    raw, preview_before, json.loads(row["price_bases_json"] or "{}"), report)
            chart_view = result.get("size_chart")
            if (isinstance(chart_view, dict) and chart_view.get("template_required") is None
                    and "requiredSizeTemplate" in saved_rules):
                chart_view["template_required"] = saved_rules["requiredSizeTemplate"]
            autofill_notice = public_autofill_notice(saved_sale_plan, raw, before)
            if autofill_notice:
                result["sale_size_autofill"] = autofill_notice
        detail = {**self.store.public(row), "result": result, "raw_result": raw,
                  "generation_id": row["generation_id"], "writeback": row["writeback"],
                  "preflight_available": self.repair_pool is not None, "preflight": public_preflight(report)}
        if before.get("cid") and self.mode == "live":
            shop, cid = row["shop_id"], str(before["cid"])
            config = self.store.guide_binding(self.scope, shop, cid)
            snapshot = (report or {}).get("guide_snapshot") or before
            detail["guide"] = guide_info(shop, cid, config, snapshot, shop_name=row["shop_name"],
                                         category=self._guide_names.get(cid) or before.get("categoryName")
                                         or before.get("category") or "")
        if self.repair_pool is None:
            detail.update(preflight_status="", preflight_id=None)
        options = self._recovery_options(row, job_view)
        if options:
            detail["recovery_options"] = options
        self._apply_queue_state([detail])
        return detail

    def preflight(self, uid, body):
        self._recover_failed_checks()
        if self.repair_pool is None:
            raise RequestError("当前未启用回传预检。", 409)
        if (not isinstance(body, dict) or set(body) - {"generation_id", "approved_attribute_pids"}
                or not isinstance(body.get("generation_id"), str) or not body["generation_id"]):
            raise RequestError("请从当前商品的生成结果发起预检。")
        current = self.store.get(uid, self.scope)
        if current["generation_id"] != body["generation_id"]:
            raise RequestError("生成结果已更新，请刷新后重新预检。", 409)
        approvals = _approved_attributes(current, body)
        try:
            attempt, row = self.store.claim_preflight(uid, self.scope, body["generation_id"],
                                                      approved_attribute_pids=approvals)
        except ValueError as exc:
            raise RequestError(str(exc), 409) from exc
        try:
            # A partial recheck can reuse confirmed images only within this same generation.
            previous = current.get("preflight") or {}
            confirmed = previous.get("patches", []) if previous.get("status") == "review" else []
            row["_batch"] = current_token() or self._batch
            self.repair_pool.submit(self._inspect_return, row, attempt, confirmed)
        except RuntimeError as exc:
            self._finish_preflight(uid, row["generation_id"], attempt, dict(
                status="failed", message="预检任务未启动，请重新检查。", issues=[], patches=[], rounds=0))
            raise RequestError("预检任务未启动，请重新检查。", 503) from exc
        return {"preflight": public_preflight(row["preflight"])}

    def _return_inputs(self, row, before):
        result = json.loads(row["generated_raw"])
        # Only locally reviewed attributes may influence the outgoing draft.
        result.pop("attribute_review", None)
        if row["attribute_review_json"] is not None:
            result["attribute_review"] = json.loads(row["attribute_review_json"])
        if row["template_choice_json"] is not None:
            options = {"template_choice": json.loads(row["template_choice_json"])}
        else:
            options = self._template_options(row["shop_id"], before)
        if row["price_bases_json"]:
            options["price_bases"] = json.loads(row["price_bases_json"])
        if self.mode == "live" and before.get("cid"):
            options["guide_config"] = self.store.guide_binding(self.scope, row["shop_id"], str(before["cid"]))
        saved_sale_plan = json.loads(row.get("sale_size_plan_json") or "null")
        if isinstance(saved_sale_plan, dict) and saved_sale_plan.get("status") == "split":
            options["saved_sale_plan"] = saved_sale_plan
            if saved_sale_plan.get("choice") is not None:
                options["sale_size_choice"] = saved_sale_plan["choice"]
        return result, options

    def _recover_failed_checks(self):
        # If even the failure receipt could not be written (disk full, prolonged
        # lock), retry on the next poll. This also covers failures before start.
        with self._unfinished_lock:
            pending = self._unfinished_checks
            self._unfinished_checks = set()
        for key in pending:
            try:
                self.store.finish_preflight(*key, dict(status="failed", message="预检中断，请重新检查。",
                                                       issues=[], patches=[], rounds=0))
            except Exception:
                with self._unfinished_lock:
                    self._unfinished_checks.add(key)

    def _finish_preflight(self, uid, generation, attempt, report):
        # Use the same compare-and-set on every retry. A superseded worker can
        # never mark the new report as failed, even if the first commit was ambiguous.
        try:
            self.store.finish_preflight(uid, generation, attempt, report)
            return
        except Exception as exc:
            logging.error("Could not persist preflight report (%s)", type(exc).__name__)
        failure = dict(status="failed", message="预检报告保存失败，请重新检查。", issues=[], patches=[], rounds=0)
        for delay in (0, 0.25, 1):
            if delay:
                time.sleep(delay)
            try:
                self.store.finish_preflight(uid, generation, attempt, failure)
                return
            except Exception as exc:
                logging.error("Could not mark preflight as failed (%s)", type(exc).__name__)
        with self._unfinished_lock:
            self._unfinished_checks.add((uid, generation, attempt))

    def _inspect_return(self, row, attempt, confirmed=()):
        uid, generation = row["id"], row["generation_id"]
        try:
            if not self.store.start_preflight(uid, generation, attempt):
                return
            before = json.loads(row["generated_before"])
            result, options = self._return_inputs(row, before)
            options["approved_attribute_pids"] = row["preflight"]["approved_attribute_pids"]
            repaired_chart = None

            def dry_run(**kwargs):
                nonlocal repaired_chart
                try:
                    return self.catalog.dry_run_return(row["shop_id"], row["draft_id"], before, result,
                                                       **options, **kwargs)
                except SizeChartRepairNeeded as gap:
                    # Legacy generations used to reach this repair only on manual save.
                    # Resolve it during preflight so the user sees the actual candidate.
                    if repaired_chart is not None:
                        raise
                    with self._chart_workflow(row["_batch"]):
                        repaired, problem = self._complete_chart(result, gap.draft, gap.rules)
                    if problem:
                        raise MiaoshouError(problem) from gap
                    repaired_chart = repaired["size_chart"]
                    result["size_chart"] = repaired_chart
                    return self.catalog.dry_run_return(row["shop_id"], row["draft_id"], before, result,
                                                       **options, **kwargs)

            saved_sale_plan = options.get("saved_sale_plan")
            evidence_before = (apply_autofilled_size_to_draft(before, saved_sale_plan)
                               if isinstance(saved_sale_plan, dict) and saved_sale_plan.get("status") == "split" else before)
            report = simulate(dry_run, self.repair_agent, result, previous=confirmed,
                              package_evidence=_package_evidence(row, evidence_before, result))
            if repaired_chart and report["status"] == "passed":
                report["repaired_chart"] = repaired_chart
        except Stopped:
            report = dict(status="review", message="扣子尺码表补齐已停止，请重新检查。", issues=[], patches=[], rounds=0)
        except Exception as exc:
            logging.error("Writeback preflight failed (%s)", type(exc).__name__)
            report = dict(status="failed", message="回传预检未完成，请重新检查。", issues=[], patches=[], rounds=0)
        self._finish_preflight(uid, generation, attempt, report)

    def writeback(self, uid, body):
        batch = self._batch
        if not isinstance(body, dict) or set(body) - {"generation_id", "approved_attribute_pids", "preflight_id"}:
            raise RequestError("回传参数有误，请从当前商品的生成结果提交。")
        generation = body.get("generation_id")
        if not isinstance(generation, str) or not generation:
            raise RequestError("请刷新生成结果后再回传。", 409)
        row = self.store.get(uid, self.scope)
        if generation != row["generation_id"]:
            raise RequestError("生成结果已更新，请重新查看后回传。", 409)
        approvals = _approved_attributes(row, body)
        preflight_id = body.get("preflight_id")
        if preflight_id is not None and not isinstance(preflight_id, str):
            raise RequestError("预检版本无效，请刷新后再回传。", 409)
        if self.repair_pool is None and preflight_id is not None:
            raise RequestError("回传预检已关闭，请刷新并核对最新商品资料后再回传。", 409)
        try:
            attempt, row = self.store.claim_writeback(
                uid, self.scope, generation_id=generation, approved_attribute_pids=approvals,
                preflight_id=preflight_id, require_preflight=self.repair_pool is not None)
        except ValueError as exc:
            raise RequestError(str(exc), 409) from exc
        if not attempt:
            receipt = row["writeback"]
            if receipt["status"] == "success":
                return {"writeback": receipt}
            raise RequestError(receipt["message"], 409, receipt)
        before = json.loads(row["generated_before"] or "{}")
        status = "success"
        invalidate_preflight = False
        applied_prices = None
        saved_template = None
        template_receipt = {}
        try:
            result, options = self._return_inputs(row, before)
            if self.mode == "live":
                options["template_receipt"] = template_receipt
            if self.repair_pool:
                report = row["preflight"]
                options["repair_patches"] = report["patches"]
                if report.get("repaired_chart"):
                    result["size_chart"] = report["repaired_chart"]

            def submit(proposal):
                return self.catalog.return_generated(row["shop_id"], row["draft_id"], before, proposal,
                                                     approved_attribute_pids=approvals, **options)

            try:
                message = submit(result)
            except SizeChartRepairNeeded as gap:
                if self.repair_pool:
                    raise ReturnValidationError("尺码表要求已变化，请重新预检后回传。") from gap
                # Preserve the manual repair path when the preflight agent is disabled.
                with self._chart_workflow(batch):
                    result, problem = self._complete_chart(result, gap.draft, gap.rules)
                if problem:
                    raise MiaoshouError(problem) from gap
                self.store.record_repaired_chart(uid, generation, attempt, result["size_chart"])
                message = submit(result)  # Fetch current rules and template again before saving.
            applied_prices = applied_price_record(before, result, sku_key_map=template_receipt.get("skuKeyMap"))
            chart = template_receipt.get("sizeChartTemplate") or {}
            if chart.get("status") == "selected" and template_receipt.get("cid"):
                saved_template = (template_receipt["cid"], str(chart["sizeTemplateId"]), chart["sizeTemplateSource"])
        except Stopped:
            status, message = "failed", "扣子尺码表补齐已停止，未提交妙手保存。"
        except (ReturnValidationError, MiaoshouMissingTemplate) as exc:
            invalidate_preflight = self.repair_pool is not None
            status, message = "failed", str(exc)
        except MiaoshouWriteUncertain as exc:
            status, message = "unknown", str(exc)
        except MiaoshouError as exc:
            status, message = "failed", str(exc)
        except Exception as exc:
            logging.error("Manual draft submission raised %s", type(exc).__name__)
            status, message = "unknown", "未能确认妙手回传结果，请先核对妙手草稿。"
        receipt = self.store.finish_writeback(uid, attempt, status, message, applied_prices=applied_prices,
                                              saved_template=saved_template, invalidate_preflight=invalidate_preflight)
        if saved_template:
            self._template_available(saved_template[0])
        if status != "success":
            raise RequestError(message, 502, receipt)
        return {"writeback": receipt}

    def _template_options(self, shop, draft):
        if self.mode == "live" and draft.get("cid"):
            preferred = self.store.preferred_size_template(self.scope, shop, str(draft["cid"]))
            if preferred:
                return {"preferred_template": preferred}
        return {}

    @contextmanager
    def _before_generation(self, row, choice, sale_size_choice=None):
        """Validate live template data before claiming a job or changing a prior result."""
        if self.mode != "live":
            if choice or sale_size_choice:
                raise RequestError("演示模式不支持选用妙手模板或尺码拆分。")
            yield None
            return
        uid, shop, draft = row["id"], row["shop_id"], row["draft_id"]
        if not row["listed"] or row["write_in_progress"]:
            raise RequestError("商品已移出采集箱或正在回传，请刷新后再试。", 409)
        with self._gen_lock:
            if uid in self._preflighting:
                raise RequestError("该商品正在检查尺码模板，请稍候。", 409)
            self._preflighting.add(uid)
            batch = self._batch
            row["_admission"] = batch
        try:
            with self.sync_lock:
                self._editor_targets.pop((shop, draft), None)
            try:
                before = self.catalog.detail(shop, draft)
                if batch.cancelled:
                    raise RequestError("本次生成已停止，未提交扣子。", 409)
                rules = self.catalog.generation_rules(shop, before, template_choice=choice,
                                                      sale_size_choice=sale_size_choice,
                                                      **self._template_options(shop, before))
            except ValueError as exc:
                raise RequestError(str(exc), 400) from exc
            except MiaoshouError as exc:
                raise RequestError(str(exc), 502) from exc
            if batch.cancelled:
                raise RequestError("本次生成已停止，未提交扣子。", 409)
            cid = str(before["cid"])
            sale_plan = rules.get("saleSizeAutofill") or {}
            if sale_plan.get("status") == "blocked":
                path = category_path(self.catalog, cid)
                name = path[-1] if path else before.get("categoryName") or before.get("category") or before.get("category_name")
                reason = str(sale_plan.get("reason") or "草稿缺少必填销售规格，请先在妙手补选后再执行。")
                detail = dict(
                    cid=cid,
                    category_name=name if isinstance(name, str) else "",
                    category_path=" > ".join(path or ()),
                    reason=reason,
                    axis_name=str(sale_plan.get("axis_name") or "尺码"),
                    kind=str(sale_plan.get("kind") or "other"),
                )
                for key in ("embedded_sizes", "existing_variants", "allowed_options",
                            "can_configure", "choose_max", "color_axis_name",
                            "editable_color", "allowed_size_options", "sku_rows"):
                    if key in sale_plan and sale_plan[key] is not None:
                        detail[key] = sale_plan[key]
                raise RequestError(reason, 409, code="sale_size_blocked", template=detail)
            template = rules.get("sizeChartTemplate") or {}
            has_chart = populated_native_chart(before.get("sizeCharts"))
            required = rules.get("requiredSizeTemplate") is True and not has_chart
            missing = required and template.get("catalogEmpty") is True
            incompatible = (
                not has_chart
                and template.get("incompatible") is True
                and (rules.get("requiredSizeTemplate") is True or rules.get("requiredSizeChart") is True)
            )
            needs_template = missing or incompatible
            if template.get("status") == "selected" or template.get("choices"):
                self._template_available(cid)
            if (required or incompatible or choice) and template.get("status") != "selected":
                path = category_path(self.catalog, cid) if needs_template else ()
                name = path[-1] if path else before.get("categoryName") or before.get("category") or before.get("category_name")
                info = dict(cid=cid, category_name=name if isinstance(name, str) else "",
                            category_path=" > ".join(path or ()))
                if needs_template:
                    with self.sync_lock:
                        # A concurrent sync can remove the draft while the live check is in flight.
                        if self.store.get(uid, self.scope)["listed"]:
                            self._editor_targets[shop, draft] = (cid, info["category_path"])
                    if missing:
                        raise RequestError("该类目缺少必填尺码表模板，尚未开始生成。", 409,
                                           code="size_template_missing", template=info)
                    reason = str(template.get("reason") or "")
                    detail = dict(info, reason=reason)
                    if template.get("recommendedColumns"):
                        detail["recommended_columns"] = template["recommendedColumns"]
                    if template.get("compatibleColumns"):
                        detail["compatible_columns"] = template["compatibleColumns"]
                    if template.get("incompatibleColumns"):
                        detail["incompatible_columns"] = template["incompatibleColumns"]
                    if template.get("existingTemplates"):
                        detail["existing_templates"] = template["existingTemplates"]
                    raise RequestError("当前没有兼容的尺码模板，尚未开始生成。" + reason, 409,
                                       code="size_template_incompatible",
                                       template=detail)
                if template.get("choices"):
                    raise RequestError("该类目有多个可用模板，请选择本次使用的尺码模板。", 409,
                                       code="size_template_choice", template=dict(info, choices=template["choices"]))
                raise RequestError("未能确认尺码模板，尚未开始生成。" + str(template.get("reason") or "请核对类目规则。"), 409)
            yield before, rules
        finally:
            with self._gen_lock:
                if batch is self._batch:
                    self._preflighting.discard(uid)

    def _complete_chart(self, result, before, rules):
        problem = required_chart_error(result, before, rules)
        if not problem:
            return result, ""
        candidate = result
        plan = (rules or {}).get("saleSizeAutofill") or {}
        if plan.get("status") == "autofill" and isinstance(result, dict):
            # A legacy generation predating one-size autofill may hold purely estimated multi-size
            # preview rows (e.g. XS~XL) with no reported measurements. Drop only those stale
            # estimated rows so Temu_Size_Chart_Repair can build the single autofilled size row.
            chart = result.get("size_chart") or {}
            option_name = str((plan.get("option") or {}).get("name") or "").strip().casefold()
            existing_rows = (chart.get("size_rows") or []) if isinstance(chart, dict) else []
            has_matching_row = any(
                isinstance(r, dict) and str(r.get("size") or "").strip().casefold() == option_name
                for r in existing_rows
            )
            all_estimated = bool(existing_rows) and all(
                isinstance(r, dict) and all(
                    isinstance(c, dict) and c.get("basis") == "estimated"
                    for c in (r.get("cells") or [])
                )
                for r in existing_rows
            )
            if all_estimated and not has_matching_row and not chart.get("rows"):
                candidate = {**result, "size_chart": {**chart, "size_rows": []}}
        estimator = getattr(self.workflow, "estimate_size_cells", None)
        try:
            if estimator:
                with self._coze_slot():
                    def estimate(context):
                        check_stop()
                        return estimator(context)
                    repaired = repair_required_chart(candidate, before, rules, estimate)
            else:
                repaired = repair_required_chart(candidate, before, rules, None)
        except CozeError as exc:
            return result, f"尺码表自动补齐未完成。{exc}"
        if repaired is not candidate or candidate is not result:
            repaired.setdefault("size_chart_before_repair", result.get("size_chart"))
        return repaired, required_chart_error(repaired, before, rules)

    def original(self, uid):
        row = self.store.get(uid, self.scope)
        try:
            draft = self.catalog.detail(row["shop_id"], row["draft_id"])
        except MiaoshouError as exc:
            raise RequestError(str(exc), 502) from exc
        with self.sync_lock:
            key = (row["shop_id"], row["draft_id"])
            target = self._editor_targets.get(key)
            if target and target[0] != str(draft.get("cid")):
                del self._editor_targets[key]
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
        if resolution == "regenerate":
            if "template_choice" in body:
                expected_keys.add("template_choice")
            if "sale_size_choice" in body:
                expected_keys.add("sale_size_choice")
        if set(body) != expected_keys:
            raise RequestError("核对参数有误")
        row = self.store.get(uid, self.scope)
        view = json.loads(row["view_json"] or "null")
        if resolution not in self._recovery_options(row, view):
            raise RequestError("当前商品状态不支持此操作，请刷新详情", 409)

        if resolution == "regenerate":
            return self._start_regeneration(row, review_view=row["view_json"],
                                            choice=_template_choice(body),
                                            sale_size_choice=_sale_size_choice(body))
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
        if (not isinstance(body, dict) or "last_run_at" not in body
                or set(body) - {"last_run_at", "template_choice", "sale_size_choice"}
                or (body["last_run_at"] is not None and not isinstance(body["last_run_at"], str))):
            raise RequestError("请从商品当前的执行记录重新执行。")
        row = self.store.get(uid, self.scope)
        if body["last_run_at"] != row["last_run_at"] or not self.store.can_rerun(row):
            raise RequestError("商品状态已更新或正在执行，请刷新后再试。", 409)
        return self._start_regeneration(row, choice=_template_choice(body),
                                        sale_size_choice=_sale_size_choice(body))

    def _start_regeneration(self, row, *, review_view=None, choice=None, sale_size_choice=None):
        if not self.workflow.ready:
            raise RequestError("请先配置扣子令牌，再重新执行", 409)
        with self._before_generation(row, choice, sale_size_choice) as prepared:
            return self._resolve_attempt(row, prepared=prepared, error="", execute_id=None, job=uuid4().hex,
                                         status="running", action="run", phase="queued", stage="等候重新生成",
                                         last_run_at=now(timespec="microseconds"), before_json=None,
                                         input_json=None, raw_json=None, manual_receipt=0, view_json=review_view)

    def _resolve_attempt(self, row, *, prepared=None, **fields):
        with self._gen_lock:
            if row.get("_admission", self._batch) is not self._batch:
                raise RequestError("本次生成已停止，未提交扣子。", 409)
            updated = self.store.resolve(row, **fields)
            if updated is None:
                raise RequestError("商品状态已更新，请刷新详情", 409)
            if updated["job"]:
                self._preflighting.discard(row["id"])
                updated["_prepared"] = prepared
                self._submit_work(updated, updated["job"])
        return self.detail(row["id"])

    def run(self, uid, body=None):
        if body is None:
            body = {}
        if not isinstance(body, dict) or set(body) - {"template_choice", "sale_size_choice"}:
            raise RequestError("执行参数有误。")
        choice = _template_choice(body)
        sale_size_choice = _sale_size_choice(body)
        state = self.store.get(uid, self.scope)
        if state["status"] in ("running", "completed") or state["action"] == "review":
            return self.detail(uid)
        if not self.workflow.ready and not state["raw_json"] and (state["action"] != "check" or state["execute_id"]):
            raise RequestError("请先在服务端配置 COZE_API_TOKEN，再执行商品工作流", 409)
        job = uuid4().hex
        if _needs_generation_slot(state) and self.mode == "live":
            with self._before_generation(state, choice, sale_size_choice) as prepared:
                # Compare the original attempt again after the remote reads.
                return self._resolve_attempt(state, prepared=prepared, job=job, status="running", error="",
                                             phase="queued", stage="等候处理", last_run_at=now(timespec="microseconds"))
        if choice or sale_size_choice:
            raise RequestError("该操作不需要选择尺码模板或拆分尺码。", 409)
        with self._gen_lock:
            row = self.store.claim(uid, self.scope, job, expected_action=state["action"])
            if row:
                self._submit_work(row, job)
        return self.detail(uid)

    def _work(self, row, job):
        uid, shop, draft = row["id"], row["shop_id"], row["draft_id"]
        def save(**fields):
            check_stop()
            self.store.update(uid, job, **fields)
            if "phase" in fields and fields["phase"] != "queued":
                with self._gen_lock:
                    check_stop()
                    self._gen_starting.discard(uid)

        def end(action, message, error="", view=None):
            fields = dict(status="completed" if action == "details" else "pending", action=action,
                          stage=message, error=error, job=None, phase="")
            if view is not None:
                fields["view_json"] = encode(view)
            if view is not None and not row["manual_receipt"] and matches_product(raw, before, shop, draft):
                fields["generation_verification"] = view
            save(**fields)
            if (self.repair_pool is not None and view is not None and not row["manual_receipt"]
                    and new_response and matches_product(raw, before, shop, draft)):
                check_stop()
                self._auto_preflight(uid, job)

        raw = json.loads(row["raw_json"] or "null")
        before = json.loads(row["before_json"] or "null")
        payload = json.loads(row["input_json"] or "null")
        image_settings = row.get("_image_settings") or (payload or {}).get("_image_settings") or self.image_settings()["settings"]
        if "_smart_images" in row:
            smart = bool(row["_smart_images"])
        elif isinstance(payload, dict) and payload.get("_smart_id"):
            smart = True
        else:
            smart = self._use_smart_images()
        try:
            new_response = raw is None
            process_new_images = smart and new_response and not row["manual_receipt"]
            if new_response:
                if row["action"] == "check" and row["execute_id"]:
                    save(stage="查询扣子运行结果", phase="dispatch")
                    if isinstance(payload, dict) and payload.get("_smart_id"):
                        raw = self.workflow.resume(row["execute_id"], workflow_id=payload["_smart_id"])
                    else:
                        raw = self.workflow.resume(row["execute_id"])
                elif row["action"] == "check":
                    save(stage="核对上次执行", phase="verify")
                    self.catalog.detail(shop, draft)
                    end("check", "缺少扣子执行回执", "上次调用的结果未知，请在扣子运行记录核对。为避免重复写入，本次只回读妙手。")
                    return
                else:
                    save(stage="读取妙手商品资料", phase="preparing", execute_id=None)
                    prepared = row.pop("_prepared", None)
                    if prepared is not None:
                        before, checked_rules = prepared
                        if row.get("_waited_in_queue"):
                            current = self.catalog.detail(shop, draft)
                            # These fields determine the category rules, template
                            # selection and sales-size plan checked on click.
                            relevant = ("cid", "title", "category", "categoryName", "sizeTemplateId",
                                        "sizeTemplateSource", "sizeCharts", "saleAttributes", "skuMap")
                            if any(current.get(k) != before.get(k) for k in relevant):
                                raise MiaoshouError("排队期间商品资料已变化，尚未调用扣子。请重新执行以检查当前类目和尺码模板。")
                            before = current
                        payload = self.catalog.workflow_input(shop, draft, before, prepared_rules=checked_rules)
                    else:
                        before = self.catalog.detail(shop, draft)
                        payload = self.catalog.workflow_input(shop, draft, before, **self._template_options(shop, before))
                    rules = payload.get("rules") or {}
                    sale_plan = rules.get("saleSizeAutofill") or {}
                    if sale_plan.get("status") == "blocked":
                        raise MiaoshouError(str(sale_plan.get("reason") or "草稿缺少必填销售规格，请先在妙手补选后再执行。"))
                    template = rules.get("sizeChartTemplate") or {}
                    if (rules.get("requiredSizeTemplate") is True and template.get("status") == "unavailable"
                            and not populated_native_chart(before.get("sizeCharts"))):
                        raise MiaoshouError("生成前未能确定妙手必填尺码模板。" + str(template.get("reason") or "请核对类目模板。"))
                    bases = reusable_price_bases(before, json.loads(row["applied_prices_json"] or "null"))
                    if bases:
                        if sale_plan.get("status") == "split":
                            kmap = sale_plan.get("sku_key_map") or {}
                            bases = {kmap.get(k, k): v for k, v in bases.items()}
                        payload["detail"] = pricing_input(payload["detail"], bases)
                    saved_payload = payload
                    if smart:
                        problem = self.image_settings()["reason"]
                        if problem:
                            raise CozeError(problem)
                        payload = {**payload, "image_mode": "off", "image_limit": 0}
                        saved_payload = {**payload, "_image_settings": image_settings, "_smart_id": self.workflow.smart_id}
                    save(before_json=encode(before), input_json=encode(saved_payload))
                    with self._coze_slot(
                        on_wait=lambda: save(stage="排队等待扣子空闲", phase="queued"),
                        on_cooldown=lambda: save(stage="等待扣子频率冷却", phase="preparing"),
                    ):
                        save(stage="扣子正在处理商品", phase="dispatch")
                        generate = self.workflow.generate_smart if smart else self.workflow.generate
                        raw = generate(payload, on_started=lambda eid: save(execute_id=eid))
                if isinstance(raw, dict) and "image_plan" in raw:
                    # Only a local review can authorize a new image selection.
                    raw = {key: value for key, value in raw.items() if key != "image_plan"}
                raw = normalize_sku_pricing(raw)
            if not row["manual_receipt"] and matches_product(raw, before, shop, draft):
                original = raw
                rules = (payload or {}).get("rules") or {}
                chart_before = apply_autofilled_size_to_draft(before, rules.get("saleSizeAutofill"))
                if required_chart_error(raw, chart_before, rules):
                    save(stage="正在补齐必填尺码表", phase="dispatch")
                raw, problem = self._complete_chart(raw, chart_before, rules)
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
                template = ((payload or {}).get("rules") or {}).get("sizeChartTemplate") or {}
                choice = None
                if template.get("_userSelected") is True:
                    choice = {"cid": str(before["cid"]), "sizeTemplateId": str(template["sizeTemplateId"]),
                              "sizeTemplateSource": template["sizeTemplateSource"]}
                run_images = process_new_images and matches_product(raw, before, shop, draft)
                if run_images:
                    previous = self.store.get(uid, self.scope)["generated_raw"]
                    previous_plan = json.loads(previous).get("image_plan") if previous else None
                    # Crash-safe checkpoint: never present unchecked originals as approved images.
                    raw = {**raw, "image_plan": {"items": [], "selected": [], "stats": {},
                                                 "error": "图片处理未完成，请重新处理图片。"}}
                rules = (payload or {}).get("rules") or {}
                saved_sale_plan = rules.get("saleSizeAutofill")
                price_before = (apply_autofilled_size_to_draft(before, saved_sale_plan)
                                if isinstance(saved_sale_plan, dict) and saved_sale_plan.get("status") == "split" else before)
                stored_sale_plan = saved_sale_plan if isinstance(saved_sale_plan, dict) and saved_sale_plan.get("status") == "split" else None
                check_stop()
                self.store.received(uid, job, raw, before, shop, draft, attribute_review=attributes,
                                    price_bases=input_price_bases(payload, price_before), template_choice=choice,
                                    sale_size_plan=stored_sale_plan)
                if run_images:
                    save(stage="正在自动筛选并去除图片中文", phase="images")
                    try:
                        raw = process_images(
                            raw, before, image_settings, self.image_provider,
                            vision=self.image_vision, previous_plan=previous_plan,
                        )
                    except Stopped:
                        raise
                    except Exception as exc:
                        logging.error("Image processing stopped (%s: %s)", type(exc).__name__, exc)
                    check_stop()
                    self.store.finish_generation_images(uid, job, raw)

            def read_result():
                save(stage="核对妙手草稿", phase="verify")
                current = self.catalog.detail(shop, draft)
                rules_now = (payload or {}).get("rules") or {}
                plan_now = rules_now.get("saleSizeAutofill")
                if isinstance(plan_now, dict) and plan_now.get("status") == "split":
                    return verify_result(
                        raw,
                        apply_autofilled_size_to_draft(before, plan_now),
                        apply_autofilled_size_to_draft(current, plan_now),
                        shop, draft,
                    )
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
                check_stop()
                raw = self.workflow.retry_write(payload, raw, pending)
                check_stop()
                save(raw_json=encode(raw), phase="verify")
                view = read_result()

            action = {"complete": "details", "review": "review", "pending": "retry",
                      "conflict": "review"}[view["outcome"]]
            msg = view["message"]
            end(action, msg, msg if action != "details" else "", view)
        except Stopped:
            raise
        except Exception as exc:
            check_stop()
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
