"""仅使用虚构 Cookie 与标准库替身；本文件不验证任何真实账号。

执行入口由主代理决定，本次实现未运行 Python 或测试。
"""
import copy
from datetime import datetime
import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, quote, urlsplit

from sources.base import SourceError
from sources.chaoxing import (
    ChaoxingSource, ChaoxingAuthError, ChaoxingNetworkError,
    ChaoxingPermissionError, ChaoxingResponseError, ChaoxingSecurityError,
    HttpResponse, _HTTPTransport,
)


COOKIE = "fid=123; _uid=fixture-user; token=fictional-secret-123456"
NOW = datetime(2026, 7, 1, 12, 0)
CONFIG = {"cookie": COOKIE, "groups": ["101"], "interval": 1800}
COURSES = """<ul><li><a href='/visit/stucoursemiddle?courseid=101&amp;clazzid=201&amp;cpi=301'>
<span class='course-name' title='高等数学 &amp; 应用'>数学</span></a></li>
<li><a onclick="open('/visit/stucoursemiddle?courseid=102&amp;clazzid=202&amp;cpi=302')">
<span title='大学英语' class='course-name'>英语</span></a></li></ul>"""
SIGNATURES = """<input value='work-sign' id='workEnc'><input name='openc' value='open-sign'>
<input id='enc' value='student-sign'>"""


def response(value="", status=200, headers=None):
    body = value if isinstance(value, bytes) else (json.dumps(value, ensure_ascii=False).encode("utf-8") if not isinstance(value, str) else value.encode("utf-8"))
    return HttpResponse(status, headers or {}, body)


def notice(nid="notice-1", course="101", **extra):
    return {"uuid": nid, "title": "课程通知", "content": "请预习下一章", "sendTime": "2026-06-30 09:10:00", "sendName": "张老师", "attachment": json.dumps([{"att_web": {"courseId": course}}]), **extra}


def work_row(work_id="work-1", title="第一次作业", status="未提交", url=None):
    url = url if url is not None else "/work/detail?workId=" + work_id + "&enc=rotating-sign"
    return ("<li onclick='goTask(this);' data='" + quote(url, safe="") + "'>"
            "<p class='overHidden2 fl'>" + title + "</p><p class='status fl'>" + status + "</p></li>")


DETAIL = "<p>发布时间：2026-06-20 08:30</p><p>作答时间：06-20 08:30 至 07-03 18:00</p>"


class FakeTransport:
    """严格模拟单跳 HTTPS；调用记录只含虚构凭据。"""
    def __init__(self):
        self.calls = []
        self.login = {"result": 1, "userId": "fixture"}
        self.courses = COURSES
        self.notices = {"101": [notice()], "102": []}
        self.works = {"101": "暂无作业", "102": "暂无作业"}
        self.details = {"work-1": DETAIL}
        self.overrides = {}

    def request(self, url, *, headers, timeout, max_bytes):
        self.calls.append({"url": url, "headers": dict(headers), "timeout": timeout, "max_bytes": max_bytes})
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        key = (parts.hostname, parts.path)
        if key in self.overrides:
            value = self.overrides[key]
            if isinstance(value, Exception):
                raise value
            return value
        if parts.path.endswith("userLogin4Uname.do"):
            return response(self.login)
        if parts.path == "/base":
            return response("<input name='fid' value='123'>var fid='123';</input>")
        if parts.path.endswith("courselistdata"):
            return response(self.courses)
        if parts.path.endswith("getNoticeList"):
            return response({"notices": {"list": self.notices.get(query["courseId"][0], [])}})
        if parts.path == "/visit/stucoursemiddle":
            return response(SIGNATURES)
        if parts.path == "/mooc2/work/list":
            return response(self.works[query["courseId"][0]])
        if parts.path == "/work/detail":
            return response(self.details[query["workId"][0]])
        raise AssertionError("替身收到未约定端点")


class ChaoxingSourceTests(unittest.TestCase):
    def setUp(self):
        self.transport = FakeTransport()
        self.source = ChaoxingSource(transport=self.transport, clock=lambda: NOW)

    def test_default_constructor_needs_no_arguments(self):
        self.assertIsInstance(ChaoxingSource(), ChaoxingSource)

    def test_groups_validates_cookie_and_parses_course_entities(self):
        groups = self.source.groups(CONFIG)
        self.assertEqual(groups, [{"id": "101", "name": "高等数学 & 应用"}, {"id": "102", "name": "大学英语"}])
        self.assertTrue(self.transport.calls[0]["url"].startswith(ChaoxingSource.SSO))
        self.assertEqual(len(self.transport.calls), 2)
        self.assertNotIn("clazz_id", str(groups))
        self.assertNotIn(COOKIE, str(groups))

    def test_cookie_without_fid_uses_base_page_metadata(self):
        self.source.groups({**CONFIG, "cookie": "token=fictional-secret-123456"})
        self.assertEqual(urlsplit(self.transport.calls[1]["url"]).path, "/base")
        query = parse_qs(urlsplit(self.transport.calls[2]["url"]).query)
        self.assertEqual(query["courseFid"], ["123"])

    def test_test_actually_requests_sso_and_courses(self):
        result = self.source.test(CONFIG)
        self.assertEqual(set(result), {"message"})
        self.assertIn("2 门课程", result["message"])
        self.assertEqual(len(self.transport.calls), 2)

    def test_empty_whitelist_performs_no_request_and_copies_cursor(self):
        cursor = {"version": 1, "seen_ids": ["old"], "initialized_courses": ["101"]}
        before = copy.deepcopy(cursor)
        batch = self.source.read({**CONFIG, "groups": []}, cursor)
        self.assertEqual(batch.records, [])
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(cursor, before)
        self.assertIsNot(batch.cursor["seen_ids"], cursor["seen_ids"])

    def test_empty_whitelist_without_cookie_is_a_noop(self):
        batch = self.source.read({"groups": []}, None)
        self.assertEqual(batch.records, [])
        self.assertEqual(self.transport.calls, [])
        with self.assertRaises(SourceError):
            self.source.test({"groups": []})

    def test_notice_explicit_deadline_is_local_iso(self):
        self.transport.notices["101"] = [notice(content="请交材料，截止时间：2026年7月3日 18:00")]
        record = self.source.read(CONFIG, {}).records[0]
        self.assertEqual(record["deadline"], "2026-07-03T18:00:00")
        self.assertEqual(record["ts"], "2026-06-30T09:10:00")

    def test_same_platform_notice_id_in_different_courses_stays_distinct(self):
        self.transport.notices["102"] = [notice(course="102")]
        records = self.source.read({**CONFIG, "groups": ["101", "102"]}, {}).records
        self.assertEqual({r["msg_id"] for r in records}, {"chaoxing:notice:101:notice-1", "chaoxing:notice:102:notice-1"})

    def test_whitelist_record_contract_and_publication_time(self):
        self.transport.notices["101"] += [notice("alien", "102")]
        batch = self.source.read(CONFIG, {})
        self.assertEqual(len(batch.records), 1)
        record = batch.records[0]
        self.assertEqual(record, {"msg_id": "chaoxing:notice:101:notice-1", "group_id": "101", "group_name": "高等数学 & 应用", "sender": "张老师", "text": "课程通知\n请预习下一章", "ts": "2026-06-30T09:10:00"})
        for call in self.transport.calls:
            query = parse_qs(urlsplit(call["url"]).query)
            self.assertNotEqual(query.get("courseId"), ["102"])
        self.assertNotIn(COOKIE, str(batch))

    def test_numeric_whitelist_keeps_original_course_id_type(self):
        batch = self.source.read({**CONFIG, "groups": [101]}, {})
        self.assertEqual(batch.records[0]["group_id"], 101)
        self.assertIs(type(batch.records[0]["group_id"]), int)

    def test_no_course_identity_in_notice_is_not_trusted(self):
        self.transport.notices["101"] = [{"uuid": "unknown", "content": "没有课程归属"}]
        self.assertEqual(self.source.read(CONFIG, {}).records, [])

    def test_attachment_json_and_content_course_name_fallback(self):
        self.transport.notices["101"] = [notice("json", attachment=json.dumps({"att_web": json.dumps({"courseId": "101"})})), notice("name", attachment=[], content="课程名称：高等数学 & 应用\n请预习")]
        self.assertEqual(len(self.source.read(CONFIG, {}).records), 2)

    def test_pending_unexpired_work_signatures_and_deadline(self):
        self.transport.works["101"] = work_row()
        batch = self.source.read(CONFIG, {})
        work = next(r for r in batch.records if ":work:" in r["msg_id"])
        self.assertEqual(work["msg_id"], "chaoxing:work:101:work-1")
        self.assertEqual(work["deadline"], "2026-07-03T18:00:00")
        self.assertEqual(work["ts"], "2026-06-20T08:30:00")
        self.assertIn("请完成作业", work["text"])
        self.assertIn("2026-07-03T18:00:00", work["text"])
        call = next(c for c in self.transport.calls if urlsplit(c["url"]).path == "/mooc2/work/list")
        query = parse_qs(urlsplit(call["url"]).query)
        for key, value in {"enc": "work-sign", "openc": "open-sign", "stuenc": "student-sign", "classId": "201", "cpi": "301"}.items():
            self.assertEqual(query[key], [value])

    def test_missing_publication_falls_back_to_current_local_time(self):
        self.transport.works["101"] = work_row()
        self.transport.details["work-1"] = "截止时间：2026-07-03 18:00"
        work = next(r for r in self.source.read(CONFIG, {}).records if ":work:" in r["msg_id"])
        self.assertEqual(work["ts"], "2026-07-01T12:00:00")
        self.assertEqual(work["deadline"], "2026-07-03T18:00:00")

    def test_submitted_expired_and_unknown_deadline_excluded(self):
        self.transport.notices["101"] = []
        self.transport.works["101"] = work_row("submitted", status="已提交") + work_row("expired") + work_row("unknown") + work_row("race")
        self.transport.details.update({"expired": "截止时间：2026-06-30 18:00", "unknown": "没有截止时间信息", "race": "作业已提交；截止时间：2026-07-03 18:00"})
        self.assertEqual(self.source.read(CONFIG, {}).records, [])
        details = [c for c in self.transport.calls if urlsplit(c["url"]).path == "/work/detail"]
        self.assertEqual(len(details), 3)
        self.assertFalse(any("submitted" in c["url"] for c in details))

    def test_expired_missing_year_not_rolled_to_next_year(self):
        self.transport.notices["101"] = []
        self.transport.works["101"] = work_row()
        self.transport.details["work-1"] = "作答时间：01-01 08:00 至 01-03 18:00"
        self.assertEqual(self.source.read(CONFIG, {}).records, [])

    def test_stable_work_id_ignores_rotating_signature_and_skips_detail(self):
        self.transport.works["101"] = work_row()
        first = self.source.read(CONFIG, {})
        self.transport.works["101"] = work_row(url="/work/detail?enc=different&workId=work-1")
        self.transport.calls.clear()
        second = self.source.read(CONFIG, first.cursor)
        self.assertEqual(second.records, [])
        self.assertEqual(first.cursor, second.cursor)
        self.assertFalse(any(urlsplit(c["url"]).path == "/work/detail" for c in self.transport.calls))

    def test_cursor_is_candidate_only_and_retry_without_commit_replays(self):
        cursor = {}
        first = self.source.read(CONFIG, cursor)
        second = self.source.read(CONFIG, cursor)
        self.assertEqual(cursor, {})
        self.assertEqual(first.records, second.records)
        self.assertEqual(self.source.read(CONFIG, first.cursor).records, [])

    def test_first_notice_batch_is_bounded_without_later_history_flood(self):
        self.transport.notices["101"] = [notice(f"n{i:03}", sendTime=f"2026-06-{1 + i // 24:02} {i % 24:02}:00:00") for i in range(80)]
        first = self.source.read(CONFIG, {})
        self.assertEqual(len(first.records), ChaoxingSource.INITIAL_NOTICES)
        self.assertEqual(len(first.cursor["seen_ids"]), 80)
        self.assertEqual(self.source.read(CONFIG, first.cursor).records, [])
        self.transport.notices["101"].append(notice("new", sendTime="2026-07-01 11:00"))
        self.assertEqual(self.source.read(CONFIG, first.cursor).records[0]["msg_id"], "chaoxing:notice:101:new")

    def test_200_cap_does_not_acknowledge_overflow(self):
        self.transport.notices["101"] = [notice(f"n{i:03}") for i in range(250)]
        cursor = {"seen_ids": [], "initialized_courses": ["101"]}
        first = self.source.read(CONFIG, cursor)
        second = self.source.read(CONFIG, first.cursor)
        self.assertEqual(len(first.records), 200)
        self.assertEqual(len(first.cursor["seen_ids"]), 200)
        self.assertEqual(len(second.records), 50)
        self.assertEqual(len({r["msg_id"] for r in first.records + second.records}), 250)

    def test_sso_expired_and_network_failure_have_distinct_errors(self):
        self.transport.login = {"result": 0}
        with self.assertRaises(ChaoxingAuthError):
            self.source.test(CONFIG)
        self.transport.overrides[("sso.chaoxing.com", "/apis/login/userLogin4Uname.do")] = OSError("secret " + COOKIE + " https://example.invalid/?token=leak")
        with self.assertRaises(ChaoxingNetworkError) as captured:
            self.source.test(CONFIG)
        self.assertNotIn(COOKIE, str(captured.exception))
        self.assertNotIn("example.invalid", str(captured.exception))
        self.assertNotIn("Cookie 已失效", str(captured.exception))
        self.assertTrue(captured.exception.__suppress_context__)

    def test_unrecognized_sso_does_not_claim_login_success(self):
        self.transport.login = "<html>服务维护</html>"
        with self.assertRaises(ChaoxingResponseError):
            self.source.test(CONFIG)

    def test_subsite_login_when_sso_valid_is_not_cookie_expired(self):
        self.transport.overrides[("mooc1.chaoxing.com", "/visit/stucoursemiddle")] = response("<form><input type='password'></form>")
        with self.assertRaises(ChaoxingPermissionError):
            self.source.read(CONFIG, {})
        sso_calls = [c for c in self.transport.calls if c["url"] == ChaoxingSource.SSO]
        self.assertEqual(len(sso_calls), 2)

    def test_403_is_permission_error_not_expired(self):
        self.transport.overrides[("mooc2-ans.chaoxing.com", "/mooc2-ans/visit/courselistdata")] = response("私密内容 " + COOKIE, 403)
        with self.assertRaises(ChaoxingPermissionError) as captured:
            self.source.groups(CONFIG)
        self.assertNotIn(COOKIE, str(captured.exception))

    def test_external_redirect_rejected_before_second_request(self):
        self.transport.overrides[("sso.chaoxing.com", "/apis/login/userLogin4Uname.do")] = response("", 302, {"Location": "https://attacker.invalid/steal"})
        with self.assertRaises(ChaoxingSecurityError):
            self.source.test(CONFIG)
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(urlsplit(self.transport.calls[0]["url"]).hostname, "sso.chaoxing.com")

    def test_every_redirect_hop_is_checked(self):
        self.transport.overrides[("sso.chaoxing.com", "/apis/login/userLogin4Uname.do")] = response("", 302, {"Location": "https://i.chaoxing.com/probe"})
        self.transport.overrides[("i.chaoxing.com", "/probe")] = response("", 302, {"location": "http://i.chaoxing.com/unsafe"})
        with self.assertRaises(ChaoxingSecurityError):
            self.source.test(CONFIG)
        self.assertEqual(len(self.transport.calls), 2)
        self.assertTrue(all(c["url"].startswith("https://") for c in self.transport.calls))

    def test_login_redirect_does_not_forward_cookie_to_login_page(self):
        self.transport.overrides[("sso.chaoxing.com", "/apis/login/userLogin4Uname.do")] = response("", 302, {"Location": "https://passport2.chaoxing.com/login"})
        with self.assertRaises(ChaoxingAuthError):
            self.source.test(CONFIG)
        self.assertEqual(len(self.transport.calls), 1)

    def test_malicious_detail_targets_never_receive_cookie(self):
        bad_urls = ["https://evil.invalid/detail?workId=bad", "http://mooc1.chaoxing.com/work/detail?workId=bad", "https://mooc1.chaoxing.com:8443/work/detail?workId=bad", "https://user:pass@mooc1.chaoxing.com/work/detail?workId=bad", "//mooc1.chaoxing.com.evil.invalid/work/detail?workId=bad", "https://mooc1.chaoxing.com\\@evil.invalid/work/detail?workId=bad"]
        for url in bad_urls:
            with self.subTest(url=url):
                self.transport.calls.clear()
                self.transport.works["101"] = work_row(url=url)
                with self.assertRaises(ChaoxingSecurityError):
                    self.source.read(CONFIG, {})
                self.assertFalse(any("workId=bad" in c["url"] for c in self.transport.calls))

    def test_detail_redirect_to_external_host_never_forwards_cookie(self):
        self.transport.works["101"] = work_row()
        self.transport.overrides[("mooc1.chaoxing.com", "/work/detail")] = response("", 302, {"Location": "https://evil.invalid/?token=do-not-log"})
        with self.assertRaises(ChaoxingSecurityError) as captured:
            self.source.read(CONFIG, {})
        self.assertTrue(all(urlsplit(c["url"]).hostname in ChaoxingSource.HOSTS for c in self.transport.calls))
        self.assertNotIn("do-not-log", str(captured.exception))
        self.assertNotIn("evil.invalid", str(captured.exception))

    def test_response_body_size_cap_and_timeout_passed_to_transport(self):
        self.transport.overrides[("sso.chaoxing.com", "/apis/login/userLogin4Uname.do")] = response(b"x" * (ChaoxingSource.MAX_BYTES + 1))
        with self.assertRaises(ChaoxingResponseError):
            self.source.test(CONFIG)
        call = self.transport.calls[0]
        self.assertEqual(call["timeout"], 12.0)
        self.assertEqual(call["max_bytes"], 2 * 1024 * 1024)

    def test_default_transport_disables_redirect_and_bounds_stream_read(self):
        class Stream:
            code = 200
            headers = {}
            requested = None
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self, size):
                self.requested = size
                return b"x" * size
        stream = Stream()
        with patch("sources.chaoxing.build_opener") as factory:
            factory.return_value.open.return_value = stream
            with self.assertRaises(ChaoxingResponseError):
                _HTTPTransport().request(ChaoxingSource.SSO, headers={"Cookie": COOKIE}, timeout=12, max_bytes=100)
            self.assertEqual(stream.requested, 101)
            handlers = factory.call_args.args
            self.assertEqual(handlers[0].proxies, {})
            self.assertIsNone(handlers[1].redirect_request(None, None, 302, "", {}, "https://evil.invalid/"))

    def test_no_environment_endpoint_override(self):
        with patch.dict("os.environ", {"NOTICEHUB_CHAOXING_BASE": "http://attacker.invalid", "QQ_DIGEST_CHAOXING_BASE": "http://attacker.invalid"}):
            self.source.groups(CONFIG)
        self.assertTrue(all(urlsplit(c["url"]).hostname in ChaoxingSource.HOSTS for c in self.transport.calls))

    def test_cookie_echo_is_redacted_in_return_values(self):
        self.transport.notices["101"] = [notice(content="回显 " + COOKIE + " fictional-secret-123456", sendName=COOKIE)]
        batch = self.source.read(CONFIG, {})
        self.assertNotIn(COOKIE, str(batch))
        self.assertNotIn("fictional-secret-123456", str(batch))
        self.assertIn("已隐藏凭据", batch.records[0]["text"])

    def test_transport_arbitrary_exception_never_reaches_user(self):
        self.transport.overrides[("sso.chaoxing.com", "/apis/login/userLogin4Uname.do")] = RuntimeError(COOKIE)
        with self.assertRaises(SourceError) as captured:
            self.source.groups(CONFIG)
        self.assertNotIn(COOKIE, str(captured.exception))
        self.assertTrue(captured.exception.__suppress_context__)

    def test_one_course_failure_aborts_round_without_mutating_cursor(self):
        cursor = {"seen_ids": ["existing"], "initialized_courses": []}
        before = copy.deepcopy(cursor)
        self.transport.works["102"] = "结构已变化"
        with self.assertRaises(ChaoxingResponseError):
            self.source.read({**CONFIG, "groups": ["101", "102"]}, cursor)
        self.assertEqual(cursor, before)
        self.transport.works["102"] = "暂无作业"
        batch = self.source.read({**CONFIG, "groups": ["101", "102"]}, cursor)
        self.assertEqual([r["msg_id"] for r in batch.records], ["chaoxing:notice:101:notice-1"])

    def test_missing_selected_course_does_not_advance_cursor(self):
        cursor = {"seen_ids": [], "initialized_courses": []}
        with self.assertRaises(ChaoxingPermissionError):
            self.source.read({**CONFIG, "groups": ["missing"]}, cursor)
        self.assertEqual(cursor, {"seen_ids": [], "initialized_courses": []})

    def test_unsupported_cursor_version_is_rejected_before_network(self):
        with self.assertRaises(SourceError):
            self.source.read(CONFIG, {"version": 2})
        self.assertEqual(self.transport.calls, [])

    def test_bad_interval_or_header_is_rejected_without_requests(self):
        for override in ({"interval": 1799}, {"interval": float("nan")}, {"cookie": "token=x\r\nX-Fake: y"}, {"groups": "101"}):
            with self.subTest(override=override), self.assertRaises(SourceError):
                self.source.groups({**CONFIG, **override})
        self.assertEqual(self.transport.calls, [])


if __name__ == "__main__":
    unittest.main()
