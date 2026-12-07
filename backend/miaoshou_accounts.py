"""Local multi-account credential storage for Miaoshou OpenAPI."""
from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path
from uuid import uuid4

from .miaoshou import MiaoshouGlobalError, account_scope, load_default_credentials
from .storage import now


def mask_credential(value):
    text = str(value or "").strip()
    if not text:
        return ""
    if len(text) <= 4:
        return "••••"
    if len(text) <= 8:
        return "••••" + text[-4:]
    return text[:4] + "••••" + text[-4:]


def _validate_ascii_token(value, label, *, max_len, required=True):
    if value is None:
        text = ""
    elif isinstance(value, str):
        text = value.strip()
    else:
        raise ValueError(f"{label}应为文本。")
    if not text:
        if required:
            raise ValueError(f"请输入有效的{label}。")
        return ""
    if len(text) > max_len or not text.isascii() or any(not 33 <= ord(c) <= 126 for c in text):
        raise ValueError(f"{label}格式无效，不能包含空格或非法字符。")
    return text


def _validate_name(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("请输入账号名称（例如：主账号、店铺二号）。")
    name = " ".join(value.strip().split())
    if len(name) > 40:
        raise ValueError("账号名称不能超过 40 个字。")
    return name


class MiaoshouAccountStore:
    """Persist named Miaoshou accounts locally with 0600 permissions."""

    def __init__(self, path, *, seed_defaults=True):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._active_id = None
        self._accounts = []
        self._load_or_seed(seed_defaults=seed_defaults)

    def _load_or_seed(self, *, seed_defaults):
        with self._lock:
            if self.path.exists():
                self._read_file()
                return
            if not seed_defaults:
                return
            try:
                defaults = load_default_credentials()
            except MiaoshouGlobalError:
                return
            if defaults["app_key"] and defaults["app_secret"]:
                stamp = now()
                account = {
                    "id": uuid4().hex,
                    "name": "默认账号",
                    "app_key": defaults["app_key"],
                    "app_secret": defaults["app_secret"],
                    "sub_account_id": defaults["sub_account_id"],
                    "created_at": stamp,
                    "updated_at": stamp,
                }
                self._accounts = [account]
                self._active_id = account["id"]
                self._persist()

    def _read_file(self):
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError("无法读取本地妙手账号配置，请检查 miaoshou_accounts.json。") from exc
        if not isinstance(raw, dict) or not isinstance(raw.get("accounts"), list):
            raise ValueError("本地妙手账号配置格式无效。")
        accounts = []
        seen_ids = set()
        seen_scopes = set()
        for item in raw["accounts"]:
            if not isinstance(item, dict):
                continue
            aid = str(item.get("id") or "").strip()
            app_key = str(item.get("app_key") or "").strip()
            app_secret = str(item.get("app_secret") or "").strip()
            sub_id = str(item.get("sub_account_id") or "").strip()
            name = str(item.get("name") or "").strip() or "未命名账号"
            if not aid or aid in seen_ids or not app_key or not app_secret:
                continue
            scope = account_scope(app_key, sub_id)
            if scope in seen_scopes:
                continue
            seen_ids.add(aid)
            seen_scopes.add(scope)
            accounts.append({
                "id": aid,
                "name": name[:40],
                "app_key": app_key,
                "app_secret": app_secret,
                "sub_account_id": sub_id,
                "created_at": str(item.get("created_at") or now()),
                "updated_at": str(item.get("updated_at") or now()),
            })
        active_id = raw.get("active_id")
        if active_id not in seen_ids:
            active_id = accounts[0]["id"] if accounts else None
        self._accounts = accounts
        self._active_id = active_id

    def _persist(self):
        payload = {
            "version": 1,
            "active_id": self._active_id,
            "accounts": self._accounts,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as f:
                temporary = Path(f.name)
                os.chmod(temporary, 0o600)
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(temporary, self.path)
            os.chmod(self.path, 0o600)
        except OSError as exc:
            raise OSError("无法保存妙手账号配置，请检查数据目录写入权限。") from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    @staticmethod
    def _public(account, active_id):
        return {
            "id": account["id"],
            "name": account["name"],
            "app_key_masked": mask_credential(account["app_key"]),
            "has_secret": bool(account["app_secret"]),
            "sub_account_id": account["sub_account_id"],
            "scope": account_scope(account["app_key"], account["sub_account_id"]),
            "active": account["id"] == active_id,
            "created_at": account["created_at"],
            "updated_at": account["updated_at"],
        }

    def list_public(self):
        with self._lock:
            return self._active_id, [self._public(a, self._active_id) for a in self._accounts]

    def active_account(self):
        with self._lock:
            for account in self._accounts:
                if account["id"] == self._active_id:
                    return dict(account)
            return None

    def get_secret_account(self, account_id):
        with self._lock:
            for account in self._accounts:
                if account["id"] == account_id:
                    return dict(account)
            return None

    def create(self, *, name, app_key, app_secret, sub_account_id="", activate=True):
        clean_name = _validate_name(name)
        clean_key = _validate_ascii_token(app_key, "妙手 AppKey", max_len=256, required=True)
        clean_secret = _validate_ascii_token(app_secret, "妙手 AppSecret", max_len=512, required=True)
        clean_sub = _validate_ascii_token(sub_account_id, "子账号 ID", max_len=100, required=False)
        new_scope = account_scope(clean_key, clean_sub)
        with self._lock:
            for existing in self._accounts:
                if account_scope(existing["app_key"], existing["sub_account_id"]) == new_scope:
                    raise LookupError("已存在相同的妙手 AppKey 与子账号配置，请直接编辑或切换该账号。")
            stamp = now()
            account = {
                "id": uuid4().hex,
                "name": clean_name,
                "app_key": clean_key,
                "app_secret": clean_secret,
                "sub_account_id": clean_sub,
                "created_at": stamp,
                "updated_at": stamp,
            }
            self._accounts.append(account)
            if activate or self._active_id is None:
                self._active_id = account["id"]
            self._persist()
            return dict(account)

    def update(self, account_id, *, name=None, app_key=None, app_secret=None, sub_account_id=None, activate=False):
        with self._lock:
            target = next((a for a in self._accounts if a["id"] == account_id), None)
            if target is None:
                raise KeyError("未找到该妙手账号配置。")
            clean_name = _validate_name(name) if name is not None else target["name"]
            if app_key is None or (isinstance(app_key, str) and not app_key.strip()):
                clean_key = target["app_key"]
            else:
                clean_key = _validate_ascii_token(app_key, "妙手 AppKey", max_len=256, required=True)
            if app_secret is None or (isinstance(app_secret, str) and not app_secret.strip()):
                clean_secret = target["app_secret"]
            else:
                clean_secret = _validate_ascii_token(app_secret, "妙手 AppSecret", max_len=512, required=True)
            if sub_account_id is None:
                clean_sub = target["sub_account_id"]
            else:
                clean_sub = _validate_ascii_token(sub_account_id, "子账号 ID", max_len=100, required=False)
            new_scope = account_scope(clean_key, clean_sub)
            for other in self._accounts:
                if other["id"] != account_id and account_scope(other["app_key"], other["sub_account_id"]) == new_scope:
                    raise LookupError("另一条保存的配置已使用相同的妙手 AppKey 与子账号 ID。")
            updated = {
                **target,
                "name": clean_name,
                "app_key": clean_key,
                "app_secret": clean_secret,
                "sub_account_id": clean_sub,
                "updated_at": now(),
            }
            idx = self._accounts.index(target)
            self._accounts[idx] = updated
            if activate:
                self._active_id = account_id
            self._persist()
            return dict(updated)

    def activate(self, account_id):
        with self._lock:
            target = next((a for a in self._accounts if a["id"] == account_id), None)
            if target is None:
                raise KeyError("未找到该妙手账号配置。")
            self._active_id = account_id
            self._persist()
            return dict(target)

    def delete(self, account_id):
        with self._lock:
            target = next((a for a in self._accounts if a["id"] == account_id), None)
            if target is None:
                raise KeyError("未找到该妙手账号配置。")
            was_active = self._active_id == account_id
            self._accounts = [a for a in self._accounts if a["id"] != account_id]
            if was_active:
                self._active_id = self._accounts[0]["id"] if self._accounts else None
            self._persist()
            return was_active, self.active_account()
