"""只使用测试创建的 SQLite 和算法夹具；不连接真实客户端，不读取个人配置。"""
import copy
from contextlib import closing
import datetime as dt
import hashlib
import hmac
import json
import sqlite3
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sources import crypto
from sources.base import SourceError
from sources.local import DingTalkSource, WeChatSource, _table


class LocalSourcesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="noticehub-test-local-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.wx = self.root / "db_storage"
        (self.wx / "contact").mkdir(parents=True)
        (self.wx / "message").mkdir()
        with closing(sqlite3.connect(self.wx / "contact" / "contact.db")) as connection, connection:
            connection.execute("CREATE TABLE contact(username TEXT,nick_name TEXT)")
            connection.executemany("INSERT INTO contact VALUES (?,?)", [("g1@chatroom", "课程一"), ("g2@chatroom", "课程二"), ("friend", "私聊")])
        self.wx_shard(0)
        self.wx_shard(1)
        self.dd = self.root / "dingtalk.db"
        with closing(sqlite3.connect(self.dd)) as connection, connection:
            connection.execute("CREATE TABLE tbconversation(cid TEXT,title TEXT,type INTEGER,subType INTEGER,visible_subdomains TEXT)")
            connection.executemany("INSERT INTO tbconversation VALUES (?,?,?,?,?)", [("g1", "课程一", 2, 0, "group"), ("g2", "课程二", 2, 0, "group"), ("private", "私聊", 1, 0, ""), ("personal", "临时", 2, 1, "personal")])
            for shard in (0, 1):
                connection.execute('CREATE TABLE "tbmsg_%03d"(cid TEXT,mid TEXT,senderId TEXT,createdAt INTEGER,contentType INTEGER,content TEXT)' % shard)
        self.wx_config = {"path": str(self.wx), "plaintext": True, "groups": ["g1@chatroom"], "interval": 60}
        self.dd_config = {"path": str(self.dd), "plaintext": True, "groups": ["g1"], "interval": 60}

    def wx_shard(self, number):
        with closing(sqlite3.connect(self.wx / "message" / ("message_%d.db" % number))) as connection, connection:
            connection.execute("CREATE TABLE Name2Id(user_name TEXT)")
            connection.execute("INSERT INTO Name2Id VALUES ('teacher')")
            for group in ("g1@chatroom", "g2@chatroom"):
                connection.execute('CREATE TABLE "' + _table(group) + '"(local_id INTEGER,local_type INTEGER,real_sender_id INTEGER,create_time INTEGER,message_content BLOB)')

    def add_wx(self, mid, group="g1@chatroom", shard=0, timestamp=100, kind=1):
        with closing(sqlite3.connect(self.wx / "message" / ("message_%d.db" % shard))) as connection, connection:
            connection.execute('INSERT INTO "' + _table(group) + '" VALUES (?,?,?,?,?)', (mid, kind, 1, timestamp, "通知%d" % mid))

    def add_dd(self, mid, group="g1", shard=0, timestamp=100000, kind=1):
        with closing(sqlite3.connect(self.dd)) as connection, connection:
            connection.execute('INSERT INTO "tbmsg_%03d" VALUES (?,?,?,?,?,?)' % shard, (group, str(mid), "teacher", timestamp, kind, json.dumps({"text": "通知%d" % mid}, ensure_ascii=False)))

    def cases(self):
        return [(WeChatSource(), self.wx_config, self.add_wx, "g1@chatroom", "g2@chatroom"), (DingTalkSource(), self.dd_config, self.add_dd, "g1", "g2")]

    def test_real_group_listing_and_configuration_validation(self):
        for source, config, _, group, other in self.cases():
            with self.subTest(source=type(source).__name__):
                without_selection = dict(config, groups=[])
                self.assertEqual(source.groups(without_selection), [{"id": group, "name": "课程一"}, {"id": other, "name": "课程二"}])
                self.assertIn("已校验", source.test(without_selection)["message"])

    def test_baseline_increment_retry_cursor_immutability_and_original_time(self):
        for source, config, add, group, _ in self.cases():
            with self.subTest(source=type(source).__name__):
                add(1)
                incoming = {}
                baseline = source.read(config, incoming)
                self.assertEqual(incoming, {})
                self.assertEqual(baseline.records, [])
                saved = copy.deepcopy(baseline.cursor)
                # 后到的旧发送时间消息仍应收取，不能用轮询时间代替原发送时间。
                add(2, timestamp=200 if isinstance(source, WeChatSource) else 200000)
                batch = source.read(config, baseline.cursor)
                self.assertEqual(baseline.cursor, saved)
                self.assertEqual(len(batch.records), 1)
                record = batch.records[0]
                self.assertEqual(record["text"], "通知2")
                self.assertEqual(record["group_id"], group)
                self.assertEqual(record["sender"], "teacher")
                self.assertEqual(record["group_name"], "课程一")
                self.assertEqual(record["ts"], dt.datetime.fromtimestamp(200).isoformat(timespec="seconds"))
                self.assertNotIn("+", record["ts"])
                self.assertNotIn("Z", record["ts"])
                self.assertTrue(record["msg_id"].startswith("wechat:" if isinstance(source, WeChatSource) else "dingtalk:"))
                # 入库失败时重试同断点，消息内容和编号必须完全一致。
                self.assertEqual(source.read(config, baseline.cursor).records, batch.records)
                self.assertEqual(source.read(config, batch.cursor).records, [])

    def test_empty_allowlist_never_opens_a_file(self):
        for source, config, _, _, _ in self.cases():
            with self.subTest(source=type(source).__name__), patch("sources.local.snapshot") as opened:
                cursor = {"anything": [1]}
                result = source.read(dict(config, groups=[]), cursor)
                self.assertEqual(result.records, [])
                self.assertEqual(result.cursor, cursor)
                self.assertIsNot(result.cursor, cursor)
                opened.assert_not_called()

    def test_cross_group_filtering_and_multiple_shards(self):
        for source, config, add, group, other in self.cases():
            with self.subTest(source=type(source).__name__):
                baseline = source.read(config, {})
                add(10, group=other)
                add(11, shard=1)
                add(12)
                batch = source.read(config, baseline.cursor)
                self.assertEqual({record["text"] for record in batch.records}, {"通知11", "通知12"})
                self.assertEqual({record["group_id"] for record in batch.records}, {group})

    def test_limit_200_does_not_advance_past_unreturned_messages(self):
        for source, config, add, _, _ in self.cases():
            with self.subTest(source=type(source).__name__):
                baseline = source.read(config, {})
                for mid in range(205):
                    add(mid)
                add(999, shard=1)
                first = source.read(config, baseline.cursor)
                self.assertEqual(len(first.records), 200)
                second = source.read(config, first.cursor)
                self.assertEqual(len(second.records), 6)
                all_records = first.records + second.records
                self.assertEqual(len({record["msg_id"] for record in all_records}), 206)
                self.assertEqual(source.read(config, second.cursor).records, [])

    def test_database_rowid_reset_is_not_silently_reported_as_no_messages(self):
        for source, config, add, group, _ in self.cases():
            with self.subTest(source=type(source).__name__):
                add(1)
                baseline = source.read(config, {})
                if isinstance(source, DingTalkSource):
                    path, table = self.dd, 'tbmsg_000'
                else:
                    path, table = self.wx / 'message/message_0.db', _table(group)
                with closing(sqlite3.connect(path)) as connection, connection:
                    connection.execute('DELETE FROM "' + table + '"')
                with self.assertRaisesRegex(SourceError, '替换|重置|断点'):
                    source.read(config, baseline.cursor)

    def test_same_local_id_in_two_wechat_shards_is_not_collapsed(self):
        source = WeChatSource()
        baseline = source.read(self.wx_config, {})
        self.add_wx(7, shard=0)
        self.add_wx(7, shard=1)
        records = source.read(self.wx_config, baseline.cursor).records
        self.assertEqual(len(records), 2)
        self.assertNotEqual(records[0]["msg_id"], records[1]["msg_id"])

    def test_new_wechat_shard_filters_history_using_initial_baseline(self):
        source = WeChatSource()
        with patch("sources.local.time.time", return_value=1000):
            baseline = source.read(self.wx_config, {})
        self.wx_shard(2)
        self.add_wx(1, shard=2, timestamp=500)
        self.add_wx(2, shard=2, timestamp=1001)
        result = source.read(self.wx_config, baseline.cursor)
        self.assertEqual([record["text"] for record in result.records], ["通知2"])
        self.assertEqual(source.read(self.wx_config, result.cursor).records, [])

    def test_non_text_rows_are_consumed_without_blocking_next_batch(self):
        source = DingTalkSource()
        baseline = source.read(self.dd_config, {})
        for mid in range(200):
            self.add_dd(mid, kind=2)
        self.add_dd(201)
        skipped = source.read(self.dd_config, baseline.cursor)
        self.assertEqual(skipped.records, [])
        next_batch = source.read(self.dd_config, skipped.cursor)
        self.assertEqual([record["text"] for record in next_batch.records], ["通知201"])

    def test_missing_paths_and_bad_manual_credentials_are_safe(self):
        for source, config, _, _, _ in self.cases():
            with self.subTest(source=type(source).__name__):
                missing = dict(config, path=str(self.root / "private-path-not-here"))
                with self.assertRaises(SourceError) as error:
                    source.test(missing)
                self.assertIn("不存在", str(error.exception))
                self.assertNotIn(str(self.root), str(error.exception))
                secret = "not-a-key-do-not-leak"
                with self.assertRaises(SourceError) as error:
                    source.test(dict(config, plaintext=False, key=secret, salt="private-salt"))
                self.assertIn("密钥格式", str(error.exception))
                self.assertNotIn(secret, str(error.exception))
                self.assertNotIn("private-salt", str(error.exception))

    def test_malformed_schema_is_an_error_not_an_empty_success(self):
        with closing(sqlite3.connect(self.dd)) as connection, connection:
            connection.execute("DROP TABLE tbmsg_001")
            connection.execute("CREATE TABLE tbmsg_001(broken TEXT)")
        with self.assertRaisesRegex(SourceError, "表结构"):
            DingTalkSource().test(self.dd_config)
        with closing(sqlite3.connect(self.wx / "contact" / "contact.db")) as connection, connection:
            connection.execute("DROP TABLE contact")
        with self.assertRaisesRegex(SourceError, "表结构"):
            WeChatSource().groups(self.wx_config)

    def test_wechat_bad_message_structure_is_not_silently_skipped(self):
        path = self.wx / "message" / "message_1.db"
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute('DROP TABLE "' + _table("g1@chatroom") + '"')
            connection.execute('CREATE TABLE "' + _table("g1@chatroom") + '"(local_id INTEGER)')
        with self.assertRaisesRegex(SourceError, "表结构"):
            WeChatSource().test(self.wx_config)
        with self.assertRaisesRegex(SourceError, "表结构"):
            WeChatSource().read(self.wx_config, {})

    def test_bad_sqlite_format_and_busy_file_are_distinct(self):
        self.dd.write_bytes(b"broken")
        with self.assertRaisesRegex(SourceError, "不是合法 SQLite"):
            DingTalkSource().test(self.dd_config)
        with patch("sources.crypto._capture", side_effect=PermissionError("private-path key-secret")):
            with self.assertRaisesRegex(SourceError, "被占用") as error:
                DingTalkSource().groups(self.dd_config)
        self.assertNotIn("key-secret", str(error.exception))

    def test_snapshot_cleanup_after_structure_error_and_on_success(self):
        work = self.root / "copies"
        work.mkdir()
        actual = tempfile.TemporaryDirectory
        created = []
        def temporary(**kwargs):
            directory = actual(dir=work, **kwargs)
            created.append(Path(directory.name))
            return directory
        with patch("sources.crypto.tempfile.TemporaryDirectory", side_effect=temporary):
            DingTalkSource().groups(self.dd_config)
            with closing(sqlite3.connect(self.dd)) as connection, connection:
                connection.execute("DROP TABLE tbconversation")
            with self.assertRaises(SourceError):
                DingTalkSource().groups(self.dd_config)
        self.assertEqual(len(created), 2)
        self.assertTrue(all(not directory.exists() for directory in created))
        self.assertEqual(list(work.iterdir()), [])

    def test_encryption_failure_does_not_create_a_temporary_plaintext_copy(self):
        with patch.object(crypto, "_capture", return_value=(bytes(4096), b"")), patch.object(crypto, "rebuild", side_effect=SourceError("密钥校验失败；请核对密钥。")), patch.object(crypto.tempfile, "TemporaryDirectory") as directory:
            with self.assertRaisesRegex(SourceError, "密钥校验失败"):
                with crypto.snapshot(self.dd, "dingtalk", bytes(16)):
                    self.fail("错误密钥不得进入可读快照")
        directory.assert_not_called()

    def test_no_source_writes_even_with_live_plaintext_wal(self):
        connection = sqlite3.connect(self.dd)
        self.addCleanup(connection.close)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("INSERT INTO tbconversation VALUES ('g3','日志中的群',2,0,'group')")
        connection.commit()
        before = {path.name: path.read_bytes() for path in self.root.glob("dingtalk.db*")}
        groups = DingTalkSource().groups(self.dd_config)
        self.assertIn({"id": "g3", "name": "日志中的群"}, groups)
        self.assertEqual({path.name: path.read_bytes() for path in self.root.glob("dingtalk.db*")}, before)


class CryptoTests(unittest.TestCase):
    @staticmethod
    def wal(pages):
        header = struct.pack(">6I", 0x377F0682, 3007000, 4096, 0, 123, 456)
        checksum = crypto._checksum(header)
        output = header + struct.pack(">II", *checksum)
        for number, size, page in pages:
            frame = struct.pack(">4I", number, size, 123, 456)
            checksum = crypto._checksum(frame[:8] + page, checksum)
            output += frame + struct.pack(">II", *checksum) + page
        return output

    def test_wal_commit_boundary_ignores_uncommitted_tail(self):
        committed, pending = b"a" * 4096, b"b" * 4096
        data = self.wal([(1, 1, committed), (1, 0, pending)])
        self.assertEqual(crypto.committed_frames(data, 4096), [(1, 1, committed)])
        self.assertEqual(crypto.committed_frames(self.wal([(1, 0, pending)]), 4096), [])
        self.assertEqual(crypto.committed_frames(data + b"partial", 4096), [(1, 1, committed)])
        broken = bytearray(data)
        broken[100] ^= 1
        with self.assertRaisesRegex(SourceError, "校验失败"):
            crypto.committed_frames(bytes(broken), 4096)

    def test_unsupported_platform_is_explicit(self):
        with patch.object(crypto.os, "name", "posix"):
            with self.assertRaisesRegex(SourceError, "仅支持 Windows"):
                crypto.rebuild(bytes(4096), b"", "dingtalk", bytes(16))

    def test_wrong_key_does_not_fall_back_and_closes_cipher(self):
        class WrongCipher:
            closed = False
            def __init__(self, key):
                pass
            def decrypt(self, data):
                return b"x" * len(data)
            def close(self):
                WrongCipher.closed = True
        with patch.object(crypto.os, "name", "nt"), patch.object(crypto, "BCryptAES", WrongCipher):
            with self.assertRaisesRegex(SourceError, "密钥校验失败"):
                crypto.rebuild(bytes(4096), b"", "dingtalk", bytes(16))
        self.assertTrue(WrongCipher.closed)

    def test_wechat_hmac_and_cbc_algorithm_with_mock_aes(self):
        key, salt, iv = b"k" * 32, b"s" * 16, b"i" * 16
        ciphertext = bytes((i % 251 for i in range(4000)))
        page = salt + ciphertext + iv
        mac_key = hashlib.pbkdf2_hmac("sha512", key, bytes(x ^ 0x3A for x in salt), 2, 32)
        page += hmac.new(mac_key, ciphertext + iv + struct.pack("<I", 1), hashlib.sha512).digest()
        class IdentityAES:
            def decrypt(self, value):
                return value
        output = crypto._wechat_page(page, 1, key, salt, IdentityAES())
        self.assertEqual(len(output), 4096)
        self.assertEqual(output[:16], crypto.SQLITE_HEADER)
        self.assertEqual(output[16:32], bytes(a ^ b for a, b in zip(ciphertext[:16], iv)))
        self.assertEqual(output[32:48], bytes(a ^ b for a, b in zip(ciphertext[16:32], ciphertext[:16])))
        with self.assertRaisesRegex(SourceError, "密钥校验失败"):
            crypto._wechat_page(page, 1, b"z" * 32, salt, IdentityAES())

    def test_windows_cng_decrypts_nist_aes128_and_aes256_vectors(self):
        if crypto.os.name != 'nt':
            with self.assertRaises(SourceError):
                crypto.BCryptAES(bytes(16))
            return
        vectors = (
            ('000102030405060708090a0b0c0d0e0f', '69c4e0d86a7b0430d8cdb78070b4c55a'),
            ('000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f', '8ea2b7ca516745bfeafc49904b496089'),
        )
        for key, encrypted in vectors:
            cipher = crypto.BCryptAES(bytes.fromhex(key))
            try:
                self.assertEqual(cipher.decrypt(bytes.fromhex(encrypted)), bytes.fromhex('00112233445566778899aabbccddeeff'))
            finally:
                cipher.close()

    def test_dingtalk_derivation_matches_v3_formula(self):
        uid, salt = "123456789", b"a" * 32
        derived = hashlib.pbkdf2_hmac("sha1", uid.encode("ascii") + salt, b"666DingT", 1000, dklen=32)
        self.assertEqual(crypto.derive_key_v3(uid, salt), hashlib.md5(derived).hexdigest()[:16].encode("ascii"))

    def test_capture_retries_mutating_source_then_reports_busy(self):
        with patch.object(crypto, "_signature", side_effect=[(i, 0, 1) for i in range(6)]), patch.object(crypto, "_optional_signature", return_value=None), patch.object(crypto, "read_shared", return_value=b"x") as read:
            with self.assertRaisesRegex(SourceError, "正在写入"):
                crypto._capture(Path("teaching-only.db"))
        self.assertEqual(read.call_count, 3)


if __name__ == "__main__":
    unittest.main()
