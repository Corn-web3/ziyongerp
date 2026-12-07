"""Same-origin local API and production React bundle, using the Python standard library."""
import argparse
import fcntl
import json
import mimetypes
import os
import re
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .storage import Store
from .workbench import RequestError, Workbench
from .writeback_repair import WritebackRepairAgent

ROOT = Path(__file__).resolve().parents[1]
PRODUCT = re.compile(r"/api/products/([0-9a-f]{32})(/run|/rerun|/resolve|/original|/attributes|/writeback|/preflight|/images)?")
ACCOUNT = re.compile(r"/api/miaoshou/accounts/([0-9a-f]{32})(/activate|/delete)?")
LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def read_env(path):
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            entry = line.strip()
            if not entry or entry.startswith("#"):
                continue
            key, sep, value = entry.partition("=")
            if sep and re.fullmatch(r"[A-Z][A-Z0-9_]*", key.strip()):
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                os.environ.setdefault(key.strip(), value)


def make_handler(app, dist, token_path, env_managed=False):
    config_lock = threading.Lock()

    def configure(body):
        if app.mode != "live":
            raise RequestError("演示模式使用本地工作流", 409)
        token = body.get("token", "") if isinstance(body, dict) else ""
        if (not isinstance(token, str) or not 1 <= len(token) <= 2048 or
                not token.isascii() or any(not 33 <= ord(c) <= 126 for c in token)):
            raise RequestError("请输入有效的扣子 API 访问令牌")
        with config_lock:
            if env_managed:
                raise RequestError("当前令牌来自环境配置，请在服务端修改后重启", 409)
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", dir=token_path.parent, delete=False) as f:
                    temporary = Path(f.name)
                    f.write(token)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(f.name, token_path)
            except OSError:
                raise RequestError("无法保存令牌，请检查工作台数据目录的写入权限", 500)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            app.workflow.token = token
        return {"saved": True}

    class Handler(BaseHTTPRequestHandler):
        server_version = "MiaoshouWorkbench"

        def send_bytes(self, status, body, content_type):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store" if "/assets/" not in self.path else "public, max-age=86400")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def reply(self, result, status=200):
            self.send_bytes(status, json.dumps(result, ensure_ascii=False).encode(), "application/json; charset=utf-8")

        def handle_request(self):
            try:
                host = urlsplit("//" + self.headers.get("Host", "")).hostname
                if host not in LOOPBACK:
                    raise RequestError("工作台仅支持本机访问", 403)
                path = unquote(urlsplit(self.path).path)
                match = PRODUCT.fullmatch(path)
                account_match = ACCOUNT.fullmatch(path)
                if self.command == "POST":
                    origin = self.headers.get("Origin")
                    if origin and urlsplit(origin).hostname not in LOOPBACK:
                        raise RequestError("请求来源无效", 403)
                    if self.headers.get_content_type() != "application/json":
                        raise RequestError("请使用 JSON 请求", 415)
                    try:
                        size = int(self.headers.get("Content-Length", 0))
                    except ValueError:
                        raise RequestError("无效的请求长度")
                    is_resolve = match and match.group(2) == "/resolve"
                    images = match and match.group(2) == "/images"
                    limit = 7 * 1024 * 1024 if images else 2 * 1024 * 1024 if is_resolve else 4096
                    if path == "/api/guide-settings":
                        limit = 16 * 1024
                    elif match and match.group(2) in ("/run", "/rerun"):
                        limit = 64 * 1024
                    if not 0 <= size <= limit:
                        raise RequestError("请求体过大", 413)
                    body = json.loads(self.rfile.read(size)) if size else {}
                    if path == "/api/coze/stop-all":
                        if body != {}:
                            raise RequestError("全部停止无需参数。")
                        return self.reply(app.stop_all())
                    if path == "/api/config/coze":
                        return self.reply(configure(body))
                    if path == "/api/miaoshou/accounts":
                        return self.reply(app.create_miaoshou_account(body))
                    if path == "/api/miaoshou/accounts/test":
                        return self.reply(app.test_miaoshou_account(body))
                    if account_match:
                        aid, sub = account_match.group(1), account_match.group(2)
                        if sub == "/activate":
                            if body != {}:
                                raise RequestError("此操作无需参数")
                            return self.reply(app.activate_miaoshou_account(aid))
                        if sub == "/delete":
                            if body != {}:
                                raise RequestError("此操作无需参数")
                            return self.reply(app.delete_miaoshou_account(aid))
                        return self.reply(app.update_miaoshou_account(aid, body))
                    if path == "/api/guide-settings":
                        return self.reply(app.configure_guide(body))
                    if path == "/api/image-settings":
                        return self.reply(app.configure_images(body))
                    if images:
                        return self.reply(app.change_images(match.group(1), body))
                    if is_resolve:
                        if not isinstance(body, dict):
                            raise RequestError("恢复操作需要 JSON 对象")
                        return self.reply(app.resolve(match.group(1), body))
                    if match and match.group(2) == "/preflight":
                        return self.reply(app.preflight(match.group(1), body), 202)
                    if match and match.group(2) == "/writeback":
                        return self.reply(app.writeback(match.group(1), body))
                    if match and match.group(2) == "/rerun":
                        return self.reply(app.rerun(match.group(1), body), 202)
                    if match and match.group(2) == "/run":
                        if not isinstance(body, dict) or set(body) - {"template_choice", "sale_size_choice"}:
                            raise RequestError("执行参数有误。")
                        uid = match.group(1)
                        return self.reply(app.run(uid, body) if body else app.run(uid), 202)
                    if path == "/api/template-audit/open":
                        return self.reply(app.open_editor(body))
                    if path == "/api/sync":
                        if body != {}:
                            raise RequestError("此操作无需参数")
                        app.sync()
                        return self.reply({"accepted": True}, 202)
                elif path == "/api/products":
                    return self.reply({**app.listing(), "coze_env_managed": env_managed})
                elif path == "/api/miaoshou/accounts":
                    state = app.miaoshou_accounts_state()
                    if state is None:
                        raise RequestError("当前模式不支持管理妙手账号。", 409)
                    return self.reply(state)
                elif path == "/api/guide-settings":
                    return self.reply(app.guide_settings())
                elif path == "/api/image-settings":
                    return self.reply(app.image_settings())
                elif match and match.group(2) == "/original":
                    return self.reply(app.original(match.group(1)))
                elif match and match.group(2) == "/attributes":
                    return self.reply(app.attributes(match.group(1)))
                elif match and not match.group(2):
                    return self.reply(app.detail(match.group(1)))
                elif not path.startswith("/api/"):
                    file = (dist / ("index.html" if path == "/" else path.lstrip("/"))).resolve()
                    if dist in file.parents and file.is_file():
                        mime = mimetypes.guess_type(file)[0] or "application/octet-stream"
                        return self.send_bytes(200, file.read_bytes(), mime)
                    if path == "/":
                        raise RequestError("请先在 frontend 下运行 npm ci 和 npm run build", 503)
                raise RequestError("未找到该地址", 404)
            except KeyError:
                self.reply({"error": "当前账号的商品列表中没有这件草稿"}, 404)
            except RequestError as exc:
                result = {"error": str(exc)}
                if exc.code:
                    result["code"] = exc.code
                if exc.template is not None:
                    result["template"] = exc.template
                if exc.writeback is not None:
                    result["writeback"] = exc.writeback
                self.reply(result, exc.status)
            except (json.JSONDecodeError, UnicodeError, ValueError):
                self.reply({"error": "请求格式无效"}, 400)
            except (ConnectionResetError, BrokenPipeError):
                pass
            except Exception as exc:
                sys.stderr.write(f"工作台请求处理异常 ({type(exc).__name__})\n")
                self.reply({"error": "处理请求失败，请重试"}, 500)

        do_GET = handle_request
        do_HEAD = handle_request
        do_POST = handle_request

        def log_message(self, fmt, *args):
            # Polling is routine. Avoid logging request URLs or product information.
            if len(args) > 1 and str(args[1]).startswith("5"):
                sys.stderr.write("工作台接口请求失败 (%s)\n" % args[1])

    return Handler


def main():
    read_env(ROOT / ".env")
    parser = argparse.ArgumentParser(description="妙手商品生成工作台")
    parser.add_argument("--demo", action="store_true", help="使用隔离的本地演示商品")
    parser.add_argument("--port", default=int(os.getenv("WORKBENCH_PORT", "8786")), type=int)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    args = parser.parse_args()
    os.umask(0o077)
    args.data_dir.mkdir(parents=True, exist_ok=True)
    mode = "demo" if args.demo else "live"
    db = args.data_dir / (mode + ".sqlite3")
    token_path = args.data_dir / "coze.token"
    server = None
    with (args.data_dir / (mode + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.exit(1, "同一数据目录的工作台已运行，请打开现有页面。\n")
        if args.demo:
            from .demo import DemoCatalog, DemoWorkflow
            catalog = DemoCatalog(db)
            workflow = DemoWorkflow(catalog)
            accounts = None
            env_managed = False
        else:
            from .miaoshou import Miaoshou
            from .miaoshou_accounts import MiaoshouAccountStore
            from .coze import Coze
            accounts = MiaoshouAccountStore(args.data_dir / "miaoshou_accounts.json")
            active = accounts.active_account()
            if active is not None:
                catalog = Miaoshou(
                    app_key=active["app_key"],
                    app_secret=active["app_secret"],
                    sub_account_id=active["sub_account_id"],
                )
            else:
                catalog = Miaoshou(app_key="", app_secret="", sub_account_id="")
            workflow = Coze()
            env_managed = bool(workflow.token)
            if not workflow.token and token_path.exists():
                workflow.token = token_path.read_text().strip()
        app = Workbench(Store(db), catalog, workflow, mode,
                        repair_agent=None if args.demo else WritebackRepairAgent.from_config(),
                        accounts=accounts)
        try:
            server = ThreadingHTTPServer(("127.0.0.1", args.port),
                                         make_handler(app, (ROOT / "frontend/dist").resolve(), token_path, env_managed))
            print(f"妙手商品工作台（{'演示' if args.demo else '真实'}） http://127.0.0.1:{server.server_port}", flush=True)
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            if server:
                server.server_close()
            app.pool.shutdown(wait=True)
            if app.repair_pool is not None:
                app.repair_pool.shutdown(wait=True)


if __name__ == "__main__":
    main()
