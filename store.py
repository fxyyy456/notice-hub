"""SQLite 存储。

消息先以 pending 入库，摘要窗口到点后批量判定，转成 processed 并写上判定方式和依据。
被判成「不是待办」的消息也留着，网页「已过滤」页和 `silent` 命令靠它回头排查。
"""

from __future__ import annotations

import datetime as dt
import json
import re
import secrets
import sqlite3
import threading
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    msg_id    TEXT PRIMARY KEY,
    group_id  TEXT NOT NULL,
    sender    TEXT NOT NULL DEFAULT '',
    text      TEXT NOT NULL,
    ts        TEXT NOT NULL,                    -- 本地时间 ISO，无时区
    state     TEXT NOT NULL DEFAULT 'pending',  -- pending / processed
    verdict   TEXT NOT NULL DEFAULT '',         -- task / silent
    method    TEXT NOT NULL DEFAULT '',         -- llm / rules / rules-fallback
    score     INTEGER,                          -- 规则分，仅作参考
    reason    TEXT NOT NULL DEFAULT '',
    digest_id INTEGER,
    source    TEXT NOT NULL DEFAULT 'qq',
    group_name TEXT NOT NULL DEFAULT '',
    deadline_hint TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_messages_state ON messages(state, ts);

CREATE TABLE IF NOT EXISTS tasks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    msg_id     TEXT NOT NULL UNIQUE REFERENCES messages(msg_id),
    summary    TEXT NOT NULL,
    deadline   TEXT NOT NULL DEFAULT '',
    category   TEXT NOT NULL DEFAULT 'action',  -- urgent / action / info
    group_id   TEXT NOT NULL,
    sender     TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL DEFAULT 'open',    -- open / done
    method     TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    done_at    TEXT NOT NULL DEFAULT '',
    pinned     INTEGER NOT NULL DEFAULT 0,
    source     TEXT NOT NULL DEFAULT 'qq',
    group_name TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, deadline);

CREATE TABLE IF NOT EXISTS digests (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    window_start  TEXT NOT NULL,
    window_end    TEXT NOT NULL,
    message_count INTEGER NOT NULL,
    task_count    INTEGER NOT NULL,
    method        TEXT NOT NULL,
    body          TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

LLM_KEY = "llm_settings"  # meta 表里的键，值是 JSON；含 API Key，库文件要保管好

_TASK_SELECT = (
    "SELECT t.*, m.text AS source_text FROM tasks t JOIN messages m ON m.msg_id = t.msg_id"
)


def _dicts(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(r) for r in rows]


class StoreError(ValueError):
    """可直接反馈给网页的业务错误。"""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def task_fields(summary: Any, deadline: Any, category: Any) -> tuple[str, str, str]:
    """手动输入统一校验；模型入库仍走原来的窗口流程。"""
    if not isinstance(summary, str) or not 1 <= len(summary.strip()) <= 200:
        raise StoreError(400, "标题不能为空且最多 200 字，请修改标题后重试。")
    if not isinstance(deadline, str):
        raise StoreError(400, "截止时间应为空或本地日期时间，请重新选择。")
    if deadline:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?", deadline):
            raise StoreError(400, "截止时间须包含日期和时间且不能带时区，请重新选择。")
        try:
            deadline = dt.datetime.fromisoformat(deadline).isoformat(timespec="seconds")
        except ValueError as error:
            raise StoreError(400, "截止时间不是有效日期时间，请重新选择。") from error
    if not isinstance(category, str) or category not in ("urgent", "action", "info"):
        raise StoreError(400, "分类只能是 urgent、action 或 info，请重新选择。")
    return summary.strip(), deadline, category


def task_id_value(value: Any) -> int:
    if type(value) is not int or not 0 < value <= 9223372036854775807:
        raise StoreError(400, "待办 ID 必须是正整数，请刷新列表后重试。")
    return value


def _ids(values: Any, *, messages: bool = False) -> list[Any]:
    if not isinstance(values, list) or not 1 <= len(values) <= 200:
        raise StoreError(400, "请选中 1 至 200 条记录后重试。")
    for value in values:
        if messages:
            if not isinstance(value, str) or not value.strip():
                raise StoreError(400, "消息 ID 必须是非空字符串，请刷新收件箱后重试。")
        else:
            task_id_value(value)
    return list(dict.fromkeys(values))


class Store:
    def __init__(self, path: str | Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()  # ThreadingHTTPServer 多线程访问，串行化即可
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.executescript(SCHEMA)
            # 旧库只补字段，不重建表，也不动历史记录。
            with self._db:
                columns = {row[1] for row in self._db.execute("PRAGMA table_info(tasks)")}
                if "pinned" not in columns:
                    self._db.execute("ALTER TABLE tasks ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
                for table, fields in {
                    'messages': {'source': "TEXT NOT NULL DEFAULT 'qq'", 'group_name': "TEXT NOT NULL DEFAULT ''", 'deadline_hint': "TEXT NOT NULL DEFAULT ''"},
                    'tasks': {'source': "TEXT NOT NULL DEFAULT 'qq'", 'group_name': "TEXT NOT NULL DEFAULT ''"},
                }.items():
                    present = {row[1] for row in self._db.execute(f'PRAGMA table_info({table})')}
                    for field, declaration in fields.items():
                        if field not in present:
                            self._db.execute(f'ALTER TABLE {table} ADD COLUMN {field} {declaration}')
                    self._db.execute(f"UPDATE {table} SET source='manual' WHERE group_id='manual'")
        except sqlite3.OperationalError as error:
            self._db.close()
            raise RuntimeError(
                f"数据库 {path} 的表结构和当前版本不一致（{error}）。"
                "这是旧版本留下的库：换一个 NOTICEHUB_DB 路径，或备份后删掉它。"
            ) from error

    def close(self) -> None:
        """调用方先停止服务线程，再释放连接。"""
        with self._lock:
            self._db.close()

    def _task(self, task_id: int) -> dict[str, Any]:
        """只在持锁期间调用，写接口返回的就是事务内读回的结果。"""
        row = self._db.execute(f"{_TASK_SELECT} WHERE t.id=?", (task_id,)).fetchone()
        if row is None:
            raise StoreError(404, "待办已不存在，请刷新列表后重试。")
        return dict(row)

    def create_task(self, *, summary: Any, deadline: Any = "", category: Any = "action") -> dict[str, Any]:
        summary, deadline, category = task_fields(summary, deadline, category)
        now = dt.datetime.now().isoformat(timespec="seconds")
        msg_id = "manual:" + secrets.token_hex(24)
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO messages (msg_id,group_id,sender,text,ts,state,verdict,method,reason,source)"
                " VALUES (?,'manual','',?,?,'processed','task','manual','手动新建待办','manual')",
                (msg_id, summary, now),
            )
            cursor = self._db.execute(
                "INSERT INTO tasks (msg_id,summary,deadline,category,group_id,method,created_at,source)"
                " VALUES (?,?,?,?,'manual','manual',?,'manual')", (msg_id, summary, deadline, category, now),
            )
            return self._task(int(cursor.lastrowid))

    def update_task(self, task_id: int, *, summary: Any, deadline: Any = "",
                    category: Any = "action") -> dict[str, Any]:
        task_id_value(task_id)
        summary, deadline, category = task_fields(summary, deadline, category)
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            self._task(task_id)
            self._db.execute("UPDATE tasks SET summary=?,deadline=?,category=? WHERE id=?",
                             (summary, deadline, category, task_id))
            return self._task(task_id)

    def pin_task(self, task_id: int, pinned: Any) -> dict[str, Any]:
        task_id_value(task_id)
        if type(pinned) is not bool:
            raise StoreError(400, "置顶值必须是 true 或 false，请重新操作。")
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            task = self._task(task_id)
            if task["status"] != "open":
                raise StoreError(409, "已完成的待办不能置顶，请先恢复为未完成。")
            self._db.execute("UPDATE tasks SET pinned=? WHERE id=?", (int(pinned), task_id))
            return self._task(task_id)

    def change_task_status(self, task_id: int, status: str, now: str) -> dict[str, Any]:
        task_id_value(task_id)
        if status not in ("open", "done"):
            raise StoreError(400, "状态无效，请选择完成或恢复。")
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            task = self._task(task_id)
            if task["status"] != status:
                self._db.execute(
                    "UPDATE tasks SET status=?,done_at=?,pinned=CASE WHEN ?='done' THEN 0 ELSE pinned END WHERE id=?",
                    (status, now if status == "done" else "", status, task_id),
                )
            return self._task(task_id)

    def delete_task(self, task_id: int) -> None:
        self.bulk_tasks([task_id], "delete")

    def bulk_tasks(self, ids: Any, action: Any) -> int:
        ids = _ids(ids)
        if not isinstance(action, str) or action not in ("done", "reopen", "delete"):
            raise StoreError(400, "批量动作只能是 done、reopen 或 delete，请重新选择。")
        marks = ",".join("?" for _ in ids)
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            count = self._db.execute(f"SELECT COUNT(*) FROM tasks WHERE id IN ({marks})", ids).fetchone()[0]
            if count != len(ids):
                raise StoreError(404, "部分待办已不存在，本次未作任何修改；请刷新列表后重新选择。")
            if action == "delete":
                self._db.execute(f"DELETE FROM tasks WHERE id IN ({marks})", ids)
            else:
                status = "done" if action == "done" else "open"
                now = dt.datetime.now().isoformat(timespec="seconds") if status == "done" else ""
                self._db.execute(
                    "UPDATE tasks SET status=?,done_at=?,pinned=CASE WHEN ?='done' THEN 0 ELSE pinned END"
                    f" WHERE id IN ({marks}) AND status<>?", [status, now, status, *ids, status],
                )
            return count

    def promote_message(self, msg_id: Any, *, summary: Any = None, deadline: Any = "",
                        category: Any = "action") -> tuple[dict[str, Any], bool]:
        if not isinstance(msg_id, str) or not msg_id.strip():
            raise StoreError(400, "消息 ID 必须是非空字符串，请刷新收件箱后重试。")
        with self._lock, self._db:
            # 先取得写锁再查重，跨连接也不会和窗口处理重复建任务。
            self._db.execute("BEGIN IMMEDIATE")
            message = self._db.execute("SELECT * FROM messages WHERE msg_id=?", (msg_id,)).fetchone()
            if message is None:
                raise StoreError(404, "消息已不存在，请刷新收件箱后重试。")
            old = self._db.execute("SELECT id FROM tasks WHERE msg_id=?", (msg_id,)).fetchone()
            if old:
                return self._task(old[0]), False
            summary, deadline, category = task_fields(summary, deadline, category)
            now = dt.datetime.now().isoformat(timespec="seconds")
            cursor = self._db.execute(
                "INSERT INTO tasks (msg_id,summary,deadline,category,group_id,sender,method,created_at,source,group_name)"
                " VALUES (?,?,?,?,?,?,'manual',?,?,?)",
                (msg_id, summary, deadline, category, message["group_id"], message["sender"], now, message['source'], message['group_name']),
            )
            self._db.execute(
                "UPDATE messages SET state='processed',verdict='task',method='manual',reason='手动确认为待办' WHERE msg_id=?",
                (msg_id,),
            )
            return self._task(int(cursor.lastrowid)), True

    def delete_messages(self, ids: Any) -> int:
        ids = _ids(ids, messages=True)
        marks = ",".join("?" for _ in ids)
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            count = self._db.execute(f"SELECT COUNT(*) FROM messages WHERE msg_id IN ({marks})", ids).fetchone()[0]
            if count != len(ids):
                raise StoreError(404, "部分消息已不存在，本次未删除；请刷新收件箱后重新选择。")
            if self._db.execute(f"SELECT 1 FROM tasks WHERE msg_id IN ({marks}) LIMIT 1", ids).fetchone():
                raise StoreError(409, "所选消息关联了待办，本次未删除；请先删除对应待办再删除原文。")
            self._db.execute(f"DELETE FROM messages WHERE msg_id IN ({marks})", ids)
            return count

    # ---- 写入 ----

    def add_message(self, *, msg_id: str, group_id: str, sender: str, text: str, ts: str) -> bool:
        """新消息入库，状态 pending。msg_id 已存在返回 False。"""
        with self._lock, self._db:
            return self._db.execute(
                "INSERT OR IGNORE INTO messages (msg_id, group_id, sender, text, ts) VALUES (?,?,?,?,?)",
                (msg_id, group_id, sender, text, ts),
            ).rowcount == 1

    def commit_digest(self, *, window_start: str, window_end: str, method: str, body: str,
                      results: list[dict[str, Any]], now: str) -> int:
        """一个窗口的结果在同一事务里落库：摘要、消息判定、待办。中途失败整体回滚，消息仍是 pending。"""
        with self._lock, self._db:
            tasks = sum(1 for r in results if r["is_task"])
            digest_id = self._db.execute(
                "INSERT INTO digests (window_start, window_end, message_count, task_count, method, body, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (window_start, window_end, len(results), tasks, method, body, now),
            ).lastrowid
            for r in results:
                updated = self._db.execute(
                    "UPDATE messages SET state='processed', verdict=?, method=?, score=?, reason=?, digest_id=?"
                    " WHERE msg_id=? AND state='pending'",
                    ("task" if r["is_task"] else "silent", r["method"], r["score"], r["reason"], digest_id, r["msg_id"]),
                ).rowcount
                if updated and r["is_task"]:
                    self._db.execute(
                        "INSERT OR IGNORE INTO tasks (msg_id, summary, deadline, category, group_id, sender, method, created_at,source,group_name)"
                        " SELECT msg_id, ?, ?, ?, group_id, sender, ?, ?,source,group_name FROM messages WHERE msg_id=?",
                        (r["summary"], r["deadline"], r["category"], r["method"], now, r["msg_id"]),
                    )
            return int(digest_id or 0)

    def set_task_status(self, task_id: int, status: str, now: str) -> bool:
        """open ↔ done。状态没变（已经是目标状态或任务不存在）返回 False。"""
        if status not in ("open", "done"):
            raise ValueError(status)
        task_id_value(task_id)
        with self._lock, self._db:
            return self._db.execute(
                "UPDATE tasks SET status=?, done_at=?, pinned=CASE WHEN ?='done' THEN 0 ELSE pinned END WHERE id=? AND status<>?",
                (status, now if status == "done" else "", status, task_id, status),
            ).rowcount == 1

    # ---- 读取 ----

    def pending(self, limit: int) -> list[dict[str, Any]]:
        with self._lock:
            return _dicts(self._db.execute(
                "SELECT * FROM messages WHERE state='pending' ORDER BY ts, msg_id LIMIT ?", (limit,)
            ).fetchall())

    def oldest_pending_ts(self) -> str:
        with self._lock:
            row = self._db.execute("SELECT MIN(ts) FROM messages WHERE state='pending'").fetchone()
            return row[0] or ""

    def tasks(self, status: str = "open") -> list[dict[str, Any]]:
        """status: open / done / all。有截止时间的在前，越近越靠前。"""
        where, args = ("", ()) if status == "all" else (" WHERE t.status=?", (status,))
        with self._lock:
            return _dicts(self._db.execute(
                f"{_TASK_SELECT}{where} ORDER BY t.deadline = '', t.deadline, t.id", args
            ).fetchall())

    def digests(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            return _dicts(self._db.execute(
                "SELECT * FROM digests ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall())

    def messages(self, verdict: str, limit: int = 50, *, q: str = "", group: str = "",
                 offset: int = 0, source: str = '') -> list[dict[str, Any]]:
        """保留命令行的列表返回值，网页用 message_page 读取分页元数据。"""
        return self.message_page(verdict, limit, q=q, group=group, offset=offset, source=source)["messages"]

    def message_page(self, verdict: str = "silent", limit: int = 50, *, q: str = "",
                     group: str = "", offset: int = 0, source: str = '') -> dict[str, Any]:
        if verdict not in ("silent", "task", "pending", "all"):
            raise StoreError(400, "消息状态无效，请重新选择筛选条件。")
        if type(limit) is not int or not 1 <= limit <= 200 or type(offset) is not int or not 0 <= offset <= 9223372036854775807:
            raise StoreError(400, "分页参数无效，请使用 1 至 200 的 limit 和非负 offset。")
        if not isinstance(q, str) or not isinstance(group, str):
            raise StoreError(400, "关键词和群号必须是字符串，请重新输入。")
        clauses, args = [], []
        if verdict == "pending":
            clauses.append("m.state='pending'")
        elif verdict != "all":
            clauses.append("m.verdict=?")
            args.append(verdict)
        if q:
            # instr 不把 % 和 _ 当通配符，筛选在数据库分页之前完成。
            clauses.append("(instr(m.text,?)>0 OR instr(m.sender,?)>0)")
            args.extend((q, q))
        if group:
            clauses.append("m.group_id=?")
            args.append(group)
        if source:
            if source not in ('qq', 'wechat', 'dingtalk', 'chaoxing', 'manual'):
                raise StoreError(400, '来源筛选无效，请重新选择。')
            clauses.append('m.source=?')
            args.append(source)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._lock:
            total = self._db.execute(f"SELECT COUNT(*) FROM messages m{where}", args).fetchone()[0]
            groups = [row[0] for row in self._db.execute("SELECT DISTINCT group_id FROM messages ORDER BY group_id")]
            rows = self._db.execute(
                "SELECT m.msg_id,m.group_id,m.sender,m.text,m.ts,m.state,m.verdict,m.method,m.score,m.reason,m.source,m.group_name,t.id AS task_id"
                f" FROM messages m LEFT JOIN tasks t ON t.msg_id=m.msg_id{where}"
                " ORDER BY m.ts DESC,m.msg_id LIMIT ? OFFSET ?", [*args, limit, offset],
            ).fetchall()
            scopes = _dicts(self._db.execute('SELECT group_id AS id,source,MAX(group_name) AS name FROM messages GROUP BY group_id,source ORDER BY source,group_id').fetchall())
            return {"messages": _dicts(rows), "total": total, "groups": groups, 'scopes': scopes}

    def counts(self) -> dict[str, int]:
        with self._lock:
            one = lambda sql: self._db.execute(sql).fetchone()[0]  # noqa: E731
            return {
                "pending": one("SELECT COUNT(*) FROM messages WHERE state='pending'"),
                "open": one("SELECT COUNT(*) FROM tasks WHERE status='open'"),
                "done": one("SELECT COUNT(*) FROM tasks WHERE status='done'"),
                "digests": one("SELECT COUNT(*) FROM digests"),
            }

    # ---- 来源批次与断点：消息和消费位置在同一事务提交 ----

    def commit_source_batch(self, source: str, records: list[dict[str, Any]], cursor: dict[str, Any]) -> int:
        with self._lock, self._db:
            count = 0
            for record in records:
                count += self._db.execute(
                    'INSERT OR IGNORE INTO messages (msg_id,group_id,group_name,source,sender,text,ts,deadline_hint) VALUES (?,?,?,?,?,?,?,?)',
                    (record['msg_id'], record['group_id'], record['group_name'], source, record['sender'], record['text'], record['ts'], record['deadline_hint']),
                ).rowcount
            self._db.execute('INSERT INTO meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                             ('source_cursor:' + source, json.dumps(cursor, ensure_ascii=False)))
            return count

    def meta_get(self, key: str, default: str = '') -> str:
        with self._lock:
            row = self._db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
            return row[0] if row else default

    def meta_set(self, key: str, value: str) -> None:
        with self._lock, self._db:
            self._db.execute('INSERT INTO meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, value))

    # ---- meta ----

    def web_token(self) -> str:
        """网页/日历令牌：没配置时随机生成一次存进库，重启后不变，日历订阅地址才稳定。"""
        with self._lock, self._db:
            row = self._db.execute("SELECT value FROM meta WHERE key='web_token'").fetchone()
            if row:
                return row[0]
            token = secrets.token_urlsafe(24)
            self._db.execute("INSERT INTO meta VALUES ('web_token', ?)", (token,))
            return token

    def get_llm_settings(self) -> dict[str, Any] | None:
        """网页保存的大模型设置；从没保存过返回 None，此时用环境变量。"""
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key=?", (LLM_KEY,)).fetchone()
        return json.loads(row[0]) if row else None

    def save_llm_settings(self, value: dict[str, Any]) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (LLM_KEY, json.dumps(value, ensure_ascii=False)),
            )

    def clear_llm_settings(self) -> None:
        """删掉网页设置，之后回到环境变量。"""
        with self._lock, self._db:
            self._db.execute("DELETE FROM meta WHERE key=?", (LLM_KEY,))
