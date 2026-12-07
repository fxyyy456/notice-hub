"""手动凭据驱动：仅读取指定库的临时快照，不查找账号、不启动线程。

微信：db_storage/contact/contact.db + message/message_<数字>.db。
钉钉：指定 dingtalk.db，V3 AES-128-ECB；显式 plaintext=True 仅供教学快照。
断点按群与分片保存 rowid；新分片以首次同步时间过滤旧历史。
"""
from __future__ import annotations

import copy
import datetime as dt
import functools
import hashlib
import json
import re
import sqlite3
import time
from pathlib import Path

from .base import Batch, SourceError
from .crypto import derive_key_v3, snapshot

LIMIT = 200
_WX_SHARD = re.compile(r"message_\d+\.db\Z")
_WX_TABLE = re.compile(r"Msg_[0-9a-f]{32}\Z")
_DT_TABLE = re.compile(r"tbmsg_\d{3}\Z")
_WX_COLUMNS = {"local_id", "local_type", "real_sender_id", "create_time", "message_content"}
_DT_COLUMNS = {"cid", "mid", "senderId", "createdAt", "contentType", "content"}


def _safe(method):
    """对外只抛固定中文，绝不暴露底层路径、SQL 或凭据。"""
    @functools.wraps(method)
    def wrapped(*args, **kwargs):
        try:
            return method(*args, **kwargs)
        except SourceError:
            raise
        except FileNotFoundError:
            raise SourceError("指定的数据库路径不存在；请在来源设置中重新填写路径。") from None
        except PermissionError:
            raise SourceError("数据库被占用或没有读取权限；请退出客户端或检查文件权限后重试。") from None
        except OSError as error:
            if getattr(error, "winerror", None) in (5, 32, 33) or error.errno in (5, 13, 16):
                raise SourceError("数据库被占用或没有读取权限；请退出客户端或检查文件权限后重试。") from None
            raise SourceError("无法读取数据库或创建临时副本；请检查文件权限与可用磁盘空间后重试。") from None
        except sqlite3.Error:
            raise SourceError("数据库格式或表结构不兼容；请确认客户端版本并重新复制完整数据库。") from None
        except Exception:
            raise SourceError("本地库内容或配置无效；请核对来源设置与数据库版本后重试。") from None
    return wrapped


def _text(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return ""
    return str(value)


def _table(group):
    return "Msg_" + hashlib.md5(group.encode("utf-8")).hexdigest()


def _columns(connection, table, required):
    # table 只能来自固定名称或受限正则；双引号仍按 SQLite 规则转义。
    quoted = '"' + table.replace('"', '""') + '"'
    columns = {row[1] for row in connection.execute("PRAGMA table_info(" + quoted + ")")}
    if not required.issubset(columns):
        raise SourceError("数据库表结构不兼容；当前仅支持微信 4.x 或钉钉 V3 对应消息表，请核对版本。")
    connection.execute("SELECT rowid FROM " + quoted + " LIMIT 0")


def _tables(connection, pattern):
    return sorted(row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'") if pattern.fullmatch(row[0]))


def _settings(config, platform):
    if not isinstance(config, dict) or not isinstance(config.get("path"), str) or not config["path"].strip():
        raise SourceError("尚未填写数据库路径；请在来源设置中填写指定目录或文件。")
    path = Path(config["path"].strip())
    path.stat()  # 区分路径不存在与无权限。
    if platform == "wechat" and not path.is_dir():
        raise SourceError("微信路径不是目录；请填写当前账号的 db_storage 目录。")
    if platform == "dingtalk" and not path.is_file():
        raise SourceError("钉钉路径不是文件；请填写 dingtalk.db 的完整路径。")
    plaintext = config.get("plaintext") is True
    if plaintext:
        return path, None, True
    key = config.get("key", "")
    length = 64 if platform == "wechat" else 32
    if key:
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-fA-F]{%d}" % length, key.strip()):
            raise SourceError("密钥格式无效；微信须填 64 位十六进制 raw key，钉钉须填 32 位十六进制 AES key。")
        return path, bytes.fromhex(key.strip()), False
    if platform == "wechat":
        raise SourceError("尚未填写微信密钥；请填写当前账号的 64 位十六进制 raw key。")
    uid, salt = config.get("uid", ""), config.get("salt", "")
    if not isinstance(uid, str) or not re.fullmatch(r"[0-9]+", uid) or not isinstance(salt, str) or len(salt) != 32 or not salt.isascii():
        raise SourceError("钉钉凭据不完整；请填写 AES key，或同时填写数字 UID 与 32 位 ASCII salt。")
    return path, derive_key_v3(uid, salt.encode("ascii")), False


def _selected(config):
    groups = config.get("groups", [])
    if not isinstance(groups, list) or any(not isinstance(group, str) or not group for group in groups):
        raise SourceError("订阅群列表无效；请重新读取群列表并勾选订阅。")
    return sorted(set(groups))


def _state(cursor):
    if not isinstance(cursor, dict):
        raise SourceError("同步断点无效；请重新保存来源设置后重试。")
    state = copy.deepcopy(cursor)
    if not state:
        return {"initialized": True, "started_at": int(time.time()), "rowids": {}}, True
    if state.get("initialized") is not True or not isinstance(state.get("rowids"), dict):
        raise SourceError("同步断点格式不兼容；请重新保存来源设置后重试。")
    if not isinstance(state.get("started_at"), int) or any(not isinstance(v, int) or v < 0 for v in state["rowids"].values()):
        raise SourceError("同步断点内容无效；请重新保存来源设置后重试。")
    return state, False


def _stream(shard, table, group):
    return json.dumps([shard, table, group], ensure_ascii=False, separators=(",", ":"))


def _iso(timestamp, milliseconds=False):
    return dt.datetime.fromtimestamp(int(timestamp) / (1000 if milliseconds else 1)).isoformat(timespec="seconds")


class WeChatSource:
    @_safe
    def groups(self, config: dict) -> list[dict]:
        root, key, plain = _settings(config, "wechat")
        with snapshot(root / "contact" / "contact.db", "wechat", key, plain) as connection:
            _columns(connection, "contact", {"username", "nick_name"})
            result = {}
            for row in connection.execute("SELECT username,nick_name FROM contact"):
                group = _text(row[0])
                if group.endswith("@chatroom"):
                    result[group] = {"id": group, "name": _text(row[1])}
            return [result[group] for group in sorted(result)]

    @staticmethod
    def _shards(root):
        directory = root / "message"
        paths = sorted((path for path in directory.iterdir() if _WX_SHARD.fullmatch(path.name) and path.is_file()), key=lambda path: path.name)
        if not paths:
            raise SourceError("未找到微信消息分片；请填写包含 contact 与 message 的 db_storage 目录。")
        return paths

    @staticmethod
    def _schema(connection):
        _columns(connection, "Name2Id", {"user_name"})
        tables = _tables(connection, _WX_TABLE)
        for table in tables:
            _columns(connection, table, _WX_COLUMNS)
        return tables

    @_safe
    def test(self, config: dict) -> dict:
        groups = self.groups(config)
        root, key, plain = _settings(config, "wechat")
        for path in self._shards(root):
            with snapshot(path, "wechat", key, plain) as connection:
                self._schema(connection)
        return {"message": "微信数据库已校验，可读取 %d 个群。" % len(groups)}

    @_safe
    def read(self, config: dict, cursor: dict) -> Batch:
        selected = _selected(config)
        if not selected:
            return Batch([], copy.deepcopy(cursor))
        names = {group["id"]: group["name"] for group in self.groups(config)}
        if any(group not in names for group in selected):
            raise SourceError("订阅列表含当前库中不存在的群；请重新读取群列表并保存。")
        root, key, plain = _settings(config, "wechat")
        state, initial = _state(cursor)
        records = []
        for path in self._shards(root):
            with snapshot(path, "wechat", key, plain) as connection:
                tables = set(self._schema(connection))
                senders = {int(row[0]): _text(row[1]) for row in connection.execute("SELECT rowid,user_name FROM Name2Id")}
                for group in selected:
                    table = _table(group)
                    if table not in tables:
                        continue
                    stream = _stream(path.name, table, group)
                    if initial:
                        state["rowids"][stream] = int(connection.execute('SELECT COALESCE(MAX(rowid),0) FROM "' + table + '"').fetchone()[0])
                        continue
                    if stream not in state["rowids"]:
                        state.setdefault("cutoffs", {})[stream] = state["started_at"]
                    maximum = int(connection.execute('SELECT COALESCE(MAX(rowid),0) FROM "' + table + '"').fetchone()[0])
                    if maximum < state['rowids'].get(stream, 0):
                        raise SourceError('微信消息库已替换或记录重排，旧断点不能安全继续；请清除来源配置后重新填写以建立基线。')
                    cutoff = state.get("cutoffs", {}).get(stream, 0)
                    rows = connection.execute(
                        'SELECT rowid AS _nh_rowid,* FROM "' + table + '" WHERE rowid>? ORDER BY rowid LIMIT ?',
                        (state["rowids"].get(stream, 0), LIMIT - len(records)),
                    )
                    for row in rows:
                        state["rowids"][stream] = int(row["_nh_rowid"])
                        if int(row["local_type"] or 0) != 1 or int(row["create_time"] or 0) < cutoff:
                            continue
                        text = _text(row["message_content"]).split("\x01", 1)[0].replace("\x00", "").strip()
                        if not text:
                            continue
                        sender = row["real_sender_id"]
                        if row["local_id"] is None:
                            raise SourceError("微信消息缺少稳定编号；请核对客户端版本后重试。")
                        records.append({
                            "msg_id": "wechat:%s:%s:%s" % (path.stem, group, row["local_id"]),
                            "group_id": group, "group_name": names[group],
                            "sender": senders.get(int(sender or 0), _text(sender)), "text": text,
                            "ts": _iso(row["create_time"]),
                        })
                    if len(records) == LIMIT:
                        return Batch(records, state)
        return Batch(records, state)


class DingTalkSource:
    @staticmethod
    def _groups(connection):
        _columns(connection, "tbconversation", {"cid", "title", "type"})
        result = {}
        for row in connection.execute("SELECT * FROM tbconversation"):
            fields = row.keys()
            if _text(row["type"]).lower() in {"1", "single", "private"}:
                continue
            if "subType" in fields and _text(row["subType"]) == "1":
                continue
            if "visible_subdomains" in fields and _text(row["visible_subdomains"]) == "personal":
                continue
            group = _text(row["cid"])
            if group:
                result[group] = _text(row["title"])
        return result

    @staticmethod
    def _schema(connection):
        tables = _tables(connection, _DT_TABLE)
        if not tables:
            raise SourceError("未找到钉钉消息分表；当前库结构不受支持，请核对钉钉 V3 数据库版本。")
        for table in tables:
            _columns(connection, table, _DT_COLUMNS)
        return tables

    @_safe
    def groups(self, config: dict) -> list[dict]:
        path, key, plain = _settings(config, "dingtalk")
        with snapshot(path, "dingtalk", key, plain) as connection:
            groups = self._groups(connection)
            return [{"id": group, "name": groups[group]} for group in sorted(groups)]

    @_safe
    def test(self, config: dict) -> dict:
        path, key, plain = _settings(config, "dingtalk")
        with snapshot(path, "dingtalk", key, plain) as connection:
            groups = self._groups(connection)
            self._schema(connection)
        return {"message": "钉钉数据库已校验，可读取 %d 个群。" % len(groups)}

    @_safe
    def read(self, config: dict, cursor: dict) -> Batch:
        selected = _selected(config)
        if not selected:
            return Batch([], copy.deepcopy(cursor))
        path, key, plain = _settings(config, "dingtalk")
        state, initial = _state(cursor)
        records = []
        with snapshot(path, "dingtalk", key, plain) as connection:
            names = self._groups(connection)
            if any(group not in names for group in selected):
                raise SourceError("订阅列表含当前库中不存在的群；请重新读取群列表并保存。")
            for table in self._schema(connection):
                for group in selected:
                    stream = _stream(path.name, table, group)
                    if initial:
                        state["rowids"][stream] = int(connection.execute('SELECT COALESCE(MAX(rowid),0) FROM "' + table + '" WHERE cid=?', (group,)).fetchone()[0])
                        continue
                    if stream not in state["rowids"]:
                        state.setdefault("cutoffs", {})[stream] = state["started_at"] * 1000
                    maximum = int(connection.execute('SELECT COALESCE(MAX(rowid),0) FROM "' + table + '" WHERE cid=?', (group,)).fetchone()[0])
                    if maximum < state['rowids'].get(stream, 0):
                        raise SourceError('钉钉消息库已替换或记录重排，旧断点不能安全继续；请清除来源配置后重新填写以建立基线。')
                    cutoff = state.get("cutoffs", {}).get(stream, 0)
                    rows = connection.execute(
                        'SELECT rowid AS _nh_rowid,* FROM "' + table + '" WHERE cid=? AND rowid>? ORDER BY rowid LIMIT ?',
                        (group, state["rowids"].get(stream, 0), LIMIT - len(records)),
                    )
                    for row in rows:
                        state["rowids"][stream] = int(row["_nh_rowid"])
                        if _text(row["contentType"]) != "1" or int(row["createdAt"] or 0) < cutoff:
                            continue
                        try:
                            content = json.loads(_text(row["content"]))
                        except (ValueError, TypeError):
                            continue
                        text = content.get("text") if isinstance(content, dict) else None
                        if not isinstance(text, str) or not text.strip():
                            continue
                        if not _text(row["mid"]):
                            raise SourceError("钉钉消息缺少稳定编号；当前库结构不兼容，请核对客户端版本。")
                        records.append({
                            "msg_id": "dingtalk:%s:%s" % (group, row["mid"]),
                            "group_id": group, "group_name": names[group],
                            "sender": _text(row["senderId"]), "text": text.strip(), "ts": _iso(row["createdAt"], True),
                        })
                    if len(records) == LIMIT:
                        return Batch(records, state)
        return Batch(records, state)
