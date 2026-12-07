"""真实 Edge 浏览器验收：只操作临时 SQLite，不连接 QQ 或模型。"""
from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
from pipeline import Engine
from server import App, make_server
from store import Store


class BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch(channel="msedge", headless=True)
        except Exception:
            cls.playwright.stop()
            raise
        cls.shots = PROJECT_ROOT / "artifacts" / "screenshots"
        cls.shots.mkdir(parents=True, exist_ok=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="noticehub-browser-")
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "browser.sqlite3")
        self.addCleanup(self.store.close)
        now = dt.datetime.now().replace(microsecond=0)
        self.today = now.strftime("%Y-%m-%d")
        self.due = (now + dt.timedelta(days=1)).replace(hour=18, minute=0, second=0).isoformat()
        self.report = self.store.create_task(summary="完成数据结构实验报告", deadline=now.replace(hour=20, minute=0, second=0).isoformat())
        self.finished = self.store.create_task(summary="提交课程选题", deadline=now.replace(hour=9, minute=0, second=0).isoformat())
        self.store.change_task_status(self.finished["id"], "done", now.isoformat())
        self.overdue = self.store.create_task(summary="补交小组资料", deadline=(now - dt.timedelta(days=2)).isoformat())
        for mid, text in (("exam", "请各位同学确认考试安排，并在明天下午前提交回执。"),
                          ("noise", "<img src=x onerror=window.injected=1><script>window.injected=2</script>"),
                          ("chat", "周末一起吃饭吗")):
            self.store.add_message(msg_id=mid, group_id="12345", sender="课程助教", text=text, ts=now.isoformat())
        engine = Engine(self.store, None, 10)
        app = App(token="test-ingest", web_token="test-web", groups=frozenset({"12345"}),
                  store=self.store, engine=engine, window_minutes=10, bind_host="127.0.0.1")
        self.server = make_server("127.0.0.1", 0, app)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(lambda: self.thread.join(timeout=5))
        self.addCleanup(self.server.shutdown)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.context = self.browser.new_context(viewport={"width": 1440, "height": 1000}, accept_downloads=True)
        self.addCleanup(self.context.close)
        self.context.add_cookies([{"name": "noticehub_token", "value": "test-web", "url": self.origin}])
        self.page = self.context.new_page()
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.set_default_timeout(7000)
        self.page.goto(self.origin)
        expect(self.page.locator("#stat-open")).to_have_text("2")

    def tearDown(self):
        self.assertEqual(self.errors, [], "浏览器不得出现未处理的脚本异常")

    def view(self, name):
        self.page.locator(f'nav [data-view="{name}"]').click()
        expect(self.page.locator(f"#view-{name}")).to_be_visible()
        self.page.wait_for_function("() => state.loaded && !document.querySelector('.view:not([hidden]) .skeleton')")

    def task(self, task_id):
        return self.page.locator(f"#task-{task_id}")

    def more(self, task_id, name):
        card = self.task(task_id)
        card.locator(".more-menu > summary").click()
        card.get_by_role("button", name=name, exact=True).click()

    def api_task(self, summary):
        return next(task for task in self.store.tasks("all") if task["summary"] == summary)

    def test_promote_edit_pin_complete_restore_calendar_export_and_delete(self):
        self.view("inbox")
        self.page.locator("#inbox-search").fill("考试安排")
        self.page.locator("#inbox-filters").get_by_role("button", name="筛选", exact=True).click()
        expect(self.page.locator(".message-card")).to_have_count(1)
        self.page.get_by_role("button", name="转成待办", exact=True).click()
        self.page.locator("#edit-summary").fill("核对操作系统考试安排")
        self.page.locator("#edit-deadline").fill(self.due)
        self.page.locator("#task-save").click()
        expect(self.page.locator("#task-dialog")).not_to_be_visible()
        expect(self.page.locator("#view-tasks")).to_be_visible()
        task = self.api_task("核对操作系统考试安排")
        expect(self.task(task["id"])).to_be_focused()
        self.assertEqual(sum(t["msg_id"] == "exam" for t in self.store.tasks("all")), 1)
        self.more(task["id"], "编辑待办")
        self.page.locator("#edit-summary").fill("确认考试时间并提交回执")
        self.page.locator("#task-save").click()
        expect(self.task(task["id"])).to_contain_text("确认考试时间并提交回执")
        self.more(task["id"], "置顶事项")
        expect(self.page.locator("#pinned-list")).to_contain_text("确认考试时间并提交回执")
        self.task(task["id"]).get_by_role("button", name="完成", exact=True).click()
        expect(self.task(task["id"])).to_have_class("task-card is-done")
        self.assertEqual(self.api_task("确认考试时间并提交回执")["pinned"], 0)
        self.task(task["id"]).get_by_role("button", name="恢复", exact=True).click()
        expect(self.task(task["id"]).get_by_role("button", name="完成", exact=True)).to_be_visible()
        self.view("calendar")
        date = self.due[:10]
        self.page.get_by_role("button", name=f"{date}，1 件事项", exact=True).click()
        expect(self.page.locator("#calendar-day-list")).to_contain_text("确认考试时间并提交回执")
        with self.page.expect_download() as download:
            self.page.locator("#download-calendar").click()
        content = Path(download.value.path()).read_text(encoding="utf-8")
        self.assertIn(f"UID:task-{task['id']}@qctd", content)
        self.assertIn("确认考试时间并提交回执", content)
        self.view("tasks")
        self.page.locator("#task-status").select_option("all")
        self.more(task["id"], "删除待办")
        self.page.locator("#confirm-submit").click()
        expect(self.task(task["id"])).to_have_count(0)
        self.assertFalse(any(t["id"] == task["id"] for t in self.store.tasks("all")))
        message = self.store.message_page("all", q="考试安排")["messages"][0]
        self.assertIsNone(message["task_id"])

    def test_new_task_and_bulk_operations_respect_current_filter(self):
        self.page.locator("#new-task").click()
        self.page.locator("#edit-summary").fill("小组核对清单")
        self.page.locator("#task-save").click()
        expect(self.page.locator("#task-dialog")).not_to_be_visible()
        task = self.api_task("小组核对清单")
        self.page.locator("#task-search").fill("小组")
        expect(self.page.locator("#task-list .task-card")).to_have_count(2)
        self.page.locator("#tasks-select-all").check()
        expect(self.page.locator("#task-selection-count")).to_have_text("已选择 2 件")
        self.page.locator("#bulk-done").click()
        expect(self.page.locator("#task-bulk")).not_to_be_visible()
        self.assertEqual(self.api_task("小组核对清单")["status"], "done")
        self.assertEqual(self.api_task("补交小组资料")["status"], "done")
        self.assertEqual(self.api_task("完成数据结构实验报告")["status"], "open")
        self.page.locator("#task-status").select_option("done")
        self.page.locator("#tasks-select-all").check()
        self.page.locator("#bulk-reopen").click()
        expect(self.page.locator("#task-bulk")).not_to_be_visible()
        self.assertEqual(self.api_task("小组核对清单")["status"], "open")
        self.page.locator("#task-status").select_option("open")
        self.page.locator("#tasks-select-all").check()
        self.page.locator("#bulk-delete").click()
        expect(self.page.locator("#confirm-text")).to_contain_text("2 件待办")
        self.page.locator("#confirm-submit").click()
        expect(self.page.locator("#confirm-dialog")).not_to_be_visible()
        self.assertFalse(any(t["id"] == task["id"] for t in self.store.tasks("all")))
        self.assertTrue(any(t["id"] == self.report["id"] for t in self.store.tasks("all")))

    def test_message_search_pagination_selection_and_xss(self):
        now = dt.datetime.now().isoformat(timespec="seconds")
        for index in range(25):
            self.store.add_message(msg_id=f"page-{index:02}", group_id="67890", sender="班长",
                                   text=f"分页验收消息 {index}", ts=now)
        self.view("inbox")
        expect(self.page.locator("#inbox-group option")).to_have_count(4)
        self.page.locator("#inbox-search").fill("分页验收消息")
        self.page.locator("#inbox-filters").get_by_role("button", name="筛选", exact=True).click()
        expect(self.page.locator(".message-card")).to_have_count(20)
        self.page.locator("#messages-next").click()
        expect(self.page.locator(".message-card")).to_have_count(5)
        self.page.locator("#messages-select-all").check()
        self.page.locator("#messages-delete").click()
        self.page.locator("#confirm-submit").click()
        expect(self.page.locator("#confirm-dialog")).not_to_be_visible()
        expect(self.page.locator("#message-page")).to_have_text("1 / 1 页")
        self.assertEqual(self.store.message_page("all", q="分页验收消息")["total"], 20)
        self.page.locator("#inbox-search").fill("<img")
        self.page.locator("#inbox-filters").get_by_role("button", name="筛选", exact=True).click()
        expect(self.page.locator(".message-card")).to_have_count(1)
        self.assertIsNone(self.page.evaluate("window.injected"))
        expect(self.page.locator("#message-list img, #message-list script")).to_have_count(0)

    def test_editor_settings_and_expansion_survive_refresh(self):
        self.task(self.report["id"]).locator("details.source > summary").click()
        self.page.evaluate("refresh()")
        expect(self.task(self.report["id"]).locator("details.source")).to_have_attribute("open", "")
        self.more(self.report["id"], "编辑待办")
        self.page.locator("#edit-summary").fill("尚未保存的输入")
        self.page.evaluate("refresh()")
        expect(self.page.locator("#edit-summary")).to_have_value("尚未保存的输入")
        self.page.locator('[data-close="task-dialog"]').first.click()
        self.view("settings")
        expect(self.page.locator("#model-fields")).to_be_enabled()
        self.page.locator("#model-name").fill("未保存模型名称")
        self.page.locator("#refresh").click()
        expect(self.page.locator("#model-name")).to_have_value("未保存模型名称")
        self.page.locator("#model-save").click()
        expect(self.page.locator("#model-result")).to_contain_text("设置已保存")
        self.assertEqual(self.store.get_llm_settings()["model"], "未保存模型名称")
        self.assertFalse(self.store.get_llm_settings()["enabled"])

    def test_failed_promote_retains_input_and_does_not_report_success(self):
        self.view("inbox")
        self.page.locator("#inbox-search").fill("考试安排")
        self.page.locator("#inbox-filters").get_by_role("button", name="筛选", exact=True).click()
        expect(self.page.locator(".message-card")).to_have_count(1)
        self.page.get_by_role("button", name="转成待办", exact=True).click()
        self.page.locator("#edit-summary").fill("请保留这段输入")
        self.page.route("**/api/messages/promote", lambda route: route.fulfill(status=500, content_type="application/json", body=json.dumps({"ok": False, "error": "写入失败，请重试"})))
        self.page.locator("#task-save").click()
        expect(self.page.locator("#task-dialog-error")).to_have_text("写入失败，请重试")
        expect(self.page.locator("#edit-summary")).to_have_value("请保留这段输入")
        expect(self.page.locator("#view-inbox")).to_be_visible()
        self.assertEqual(len(self.store.tasks("all")), 3)
        self.page.unroute("**/api/messages/promote")
        self.page.locator("#task-save").click()
        expect(self.page.locator("#task-dialog")).not_to_be_visible()
        self.assertEqual(sum(t["msg_id"] == "exam" for t in self.store.tasks("all")), 1)

    def test_readback_failure_is_not_claimed_as_success(self):
        self.page.route("**/api/tasks?status=all", lambda route: route.fulfill(status=503, content_type="application/json", body='{"ok":false,"error":"读取暂时失败"}'))
        self.task(self.report["id"]).get_by_role("button", name="完成", exact=True).click()
        expect(self.page.locator("#feedback")).to_contain_text("操作已提交，但未能重新读取结果")
        expect(self.page.locator("#toast")).not_to_be_visible()
        self.assertEqual(self.api_task("完成数据结构实验报告")["status"], "done")
        self.page.unroute("**/api/tasks?status=all")
        self.page.locator("#refresh").click()
        expect(self.task(self.report["id"])).to_have_count(0)
        expect(self.page.locator("#feedback")).to_be_visible()

    def test_save_response_without_database_effect_is_not_success(self):
        self.page.locator("#new-task").click()
        self.page.locator("#edit-summary").fill("服务未写入的事项")
        fake = {"ok": True, "task": {**self.report, "summary": "服务未写入的事项", "deadline": ""}}
        self.page.route("**/api/tasks", lambda route: route.fulfill(status=200, content_type="application/json", body=json.dumps(fake)))
        self.page.locator("#task-save").click()
        expect(self.page.locator("#task-dialog-error")).to_contain_text("操作结果与预期不一致")
        expect(self.page.locator("#task-dialog")).to_be_visible()
        expect(self.page.locator("#edit-summary")).to_have_value("服务未写入的事项")
        expect(self.page.locator("#toast")).not_to_be_visible()
        self.assertEqual(len(self.store.tasks("all")), 3)

    def test_stale_inbox_response_does_not_overwrite_new_view(self):
        held = []
        self.page.route("**/api/messages?*", lambda route: held.append(route))
        with self.page.expect_request("**/api/messages?*"):
            self.page.locator('nav [data-view="inbox"]').click()
        self.page.locator('nav [data-view="calendar"]').click()
        expect(self.page.locator("#calendar-grid button")).to_have_count(42)
        self.assertEqual(len(held), 1)
        held[0].fulfill(status=200, content_type="application/json", body='{"messages":[],"total":999,"groups":[]}')
        self.page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        expect(self.page.locator("#view-calendar")).to_be_visible()
        expect(self.page.locator("#page-title")).to_have_text("日历日程")
        self.assertNotEqual(self.page.evaluate("state.messageTotal"), 999)

    def test_overview_and_calendar_are_independent_of_task_filters(self):
        expect(self.page.locator("#stat-today")).to_have_text("2")
        expect(self.page.locator("#stat-progress")).to_have_text("50%")
        expect(self.page.locator("#today-progress")).to_have_attribute("value", "50")
        self.page.locator("#task-search").fill("不存在的事项")
        expect(self.page.locator("#task-list .task-card")).to_have_count(0)
        expect(self.page.locator("#stat-today")).to_have_text("2")
        self.view("calendar")
        self.page.get_by_role("button", name=f"{self.today}，2 件事项", exact=True).click()
        expect(self.page.locator("#calendar-day-list .task-card")).to_have_count(2)
        self.page.locator("#calendar-prev").click()
        self.page.locator("#calendar-today").click()
        expect(self.page.locator("#calendar-day-title")).to_contain_text(self.today.replace("-", "/"))
        self.page.evaluate("Object.defineProperty(navigator, 'clipboard', {value: {writeText: async () => {throw new Error('denied')}}})")
        self.page.locator("#copy-calendar").click()
        expect(self.page.locator("#calendar-url-wrap")).to_be_visible()
        expect(self.page.locator("#calendar-url")).to_have_value(self.origin + "/calendar.ics?token=test-web")

    def test_real_http_source_settings_and_sync_drive_task_and_calendar(self):
        from sources.manager import SourceManager
        from sources.base import Batch
        class FixtureDriver:
            def test(self, config):
                return {'message': '测试夹具已校验。'}
            def groups(self, config):
                return [{'id': 'class1', 'name': '微信群课程'}]
            def read(self, config, cursor):
                return Batch([{'msg_id': 'wechat:fixture:1', 'group_id': 'class1', 'group_name': '微信群课程',
                               'sender': '测试助教', 'text': '请各位同学明天18:00前提交微信回执。',
                               'ts': '2026-12-07T09:00:00', 'deadline': self_due}], {'position': 1})
        self_due = self.due
        self.server.app.sources = SourceManager(self.store, drivers={'wechat': FixtureDriver()})
        self.view('settings')
        self.page.locator('#source-wechat > summary').click()
        expect(self.page.locator('#source-wechat-fields')).to_be_enabled()
        self.page.locator('#source-wechat-path').fill('fixture-only')
        self.page.locator('#source-wechat-key').fill('a' * 64)
        self.page.locator('#source-wechat-confirm').check()
        self.page.locator('#source-wechat-read-groups').click()
        expect(self.page.locator('#source-wechat-choices')).to_contain_text('微信群课程')
        self.page.locator('#source-wechat-choices input').check()
        self.page.locator('#source-wechat-enabled').check()
        self.page.locator('#source-wechat-settings').click()
        expect(self.page.locator('#source-wechat-result')).to_contain_text('已保存')
        expect(self.page.locator('#source-wechat-key')).to_have_value('')
        self.page.locator('#source-wechat-sync').click()
        expect(self.page.locator('#source-wechat-result')).to_contain_text('实际新增 1 条')
        self.assertEqual(self.store.message_page('all', source='wechat')['total'], 1)
        self.view('inbox')
        self.page.locator('#inbox-source').select_option('wechat')
        expect(self.page.locator('.message-card')).to_have_count(1)
        expect(self.page.locator('.message-card')).to_contain_text('微信群课程')
        self.page.locator('#process-now').click()
        expect(self.page.locator('#window-status')).to_contain_text('0 条消息待处理')
        task = self.api_task('请各位同学明天18:00前提交微信回执。')
        self.assertEqual(task['source'], 'wechat')
        self.assertEqual(task['deadline'], self_due)
        self.view('calendar')
        self.page.get_by_role('button', name=f'{self_due[:10]}，2 件事项', exact=True).click()
        expect(self.page.locator('#calendar-day-list')).to_contain_text('微信回执')

    def test_process_window_creates_tasks_and_digest_without_model(self):
        self.view("inbox")
        self.page.locator("#process-now").click()
        expect(self.page.locator("#window-status")).to_contain_text("0 条消息待处理")
        self.assertEqual(self.store.counts()["pending"], 0)
        self.assertEqual(sum(task["msg_id"] == "exam" for task in self.store.tasks("all")), 1)
        self.assertEqual(len(self.store.tasks("all")), 4)
        self.assertEqual(self.store.message_page("silent")["total"], 2)
        self.view("digests")
        expect(self.page.locator(".digest-card")).to_have_count(1)
        expect(self.page.locator(".digest-card")).to_contain_text("3 条消息")
        self.assertEqual(self.store.digests()[0]["task_count"], 1)

    def test_desktop_mobile_visuals_and_keyboard(self):
        self.page.screenshot(path=str(self.shots / "desktop-tasks.png"), full_page=True)
        self.page.locator("#new-task").focus()
        self.page.keyboard.press("Enter")
        expect(self.page.locator("#task-dialog")).to_be_visible()
        self.page.keyboard.press("Escape")
        expect(self.page.locator("#task-dialog")).not_to_be_visible()
        self.view("calendar")
        self.page.screenshot(path=str(self.shots / "desktop-calendar.png"), full_page=True)
        for width in (390, 320):
            self.page.set_viewport_size({"width": width, "height": 844})
            for view in ("tasks", "inbox", "calendar", "digests", "settings"):
                self.view(view)
                if view == "settings":
                    expect(self.page.locator("#model-fields")).to_be_enabled()
                self.assertTrue(self.page.evaluate("document.documentElement.scrollWidth <= innerWidth"), f"{width}px 的 {view} 不得横向溢出")
                if width == 390 and view in ("tasks", "inbox", "calendar"):
                    self.page.screenshot(path=str(self.shots / f"mobile-{view}.png"), full_page=True)
        self.assertEqual(self.page.locator('a[href*="donat"],a[href*="sponsor"]').count(), 0)


if __name__ == "__main__":
    unittest.main()
