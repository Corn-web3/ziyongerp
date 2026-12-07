"""Durable product state, isolated by connection and by draft identity."""
import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from time import time
from uuid import uuid4

from .guides import CATEGORY_GUIDES, binding, guide_rejection
from .results import matches_product, required_chart_error


# Queued checks share one worker and may wait behind a whole batch. Only a
# worker that has actually started a simulation holds a time-limited lease.
PREFLIGHT_TIMEOUT = 15 * 60
PREFLIGHT_EXPIRED = "回传预检超时，请重新检查。"


def now(*, timespec="seconds"):
    return datetime.now(timezone.utc).isoformat(timespec=timespec)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _verification(view):
    if view is None:
        return None
    return encode({k: view[k] for k in ("outcome", "message", "changes") if k in view})


def _preflight_report(status, message):
    return dict(status=status, message=message, rounds=0, patches=[], issues=[], updated_at=now())


def _preflight_json(report, attempt, approvals):
    """Keep report metadata server-owned and never persist lone Unicode surrogates."""
    metadata = dict(preflight_id=attempt, approved_attribute_pids=approvals, updated_at=now())
    try:
        data = encode({**report, **metadata})
        data.encode("utf-8")
        return report["status"], data
    except UnicodeEncodeError:
        failure = _preflight_report("failed", "预检报告包含无效文本，请重新检查。")
        return "failed", encode({**failure, **metadata})


class Store:
    def __init__(self, path):
        self.path = path
        with self.transaction() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS products (
                    id TEXT PRIMARY KEY, scope TEXT NOT NULL, shop_id TEXT NOT NULL,
                    draft_id TEXT NOT NULL, shop_name TEXT, title TEXT, image_url TEXT,
                    listed INTEGER NOT NULL DEFAULT 1, list_order INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', action TEXT NOT NULL DEFAULT 'run',
                    stage TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
                    last_run_at TEXT, job TEXT, execute_id TEXT, phase TEXT NOT NULL DEFAULT '',
                    before_json TEXT, input_json TEXT, raw_json TEXT, view_json TEXT,
                    manual_receipt INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(scope, shop_id, draft_id)
                );
                CREATE INDEX IF NOT EXISTS products_list ON products(scope, listed, list_order);
                CREATE TABLE IF NOT EXISTS syncs (scope TEXT PRIMARY KEY, synced_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS image_settings (
                    scope TEXT PRIMARY KEY, settings_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS size_template_preferences (
                    scope TEXT NOT NULL, shop_id TEXT NOT NULL, category_id TEXT NOT NULL,
                    template_id TEXT NOT NULL, template_source TEXT NOT NULL,
                    PRIMARY KEY(scope, shop_id, category_id)
                );
            """)
            db.execute("BEGIN IMMEDIATE")
            columns = {column["name"] for column in db.execute("PRAGMA table_info(products)")}
            if "manual_receipt" not in columns:
                db.execute("ALTER TABLE products ADD COLUMN manual_receipt INTEGER NOT NULL DEFAULT 0")
            if "applied_prices_json" not in columns:
                db.execute("ALTER TABLE products ADD COLUMN applied_prices_json TEXT")
            db.execute("""CREATE TABLE IF NOT EXISTS generated_results (
                product_id TEXT PRIMARY KEY REFERENCES products(id), returned_at TEXT,
                raw_json TEXT NOT NULL, before_json TEXT, verification_json TEXT,
                generation_id TEXT NOT NULL DEFAULT '', attribute_review_json TEXT
            )""")
            result_columns = {c["name"] for c in db.execute("PRAGMA table_info(generated_results)")}
            if "generation_id" not in result_columns:
                db.execute("ALTER TABLE generated_results ADD COLUMN generation_id TEXT NOT NULL DEFAULT ''")
            if "attribute_review_json" not in result_columns:
                db.execute("ALTER TABLE generated_results ADD COLUMN attribute_review_json TEXT")
            if "price_bases_json" not in result_columns:
                db.execute("ALTER TABLE generated_results ADD COLUMN price_bases_json TEXT")
            if "template_choice_json" not in result_columns:
                db.execute("ALTER TABLE generated_results ADD COLUMN template_choice_json TEXT")
            if "sale_size_plan_json" not in result_columns:
                db.execute("ALTER TABLE generated_results ADD COLUMN sale_size_plan_json TEXT")
            # Replacing a generation atomically discards its report and invalidates its worker.
            for column in ("preflight_status", "preflight_attempt", "preflight_json"):
                if column not in result_columns:
                    db.execute(f"ALTER TABLE generated_results ADD COLUMN {column} TEXT")
            if "preflight_started_at" not in result_columns:
                db.execute("ALTER TABLE generated_results ADD COLUMN preflight_started_at REAL")
                # Earlier versions cleared the attempt on completion, so the
                # displayed report cannot authorize a save after upgrading.
                for old in db.execute("""
                    SELECT product_id,preflight_json FROM generated_results
                    WHERE preflight_status IN ('passed','review','failed') AND preflight_attempt IS NULL
                """).fetchall():
                    previous = json.loads(old["preflight_json"] or "{}")
                    if previous.get("status") not in ("review", "failed"):
                        previous.update(status="review", message="旧版预检未记录勾选项，请重新检查。", issues=[])
                    attempt = uuid4().hex
                    status, data = _preflight_json(previous, attempt, [])
                    db.execute("""
                        UPDATE generated_results SET preflight_status=?,preflight_attempt=?,preflight_json=?
                        WHERE product_id=?
                    """, (status, attempt, data, old["product_id"]))
            db.execute("""CREATE TABLE IF NOT EXISTS manual_writebacks (
                product_id TEXT PRIMARY KEY REFERENCES products(id), generation_id TEXT NOT NULL,
                attempt_id TEXT NOT NULL, status TEXT NOT NULL, message TEXT NOT NULL, updated_at TEXT NOT NULL,
                approved_attributes_json TEXT NOT NULL DEFAULT '[]'
            )""")
            if "approved_attributes_json" not in {c["name"] for c in db.execute("PRAGMA table_info(manual_writebacks)")}:
                db.execute("ALTER TABLE manual_writebacks ADD COLUMN approved_attributes_json TEXT NOT NULL DEFAULT '[]'")
            # Older workbenches only recorded when a job was started.
            # Keep unknown completion times NULL when importing their Coze responses.
            for row in db.execute("""
                SELECT p.id,p.shop_id,p.draft_id,p.raw_json,p.before_json,p.view_json,p.input_json
                FROM products p LEFT JOIN generated_results g ON g.product_id=p.id
                WHERE g.product_id IS NULL AND p.raw_json IS NOT NULL AND p.manual_receipt=0
            """):
                raw = json.loads(row["raw_json"])
                before = json.loads(row["before_json"] or "{}")
                rules = (json.loads(row["input_json"] or "null") or {}).get("rules")
                if matches_product(raw, before, row["shop_id"], row["draft_id"]) and not required_chart_error(raw, before, rules):
                    db.execute("""
                        INSERT INTO generated_results(product_id,raw_json,before_json,verification_json)
                        VALUES(?,?,?,?)
                    """, (row["id"], row["raw_json"], row["before_json"],
                          _verification(json.loads(row["view_json"] or "null"))))
            # A pre-version receipt belongs to the then-current legacy generation only.
            for row in db.execute("SELECT product_id FROM generated_results WHERE generation_id=''").fetchall():
                version = (uuid4().hex, row["product_id"])
                db.execute("UPDATE generated_results SET generation_id=? WHERE product_id=?", version)
                db.execute("UPDATE manual_writebacks SET generation_id=? WHERE product_id=? AND generation_id=''", version)

            # Import confirmed failures once, while the receipt still matches its generation.
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='category_guides'").fetchone():
                db.execute("""CREATE TABLE category_guides (
                    scope TEXT NOT NULL, shop_id TEXT NOT NULL, cid TEXT NOT NULL, settings_json TEXT,
                    rejected INTEGER NOT NULL DEFAULT 0, platform INTEGER, PRIMARY KEY(scope,shop_id,cid)
                )""")
                for row in db.execute("""
                    SELECT p.scope,p.shop_id,CAST(json_extract(g.before_json,'$.cid') AS TEXT) AS cid,w.message
                    FROM manual_writebacks w JOIN products p ON p.id=w.product_id
                    JOIN generated_results g ON g.product_id=p.id AND g.generation_id=w.generation_id
                    WHERE w.status='failed' AND w.message LIKE '%说明书%'
                """).fetchall():
                    if guide_rejection(row["message"]):
                        self._learn_guide_rejection(db, row["scope"], row["shop_id"], row["cid"])

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _invalidate_guides(db, scope, shop, cid, message, *, passed_only=False):
        # Replace the attempt too, so an older in-flight simulation cannot publish a pass.
        rows = db.execute("""
            SELECT g.product_id,g.preflight_json FROM generated_results g JOIN products p ON p.id=g.product_id
            LEFT JOIN manual_writebacks w ON w.product_id=p.id AND w.generation_id=g.generation_id
            WHERE p.scope=? AND p.shop_id=? AND CAST(json_extract(g.before_json,'$.cid') AS TEXT)=?
              AND g.preflight_status IS NOT NULL AND (?=0 OR g.preflight_status IN ('passed','running'))
              AND COALESCE(w.status,'') NOT IN ('success','running')
        """, (scope, shop, cid, passed_only)).fetchall()
        for row in rows:
            old = json.loads(row["preflight_json"] or "{}")
            report = _preflight_report("review", message)
            report["patches"] = [p for p in old.get("patches") or [] if p.get("op") == "identify_quantity"]
            if "guide_snapshot" in old:
                report["guide_snapshot"] = old["guide_snapshot"]
            attempt = uuid4().hex
            _, data = _preflight_json(report, attempt, old.get("approved_attribute_pids", []))
            db.execute("""UPDATE generated_results SET preflight_status='review',preflight_json=?,
                          preflight_attempt=?,preflight_started_at=NULL WHERE product_id=?""",
                       (data, attempt, row["product_id"]))

    @classmethod
    def _learn_guide_rejection(cls, db, scope, shop, cid):
        if not cid:
            return
        db.execute("""INSERT INTO category_guides(scope,shop_id,cid,rejected) VALUES(?,?,?,1)
                      ON CONFLICT(scope,shop_id,cid) DO UPDATE SET rejected=1,platform=NULL""", (scope, shop, cid))
        cls._invalidate_guides(db, scope, shop, cid,
                               "妙手已确认该类目要求说明书，请核对文件后重新检查。", passed_only=True)

    def guide_binding(self, scope, shop, cid):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM category_guides WHERE scope=? AND shop_id=? AND cid=?",
                             (scope, shop, cid)).fetchone()
            return binding(cid, row)

    def guide_catalog(self, scope):
        with self.transaction() as db:
            shops = {r[0]: r[1] or r[0] for r in db.execute(
                "SELECT shop_id,MAX(shop_name) FROM products WHERE scope=? GROUP BY shop_id", (scope,))}
            categories = {(r["shop_id"], r["cid"]): r["label"] or "" for r in db.execute("""
                SELECT DISTINCT p.shop_id,CAST(json_extract(g.before_json,'$.cid') AS TEXT) AS cid,
                    COALESCE(json_extract(g.before_json,'$.categoryName'),json_extract(g.before_json,'$.category')) AS label
                FROM products p JOIN generated_results g ON p.id=g.product_id WHERE p.scope=?
            """, (scope,)) if r["cid"]}
            saved = {(r["shop_id"], r["cid"]): r for r in db.execute(
                "SELECT * FROM category_guides WHERE scope=?", (scope,))}
        for shop, cid in saved:
            shops.setdefault(shop, shop)
            categories.setdefault((shop, cid), "")
        for shop in shops:
            for cid in CATEGORY_GUIDES:
                categories.setdefault((shop, cid), "")
        return shops, [(shop, cid, label, binding(cid, saved.get((shop, cid))))
                       for (shop, cid), label in sorted(categories.items())]

    def save_guide(self, scope, shop, cid, setting):
        with self.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("""
                SELECT 1 FROM products p JOIN generated_results g ON g.product_id=p.id
                JOIN manual_writebacks w ON w.product_id=p.id AND w.generation_id=g.generation_id
                WHERE p.scope=? AND p.shop_id=? AND CAST(json_extract(g.before_json,'$.cid') AS TEXT)=?
                  AND w.status='running'
            """, (scope, shop, cid)).fetchone():
                raise ValueError("该类目有商品正在回传，请稍后再修改说明书设置。")
            db.execute("""INSERT INTO category_guides(scope,shop_id,cid,settings_json) VALUES(?,?,?,?)
                          ON CONFLICT(scope,shop_id,cid) DO UPDATE SET settings_json=excluded.settings_json""",
                       (scope, shop, cid, encode(setting)))
            self._invalidate_guides(db, scope, shop, cid, "类目说明书设置已更新，请重新检查。")

    def image_settings(self, scope):
        with self.transaction() as db:
            row = db.execute("SELECT settings_json FROM image_settings WHERE scope=?", (scope,)).fetchone()
            return json.loads(row[0]) if row else {}

    def save_image_settings(self, scope, settings):
        with self.transaction() as db:
            db.execute("INSERT OR REPLACE INTO image_settings VALUES (?,?)", (scope, encode(settings)))

    def has_synced(self, scope):
        with self.transaction() as db:
            return db.execute("SELECT 1 FROM syncs WHERE scope=?", (scope,)).fetchone() is not None

    def active_work_counts(self, scope):
        with self.transaction() as db:
            self._recover_preflights(db, scope)
            running_products = db.execute(
                "SELECT COUNT(*) FROM products WHERE scope=? AND status='running'", (scope,)
            ).fetchone()[0]
            running_preflights = db.execute("""
                SELECT COUNT(*) FROM generated_results g JOIN products p ON p.id=g.product_id
                WHERE p.scope=? AND g.preflight_status='running'
            """, (scope,)).fetchone()[0]
            running_writebacks = db.execute("""
                SELECT COUNT(*) FROM manual_writebacks w JOIN products p ON p.id=w.product_id
                WHERE p.scope=? AND w.status='running'
            """, (scope,)).fetchone()[0]
        return {
            "running_products": running_products,
            "running_preflights": running_preflights,
            "running_writebacks": running_writebacks,
        }

    def scope_summaries(self, scopes):
        unique = list(dict.fromkeys(s for s in scopes if s))
        if not unique:
            return {}
        placeholders = ",".join("?" for _ in unique)
        result = {
            s: {"total": 0, "completed": 0, "running": 0, "pending": 0,
                "archived_generated": 0, "synced_at": None, "shops": []}
            for s in unique
        }
        with self.transaction() as db:
            for row in db.execute(f"""
                SELECT p.scope,
                       SUM(CASE WHEN p.listed=1 THEN 1 ELSE 0 END) AS total,
                       SUM(CASE WHEN p.listed=1 AND g.product_id IS NOT NULL THEN 1 ELSE 0 END) AS completed,
                       SUM(CASE WHEN p.listed=1 AND p.status='running' THEN 1 ELSE 0 END) AS running,
                       SUM(CASE WHEN p.listed=1 AND g.product_id IS NULL AND p.status!='running' THEN 1 ELSE 0 END) AS pending,
                       SUM(CASE WHEN p.listed=0 AND g.product_id IS NOT NULL THEN 1 ELSE 0 END) AS archived_generated
                FROM products p LEFT JOIN generated_results g ON g.product_id=p.id
                WHERE p.scope IN ({placeholders})
                GROUP BY p.scope
            """, unique):
                entry = result[row["scope"]]
                entry["total"] = row["total"] or 0
                entry["completed"] = row["completed"] or 0
                entry["running"] = row["running"] or 0
                entry["pending"] = row["pending"] or 0
                entry["archived_generated"] = row["archived_generated"] or 0
            for row in db.execute(f"""
                SELECT scope, shop_id, MAX(shop_name) AS shop_name, MAX(listed) AS any_listed
                FROM products WHERE scope IN ({placeholders})
                GROUP BY scope, shop_id
                ORDER BY any_listed DESC, shop_id
            """, unique):
                label = row["shop_name"] or f"店铺 {row['shop_id']}"
                shops = result[row["scope"]]["shops"]
                if label not in shops:
                    shops.append(label)
            for row in db.execute(f"SELECT scope, synced_at FROM syncs WHERE scope IN ({placeholders})", unique):
                result[row["scope"]]["synced_at"] = row["synced_at"]
        return result

    def synchronize(self, scope, rows):
        with self.transaction() as db:
            db.execute("UPDATE products SET listed=0 WHERE scope=?", (scope,))
            for order, row in enumerate(rows):
                key = encode([scope, row["shop_id"], row["draft_id"]]).encode()
                uid = hashlib.sha256(key).hexdigest()[:32]
                db.execute("""
                    INSERT INTO products(id,scope,shop_id,draft_id,shop_name,title,image_url,list_order)
                    VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(scope,shop_id,draft_id) DO UPDATE SET
                    shop_name=excluded.shop_name,title=excluded.title,image_url=excluded.image_url,
                    list_order=excluded.list_order,listed=1
                """, (uid, scope, row["shop_id"], row["draft_id"], row["shop_name"],
                      row["title"], row.get("image_url", ""), order))
            db.execute("INSERT OR REPLACE INTO syncs VALUES(?,?)", (scope, now()))

    @staticmethod
    def can_rerun(row):
        return bool(row["listed"] and (row["last_run_at"] or row["has_generation"])
                    and row["status"] != "running" and not row["write_in_progress"])

    @staticmethod
    def public(row):
        fields = ("id", "shop_id", "draft_id", "shop_name", "title", "image_url",
                  "stage", "error", "last_run_at", "action", "generated_at")
        generated = bool(row["has_generation"])
        running = row["status"] == "running"
        status = "completed" if generated else "running" if running else "pending"
        phase = (row["phase"] or "") if running else ""
        image_action = phase.startswith("images:")
        run_state = ("queued" if phase == "queued" else "generating") if running else None
        return {**{k: row[k] for k in fields}, "listed": bool(row["listed"]),
                "status": status, "job_status": row["status"], "phase": "images" if image_action else phase,
                "stage": "正在处理商品图片" if image_action else row["stage"],
                "preflight_status": row["preflight_status"] or "", "preflight_id": row["preflight_id"],
                "writeback_status": row["writeback_status"] or "",
                "run_state": run_state, "queue_position": None, "has_generation": generated,
                "has_result": generated or bool(row["has_result"]), "can_rerun": Store.can_rerun(row)}

    def listing(self, scope):
        with self.transaction() as db:
            self._recover_preflights(db, scope)
            rows = db.execute("""
                SELECT p.id,p.shop_id,p.draft_id,p.shop_name,p.title,p.image_url,p.status,p.stage,p.error,p.last_run_at,
                       p.listed,p.action,p.phase,p.view_json IS NOT NULL AS has_result,
                       g.product_id IS NOT NULL AS has_generation,g.returned_at AS generated_at,g.preflight_status,
                       g.preflight_attempt AS preflight_id,w.status AS writeback_status,
                       EXISTS(SELECT 1 FROM manual_writebacks WHERE product_id=p.id AND status='running') AS write_in_progress
                FROM products p LEFT JOIN generated_results g ON g.product_id=p.id
                LEFT JOIN manual_writebacks w ON w.product_id=p.id AND w.generation_id=g.generation_id
                WHERE p.scope=? AND p.listed=1
                ORDER BY p.list_order,p.id
            """, (scope,)).fetchall()
            sync = db.execute("SELECT synced_at FROM syncs WHERE scope=?", (scope,)).fetchone()
        return [self.public(row) for row in rows], sync[0] if sync else None

    @staticmethod
    def _product(db, uid, scope):
        row = db.execute("""
            SELECT p.*,view_json IS NOT NULL AS has_result,
                   g.product_id IS NOT NULL AS has_generation,g.returned_at AS generated_at,
                   g.raw_json AS generated_raw,g.before_json AS generated_before,
                   g.verification_json AS generated_verification,g.generation_id,g.attribute_review_json,
                   g.price_bases_json,g.template_choice_json,g.sale_size_plan_json,w.approved_attributes_json,
                   g.preflight_status,g.preflight_attempt AS preflight_id,g.preflight_json,
                   w.status AS write_status,w.message AS write_message,w.updated_at AS write_time,
                   EXISTS(SELECT 1 FROM manual_writebacks WHERE product_id=p.id AND status='running') AS write_in_progress
            FROM products p LEFT JOIN generated_results g ON g.product_id=p.id
            LEFT JOIN manual_writebacks w ON w.product_id=p.id AND w.generation_id=g.generation_id
            WHERE p.id=? AND p.scope=?
        """, (uid, scope)).fetchone()
        if row is None:
            raise KeyError("找不到此商品")
        result = dict(row)
        receipt = dict(status=result.pop("write_status"), message=result.pop("write_message"),
                       updated_at=result.pop("write_time"))
        result["writeback"] = receipt if receipt["status"] else None
        result["writeback_status"] = receipt["status"] or ""
        result["preflight"] = json.loads(result.pop("preflight_json") or "null")
        return result

    def get(self, uid, scope):
        with self.transaction() as db:
            self._recover_preflights(db, scope, uid)
            return self._product(db, uid, scope)

    @staticmethod
    def _recover_preflights(db, scope, uid=None, *, restart=False):
        """Expire stalled checks on the next poll, without locking ordinary reads."""
        message = "服务重启，回传预检已中断，请重新检查。" if restart else PREFLIGHT_EXPIRED
        rows = db.execute("""
            SELECT g.product_id,g.generation_id,g.preflight_attempt,g.preflight_json
            FROM generated_results g JOIN products p ON g.product_id=p.id
            WHERE p.scope=? AND (? IS NULL OR p.id=?) AND g.preflight_status='running'
              AND (? OR g.preflight_started_at<=?)
        """, (scope, uid, uid, restart, time() - PREFLIGHT_TIMEOUT)).fetchall()
        for row in rows:
            attempt = row["preflight_attempt"]
            approvals = json.loads(row["preflight_json"] or "{}").get("approved_attribute_pids", [])
            status, data = _preflight_json(_preflight_report("failed", message), attempt, approvals)
            db.execute("""
                UPDATE generated_results SET preflight_status=?,preflight_json=?,preflight_started_at=NULL
                WHERE product_id=? AND generation_id=? AND preflight_attempt=? AND preflight_status='running'
            """, (status, data, row["product_id"], row["generation_id"], attempt))

    def claim_preflight(self, uid, scope, generation_id, *, approved_attribute_pids=()):
        """Reserve the current generation for a dry run, without claiming a remote write."""
        with self.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            self._recover_preflights(db, scope, uid)
            row = self._product(db, uid, scope)
            if not row["has_generation"] or row["generation_id"] != generation_id:
                raise ValueError("请刷新后选择当前生成结果进行预检。")
            if not row["listed"]:
                raise ValueError("草稿已移出当前商品列表，请刷新商品。")
            if row["status"] == "running" or row["write_in_progress"]:
                raise ValueError("商品正在生成或回传，请稍后再检查。")
            if row["writeback"] and row["writeback"]["status"] == "success":
                raise ValueError("当前生成结果已回传，无需重新检查。")
            if row["preflight_status"] == "running":
                raise ValueError("正在进行回传预检，请稍后查看。")
            attempt = uuid4().hex
            report = dict(_preflight_report("running", "正在进行回传预检"), preflight_id=attempt,
                          approved_attribute_pids=sorted(approved_attribute_pids))
            db.execute("""
                UPDATE generated_results SET preflight_status='running',preflight_attempt=?,preflight_json=?,
                    preflight_started_at=NULL
                WHERE product_id=? AND generation_id=?
            """, (attempt, encode(report), uid, generation_id))
            row.update(preflight=report, preflight_status="running", preflight_id=attempt)
            return attempt, row

    def claim_image_action(self, uid, scope, generation, job):
        """Reserve the product without changing the previous proposal or its evidence."""
        with self.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            self._recover_preflights(db, scope, uid)
            row = self._product(db, uid, scope)
            if not row["listed"] or not row["has_generation"] or row["generation_id"] != generation:
                raise ValueError("生成结果已更新或草稿不在列表中，请刷新后再处理图片。")
            if row["status"] == "running" or row["write_in_progress"] or row["preflight_status"] == "running":
                raise ValueError("商品正在执行、预检或回传，请稍后再处理图片。")
            if (row["writeback"] or {}).get("status") in ("success", "unknown"):
                raise ValueError("这份结果已回传或回传状态未确认，请核对妙手后重新生成。")
            db.execute("""
                UPDATE products SET phase='images:' || status,status='running',job=? WHERE id=?
            """, (job, uid))
            return row

    def finish_image_action(self, row, job, raw=None):
        """Atomically replace only the reserved revision. Never reuse an old preflight."""
        uid = row["id"]
        with self.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            current = self._product(db, uid, row["scope"])
            if current["job"] != job or current["generation_id"] != row["generation_id"]:
                return False
            if raw is not None:
                response = encode(raw)
                db.execute("""
                    UPDATE generated_results SET raw_json=?,generation_id=?,preflight_status=NULL,
                        preflight_attempt=NULL,preflight_json=NULL,preflight_started_at=NULL
                    WHERE product_id=?
                """, (response, job, uid))
                # A failed subsequent generation may have left different execution evidence.
                db.execute("UPDATE products SET raw_json=? WHERE id=? AND raw_json=?",
                           (response, uid, row["generated_raw"]))
            db.execute("UPDATE products SET status=?,job=NULL,phase=? WHERE id=?",
                       (row["status"], row["phase"], uid))
            return True

    def finish_generation_images(self, uid, job, raw):
        """Publish image results to both snapshots only while this job still owns them."""
        response = encode(raw)
        with self.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            updated = db.execute("""
                UPDATE generated_results SET raw_json=? WHERE product_id=? AND generation_id=?
                    AND EXISTS (SELECT 1 FROM products WHERE id=? AND job=?)
            """, (response, uid, job, uid, job))
            if updated.rowcount:
                db.execute("UPDATE products SET raw_json=? WHERE id=?", (response, uid))

    def start_preflight(self, uid, generation_id, attempt_id):
        """Start the timeout only when this exact worker leaves the queue."""
        with self.transaction() as db:
            changed = db.execute("""
                UPDATE generated_results SET preflight_started_at=?
                WHERE product_id=? AND generation_id=? AND preflight_attempt=?
                    AND preflight_status='running' AND preflight_started_at IS NULL
            """, (time(), uid, generation_id, attempt_id))
            return changed.rowcount == 1

    def finish_preflight(self, uid, generation_id, attempt_id, report):
        """Only the active worker can publish patches for this exact generation."""
        if report.get("status") not in ("passed", "review", "failed"):
            raise ValueError("无效的回传预检状态")
        with self.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            active = db.execute("""
                SELECT preflight_json,preflight_started_at FROM generated_results
                WHERE product_id=? AND generation_id=? AND preflight_attempt=? AND preflight_status='running'
            """, (uid, generation_id, attempt_id)).fetchone()
            if not active:
                return False
            started = active["preflight_started_at"]
            expired = started is not None and started <= time() - PREFLIGHT_TIMEOUT
            if expired:
                report = _preflight_report("failed", PREFLIGHT_EXPIRED)
            approvals = json.loads(active["preflight_json"])["approved_attribute_pids"]
            flag = report.get("guide_snapshot", {}).get("flag")
            if type(flag) is bool:
                db.execute("""INSERT INTO category_guides(scope,shop_id,cid,platform)
                    SELECT p.scope,p.shop_id,CAST(json_extract(g.before_json,'$.cid') AS TEXT),?
                    FROM products p JOIN generated_results g ON g.product_id=p.id WHERE p.id=?
                    ON CONFLICT(scope,shop_id,cid) DO UPDATE SET platform=excluded.platform""", (flag, uid))
            status, data = _preflight_json(report, attempt_id, approvals)
            changed = db.execute("""
                UPDATE generated_results SET preflight_status=?,preflight_started_at=NULL,preflight_json=?
                WHERE product_id=? AND generation_id=? AND preflight_attempt=? AND preflight_status='running'
            """, (status, data, uid, generation_id, attempt_id))
            return not expired and changed.rowcount == 1

    def claim_writeback(self, uid, scope, *, generation_id=None, approved_attribute_pids=(),
                        preflight_id=None, require_preflight=False):
        """Read the exact generation being sent and reserve its product before contacting Miaoshou."""
        with self.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._product(db, uid, scope)
            if not row["has_generation"]:
                raise ValueError("请先生成这件商品")
            if generation_id is not None and row["generation_id"] != generation_id:
                raise ValueError("这件商品已有新的生成结果，请刷新后重新查看")
            approvals = encode(sorted(approved_attribute_pids))
            if row["writeback"] and row["writeback"]["status"] in ("running", "success"):
                if approvals != row["approved_attributes_json"]:
                    raise ValueError("这次生成已有其他属性选择的回传记录，请刷新核对。")
                return None, row
            if not row["listed"]:
                raise ValueError("草稿已移出当前商品列表，请刷新商品")
            if row["status"] == "running":
                raise ValueError("商品正在执行，请稍后回传")
            if row["preflight_status"] == "running":
                raise ValueError("正在进行回传预检，请稍后回传。")
            if require_preflight:
                report = row["preflight"] or {}
                if (not preflight_id or preflight_id != row["preflight_id"]
                        or preflight_id != report.get("preflight_id")):
                    raise ValueError("预检结果已更新或尚未生成，请刷新后核对并重新检查。")
                if row["preflight_status"] != "passed" or report.get("status") != "passed":
                    raise ValueError("回传预检尚未通过，请处理待确认项后重新检查。")
                if sorted(approved_attribute_pids) != report.get("approved_attribute_pids"):
                    raise ValueError("属性纠正项与预检结果不一致，请重新检查。")
            attempt = uuid4().hex
            receipt = dict(status="running", message="正在回传妙手", updated_at=now())
            db.execute("""
                INSERT OR REPLACE INTO manual_writebacks
                (product_id,generation_id,attempt_id,status,message,updated_at,approved_attributes_json)
                VALUES(?,?,?,?,?,?,?)
            """, (uid, row["generation_id"], attempt, receipt["status"], receipt["message"], receipt["updated_at"], approvals))
            row["writeback"] = receipt
            return attempt, row

    def preferred_size_template(self, scope, shop, category):
        with self.transaction() as db:
            row = db.execute("""
                SELECT template_id AS sizeTemplateId, template_source AS sizeTemplateSource
                FROM size_template_preferences WHERE scope=? AND shop_id=? AND category_id=?
            """, (scope, shop, category)).fetchone()
            return dict(row) if row else None

    def record_repaired_chart(self, uid, generation, attempt, chart):
        """Keep the validated chart and its original alongside the exact active submission."""
        with self.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""
                SELECT g.raw_json FROM generated_results g JOIN manual_writebacks w
                  ON w.product_id=g.product_id AND w.generation_id=g.generation_id
                WHERE g.product_id=? AND g.generation_id=? AND w.attempt_id=? AND w.status='running'
            """, (uid, generation, attempt)).fetchone()
            if row is None:
                raise ValueError("回传记录已更新，请重新读取商品结果。")
            result = json.loads(row["raw_json"])
            result.setdefault("size_chart_before_repair", result.get("size_chart"))
            result["size_chart"] = chart
            updated = encode(result)
            db.execute("UPDATE generated_results SET raw_json=? WHERE product_id=? AND generation_id=?",
                       (updated, uid, generation))
            db.execute("UPDATE products SET raw_json=? WHERE id=? AND raw_json=?",
                       (updated, uid, row["raw_json"]))

    def finish_writeback(self, uid, attempt, status, message, *, applied_prices=None, saved_template=None,
                         invalidate_preflight=False):
        if status not in ("success", "failed", "unknown"):
            raise ValueError("无效的回传状态")
        updated_at = now()
        with self.transaction() as db:
            changed = db.execute("""
                UPDATE manual_writebacks SET status=?,message=?,updated_at=?
                WHERE product_id=? AND attempt_id=? AND status='running'
            """, (status, message, updated_at, uid, attempt))
            if changed.rowcount != 1:
                raise ValueError("这次回传状态已更新，请刷新详情")
            if status == "failed" and guide_rejection(message):
                identity = db.execute("""
                    SELECT p.scope,p.shop_id,CAST(json_extract(g.before_json,'$.cid') AS TEXT)
                    FROM products p JOIN generated_results g ON g.product_id=p.id
                    JOIN manual_writebacks w ON w.product_id=p.id AND w.generation_id=g.generation_id WHERE p.id=?
                """, (uid,)).fetchone()
                if identity:
                    self._learn_guide_rejection(db, *identity)
            if invalidate_preflight and status == "failed":
                current = db.execute("""
                    SELECT g.preflight_json,g.preflight_attempt FROM generated_results g
                    JOIN manual_writebacks w ON w.product_id=g.product_id AND w.generation_id=g.generation_id
                    WHERE g.product_id=? AND w.attempt_id=? AND g.preflight_status='passed'
                """, (uid, attempt)).fetchone()
                if current:
                    report = json.loads(current["preflight_json"])
                    report.update(status="review", message=message, issues=[], updated_at=updated_at)
                    db.execute("""
                        UPDATE generated_results SET preflight_status='review',preflight_json=?
                        WHERE product_id=? AND preflight_attempt=?
                    """, (encode(report), uid, current["preflight_attempt"]))
            if status == "success" and applied_prices is not None:
                db.execute("UPDATE products SET applied_prices_json=? WHERE id=?", (encode(applied_prices), uid))
            if status == "success" and saved_template:
                category, template_id, source = saved_template
                db.execute("""
                    INSERT INTO size_template_preferences (scope, shop_id, category_id, template_id, template_source)
                    SELECT scope, shop_id, ?, ?, ? FROM products WHERE id=?
                    ON CONFLICT (scope, shop_id, category_id) DO UPDATE SET
                        template_id=excluded.template_id, template_source=excluded.template_source
                """, (category, template_id, source, uid))
        return dict(status=status, message=message, updated_at=updated_at)

    def received(self, uid, job, raw, before, shop, draft, *, attribute_review=None, price_bases=None,
                 template_choice=None, sale_size_plan=None):
        """Commit the worker response and its preview together before any read-back."""
        response = encode(raw)
        with self.transaction() as db:
            updated = db.execute("""
                UPDATE products SET raw_json=?,phase='verify',view_json=NULL
                WHERE id=? AND job=? AND manual_receipt=0
            """, (response, uid, job))
            if updated.rowcount and matches_product(raw, before, shop, draft):
                db.execute("""
                    INSERT OR REPLACE INTO generated_results
                        (product_id,returned_at,raw_json,before_json,verification_json,generation_id,
                         attribute_review_json,price_bases_json,template_choice_json,sale_size_plan_json)
                    VALUES(?,?,?,?,NULL,?,?,?,?,?)
                """, (uid, now(), response, encode(before), job,
                      encode(attribute_review) if attribute_review is not None else None,
                      encode(price_bases) if price_bases else None,
                      encode(template_choice) if template_choice is not None else None,
                      encode(sale_size_plan) if sale_size_plan is not None else None))

    def claim(self, uid, scope, job, expected_action=None):
        with self.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM products WHERE id=? AND scope=?", (uid, scope)).fetchone()
            if row is None or not row["listed"]:
                raise KeyError("草稿已移出当前商品列表，请刷新")
            if row["status"] in ("running", "completed") or row["action"] == "review":
                return None
            if expected_action is not None and row["action"] != expected_action:
                return None
            if db.execute("SELECT 1 FROM manual_writebacks WHERE product_id=? AND status='running'", (uid,)).fetchone():
                return None
            db.execute("""
                UPDATE products SET status='running',stage='等候处理',last_run_at=?,job=?,error='',
                       phase='queued' WHERE id=?
            """, (now(timespec="microseconds"), job, uid))
            return dict(row)

    def update(self, uid, active_job, *, generation_verification=None, **values):
        # Column names come only from the worker's explicitly named keyword arguments.
        sql = ", ".join(f"{key}=?" for key in values)
        with self.transaction() as db:
            updated = db.execute(f"UPDATE products SET {sql} WHERE id=? AND job=?",
                                 (*values.values(), uid, active_job))
            if updated.rowcount and generation_verification is not None:
                db.execute("UPDATE generated_results SET verification_json=? WHERE product_id=?",
                           (_verification(generation_verification), uid))

    def resolve(self, previous, **values):
        """Change only the idle attempt the operator actually reviewed."""
        sql = ", ".join(f"{key}=?" for key in values)
        with self.transaction() as db:
            updated = db.execute(f"""
                UPDATE products SET {sql} WHERE id=? AND scope=? AND listed=1 AND status=? AND status!='running'
                    AND job IS NULL AND action=? AND raw_json IS ? AND execute_id IS ?
                    AND last_run_at IS ? AND view_json IS ?
                    AND NOT EXISTS (SELECT 1 FROM manual_writebacks WHERE product_id=products.id AND status='running')
            """, (*values.values(), previous["id"], previous["scope"], previous["status"], previous["action"],
                  previous["raw_json"], previous["execute_id"], previous["last_run_at"], previous["view_json"]))
            if updated.rowcount != 1:
                return None
            row = db.execute("SELECT * FROM products WHERE id=?", (previous["id"],)).fetchone()
            return dict(row)

    def stop_coze_jobs(self, scope, jobs):
        """Revoke only this workbench's job IDs. Late workers cannot commit over a new run."""
        stopped = queued = unconfirmed = 0
        with self.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("""SELECT id,job,phase,action,execute_id,raw_json IS NOT NULL AS received
                                 FROM products WHERE scope=? AND status='running'""", (scope,)).fetchall()
            for row in rows:
                if row["job"] not in jobs:
                    continue
                phase = row["phase"]
                stopped += 1
                queued += int(phase == "queued")
                if phase in ("images:pending", "images:completed"):
                    # A manual image edit reserves the existing result without replacing it.
                    unconfirmed += 1
                    db.execute("UPDATE products SET status=?,job=NULL,phase='' WHERE id=? AND job=?",
                               (phase.split(":")[1], row["id"], row["job"]))
                    continue
                submitted = phase in ("dispatch", "writing", "images") or bool(row["execute_id"])
                unconfirmed += int(submitted)
                check = submitted or row["received"] or row["action"] == "check"
                if phase == "images":
                    message = "图片处理已停止，已保留商品资料。请核对扣子记录后按需重新处理图片。"
                elif submitted:
                    message = "已停止本地处理，扣子端可能仍在运行。请核对运行记录，避免重复执行。"
                elif check:
                    message = "已停止，原记录已保留，请核对执行结果。"
                else:
                    message = "已取消排队，可重新执行。" if phase == "queued" else "已停止，可重新执行。"
                db.execute("""UPDATE products SET status='pending',job=NULL,phase='',action=?,stage=?,error=?
                              WHERE id=? AND job=?""",
                           ("check" if check else "retry", "已停止，结果待核对" if check else "已停止",
                            message, row["id"], row["job"]))
        return stopped, queued, unconfirmed

    def recover(self, scope):
        with self.transaction() as db:
            self._recover_preflights(db, scope, restart=True)
            # A single-image request never writes to Miaoshou. Its previous generation
            # and preflight are intact unless both were atomically replaced.
            db.execute("""
                UPDATE products SET status=substr(phase,8),phase='',job=NULL
                WHERE scope=? AND status='running' AND phase IN ('images:pending','images:completed')
            """, (scope,))
            db.execute("""
                UPDATE manual_writebacks SET status='unknown',message=?,updated_at=?
                WHERE status='running' AND product_id IN (SELECT id FROM products WHERE scope=?)
            """, ("服务重启，妙手回传结果待核对，请先检查妙手草稿。", now(), scope))
            db.execute("""
                UPDATE products SET status='pending',job=NULL,
                  action=CASE WHEN raw_json IS NOT NULL OR execute_id IS NOT NULL OR phase='dispatch' OR action='check'
                              THEN 'check' ELSE 'retry' END,
                  error=CASE WHEN raw_json IS NOT NULL THEN '服务已重启，点击核对妙手中的结果'
                             WHEN phase='dispatch' OR action='check' THEN '调用中断，请核对扣子运行记录'
                             ELSE '上次任务中断，可以重试' END,
                  stage='上次执行中断'
                WHERE scope=? AND status='running'
            """, (scope,))
