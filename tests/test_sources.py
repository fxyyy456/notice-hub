"""三源管理、持久化与接口验收，只使用隔离库和可控读取器。"""
from __future__ import annotations

import datetime as dt
import http.client
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from config import from_env, require_run
from pipeline import Engine
from sources.base import Batch, SourceError
from sources.manager import SourceManager, SourceBusy
from store import Store
from server import App, make_server, _Handler


class FakeDriver:
    def __init__(self, records=None):
        self.records = records or []
        self.calls = 0
        self.error = None

    def groups(self, config):
        return [{'id': 'g1', 'name': '课程通知'}]

    def test(self, config):
        if self.error:
            raise self.error
        return {'message': '已实际检查测试快照。'}

    def read(self, config, cursor):
        self.calls += 1
        if self.error:
            raise self.error
        return Batch(self.records, {'position': self.calls})


def record(mid='1', group='g1', text='请各位同学明天18:00前提交材料。'):
    return {'msg_id': mid, 'group_id': group, 'group_name': '课程通知', 'sender': '助教',
            'text': text, 'ts': '2026-12-07T09:00:00', 'deadline': '2026-12-08T18:00:00'}


class SourceManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='noticehub-sources-')
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'test.sqlite3')
        self.addCleanup(self.store.close)
        self.driver = FakeDriver([record()])
        self.clock = [100.0]
        self.manager = SourceManager(self.store, drivers={source: self.driver for source in ('wechat', 'dingtalk', 'chaoxing')}, clock=lambda: self.clock[0])

    def config(self, source='wechat', **changes):
        values = {'enabled': True, 'groups': ['g1'], 'path': '/test-only/database', 'key': 'a' * (64 if source == 'wechat' else 32), 'cookie': 'test-cookie-private-value'}
        values.update(changes)
        return self.manager.save(source, values)

    def test_pre_source_schema_migrates_old_qq_and_manual_without_changing_ids(self):
        path = Path(self.tmp.name) / 'legacy.sqlite3'
        # 显式保留多来源改造前的字段，不能用当前 SCHEMA 假装旧版本。
        from contextlib import closing
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript('''
              CREATE TABLE messages(msg_id TEXT PRIMARY KEY,group_id TEXT NOT NULL,sender TEXT NOT NULL DEFAULT '',
                text TEXT NOT NULL,ts TEXT NOT NULL,state TEXT NOT NULL DEFAULT 'pending',verdict TEXT NOT NULL DEFAULT '',
                method TEXT NOT NULL DEFAULT '',score INTEGER,reason TEXT NOT NULL DEFAULT '',digest_id INTEGER);
              CREATE TABLE tasks(id INTEGER PRIMARY KEY AUTOINCREMENT,msg_id TEXT NOT NULL UNIQUE,summary TEXT NOT NULL,
                deadline TEXT NOT NULL DEFAULT '',category TEXT NOT NULL DEFAULT 'action',group_id TEXT NOT NULL,
                sender TEXT NOT NULL DEFAULT '',status TEXT NOT NULL DEFAULT 'open',method TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,done_at TEXT NOT NULL DEFAULT '',pinned INTEGER NOT NULL DEFAULT 0);
              INSERT INTO messages(msg_id,group_id,text,ts) VALUES('10001:1','10001','QQ原文','2026-12-07T09:00:00');
              INSERT INTO messages(msg_id,group_id,text,ts) VALUES('manual:old','manual','手动原文','2026-12-07T09:00:00');
              INSERT INTO tasks(msg_id,summary,group_id,created_at,pinned) VALUES('10001:1','QQ旧任务','10001','2026-12-07T09:00:00',1);
              INSERT INTO tasks(msg_id,summary,group_id,created_at) VALUES('manual:old','手工旧任务','manual','2026-12-07T09:00:00');
            ''')
        for _ in range(2):
            legacy = Store(path)
            try:
                tasks = sorted(legacy.tasks('all'), key=lambda task: task['id'])
                self.assertEqual([(task['id'], task['source']) for task in tasks], [(1, 'qq'), (2, 'manual')])
                self.assertEqual(tasks[0]['pinned'], 1)
                self.assertEqual(tasks[0]['source_text'], 'QQ原文')
                self.assertEqual(tasks[1]['source_text'], '手动原文')
                self.assertEqual(legacy.message_page('all', source='qq')['total'], 1)
                self.assertEqual(legacy.message_page('all', source='manual')['total'], 1)
            finally:
                legacy.close()

    def test_safe_config_blank_keeps_secret_clear_removes_it_and_empty_is_closed(self):
        self.config()
        view = self.manager.view('wechat')
        self.assertTrue(view['has_key'])
        self.assertNotIn('a' * 64, json.dumps(view))
        self.manager.save('wechat', {'key': '', 'interval': 90})
        self.assertEqual(self.manager.config('wechat')['key'], 'a' * 64)
        with self.assertRaises(SourceError):
            self.manager.save('wechat', {'groups': []})
        self.assertEqual(self.manager.config('wechat')['groups'], ['g1'])
        self.assertEqual(self.manager.views(local=False)['sources'][0]['path'], '')
        self.manager.clear('wechat')
        self.assertFalse(self.manager.view('wechat')['has_key'])
        with self.assertRaises(SourceError):
            self.manager.sync('wechat')
        self.assertEqual(self.driver.calls, 0)

    def test_source_ids_are_isolated_and_deadlines_survive_rule_pipeline_and_calendar(self):
        for source in ('wechat', 'dingtalk', 'chaoxing'):
            self.config(source)
            self.assertEqual(self.manager.sync(source), 1)
        self.assertEqual(self.store.message_page('all')['total'], 3)
        self.assertEqual(self.store.message_page('all', source='wechat')['messages'][0]['msg_id'], 'wechat:1')
        self.assertEqual(len(self.store.message_page('all')['scopes']), 3)
        Engine(self.store, None, 10, clock=lambda: dt.datetime(2026, 12, 7, 10)).tick(force=True)
        tasks = self.store.tasks('all')
        self.assertEqual({task['source'] for task in tasks}, {'wechat', 'dingtalk', 'chaoxing'})
        self.assertTrue(all(task['deadline'] == '2026-12-08T18:00:00' for task in tasks))
        from ics import render
        self.assertEqual(render(tasks).count('BEGIN:VEVENT'), 3)
        self.assertTrue(all(task['group_name'] == '课程通知' for task in tasks))

    def test_duplicate_is_not_failure_and_whitelist_is_checked_before_insert(self):
        self.config()
        self.driver.records.append(record('2', group='not-subscribed'))
        self.assertEqual(self.manager.sync('wechat'), 1)
        self.clock[0] += 11
        self.assertEqual(self.manager.sync('wechat'), 0)
        self.assertEqual(self.manager.view('wechat')['state'], 'ok')
        self.assertEqual(self.store.message_page('all')['total'], 1)
        self.assertEqual(json.loads(self.store.meta_get('source_cursor:wechat'))['position'], 2)

    def test_database_failure_rolls_back_messages_and_cursor_and_has_no_false_success(self):
        self.config()
        self.driver.records.append(record('2', text='fail'))
        self.store._db.execute("CREATE TRIGGER reject_message BEFORE INSERT ON messages WHEN NEW.text='fail' BEGIN SELECT RAISE(ABORT,'fixture failure'); END")
        with self.assertRaises(SourceError):
            self.manager.sync('wechat')
        self.assertEqual(self.store.message_page('all')['total'], 0)
        self.assertEqual(json.loads(self.store.meta_get('source_cursor:wechat', '{}')), {})
        self.assertEqual(self.manager.view('wechat')['state'], 'error')
        self.assertEqual(self.manager.view('wechat')['last_sync'], '')

    def test_configuration_change_discards_inflight_old_results(self):
        self.config()
        entered, release = threading.Event(), threading.Event()
        failure = []
        def read(config, cursor):
            entered.set()
            release.wait(timeout=5)
            return Batch([record()], {'position': 1})
        self.driver.read = read
        def run():
            try:
                self.manager.sync('wechat')
            except SourceError as error:
                failure.append(str(error))
        thread = threading.Thread(target=run)
        thread.start()
        self.assertTrue(entered.wait(timeout=3))
        with self.assertRaises(SourceBusy):
            self.manager.sync('wechat')
        self.manager.clear('wechat')
        release.set()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertTrue(failure)
        self.assertEqual(self.store.message_page('all')['total'], 0)
        self.assertEqual(self.manager.view('wechat')['state'], 'disabled')

    def test_each_source_worker_runs_independently_and_stops(self):
        entered = threading.Event()
        class SignalingDriver(FakeDriver):
            def read(inner, config, cursor):
                batch = super(SignalingDriver, inner).read(config, cursor)
                entered.set()
                return batch
        driver = SignalingDriver([record()])
        self.manager._drivers = {'wechat': driver, 'dingtalk': FakeDriver(), 'chaoxing': FakeDriver()}
        self.config()
        self.manager.start()
        try:
            self.assertTrue(entered.wait(timeout=4))
        finally:
            self.assertTrue(self.manager.stop(timeout=5))
        self.assertEqual(self.store.message_page('all', source='wechat')['total'], 1)
        self.assertEqual(self.manager.view('wechat')['state'], 'ok')
        self.assertEqual(self.manager.view('dingtalk')['state'], 'disabled')
        self.assertEqual(driver.calls, 1)

    def test_failure_redacts_credentials_and_network_does_not_claim_success(self):
        self.config('chaoxing')
        self.driver.error = SourceError('网络失败 test-cookie-private-value，请重试。')
        with self.assertRaises(SourceError) as error:
            self.manager.sync('chaoxing')
        self.assertNotIn('test-cookie-private-value', str(error.exception))
        self.assertNotIn('test-cookie-private-value', json.dumps(self.manager.views()))
        self.assertEqual(self.manager.view('chaoxing')['state'], 'error')
        with self.assertRaises(SourceBusy):
            self.manager.sync('chaoxing')
        self.assertEqual(self.driver.calls, 1)

    def test_interval_formats_demo_isolation_and_qq_optional(self):
        for values in ({'enabled': 1}, {'groups': 'g1'}, {'key': 'bad'}, {'interval': True}, {'interval': 29}, {'path': 'bad\npath'}):
            with self.assertRaises(SourceError):
                self.manager.save('wechat', values)
        with self.assertRaises(SourceError):
            self.manager.save('chaoxing', {'interval': 1799})
        demo = SourceManager(self.store, drivers={'wechat': self.driver}, demo_mode=True)
        self.config()
        with self.assertRaises(SourceError):
            demo.sync('wechat')
        self.assertEqual(self.driver.calls, 0)
        require_run(from_env({'NOTICEHUB_QQ_ENABLED': '0'}))
        with self.assertRaises(Exception):
            from_env({'NOTICEHUB_QQ_ENABLED': 'yes'})


class SourceHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='noticehub-source-http-')
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'test.sqlite3')
        self.addCleanup(self.store.close)
        self.manager = SourceManager(self.store, drivers={'wechat': FakeDriver([record()])})
        app = App(token='test-ingest', web_token='test-web', groups=frozenset(), store=self.store,
                  engine=Engine(self.store, None, 10), window_minutes=10, bind_host='127.0.0.1',
                  sources=self.manager, qq_enabled=False)
        self.server = make_server('127.0.0.1', 0, app)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()

    def request(self, path, form=None, expected=200, *, auth=True):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        headers = {'X-NOTICEHUB': '1', 'Content-Type': 'application/json'}
        if auth:
            headers['Authorization'] = 'Bearer test-web'
        try:
            connection.request('GET' if form is None else 'POST', path, body=None if form is None else json.dumps(form).encode(), headers=headers)
            response = connection.getresponse()
            data = json.loads(response.read())
            self.assertEqual(response.status, expected, data)
            return data
        finally:
            connection.close()

    def test_local_confirm_auth_settings_probe_groups_sync_and_no_secret_echo(self):
        self.request('/api/sources', expected=401, auth=False)
        form = {'path': '/test-only/database', 'key': 'a' * 64, 'groups': ['g1'], 'enabled': True}
        self.request('/api/sources/wechat/settings', form, expected=400)
        form['confirm'] = True
        self.request('/api/sources/wechat/test', form)
        groups = self.request('/api/sources/wechat/groups', form)['groups']
        self.assertEqual(groups, [{'id': 'g1', 'name': '课程通知'}])
        saved = self.request('/api/sources/wechat/settings', form)
        self.assertNotIn('a' * 64, json.dumps(saved))
        self.assertEqual(saved['source']['state'], 'idle')
        synced = self.request('/api/sources/wechat/sync', {'confirm': True})
        self.assertEqual(synced['count'], 1)
        self.assertEqual(self.request('/api/messages?verdict=all&source=wechat')['total'], 1)
        self.assertEqual(self.request('/api/messages?verdict=all&source=qq')['total'], 0)
        self.request('/api/sources/wechat/clear', {'confirm': True})
        self.assertFalse(self.request('/api/sources')['sources'][0]['has_key'])
        self.request('/onebot/event', {'post_type': 'message'}, expected=409)

    def test_remote_and_demo_cannot_read_local_credentials(self):
        original = _Handler._source_api
        def remote(handler, method, path, form):
            handler.client_address = ('192.0.2.10', 1234)
            return original(handler, method, path, form)
        with mock.patch.object(_Handler, '_source_api', remote):
            self.request('/api/sources/wechat/test', {'confirm': True}, expected=403)
            self.assertFalse(self.request('/api/sources')['local'])
        self.server.app.sources.demo_mode = True
        self.request('/api/sources/wechat/settings', {'confirm': True}, expected=403)
        self.assertFalse(self.request('/api/sources')['local'])


if __name__ == '__main__':
    unittest.main()
