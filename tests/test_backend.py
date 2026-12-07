"""隔离临时库与本地 HTTP 验收；不连接 QQ 或模型，不读取实际 data/logs。"""

from __future__ import annotations

import concurrent.futures
from contextlib import closing
import datetime as dt
import http.client
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

# noticehub 同时支持直接运行 main.py，其内部导入沿用同级模块名。
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
import server as web
from pipeline import Engine
from store import SCHEMA, Store, StoreError

NOW = "2026-07-01T10:00:00"


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="noticehub-backend-")
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "test.sqlite3"
        self.store = Store(self.db_path)
        self.addCleanup(self.store.close)

    def message(self, msg_id="m1", **kwargs):
        values = dict(msg_id=msg_id, group_id="123", sender="张同学", text="原消息", ts=NOW)
        values.update(kwargs)
        self.assertTrue(self.store.add_message(**values))

    def error(self, status, fn, *args, **kwargs):
        with self.assertRaises(StoreError) as result:
            fn(*args, **kwargs)
        self.assertEqual(result.exception.status, status)
        self.assertTrue(str(result.exception))

    def digest(self, msg_id):
        return self.store.commit_digest(
            window_start=NOW, window_end=NOW, method="rules", body="测试摘要", now=NOW,
            results=[dict(msg_id=msg_id, is_task=True, summary="规则待办", deadline="", category="action",
                          method="rules", score=3, reason="规则判定")],
        )

    def test_old_schema_migration_preserves_all_records_and_is_repeatable(self):
        path = Path(self.tmp.name) / "old.sqlite3"
        old_schema = SCHEMA.replace("    done_at    TEXT NOT NULL DEFAULT '',\n    pinned     INTEGER NOT NULL DEFAULT 0",
                                    "    done_at    TEXT NOT NULL DEFAULT ''")
        self.assertNotIn("pinned", old_schema)
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(old_schema)
            db.execute("INSERT INTO messages(msg_id,group_id,text,ts) VALUES('old','42','保留原文',?)", (NOW,))
            db.execute("INSERT INTO tasks(msg_id,summary,group_id,created_at) VALUES('old','旧标题','42',?)", (NOW,))
            db.execute("INSERT INTO meta VALUES('web_token','old-token')")
            db.execute("INSERT INTO digests(window_start,window_end,message_count,task_count,method,body,created_at)"
                       " VALUES(?,?,1,1,'rules','旧摘要',?)", (NOW, NOW, NOW))
        for _ in range(2):
            migrated = Store(path)
            try:
                task = migrated.tasks("all")[0]
                self.assertEqual((task["summary"], task["source_text"], task["pinned"]), ("旧标题", "保留原文", 0))
                self.assertEqual(migrated.web_token(), "old-token")
                self.assertEqual(migrated.digests()[0]["body"], "旧摘要")
                self.assertEqual(migrated.message_page("all")["total"], 1)
            finally:
                migrated.close()

    def test_manual_create_edit_pin_complete_reopen_delete_preserves_source(self):
        task = self.store.create_task(summary="  手工待办  ", deadline="2026-07-02T12:30", category="urgent")
        other = self.store.create_task(summary="另一条")
        self.assertNotEqual(task["msg_id"], other["msg_id"])
        self.assertEqual((task["summary"], task["deadline"], task["method"], task["group_id"]),
                         ("手工待办", "2026-07-02T12:30:00", "manual", "manual"))
        self.assertEqual(task["source_text"], "手工待办")
        edited = self.store.update_task(task["id"], summary="编辑后", deadline="", category="info")
        self.assertEqual((edited["summary"], edited["source_text"], edited["deadline"]), ("编辑后", "手工待办", ""))
        self.assertEqual(self.store.pin_task(task["id"], True)["pinned"], 1)
        self.error(400, self.store.pin_task, task["id"], 1)
        done = self.store.change_task_status(task["id"], "done", NOW)
        self.assertEqual((done["status"], done["pinned"], done["done_at"]), ("done", 0, NOW))
        self.error(409, self.store.pin_task, task["id"], True)
        reopened = self.store.change_task_status(task["id"], "open", NOW)
        self.assertEqual((reopened["done_at"], reopened["pinned"]), ("", 0))
        self.store.pin_task(task["id"], True)
        self.assertTrue(self.store.set_task_status(task["id"], "done", NOW))
        self.assertFalse(self.store.set_task_status(task["id"], "done", NOW))
        self.assertEqual(self.store.tasks("done")[0]["pinned"], 0)
        self.store.delete_task(task["id"])
        source = self.store.message_page("all", q="手工待办")["messages"][0]
        self.assertEqual((source["msg_id"], source["task_id"]), (task["msg_id"], None))
        self.error(404, self.store.delete_task, task["id"])
        self.error(404, self.store.update_task, task["id"], summary="不存在")
        self.error(404, self.store.pin_task, task["id"], True)
        self.error(404, self.store.change_task_status, task["id"], "done", NOW)

    def test_promote_is_idempotent_and_does_not_restore_or_overwrite(self):
        self.message()
        task, created = self.store.promote_message("m1", summary="人工标题", deadline="2026-07-02T08:00")
        self.assertTrue(created)
        self.assertEqual(task["source_text"], "原消息")
        self.store.update_task(task["id"], summary="后来编辑", category="urgent")
        self.store.change_task_status(task["id"], "done", NOW)
        again, created = self.store.promote_message("m1", summary="不覆盖", deadline="2026-08-01T00:00")
        self.assertFalse(created)
        self.assertEqual((again["id"], again["summary"], again["status"], again["category"]),
                         (task["id"], "后来编辑", "done", "urgent"))
        message = self.store.message_page("task")["messages"][0]
        self.assertEqual((message["task_id"], message["method"], message["state"]), (task["id"], "manual", "processed"))
        self.assertIn("手动", message["reason"])
        self.error(404, self.store.promote_message, "missing", summary="不存在")
        self.assertEqual(len(self.store.tasks("all")), 1)

    def test_concurrent_promotion_across_connections_creates_one_task(self):
        self.message()
        other = Store(self.db_path)
        self.addCleanup(other.close)
        barrier = threading.Barrier(2)

        def promote(store):
            barrier.wait(timeout=5)
            return store.promote_message("m1", summary="并发手动确认")

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(promote, store) for store in (self.store, other)]
            results = [future.result(timeout=10) for future in futures]
        self.assertEqual(sum(created for _, created in results), 1)
        self.assertEqual(len({task["id"] for task, _ in results}), 1)
        self.assertEqual(len(self.store.tasks("all")), 1)

    def test_stale_pipeline_result_and_promotion_do_not_duplicate_or_overwrite(self):
        self.message()
        barrier = threading.Barrier(2)

        def pipeline():
            barrier.wait(timeout=5)
            return self.digest("m1")

        def manual():
            barrier.wait(timeout=5)
            return self.store.promote_message("m1", summary="人工待办")

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            one, two = pool.submit(pipeline), pool.submit(manual)
            one.result(timeout=10)
            task, _ = two.result(timeout=10)
        self.assertEqual(len(self.store.tasks("all")), 1)
        self.assertEqual(self.store.tasks("all")[0]["id"], task["id"])
        # 无论谁先提交，之后重复到达的窗口结果都不能覆盖人工编辑。
        self.store.update_task(task["id"], summary="锁住编辑")
        self.digest("m1")
        self.assertEqual(self.store.tasks("all")[0]["summary"], "锁住编辑")

    def test_batch_validation_and_missing_id_roll_back_every_action(self):
        first = self.store.create_task(summary="一")
        second = self.store.create_task(summary="二")
        ids = [first["id"], second["id"]]
        self.store.pin_task(first["id"], True)
        for action in ("done", "reopen", "delete"):
            before = self.store.tasks("all")
            self.error(404, self.store.bulk_tasks, ids + [99999], action)
            self.assertEqual(self.store.tasks("all"), before)
        for bad in ([], [True], [0], [-1], ["1"], [1.0], [1] * 201, [2**64], None):
            self.error(400, self.store.bulk_tasks, bad, "done")
        self.error(400, self.store.bulk_tasks, ids, "invalid")
        self.assertEqual(self.store.bulk_tasks(ids + [ids[0]], "done"), 2)
        self.assertTrue(all(t["status"] == "done" and not t["pinned"] for t in self.store.tasks("all")))
        self.assertEqual(self.store.bulk_tasks(ids, "done"), 2)
        self.assertEqual(self.store.bulk_tasks(ids, "reopen"), 2)
        self.assertTrue(all(t["status"] == "open" and not t["done_at"] for t in self.store.tasks("all")))
        self.assertEqual(self.store.bulk_tasks(ids, "delete"), 2)
        self.assertEqual(self.store.tasks("all"), [])
        self.assertEqual(self.store.message_page("all")["total"], 2)

    def test_message_search_all_rows_literal_sender_group_stable_pagination(self):
        for i in range(215):
            self.message(f"m{i:03}", text="字面%_命中" if i == 0 else "普通正文",
                         sender="稀有发送者" if i == 1 else "同学", group_id="12" if i < 2 else "123")
        page = self.store.message_page("all", 1, q="%_")
        self.assertEqual((page["total"], page["messages"][0]["msg_id"]), (1, "m000"))
        self.assertEqual(page["groups"], ["12", "123"])
        self.assertIsNone(page["messages"][0]["task_id"])
        self.assertEqual(self.store.message_page("all", q="稀有发送者")["total"], 1)
        self.assertEqual(self.store.message_page("all", group="12")["total"], 2)
        self.assertEqual(self.store.message_page("all", group="1")["total"], 0)
        # 同 ts 时按 msg_id 升序，offset 不改变总数。
        first = self.store.message_page("all", 200)
        rest = self.store.message_page("all", 200, offset=200)
        self.assertEqual((first["total"], rest["total"]), (215, 215))
        ids = [row["msg_id"] for row in first["messages"] + rest["messages"]]
        self.assertEqual(ids, [f"m{i:03}" for i in range(215)])
        self.assertEqual(self.store.message_page()["total"], 0)
        self.assertEqual(self.store.message_page("pending")["total"], 215)
        self.assertEqual(self.store.message_page("all", offset=999)["messages"], [])

    def test_filtered_messages_default_silent_and_database_wide_groups(self):
        self.message("silent", group_id="456", ts="2026-07-02T10:00:00")
        self.message("task", group_id="123")
        self.message("pending", group_id="789", ts="2026-07-03T10:00:00")
        self.store.commit_digest(
            window_start=NOW, window_end=NOW, method="rules", body="混合判定", now=NOW,
            results=[dict(msg_id=mid, is_task=is_task, summary="待办", deadline="", category="action",
                          method="rules", score=1, reason="判定说明")
                     for mid, is_task in (("silent", False), ("task", True))],
        )
        filtered = self.store.message_page()
        self.assertEqual([row["msg_id"] for row in filtered["messages"]], ["silent"])
        self.assertEqual(filtered["groups"], ["123", "456", "789"])
        self.assertIsNone(filtered["messages"][0]["task_id"])
        linked = self.store.message_page("task")["messages"][0]
        self.assertEqual(linked["task_id"], self.store.tasks()[0]["id"])
        self.assertEqual(linked["reason"], "判定说明")
        self.assertEqual([row["msg_id"] for row in self.store.message_page("all")["messages"]],
                         ["pending", "silent", "task"])

    def test_message_delete_protects_linked_source_and_is_atomic(self):
        self.message("plain")
        self.message("linked")
        task, _ = self.store.promote_message("linked", summary="关联待办")
        self.error(409, self.store.delete_messages, ["plain", "linked"])
        self.assertEqual(self.store.message_page("all")["total"], 2)
        self.error(404, self.store.delete_messages, ["plain", "missing"])
        self.assertEqual(self.store.message_page("all")["total"], 2)
        for bad in ([], [True], [1], [""], ["plain"] * 201):
            self.error(400, self.store.delete_messages, bad)
        self.assertEqual(self.store.delete_messages(["plain", "plain"]), 1)
        self.store.delete_task(task["id"])
        self.assertEqual(self.store.delete_messages(["linked"]), 1)
        self.assertEqual(self.store.message_page("all")["groups"], [])


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="noticehub-http-")
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "http.sqlite3")
        self.addCleanup(self.store.close)
        self.token = "test-web-token"
        self.app = web.App(token="test-ingest-token", web_token=self.token, groups=frozenset({"456", "123"}),
                           store=self.store, engine=Engine(self.store, None, 5), window_minutes=5, bind_host="127.0.0.1")
        self.server = web.make_server("127.0.0.1", 0, self.app)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.assertFalse(self.thread.is_alive())

    def request(self, method, path, data=None, *, auth=True, csrf=True, raw=None, headers=None):
        sent = {}
        if auth:
            sent["Authorization"] = "Bearer " + self.token
        if csrf:
            sent["X-NOTICEHUB"] = "1"
        sent.update(headers or {})
        body = raw if raw is not None else (json.dumps(data).encode("utf-8") if data is not None else b"")
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=sent)
            response = conn.getresponse()
            status, response_headers, content = response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()
        return status, response_headers, content

    def api(self, method, path, data=None, *, expected=200, **kwargs):
        status, _, content = self.request(method, path, data, **kwargs)
        self.assertEqual(status, expected, content.decode("utf-8", "replace"))
        payload = json.loads(content)
        if expected >= 400:
            self.assertFalse(payload["ok"])
            self.assertTrue(payload["error"])
        return payload

    def create(self, **kwargs):
        return self.api("POST", "/api/tasks", {"summary": "待办", **kwargs})["task"]

    def test_authentication_cookie_csrf_and_status_does_not_leak_tokens(self):
        self.api("GET", "/api/status", expected=401, auth=False)
        self.api("GET", "/api/status?token=" + self.token, expected=401, auth=False)
        self.api("POST", "/api/tasks", {"summary": "拒绝"}, expected=403, csrf=False)
        self.api("POST", "/api/tasks", {"summary": "拒绝"}, expected=401, auth=False)
        status = self.api("GET", "/api/status", auth=False, headers={"Cookie": "noticehub_token=" + self.token})
        self.assertEqual(status["groups"], ["123", "456"])
        self.assertNotIn(self.token, json.dumps(status))
        self.assertNotIn(self.app.token, json.dumps(status))
        code, headers, _ = self.request("GET", "/?token=" + self.token, auth=False)
        self.assertEqual((code, headers["Location"]), (302, "/"))
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])
        self.assertEqual(self.request("GET", "/api/status", headers={"Host": "attacker.example"})[0], 403)
        self.assertEqual(self.store.tasks("all"), [])

    def test_rejected_post_with_body_returns_explicit_auth_error_without_writes(self):
        payload = {"summary": "不允许写入", "padding": "拒绝路径" * 8192}
        for _ in range(5):
            self.api("POST", "/api/tasks", payload, expected=403, csrf=False)
            self.api("POST", "/api/tasks", payload, expected=401, auth=False)
        self.assertEqual(self.store.tasks("all"), [])

    def test_invalid_json_fields_dates_ids_and_missing_resources(self):
        for raw in (b"[1]", b"null", b"true", b"42", b'"text"', b"{", b"\xff", b'{"x": NaN}'):
            self.api("POST", "/api/tasks", raw=raw, expected=400)
        for summary in ("", "  ", "长" * 201, True, 123):
            self.api("POST", "/api/tasks", {"summary": summary}, expected=400)
        for deadline in ("2026-07-02", "2026-02-30T10:00", "2026-07-02T25:00", "2026-07-02T10:00Z",
                         "2026-07-02T10:00+08:00", "2026-07-02T10:00-05:00", None, False):
            self.api("POST", "/api/tasks", {"summary": "坏日期", "deadline": deadline}, expected=400)
        self.api("POST", "/api/tasks", {"summary": "坏分类", "category": "other"}, expected=400)
        self.api("POST", "/api/tick", raw=b"[]", expected=400)
        self.api("POST", "/api/llm-clear", raw=b"[]", expected=400)
        for value in ("0", "-1", "true", "1.0", str(2**64)):
            self.api("POST", f"/api/tasks/{value}/done", {}, expected=400)
        for action in ("update", "pin", "done", "reopen", "delete"):
            self.api("POST", f"/api/tasks/999/{action}", {"summary": "缺失", "pinned": True}, expected=404)
        self.api("POST", "/api/messages/promote", {"msg_id": "missing", "summary": "缺失"}, expected=404)
        self.api("GET", "/api/missing", expected=404)
        for query in ("limit=0", "limit=201", "limit=x", "limit=", "offset=-1", "offset=true", "offset=", "verdict=bad"):
            self.api("GET", "/api/messages?" + query, expected=400)
        self.assertEqual(self.store.tasks("all"), [])

    def test_http_task_lifecycle_batch_and_ics_are_read_from_current_database(self):
        task = self.create(summary="原始", deadline="2026-07-02T08:30", category="urgent")
        task_id = task["id"]
        uid = f"UID:task-{task_id}@qctd"
        original = self.request("GET", "/calendar.ics")[2].decode("utf-8")
        self.assertIn(uid, original)
        self.assertIn("原始", original)
        updated = self.api("POST", f"/api/tasks/{task_id}/update",
                           {"summary": "改后", "deadline": "2026-07-03T11:00", "category": "info"})["task"]
        self.assertEqual(updated["source_text"], "原始")
        changed = self.request("GET", "/calendar.ics")[2].decode("utf-8")
        self.assertIn(uid, changed)
        self.assertIn("改后", changed)
        self.assertNotIn("原始", changed)
        expected_start = dt.datetime.fromisoformat(updated["deadline"]).astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.assertIn("DTSTART:" + expected_start, changed)
        for bad in (1, "true", None):
            self.api("POST", f"/api/tasks/{task_id}/pin", {"pinned": bad}, expected=400)
        self.assertEqual(self.api("POST", f"/api/tasks/{task_id}/pin", {"pinned": True})["task"]["pinned"], 1)
        self.api("POST", "/api/tasks/bulk", {"ids": [task_id, 99999], "action": "done"}, expected=404)
        for ids in ([], [True], [task_id] * 201):
            self.api("POST", "/api/tasks/bulk", {"ids": ids, "action": "done"}, expected=400)
        self.api("POST", f"/api/tasks/{task_id}/update",
                 {"summary": "不能写入", "deadline": "2026-02-30T10:00", "category": "action"}, expected=400)
        remaining = self.api("GET", "/api/tasks?status=all")["tasks"][0]
        self.assertEqual((remaining["pinned"], remaining["summary"], remaining["deadline"]),
                         (1, "改后", "2026-07-03T11:00:00"))
        done = self.api("POST", f"/api/tasks/{task_id}/done", {})["task"]
        self.assertEqual((done["status"], done["pinned"]), ("done", 0))
        self.assertNotIn(uid, self.request("GET", "/calendar.ics")[2].decode("utf-8"))
        self.api("POST", f"/api/tasks/{task_id}/pin", {"pinned": True}, expected=409)
        self.api("POST", f"/api/tasks/{task_id}/reopen", {})
        self.assertIn(uid, self.request("GET", "/calendar.ics")[2].decode("utf-8"))
        self.api("POST", "/api/tasks/bulk", {"ids": [task_id, task_id], "action": "done"})
        self.assertEqual(self.api("POST", "/api/tasks/bulk", {"ids": [task_id], "action": "reopen"})["count"], 1)
        self.api("POST", f"/api/tasks/{task_id}/delete", {})
        self.assertEqual(self.api("GET", "/api/tasks?status=all")["tasks"], [])
        self.assertNotIn(uid, self.request("GET", "/calendar.ics")[2].decode("utf-8"))
        self.assertEqual(self.store.message_page("all")["total"], 1)

    def test_http_message_search_promote_idempotence_and_delete_guard(self):
        for i in range(205):
            self.store.add_message(msg_id=f"h{i:03}", group_id="123", sender="同学", ts=NOW,
                                   text="唯一%_正文" if i == 204 else "普通正文")
        page = self.api("GET", "/api/messages?verdict=all&q=%25_&group=123&limit=1&offset=0")
        self.assertEqual((page["total"], page["messages"][0]["msg_id"]), (1, "h204"))
        self.assertEqual(page["groups"], ["123"])
        self.assertIsNone(page["messages"][0]["task_id"])
        promoted = self.api("POST", "/api/messages/promote", {"msg_id": "h204", "summary": "转换标题"})
        self.assertTrue(promoted["created"])
        task_id = promoted["task"]["id"]
        self.api("POST", f"/api/tasks/{task_id}/done", {})
        duplicate = self.api("POST", "/api/messages/promote", {"msg_id": "h204", "summary": "不能覆盖"})
        self.assertFalse(duplicate["created"])
        self.assertEqual((duplicate["task"]["id"], duplicate["task"]["summary"], duplicate["task"]["status"]),
                         (task_id, "转换标题", "done"))
        linked = self.api("GET", "/api/messages?verdict=task")["messages"][0]
        self.assertEqual(linked["task_id"], task_id)
        self.api("POST", "/api/messages/delete", {"ids": ["h000", "h204"]}, expected=409)
        self.api("POST", "/api/messages/delete", {"ids": ["h000", "missing"]}, expected=404)
        self.assertEqual(self.api("GET", "/api/messages?verdict=all")["total"], 205)
        deleted = self.api("POST", "/api/messages/delete", {"ids": ["h000", "h000", "h001"]})
        self.assertEqual(deleted["count"], 2)
        self.assertEqual(self.api("GET", "/api/messages?verdict=all&offset=200")["total"], 203)
        self.assertEqual(self.api("GET", "/api/messages")["messages"], [])

    def test_static_whitelist_auth_missing_files_content_types_and_csp(self):
        # 不依赖主代理尚未写完的前端，用临时文件只替换固定白名单的两个值。
        root = Path(self.tmp.name)
        css, js = root / "app.css", root / "app.js"
        css.write_text("body { color: black; }", encoding="utf-8")
        js.write_text("console.log('test');", encoding="utf-8")
        resources = {"/static/app.css": (css, "text/css; charset=utf-8"),
                     "/static/app.js": (js, "text/javascript; charset=utf-8")}
        with mock.patch.object(web, "STATIC", resources):
            for path, mime in (("/static/app.css", "text/css"), ("/static/app.js", "text/javascript")):
                self.assertEqual(self.request("GET", path, auth=False)[0], 401)
                self.assertEqual(self.request("GET", path + "?token=" + self.token, auth=False)[0], 401)
                code, headers, content = self.request("GET", path)
                self.assertEqual(code, 200)
                self.assertTrue(headers["Content-Type"].startswith(mime))
                self.assertTrue(content)
                self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
                self.assertIn("style-src 'self'", headers["Content-Security-Policy"])
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            css.unlink()
            self.api("GET", "/static/app.css", expected=404)
        for path in ("/static/server.py", "/static/../store.py", "/static/%2e%2e/store.py", "/static/app.js/extra"):
            self.api("GET", path, expected=404)
        self.api("POST", "/static/app.js", {}, expected=404)
        self.assertEqual(self.request("GET", "/calendar.ics?token=" + self.token, auth=False)[0], 200)


if __name__ == "__main__":
    unittest.main()
