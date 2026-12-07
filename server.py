"""HTTP 服务：OneBot 上报入口 + 网页 GUI + JSON 接口 + 日历订阅，同一个端口。

两套令牌互相独立：
- 上报令牌（NOTICEHUB_TOKEN）：只能 POST /onebot/event，给 NapCat 用。
- 网页令牌：看待办、改状态、订阅日历。首次用 /?token=... 打开，换成 HttpOnly 的 Cookie 后地址栏里不再带令牌。
  日历订阅 App 发不了 Cookie，所以 /calendar.ics 额外接受 ?token=。其余接口只认 Cookie 或 Bearer 头。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import logging
import re
import urllib.parse
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import ics
from config import ConfigError, LlmConfig, check_llm_settings
from llm import LlmClient, LlmError
from pipeline import Busy, Engine
from receiver import handle_event
from store import Store, StoreError, task_id_value
from sources.base import SourceError
from sources.manager import SourceManager, SourceBusy

LOG = logging.getLogger("noticehub")
MAX_BODY = 1024 * 1024
COOKIE = "noticehub_token"
PAGE = Path(__file__).with_name("index.html")
STATIC = {
    "/static/app.css": (Path(__file__).with_name("static") / "app.css", "text/css; charset=utf-8"),
    "/static/app.js": (Path(__file__).with_name("static") / "app.js", "text/javascript; charset=utf-8"),
    "/static/sources.js": (Path(__file__).with_name("static") / "sources.js", "text/javascript; charset=utf-8"),
}
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]"}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; "
       "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class App:
    """handler 用到的共享状态。"""

    def __init__(self, *, token: str, web_token: str, groups: frozenset[str], store: Store,
                 engine: Engine, window_minutes: int, bind_host: str,
                 env_llm: LlmConfig | None = None, sources: SourceManager | None = None,
                 qq_enabled: bool = True, demo_mode: bool = False) -> None:
        self.token, self.web_token, self.groups = token, web_token, groups
        self.sources = sources or SourceManager(store, demo_mode=demo_mode)
        self.qq_enabled = qq_enabled
        self.store, self.engine, self.window_minutes = store, engine, window_minutes
        self.env_llm = env_llm  # 环境变量里的大模型设置，网页没保存过时生效
        # 只绑本机时校验 Host 头，挡 DNS 重绑定；绑 0.0.0.0 时无法预知域名，不校验
        self.allowed_hosts = LOOPBACK_HOSTS if bind_host in ("127.0.0.1", "localhost", "::1") else None


def _same(a: str, b: str) -> bool:
    # compare_digest 对含非 ASCII 的 str 会抛 TypeError，先转字节
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


class _Handler(BaseHTTPRequestHandler):
    server_version = "noticehub/1.0"

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(30)  # 请求正文不能无限等待，包含最终会被鉴权拒绝的请求。

    def log_message(self, *args: Any) -> None:  # 用自己的 logger，访问日志不打 URL（可能带令牌）
        pass

    @property
    def app(self) -> App:
        return self.server.app  # type: ignore[attr-defined]

    # ---- 输出 ----

    def _send(self, status: int, body: bytes = b"", ctype: str = "application/json; charset=utf-8",
              headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, status: int, payload: Any) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def _error(self, status: int, message: str) -> None:
        self._json(status, {"ok": False, "error": message})

    # ---- 鉴权 ----

    def _bearer_or_cookie(self) -> list[str]:
        found = []
        header = self.headers.get("Authorization", "")
        if header.startswith("Bearer "):
            found.append(header[7:].strip())
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except Exception:  # noqa: BLE001 - 畸形 Cookie 头当作没带
            return found
        if COOKIE in cookie:
            found.append(cookie[COOKIE].value)
        return found

    def _web_ok(self, query_token: str = "") -> bool:
        return any(_same(t, self.app.web_token) for t in [*self._bearer_or_cookie(), query_token] if t)

    def _ingest_ok(self, query: dict[str, list[str]], raw: bytes) -> bool:
        """上报令牌的三种带法：?access_token=、Bearer 头、OneBot 标准的 X-Signature（NapCat 只发这一种）。"""
        token = self.app.token
        header = self.headers.get("Authorization", "")
        given = [*query.get("access_token", []), header.removeprefix("Bearer ").strip()]
        if any(_same(g, token) for g in given if g):
            return True
        signature = self.headers.get("X-Signature", "").strip().lower()
        if signature.startswith("sha1="):
            expected = hmac.new(token.encode("utf-8"), raw, hashlib.sha1).hexdigest()
            return _same(signature[5:], expected)
        return False

    def _host_ok(self) -> bool:
        allowed = self.app.allowed_hosts
        if allowed is None:
            return True
        host = self.headers.get("Host", "")
        name = host.rsplit(":", 1)[0] if not host.endswith("]") else host
        return name in allowed

    # ---- 路由 ----

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        try:
            parts = urllib.parse.urlsplit(self.path)
            query = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
            path = parts.path
            if not self._host_ok():
                return self._error(403, "Host 头不在允许范围内。")
            if method == "GET" and path == "/health":
                return self._json(200, {"ok": True})
            if method == "POST" and path == "/onebot/event":
                return self._onebot(query)
            if method == "GET" and path == "/":
                return self._page(query)
            if method == "GET" and path == "/calendar.ics":
                return self._calendar(query)
            if method == "GET" and path in STATIC:
                return self._static(path)
            if path.startswith("/api/"):
                return self._api(method, path, query)
            self._error(404, "地址不存在，请刷新页面后重试。")
        except SourceBusy as error:
            self._error(409, str(error))
        except SourceError as error:
            self._error(400, str(error))
        except StoreError as error:
            self._error(error.status, str(error))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:  # noqa: BLE001 - 不能把异常细节回给客户端，也不能静默
            LOG.exception("处理请求失败：%s %s", method, self.path.split("?")[0])
            try:
                self._error(500, "服务处理失败，请稍后重试；仍失败时查看服务日志。")
            except OSError:
                pass

    def _read_body(self) -> bytes | None:
        # NapCat 的 Node http.request 不设 Content-Length，正文用 chunked 编码发送
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            return self._read_chunked()
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BODY:
            self._error(400, "请求长度无效或超过 1 MiB，请缩小请求后重试。")
            return None
        return self.rfile.read(length) if length else b""

    def _read_chunked(self) -> bytes | None:
        """按 RFC 9112 读 chunked 正文。大小超限或格式错误都返回 400，不假装读到了数据。"""
        body = bytearray()
        while True:
            line = self.rfile.readline(64 * 1024)
            size_text = line[:-2].split(b";", 1)[0].strip() if line.endswith(b"\r\n") else b""
            if not re.fullmatch(rb"[0-9a-fA-F]+", size_text):
                self._error(400, "分块请求格式错误，请重新发送。")
                return None
            size = int(size_text, 16)
            if size == 0:
                # 跳过 trailer，直到空行
                while True:
                    trailer = self.rfile.readline(64 * 1024)
                    if trailer in (b"\r\n", b""):
                        break
                return bytes(body)
            if len(body) + size > MAX_BODY:
                self._error(400, "请求超过 1 MiB，请缩小请求后重试。")
                return None
            chunk = self.rfile.read(size)
            if len(chunk) != size or self.rfile.read(2) != b"\r\n":
                self._error(400, "分块请求不完整，请重新发送。")
                return None
            body += chunk

    # ---- OneBot ----

    def _onebot(self, query: dict[str, list[str]]) -> None:
        raw = self._read_body()
        if raw is None:
            return
        if not self.app.qq_enabled:
            return self._error(409, 'QQ 接入已关闭，请在本机配置 NOTICEHUB_QQ_ENABLED=1 后重启。')
        if not self._ingest_ok(query, raw):
            return self._error(403, "invalid token")
        try:
            # 严格 UTF-8：宁可 400 让上游发现，也不要把乱码静默写进库
            text = raw.decode("utf-8", errors="strict")
            if "�" in text:
                raise ValueError("replacement character in body")
            payload = json.loads(text)
            if not isinstance(payload, dict):
                raise ValueError("not an object")
        except ValueError as error:
            LOG.warning("拒绝上报：%s", error)
            return self._error(400, f"bad body: {error}")
        try:
            status, body = handle_event(payload, store=self.app.store, groups=self.app.groups)
        except Exception:  # noqa: BLE001 - 入库失败要让上游看到 500，而不是假装成功
            LOG.exception("入库失败")
            return self._error(500, "internal error")
        if status == 204:
            self._send(204)
        else:
            self._json(status, body)

    # ---- 页面与日历 ----

    def _page(self, query: dict[str, list[str]]) -> None:
        given = (query.get("token") or [""])[0]
        if given and _same(given, self.app.web_token):
            # 令牌换成 Cookie，再跳转去掉地址栏里的令牌
            cookie = f"{COOKIE}={self.app.web_token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=31536000"
            return self._send(302, headers={"Location": "/", "Set-Cookie": cookie})
        if not self._web_ok():
            return self._send(401, "需要访问令牌：请用启动日志里打印的完整网址打开（带 ?token=...）。".encode("utf-8"),
                              "text/plain; charset=utf-8")
        try:
            body = PAGE.read_bytes()
        except FileNotFoundError:
            return self._error(404, "页面文件缺失，请检查安装文件后重新打开。")
        self._send(200, body, "text/html; charset=utf-8", {"Content-Security-Policy": CSP})

    def _static(self, path: str) -> None:
        if not self._web_ok():
            return self._error(401, "需要访问令牌，请从启动时的完整网址重新打开。")
        resource, ctype = STATIC[path]
        try:
            body = resource.read_bytes()
        except FileNotFoundError:
            return self._error(404, "页面资源缺失，请检查安装文件后刷新页面。")
        self._send(200, body, ctype, {"Content-Security-Policy": CSP})

    def _calendar(self, query: dict[str, list[str]]) -> None:
        if not self._web_ok((query.get("token") or [""])[0]):
            return self._error(401, "需要访问令牌。")
        body = ics.render(self.app.store.tasks("open")).encode("utf-8")
        self._send(200, body, "text/calendar; charset=utf-8", {"Content-Disposition": 'inline; filename="noticehub.ics"'})

    # ---- JSON 接口 ----

    def _api(self, method: str, path: str, query: dict[str, list[str]]) -> None:
        app = self.app
        raw = b""
        form: dict[str, Any] = {}
        if method == "POST":
            # 先读完受大小和超时限制的正文再拒绝请求，避免 Windows 因未读正文
            # 复位连接，让客户端收不到本应返回的 401/403。此时不解析、更不执行业务。
            body = self._read_body()
            if body is None:
                return
            raw = body
        if not self._web_ok():
            return self._error(401, "需要访问令牌，请从启动时的完整网址重新打开。")
        if method == "POST":
            # 自定义头会让跨站表单/简单请求发不出来，配合 SameSite=Strict 防 CSRF
            if self.headers.get("X-NOTICEHUB") != "1":
                return self._error(403, "缺少 X-NOTICEHUB 头，请刷新页面后重试。")
            parsed = self._form(raw)
            if parsed is None:
                return
            form = parsed

        if path.startswith('/api/sources'):
            return self._source_api(method, path, form)
        if method == "GET" and path == "/api/status":
            return self._json(200, self._status())
        if method == "GET" and path == "/api/tasks":
            status = (query.get("status") or ["open"])[0]
            if status not in ("open", "done", "all"):
                return self._error(400, "status 只能是 open / done / all。")
            return self._json(200, {"tasks": app.store.tasks(status)})
        if method == "GET" and path == "/api/digests":
            return self._json(200, {"digests": app.store.digests(self._limit(query, 30))})
        if method == "GET" and path == "/api/messages":
            verdict = (query.get("verdict") or ["silent"])[0]
            if verdict not in ("silent", "task", "pending", "all"):
                return self._error(400, "verdict 只能是 silent / task / pending / all，请重新选择。")
            limit = self._page_number(query, "limit", 50, minimum=1, maximum=200)
            offset = self._page_number(query, "offset", 0, minimum=0, maximum=9223372036854775807)
            return self._json(200, app.store.message_page(
                verdict, limit, q=(query.get("q") or [""])[0],
                group=(query.get("group") or [""])[0], offset=offset, source=(query.get('source') or [''])[0],
            ))
        if method == "GET" and path == "/api/calendar-url":
            return self._json(200, {"path": "/calendar.ics?token=" + urllib.parse.quote(app.web_token, safe="")})
        if method == "GET" and path == "/api/llm-settings":
            return self._json(200, self._llm_view())
        if method == "POST" and path == "/api/llm-settings":
            return self._llm_save(raw)
        if method == "POST" and path == "/api/llm-test":
            return self._llm_test(raw)
        if method == "POST" and path == "/api/llm-clear":
            app.store.clear_llm_settings()
            return self._json(200, {"ok": True, "settings": self._llm_view()})
        if method == "POST" and path == "/api/tick":
            return self._tick()
        if method == "POST" and path == "/api/tasks":
            task = app.store.create_task(summary=form.get("summary"), deadline=form.get("deadline", ""),
                                         category=form.get("category", "action"))
            return self._json(200, {"ok": True, "task": task})
        if method == "POST" and path == "/api/tasks/bulk":
            count = app.store.bulk_tasks(form.get("ids"), form.get("action"))
            return self._json(200, {"ok": True, "count": count})
        if method == "POST" and path == "/api/messages/promote":
            task, created = app.store.promote_message(
                form.get("msg_id"), summary=form.get("summary"), deadline=form.get("deadline", ""),
                category=form.get("category", "action"),
            )
            return self._json(200, {"ok": True, "task": task, "created": created})
        if method == "POST" and path == "/api/messages/delete":
            return self._json(200, {"ok": True, "count": app.store.delete_messages(form.get("ids"))})
        if method == "POST" and path.startswith("/api/tasks/"):
            return self._task_action(path, form)
        self._error(404, "接口不存在，请刷新页面后重试。")

    # 来源凭据与本机文件读取只允许本机、已鉴权且明确确认的操作。
    def _source_api(self, method: str, path: str, form: dict[str, Any]) -> None:
        local = self.client_address[0] in ('127.0.0.1', '::1')
        manager = self.app.sources
        if method == 'GET' and path == '/api/sources':
            return self._json(200, manager.views(local=local))
        pieces = path.split('/')
        if method != 'POST' or len(pieces) != 5 or pieces[3] not in ('wechat', 'dingtalk', 'chaoxing'):
            return self._error(404, '来源接口不存在，请刷新设置页面。')
        if not local or manager.demo_mode:
            return self._error(403, '请在电脑本机的正常服务中配置来源；远程页面和演示模式不读取本机凭据。')
        if form.get('confirm') is not True:
            return self._error(400, '请先确认仅使用本人账号和指定本机数据，再继续。')
        source, action = pieces[3], pieces[4]
        if action in ('test', 'groups'):
            result = manager.probe(source, form, groups=action == 'groups')
            return self._json(200, {'ok': True, **result})
        if action == 'settings':
            return self._json(200, {'ok': True, 'source': manager.save(source, form)})
        if action == 'sync':
            return self._json(200, {'ok': True, 'count': manager.sync(source)})
        if action == 'clear':
            return self._json(200, {'ok': True, 'source': manager.clear(source)})
        self._error(404, '来源操作不存在，请刷新页面。')

    # ---- 大模型设置 ----
    # API Key 只写不读：任何响应都不回显密钥，只告诉网页「有没有」。

    def _form(self, raw: bytes) -> dict[str, Any] | None:
        try:
            data = json.loads(raw.decode("utf-8") or "{}", parse_constant=self._bad_constant)
        except ValueError:
            self._error(400, "请求体不是合法 JSON，请检查输入后重试。")
            return None
        if not isinstance(data, dict):
            self._error(400, "请求体必须是 JSON 对象，请检查输入后重试。")
            return None
        return data

    def _saved_key(self) -> str:
        """库里网页保存的密钥（可能为空，表示沿用环境变量里的）。"""
        saved = self.app.store.get_llm_settings()
        return str(saved.get("api_key") or "") if saved else ""

    def _env_key(self) -> str:
        return self.app.env_llm.api_key if self.app.env_llm else ""

    def _llm_view(self) -> dict[str, Any]:
        saved = self.app.store.get_llm_settings()
        env = self.app.env_llm
        if saved is not None:
            source = "web"
            view = {"enabled": bool(saved.get("enabled")), "base_url": saved.get("base_url", ""),
                    "model": saved.get("model", ""), "timeout": saved.get("timeout", 30),
                    "has_key": bool(saved.get("api_key") or self._env_key())}
        elif env is not None:
            source = "env"
            view = {"enabled": True, "base_url": env.base_url, "model": env.model,
                    "timeout": int(env.timeout), "has_key": True}
        else:
            source = "none"
            view = {"enabled": False, "base_url": "", "model": "", "timeout": 30, "has_key": False}
        return {**view, "source": source}

    def _llm_save(self, raw: bytes) -> None:
        form = self._form(raw)
        if form is None:
            return
        try:
            settings = check_llm_settings(form, self._saved_key(), self._env_key())
        except ConfigError as error:
            return self._error(400, str(error))
        # 库里只存网页里输入的密钥；留空时存空串，运行时再沿用环境变量的密钥
        self.app.store.save_llm_settings(settings)
        self._json(200, {"ok": True, "settings": self._llm_view()})

    def _llm_test(self, raw: bytes) -> None:
        """用表单里的值（不必先保存）发一句极短的请求，确认地址、模型、密钥可用。"""
        form = self._form(raw)
        if form is None:
            return
        try:
            settings = check_llm_settings({**form, "enabled": True}, self._saved_key(), self._env_key())
        except ConfigError as error:
            return self._error(400, str(error))
        key = settings["api_key"] or self._env_key()
        cfg = LlmConfig(settings["base_url"], key, settings["model"], float(settings["timeout"]))
        try:
            reply = LlmClient(cfg, attempts=1).ping()
        except LlmError as error:
            return self._error(502, str(error))
        self._json(200, {"ok": True, "reply": reply, "model": cfg.model})

    @staticmethod
    def _bad_constant(value: str) -> None:
        raise ValueError("JSON 不允许 NaN 或 Infinity")

    @staticmethod
    def _page_number(query: dict[str, list[str]], key: str, default: int, *, minimum: int, maximum: int) -> int:
        text = (query.get(key) or [str(default)])[0]
        if not re.fullmatch(r"[0-9]{1,19}", text):
            raise StoreError(400, f"{key} 必须是整数，请检查分页参数后重试。")
        value = int(text)
        if not minimum <= value <= maximum:
            raise StoreError(400, f"{key} 应在 {minimum} 至 {maximum} 之间，请重新选择。")
        return value

    @staticmethod
    def _limit(query: dict[str, list[str]], default: int) -> int:
        try:
            return max(1, min(200, int((query.get("limit") or [default])[0])))
        except ValueError:
            return default

    def _status(self) -> dict[str, Any]:
        app = self.app
        return {
            **app.store.counts(),
            "window_minutes": app.window_minutes,
            "groups": sorted(app.groups),
            'qq_enabled': app.qq_enabled,
            "next_due": app.engine.next_due(),
            "llm_enabled": app.engine.llm is not None,
            "llm_model": app.engine.llm.cfg.model if app.engine.llm else "",
            "llm_source": self._llm_view()["source"],
            "llm_last_error": app.engine.last_llm_error,
            "now": dt.datetime.now().isoformat(timespec="seconds"),
        }

    def _tick(self) -> None:
        try:
            result = self.app.engine.tick(force=True)
        except Busy as error:
            return self._error(409, str(error))
        self._json(200, {"ok": True, "result": result})

    def _task_action(self, path: str, form: dict[str, Any]) -> None:
        pieces = path.split("/")
        actions = ("done", "reopen", "update", "pin", "delete")
        if len(pieces) != 5 or pieces[4] not in actions:
            return self._error(404, "接口不存在，请刷新页面后重试。")
        if not re.fullmatch(r"[0-9]{1,19}", pieces[3]):
            raise StoreError(400, "待办 ID 必须是正整数，请刷新列表后重试。")
        task_id = task_id_value(int(pieces[3]))
        action, store = pieces[4], self.app.store
        if action == "delete":
            store.delete_task(task_id)
            return self._json(200, {"ok": True})
        if action == "update":
            task = store.update_task(task_id, summary=form.get("summary"), deadline=form.get("deadline", ""),
                                     category=form.get("category", "action"))
        elif action == "pin":
            task = store.pin_task(task_id, form.get("pinned"))
        else:
            task = store.change_task_status(task_id, "done" if action == "done" else "open",
                                            dt.datetime.now().isoformat(timespec="seconds"))
        self._json(200, {"ok": True, "task": task})


def make_server(host: str, port: int, app: App) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), _Handler)
    server.app = app  # type: ignore[attr-defined]
    return server
