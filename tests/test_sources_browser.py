"""三来源前端验收：仅静态文件和 Mock API，不加载后端、配置或真实账号。"""
from __future__ import annotations

import datetime as dt
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

PROJECT_ROOT = Path(__file__).resolve().parents[1]
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/static/app.js": ("static/app.js", "text/javascript; charset=utf-8"),
    "/static/sources.js": ("static/sources.js", "text/javascript; charset=utf-8"),
    "/static/app.css": ("static/app.css", "text/css; charset=utf-8"),
}


class StaticHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        item = STATIC_FILES.get(urlsplit(self.path).path)
        if item is None:
            self.send_error(404)
            return
        data = (PROJECT_ROOT / item[0]).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", item[1])
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_args):
        pass


class SourcesBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch(channel="msedge", headless=True)
        except Exception:
            cls.playwright.stop()
            raise
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), StaticHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.origin = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join(timeout=5)
        cls.server.server_close()
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.local = True
        self.calls = []
        self.fail = {}
        self.sync_count = 0
        self.today = dt.datetime.now().date().isoformat()
        self.sources = {
            source: dict(id=source, name=name, enabled=False, groups=[], interval=interval,
                         path="", uid="", has_key=False, has_salt=False, has_cookie=False,
                         state="disabled", last_error="", last_sync=None, last_count=0, message="")
            for source, name, interval in (("wechat", "微信", 60), ("dingtalk", "钉钉", 60), ("chaoxing", "学习通", 1800))
        }
        self.tasks = []
        for index, source in enumerate(("qq", "wechat", "dingtalk", "chaoxing", "manual"), 1):
            self.tasks.append(dict(id=index, summary=f"{source} 事项", source=source,
                                   group_id="manual" if source == "manual" else "42" if source == "qq" else f"{source}:42",
                                   group_name="同名课程" if source == "chaoxing" else "同名小组",
                                   deadline=self.today + "T18:00:00", status="open", category="action",
                                   source_text="模拟通知正文", sender="课程助教", method="manual" if source == "manual" else "rules",
                                   pinned=False, msg_id=f"{source}:message"))
        self.messages = [dict(msg_id=task["msg_id"], group_id=task["group_id"], source=task["source"],
                              group_name=task["group_name"], text=f'{task["source"]} 模拟通知', sender="课程助教",
                              ts=self.today + "T10:00:00", task_id=None, state="pending", verdict=None,
                              method=None, reason="", score=None) for task in self.tasks if task["source"] != "manual"]
        self.context = self.browser.new_context(viewport={"width": 1440, "height": 1000})
        self.addCleanup(self.context.close)
        self.page = self.context.new_page()
        self.page.set_default_timeout(7000)
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.route("**/api/**", self.mock_api)
        self.page.goto(self.origin)
        expect(self.page.locator("#stat-open")).to_have_text("5")

    def tearDown(self):
        self.assertEqual(self.errors, [], "浏览器不得出现未处理的脚本异常")

    def reply(self, route, payload, status=200):
        route.fulfill(status=status, content_type="application/json", body=json.dumps(payload, ensure_ascii=False))

    def mock_api(self, route):
        request = route.request
        url = urlsplit(request.url)
        query = parse_qs(url.query, keep_blank_values=True)
        body = request.post_data_json if request.method == "POST" else None
        self.calls.append((request.method, url.path, body, query))
        if url.path in self.fail:
            self.reply(route, {"ok": False, "error": self.fail[url.path]}, 503)
            return
        if url.path == "/api/status":
            self.reply(route, dict(open=sum(t["status"] == "open" for t in self.tasks), pending=4,
                                   window_minutes=10, groups=["42"], llm_enabled=False))
        elif url.path == "/api/tasks":
            if request.method == "POST":
                task = {**self.tasks[-1], **body, "id": max(t["id"] for t in self.tasks) + 1,
                        "source": "manual", "group_id": "manual", "group_name": "", "status": "open"}
                if len(task["deadline"]) == 16:
                    task["deadline"] += ":00"
                self.tasks.append(task)
                self.reply(route, {"ok": True, "task": task})
            else:
                self.reply(route, {"tasks": self.tasks})
        elif url.path == "/api/llm-settings":
            self.reply(route, dict(enabled=False, source="none", model="", base_url="", timeout=30, has_key=False))
        elif url.path == "/api/sources":
            views = []
            for view in self.sources.values():
                safe = dict(view)
                if not self.local:
                    safe.pop("path", None)
                    safe.pop("uid", None)
                views.append(safe)
            self.reply(route, {"local": self.local, "sources": views})
        elif url.path.startswith("/api/sources/"):
            _, _, _, source, action = url.path.split("/")
            view = self.sources[source]
            if action == "groups":
                self.reply(route, {"ok": True, "groups": [{"id": "42", "name": "同名小组"}, {"id": "84", "name": "另一门课"}]})
            elif action == "test":
                self.reply(route, {"ok": True, "message": "模拟配置测试通过，尚未保存订阅。"})
            elif action == "settings":
                for name in ("enabled", "groups", "interval", "path", "uid"):
                    if name in body:
                        view[name] = body[name]
                for name in ("key", "salt", "cookie"):
                    if body.get(name):
                        view["has_" + name] = True
                view["state"] = "idle" if view["enabled"] else "disabled"
                self.reply(route, {"ok": True, "source": view})
            elif action == "sync":
                view.update(state="ok", last_sync=self.today + "T12:00:00", last_count=self.sync_count)
                self.reply(route, {"ok": True, "count": self.sync_count})
            elif action == "clear":
                view.update(enabled=False, groups=[], path="", uid="", has_key=False,
                            has_salt=False, has_cookie=False, state="disabled")
                self.reply(route, {"ok": True, "source": view})
            else:
                self.reply(route, {"ok": False, "error": "未知操作"}, 400)
        elif url.path == "/api/messages":
            source = query.get("source", [""])[0]
            group = query.get("group", [""])[0]
            messages = [m for m in self.messages if (not source or m["source"] == source) and (not group or m["group_id"] == group)]
            self.reply(route, {"messages": messages, "total": len(messages),
                               "groups": [m["group_id"] for m in self.messages],
                               "scopes": [{"id": m["group_id"], "source": m["source"], "name": m["group_name"]} for m in self.messages]})
        elif url.path == "/api/messages/promote":
            message = next(m for m in self.messages if m["msg_id"] == body["msg_id"])
            task = {**self.tasks[0], **body, "id": 20, "source": message["source"],
                    "group_id": message["group_id"], "group_name": message["group_name"]}
            self.tasks.append(task)
            message["task_id"] = task["id"]
            self.reply(route, {"ok": True, "task": task, "created": True})
        elif url.path == "/api/digests":
            self.reply(route, {"digests": []})
        else:
            self.reply(route, {"ok": False, "error": "未定义的模拟 API"}, 404)

    def view(self, view):
        self.page.locator(f'nav [data-view="{view}"]').click()
        expect(self.page.locator(f"#view-{view}")).to_be_visible()
        if view == "settings":
            expect(self.page.locator("#source-wechat-fields")).to_be_enabled() if self.local else expect(self.page.locator("#sources-access")).to_contain_text("不是本机")

    def card(self, source):
        self.view("settings")
        self.page.locator(f"#source-{source}").evaluate("element => {element.open = true}")

    def fill(self, source):
        self.card(source)
        if source != "chaoxing":
            self.page.locator(f"#source-{source}-path").fill("C:/mock-only/messages.db")
            self.page.locator(f"#source-{source}-key").fill("a" * (64 if source == "wechat" else 32))
        else:
            self.page.locator("#source-chaoxing-cookie").fill("mock_session=not-a-real-cookie")
        self.page.locator(f"#source-{source}-confirm").check()

    def save(self, source):
        self.fill(source)
        self.page.locator(f"#source-{source}-groups").fill("42")
        self.page.locator(f"#source-{source}-enabled").check()
        self.page.locator(f"#source-{source}-settings").click()
        expect(self.page.locator(f"#source-{source}-result")).to_contain_text("已保存")
        expect(self.page.locator(f"#source-{source}-fields")).to_be_enabled()

    def test_source_cards_responsive_and_screenshots(self):
        self.view('settings')
        self.page.locator('#source-wechat').evaluate('element => {element.open = true}')
        shots = PROJECT_ROOT / 'artifacts/screenshots'
        shots.mkdir(parents=True, exist_ok=True)
        self.page.screenshot(path=str(shots / 'desktop-sources.png'), full_page=True)
        for width in (390, 320):
            self.page.set_viewport_size({'width': width, 'height': 844})
            for source in self.sources:
                self.page.locator(f'#source-{source}').evaluate('element => {element.open = true}')
            self.assertTrue(self.page.evaluate('document.documentElement.scrollWidth <= innerWidth'), f'{width}px 来源配置不得横向溢出')
            if width == 390:
                self.page.screenshot(path=str(shots / 'mobile-sources.png'), full_page=True)

    def test_three_cards_manual_credentials_group_selection_and_save(self):
        self.view("settings")
        expect(self.page.locator(".source-card")).to_have_count(3)
        for source in self.sources:
            with self.subTest(source=source):
                self.fill(source)
                self.page.locator(f"#source-{source}-test").click()
                expect(self.page.locator(f"#source-{source}-result")).to_contain_text("测试通过")
                self.page.locator(f"#source-{source}-groups").fill("")
                self.page.locator(f"#source-{source}-groups",).press("Tab")
                self.page.locator(f"#source-{source}-form").get_by_role("button", name="读取", exact=False).click()
                expect(self.page.locator(f"#source-{source}-choices input")).to_have_count(2)
                expect(self.page.locator(f"#source-{source}-choices input:checked")).to_have_count(0)
                self.page.locator(f"#source-{source}-choice-0").check()
                expect(self.page.locator(f"#source-{source}-groups")).to_have_value("42")
                self.page.locator(f"#source-{source}-enabled").check()
                self.page.locator(f"#source-{source}-settings").click()
                expect(self.page.locator(f"#source-{source}-result")).to_contain_text("已保存")
                self.assertEqual(self.sources[source]["groups"], ["42"])
                calls = [call for call in self.calls if call[1] == f"/api/sources/{source}/settings"]
                self.assertIs(calls[-1][2]["enabled"], True)
                self.assertIs(calls[-1][2]["confirm"], True)
                self.assertIsInstance(calls[-1][2]["interval"], int)

    def test_zero_sync_reports_actual_zero_and_time_not_received_data(self):
        self.save("wechat")
        self.page.locator("#source-wechat-sync").click()
        result = self.page.locator("#source-wechat-result")
        expect(result).to_contain_text("实际新增 0 条")
        expect(result).to_contain_text("完成时间")
        self.assertNotIn("拉到数据", result.inner_text())
        expect(self.page.locator("#source-wechat-status")).to_contain_text(self.today)
        syncs = [call for call in self.calls if call[1] == "/api/sources/wechat/sync"]
        self.assertEqual(syncs[-1][2], {"confirm": True})

    def test_failed_credentials_remain_and_retry_redacts_error(self):
        self.fill("wechat")
        key = "a" * 64
        self.fail["/api/sources/wechat/test"] = "密钥错误 " + key
        self.page.locator("#source-wechat-test").click()
        expect(self.page.locator("#source-wechat-result")).to_contain_text("核对")
        expect(self.page.locator("#source-wechat-key")).to_have_value(key)
        expect(self.page.locator("#source-wechat-retry")).to_be_visible()
        self.assertNotIn(key, self.page.locator("#source-wechat-result").inner_text())
        del self.fail["/api/sources/wechat/test"]
        self.page.locator("#source-wechat-retry").click()
        expect(self.page.locator("#source-wechat-result")).to_contain_text("测试通过")

    def test_network_and_schema_errors_are_not_cookie_expired(self):
        self.fill("chaoxing")
        self.fail["/api/sources/chaoxing/test"] = "网络连接超时"
        self.page.locator("#source-chaoxing-test").click()
        expect(self.page.locator("#source-chaoxing-result")).to_contain_text("网络异常不代表凭据失效")
        expect(self.page.locator("#source-chaoxing-cookie")).to_have_value("mock_session=not-a-real-cookie")
        self.fill("dingtalk")
        self.fail["/api/sources/dingtalk/test"] = "数据库表结构不兼容"
        self.page.locator("#source-dingtalk-test").click()
        expect(self.page.locator("#source-dingtalk-result")).to_contain_text("客户端版本")

    def test_no_secret_echo_and_refresh_preserves_dirty_forms_and_model(self):
        self.sources["wechat"].update(path="C:/mock-only/saved.db", has_key=True,
                                      key="server-secret-must-not-echo", salt="server-salt-must-not-echo",
                                      cookie="server-cookie-must-not-echo")
        self.card("wechat")
        self.assertNotIn("server-secret-must-not-echo", self.page.locator("body").inner_text())
        expect(self.page.locator("#source-wechat-key")).to_have_value("")
        expect(self.page.locator("#source-wechat-key")).to_have_attribute("placeholder", "已保存，留空不修改")
        self.page.locator("#source-wechat-path").fill("C:/mock-only/unsaved.db")
        self.page.locator("#source-wechat-key").fill("b" * 64)
        self.page.locator("#source-wechat-groups").fill("unsaved-group")
        self.page.locator("#model-name").fill("尚未保存的模型")
        with self.page.expect_response("**/api/sources"):
            self.page.evaluate("document.dispatchEvent(new CustomEvent('noticehub:status', {detail:{view:'settings'}}))")
        expect(self.page.locator("#source-wechat-path")).to_have_value("C:/mock-only/unsaved.db")
        expect(self.page.locator("#source-wechat-key")).to_have_value("b" * 64)
        expect(self.page.locator("#source-wechat-groups")).to_have_value("unsaved-group")
        expect(self.page.locator("#model-name")).to_have_value("尚未保存的模型")

    def test_remote_all_configuration_cards_disabled(self):
        self.local = False
        self.sources["wechat"].update(path="C:/mock-only/private.db", uid="mock-private-uid")
        self.view("settings")
        for source in self.sources:
            self.page.locator(f"#source-{source}").evaluate("element => {element.open = true}")
            expect(self.page.locator(f"#source-{source}-fields")).to_be_disabled()
            expect(self.page.locator(f"#source-{source}-settings")).to_be_disabled()
        expect(self.page.locator("#source-wechat-path")).to_have_value("")
        self.assertFalse(any(call[0] == "POST" for call in self.calls))

    def test_whitelist_confirmation_intervals_and_manual_id_fallback(self):
        self.fill("chaoxing")
        self.page.locator("#source-chaoxing-enabled").check()
        self.page.locator("#source-chaoxing-settings").click()
        expect(self.page.locator("#source-chaoxing-result")).to_contain_text("空订阅名单不接收")
        self.page.locator("#source-chaoxing-groups").fill("42\n84,42")
        self.page.locator("#source-chaoxing-interval").fill("60")
        self.page.locator("#source-chaoxing-settings").click()
        expect(self.page.locator("#source-chaoxing-result")).to_contain_text("1800")
        self.page.locator("#source-chaoxing-interval").fill("1800")
        self.page.locator("#source-chaoxing-confirm").uncheck()
        self.page.locator("#source-chaoxing-settings").click()
        expect(self.page.locator("#source-chaoxing-result")).to_contain_text("请先勾选")
        self.assertFalse(any(call[1].endswith("/settings") for call in self.calls))
        self.page.locator("#source-chaoxing-confirm").check()
        self.page.locator("#source-chaoxing-settings").click()
        expect(self.page.locator("#source-chaoxing-result")).to_contain_text("已保存")
        self.assertEqual(self.sources["chaoxing"]["groups"], ["42", "84"])

    def test_clear_requires_separate_confirmation_and_empty_credentials_reuse(self):
        self.save("wechat")
        expect(self.page.locator("#source-wechat-key")).to_have_value("")
        self.page.locator("#source-wechat-test").click()
        expect(self.page.locator("#source-wechat-result")).to_contain_text("测试通过")
        self.page.locator("#source-wechat-clear").click()
        expect(self.page.locator("#source-clear-dialog")).to_be_visible()
        self.page.locator('#source-clear-dialog button[value="cancel"]').first.click()
        self.assertTrue(self.sources["wechat"]["has_key"])
        self.page.locator("#source-wechat-clear").click()
        self.page.locator("#source-clear-submit").click()
        expect(self.page.locator("#source-wechat-result")).to_contain_text("已清除")
        self.assertFalse(self.sources["wechat"]["has_key"])

    def test_dingtalk_uid_salt_alternative_and_minimum_interval(self):
        self.card("dingtalk")
        self.page.locator("#source-dingtalk-path").fill("C:/mock-only/dingtalk.db")
        self.page.locator("#source-dingtalk-uid").fill("mock-local-uid")
        self.page.locator("#source-dingtalk-salt").fill("s" * 32)
        self.page.locator("#source-dingtalk-confirm").check()
        self.page.locator("#source-dingtalk-interval").fill("29")
        self.page.locator("#source-dingtalk-test").click()
        expect(self.page.locator("#source-dingtalk-result")).to_contain_text("30")
        self.assertFalse(any(call[1] == "/api/sources/dingtalk/test" for call in self.calls))
        self.page.locator("#source-dingtalk-interval").fill("30")
        self.page.locator("#source-dingtalk-test").click()
        expect(self.page.locator("#source-dingtalk-result")).to_contain_text("测试通过")
        call = next(call for call in self.calls if call[1] == "/api/sources/dingtalk/test")
        self.assertEqual(call[2]["key"], "")
        self.assertEqual(call[2]["uid"], "mock-local-uid")
        self.assertEqual(call[2]["salt"], "s" * 32)

    def test_save_without_matching_safe_view_retains_input_not_success(self):
        self.fill("wechat")
        self.page.locator("#source-wechat-groups").fill("42")
        self.page.locator("#source-wechat-enabled").check()
        self.page.route("**/api/sources/wechat/settings", lambda route: self.reply(
            route, {"ok": True, "source": self.sources["wechat"]}))
        self.page.locator("#source-wechat-settings").click()
        expect(self.page.locator("#source-wechat-result")).to_contain_text("保存结果与输入不一致")
        expect(self.page.locator("#source-wechat-key")).to_have_value("a" * 64)
        expect(self.page.locator("#source-wechat-retry")).to_be_visible()
        self.assertNotIn("已保存。", self.page.locator("#source-wechat-result").inner_text())

    def test_platform_filter_isolation_clears_selection_calendar_remains_full(self):
        self.page.locator("#tasks-select-all").check()
        self.page.locator("#task-source").select_option("wechat")
        expect(self.page.locator("#task-list .task-card")).to_have_count(1)
        expect(self.page.locator("#task-list")).to_contain_text("微信群 同名小组")
        expect(self.page.locator("#task-bulk")).not_to_be_visible()
        self.page.locator("#task-source").select_option("chaoxing")
        expect(self.page.locator("#task-list")).to_contain_text("学习通课程 同名课程")
        self.assertNotIn("群 chaoxing:", self.page.locator("#task-list").inner_text())
        self.view("calendar")
        self.page.get_by_role("button", name=f"{self.today}，5 件事项", exact=True).click()
        expect(self.page.locator("#calendar-day-list .task-card")).to_have_count(5)
        self.view("inbox")
        self.page.locator("#messages-select-all").check()
        self.page.locator("#inbox-source").select_option("dingtalk")
        expect(self.page.locator("#message-list .message-card")).to_have_count(1)
        expect(self.page.locator("#message-list")).to_contain_text("钉钉群 同名小组")
        expect(self.page.locator("#message-bulk")).not_to_be_visible()
        expect(self.page.locator("#inbox-group option")).to_have_count(2)
        messages = [call for call in self.calls if call[1] == "/api/messages"]
        self.assertEqual(messages[-1][3]["source"], ["dingtalk"])
        self.page.locator("#inbox-source").select_option("qq")
        expect(self.page.locator("#message-list")).to_contain_text("QQ 群 同名小组")

    def test_promote_across_source_filter_and_manual_task_editor_unchanged(self):
        self.page.locator("#task-source").select_option("qq")
        self.view("inbox")
        self.page.locator("#inbox-source").select_option("chaoxing")
        expect(self.page.locator("#message-list .message-card")).to_have_count(1)
        self.page.get_by_role("button", name="转成待办", exact=True).click()
        self.page.locator("#edit-summary").fill("整理模拟课程通知")
        self.page.locator("#task-save").click()
        expect(self.page.locator("#task-dialog")).not_to_be_visible()
        expect(self.page.locator("#task-20")).to_be_visible()
        expect(self.page.locator("#task-source")).to_have_value("")
        expect(self.page.locator("#task-20")).to_contain_text("学习通课程 同名课程")
        self.page.locator("#new-task").click()
        self.page.locator("#edit-summary").fill("手动补记事项")
        self.page.locator("#task-save").click()
        expect(self.page.locator("#task-dialog")).not_to_be_visible()
        self.page.locator("#task-source").select_option("manual")
        expect(self.page.locator("#task-list")).to_contain_text("手动新建")
        expect(self.page.locator("#task-list")).to_contain_text("手动补记事项")


if __name__ == "__main__":
    unittest.main()
