"""学习通手动 Cookie 来源；仅标准库，不登录账号、不读取浏览器或环境配置。

transport 契约：request(url, *, headers, timeout, max_bytes) -> HttpResponse。
替身必须返回单跳响应，不得自行跟随重定向；body 必须是 bytes，网络失败应抛出
OSError／TimeoutError。真实传输在读取时限制大小，来源层再次校验替身响应。
clock 是返回本地 datetime 的可调用对象。cursor v1 含 seen_ids 与
initialized_courses；仅由调用方在入库成功后保存，不做有损 ID 淘汰。
仅支持已核对的泛雅网页结构；离线 fixtures 不代表真实账号已经接通。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from html import unescape
from html.parser import HTMLParser
from http.client import HTTPException
import json
import re
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .base import Batch, SourceError


class ChaoxingAuthError(SourceError):
    """SSO 明确拒绝登录态。"""


class ChaoxingNetworkError(SourceError):
    """网络失败；不能据此判断 Cookie 过期。"""


class ChaoxingPermissionError(SourceError):
    """已登录，但课程或子站没有访问权限。"""


class ChaoxingResponseError(SourceError):
    """响应结构不兼容或超过安全上限。"""


class ChaoxingSecurityError(SourceError):
    """拒绝不可信目标，不携带 Cookie 发出请求。"""


class _SiteLogin(SourceError):
    pass


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _HTTPTransport:
    def request(self, url, *, headers, timeout, max_bytes):
        # 不继承系统代理；重定向由来源层逐跳校验，urllib 不自动转发凭据。
        opener = build_opener(ProxyHandler({}), _NoRedirect())
        try:
            response = opener.open(Request(url, headers=headers, method="GET"), timeout=timeout)
        except HTTPError as exc:
            response = exc
        with response:
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise ChaoxingResponseError("学习通响应超过大小限制，请稍后重试或减少订阅课程。")
            return HttpResponse(int(response.code), dict(response.headers.items()), body)


class _Node:
    def __init__(self, tag="", attrs=None, parent=None):
        self.tag, self.attrs, self.parent = tag, dict(attrs or []), parent
        self.children: list[Any] = []

    def walk(self):
        yield self
        for child in self.children:
            if isinstance(child, _Node):
                yield from child.walk()

    def text(self):
        return " ".join(child.text() if isinstance(child, _Node) else child for child in self.children)


class _HTML(HTMLParser):
    def __init__(self, text):
        super().__init__(convert_charrefs=True)
        self.root = self.current = _Node()
        self.feed(text)
        self.close()

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, attrs, self.current)
        self.current.children.append(node)
        if tag not in {"input", "br", "img", "hr", "meta", "link", "source", "wbr", "area", "base", "embed", "param", "col"}:
            self.current = node

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if self.current.tag == tag:
            self.current = self.current.parent

    def handle_endtag(self, tag):
        node = self.current
        while node.parent is not None:
            if node.tag == tag:
                self.current = node.parent
                return
            node = node.parent

    def handle_data(self, data):
        self.current.children.append(data)


def _plain(value):
    return " ".join(_HTML(str(value or "")).root.text().split())


_DATE = re.compile(
    r"(?<!\d)(?:(\d{4})\s*[年./-]\s*)?(\d{1,2})\s*[月./-]\s*(\d{1,2})日?[ T]+(\d{1,2}):(\d{2})(?::(\d{2}))?(?!\d)"
)


def _date(value, now):
    if value is None or value == "":
        return None
    try:
        if isinstance(value, (int, float)) or re.fullmatch(r"\d{10}|\d{13}", str(value)):
            number = float(value)
            return datetime.fromtimestamp(number / 1000 if number > 100000000000 else number)
        text = str(value).strip()
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            return parsed.astimezone().replace(tzinfo=None) if parsed.tzinfo else parsed
        except ValueError:
            pass
        match = _DATE.search(text)
        if match:
            y, m, d, hour, minute, second = match.groups()
            return datetime(int(y or now.year), int(m), int(d), int(hour), int(minute), int(second or 0))
    except (ValueError, TypeError, OSError, OverflowError):
        pass
    return None


def _iso(value):
    return value.replace(tzinfo=None).isoformat(timespec="seconds")


class ChaoxingSource:
    MAX_BYTES = 2 * 1024 * 1024
    TIMEOUT = 12.0
    MAX_RECORDS = 200
    INITIAL_NOTICES = 20
    MAX_REDIRECTS = 5
    # 精确主机，不接受 *.chaoxing.com，更不允许学校自定义域名携带凭据。
    HOSTS = frozenset({"sso.chaoxing.com", "i.chaoxing.com", "mooc2-ans.chaoxing.com", "notice.chaoxing.com", "mooc1.chaoxing.com", "passport2.chaoxing.com", "passport.chaoxing.com"})
    SSO = "https://sso.chaoxing.com/apis/login/userLogin4Uname.do"
    BASE = "https://i.chaoxing.com/base"
    COURSES = "https://mooc2-ans.chaoxing.com/mooc2-ans/visit/courselistdata"
    NOTICES = "https://notice.chaoxing.com/pc/notice/getNoticeList"
    COURSE_PAGE = "https://mooc1.chaoxing.com/visit/stucoursemiddle"
    WORK_LIST = "https://mooc1.chaoxing.com/mooc2/work/list"

    def __init__(self, *, transport=None, clock=None):
        self._transport = transport if transport is not None else _HTTPTransport()
        self._clock = clock if clock is not None else datetime.now

    @staticmethod
    def _config(config, *, allow_empty=False):
        if not isinstance(config, dict):
            raise SourceError("学习通配置格式错误，请重新保存配置。")
        groups = config.get("groups", [])
        if not isinstance(groups, list) or any(not isinstance(g, (str, int)) or isinstance(g, bool) for g in groups):
            raise SourceError("学习通订阅课程格式错误，请重新选择课程。")
        cookie = config.get("cookie", "")
        if (not isinstance(cookie, str) or any(ord(c) < 32 or ord(c) > 126 for c in cookie)
                or not cookie.strip() and not (allow_empty and not groups)):
            raise SourceError("请粘贴有效的学习通网页 Cookie，不能包含换行或非 ASCII 字符。")
        interval = config.get("interval", 1800)
        if isinstance(interval, bool) or not isinstance(interval, (int, float)) or not 1800 <= interval < float("inf"):
            raise SourceError("学习通同步间隔不能少于 1800 秒，请修改设置。")
        return cookie.strip(), groups

    @classmethod
    def _safe_url(cls, url):
        try:
            if not isinstance(url, str) or any(ord(c) <= 32 or ord(c) == 127 for c in url) or "\\" in url:
                raise ValueError
            parsed = urlsplit(url)
            if (parsed.scheme != "https" or parsed.hostname not in cls.HOSTS or parsed.port not in (None, 443)
                    or parsed.username is not None or parsed.password is not None or parsed.fragment):
                raise ValueError
        except (ValueError, TypeError):
            raise ChaoxingSecurityError("学习通返回了不可信链接，已阻止携带 Cookie 访问；请检查课程页面。") from None
        return url

    @staticmethod
    def _clean(value, cookie):
        text = str(value or "").replace(cookie, "[已隐藏凭据]")
        # 响应意外回显单个 Cookie 值时也不交给管理器或界面。
        for part in cookie.split(";"):
            _, sep, secret = part.strip().partition("=")
            if sep and len(secret) >= 8:
                text = text.replace(secret, "[已隐藏凭据]")
        return text

    def _fetch(self, cookie, url, params=None):
        if params:
            url += ("&" if "?" in url else "?") + urlencode(params)
        for hop in range(self.MAX_REDIRECTS + 1):
            self._safe_url(url)
            target = urlsplit(url)
            if target.hostname in {"passport2.chaoxing.com", "passport.chaoxing.com"} or "login" in target.path.lower() and url.split("?", 1)[0] != self.SSO:
                raise _SiteLogin("学习通子站要求重新验证登录。")
            try:
                response = self._transport.request(url, headers={"Cookie": cookie, "User-Agent": "noticehub-chaoxing/1.0 (read-only)", "Accept": "*/*", "Accept-Encoding": "identity"}, timeout=self.TIMEOUT, max_bytes=self.MAX_BYTES)
            except SourceError:
                # 不信任注入传输的错误文本，避免把 Cookie 或 URL 查询串带出去。
                raise ChaoxingResponseError("学习通响应读取失败或超过大小限制，请稍后重试。") from None
            except (URLError, TimeoutError, OSError, HTTPException):
                raise ChaoxingNetworkError("学习通网络连接失败，无法判断登录是否过期；请检查网络后重试。") from None
            except Exception:
                raise ChaoxingResponseError("学习通传输返回异常，请检查网络或更新来源适配器。") from None
            if (not isinstance(response, HttpResponse) or not isinstance(response.body, bytes)
                    or not isinstance(response.headers, dict) or type(response.status) is not int
                    or not all(isinstance(k, str) and isinstance(v, str) for k, v in response.headers.items())):
                raise ChaoxingResponseError("学习通传输响应格式不兼容，请更新来源适配器。")
            if len(response.body) > self.MAX_BYTES:
                raise ChaoxingResponseError("学习通响应超过大小限制，请稍后重试或减少订阅课程。")
            status = response.status
            if status in {301, 302, 303, 307, 308}:
                location = next((v for k, v in response.headers.items() if k.lower() == "location"), None)
                if not isinstance(location, str) or not location:
                    raise ChaoxingResponseError("学习通重定向缺少目标，请稍后重试。")
                url = self._safe_url(urljoin(url, location))
                continue
            if status == 401:
                raise _SiteLogin("学习通子站要求重新验证登录。")
            if status == 403:
                raise ChaoxingPermissionError("学习通拒绝访问此课程或子站，请检查课程权限和 Cookie 是否完整。")
            if not 200 <= status < 300:
                raise ChaoxingNetworkError("学习通服务暂时不可用，未判定 Cookie 过期；请稍后重试。")
            return response.body.decode("utf-8", errors="replace")
        raise ChaoxingSecurityError("学习通重定向次数过多，已停止访问；请稍后重试。")

    def _get(self, cookie, url, params=None):
        text = self._fetch(cookie, url, params)
        low = text.lower()
        # 不用通知正文中的“请登录”等自然语言判失效。
        if ("fanyalogin" in low or re.search(r'<input\b[^>]*type\s*=\s*[\'"]password', low)
                or "账号密码登录" in low and "<form" in low):
            raise _SiteLogin("学习通子站要求重新验证登录。")
        if "没有此页面访问权限" in text or "无权限" in text:
            raise ChaoxingPermissionError("学习通课程权限不足，请确认仍在该课程中并重新导入完整 Cookie。")
        return text

    def _validate(self, cookie):
        try:
            text = self._fetch(cookie, self.SSO)
        except _SiteLogin:
            raise ChaoxingAuthError("学习通 Cookie 已失效，请重新登录网页并导入 Cookie。") from None
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
        if isinstance(payload, dict) and "result" in payload:
            if str(payload["result"]) == "1":
                return
            if payload["result"] in (0, "0", False, -1, "-1"):
                raise ChaoxingAuthError("学习通 Cookie 已失效，请重新登录网页并导入 Cookie。")
            raise ChaoxingResponseError("学习通登录校验响应不兼容，不能确认登录状态；请稍后重试。")
        # SSO 结构变化时只能报告未知，不能把任意首页 200 当成登录成功。
        raise ChaoxingResponseError("学习通登录校验响应不兼容，不能确认登录状态；请稍后重试。")

    def _site_failure(self, cookie):
        self._validate(cookie)
        raise ChaoxingPermissionError("学习通登录仍有效，但课程子站要求登录；请重新导入包含该子站的完整 Cookie。")

    def _courses(self, cookie):
        match = re.search(r"(?:^|;\s*)fid=([^;]+)", cookie, re.I)
        if match:
            fid = match.group(1).strip()
        else:
            page = self._get(cookie, self.BASE)
            match = re.search(r'''(?:fid|courseFid)\s*[=:]\s*['"]?(\d+)''', page, re.I)
            if not match:
                raise ChaoxingResponseError("学习通课程机构信息缺失，请重新导入完整 Cookie。")
            fid = match.group(1)
        page = self._get(cookie, self.COURSES, {"courseType": "1", "courseFid": fid})
        root = _HTML(page).root
        names = [n.attrs.get("title") or n.text().strip() for n in root.walk() if "course-name" in (n.attrs.get("class") or "")]
        rows, seen = [], set()
        for node in root.walk():
            for value in node.attrs.values():
                if not value or "/visit/stucoursemiddle?" not in value:
                    continue
                match = re.search(r"(?:https://[^\s\'\"<>]+)?/visit/stucoursemiddle\?[^\s\'\"<>]+", value)
                if not match:
                    continue
                query = parse_qs(urlsplit(unescape(match.group(0))).query)
                cid, clazz, cpi = (query.get(k, [""])[0] for k in ("courseid", "clazzid", "cpi"))
                if not (cid and clazz and cpi) or cid in seen:
                    continue
                if self._clean(cid, cookie) != cid:
                    raise ChaoxingResponseError("学习通课程标识包含异常凭据内容，已停止读取。")
                seen.add(cid)
                name = names[len(rows)] if len(rows) < len(names) else cid
                rows.append({"id": cid, "name": self._clean(name, cookie), "clazz_id": clazz, "cpi": cpi})
        if not rows and not any(marker in page for marker in ("暂无课程", "没有课程")):
            raise ChaoxingResponseError("学习通课程页面结构不兼容，请更新来源适配器。")
        return rows

    def groups(self, config):
        """真实校验登录并返回 [{id: str, name: str}]，不公开课程签名。"""
        cookie, _ = self._config(config)
        self._validate(cookie)
        try:
            return [{"id": row["id"], "name": row["name"]} for row in self._courses(cookie)]
        except _SiteLogin:
            self._site_failure(cookie)

    def test(self, config):
        """真实读取课程后返回唯一字段 message，不缓存连接成功状态。"""
        courses = self.groups(config)
        return {"message": f"学习通登录有效，已读取 {len(courses)} 门课程。"}

    @staticmethod
    def _notice_course(item, courses):
        cid = item.get("courseId", item.get("courseid", ""))
        attachments = item.get("attachment", [])
        if isinstance(attachments, str):
            try:
                attachments = json.loads(attachments)
            except ValueError:
                attachments = []
        if isinstance(attachments, dict):
            attachments = [attachments]
        for attachment in attachments if isinstance(attachments, list) else []:
            if not isinstance(attachment, dict):
                continue
            raw = attachment.get("att_web", attachment)
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except ValueError:
                    continue
            if isinstance(raw, dict):
                cid = raw.get("courseId") or raw.get("courseid") or cid
        if not cid:
            match = re.search(r"课程名称[:：]\s*([^：\n<]+)", str(item.get("content") or ""))
            matches = [c["id"] for c in courses if match and c["name"] == match.group(1).strip()]
            if len(matches) == 1:
                cid = matches[0]
        return str(cid or "")

    def _notices(self, cookie, course, courses, original_id, now):
        text = self._get(cookie, self.NOTICES, {"courseId": course["id"]})
        try:
            payload = json.loads(text)
        except ValueError:
            raise ChaoxingResponseError("学习通通知响应格式不兼容，请更新来源适配器。") from None
        if isinstance(payload, dict) and isinstance(payload.get("notices"), dict):
            items = payload["notices"].get("list")
        elif isinstance(payload, dict):
            items = payload.get("data")
        else:
            items = payload
        if not isinstance(items, list):
            raise ChaoxingResponseError("学习通通知列表缺失，请检查课程权限或更新来源适配器。")
        records = []
        for item in items:
            if not isinstance(item, dict):
                raise ChaoxingResponseError("学习通通知字段不兼容，请更新来源适配器。")
            # 即使接口接收 courseId，也不能相信返回结果已完成白名单过滤。
            if self._notice_course(item, courses) != course["id"]:
                continue
            nid = item.get("uuid") or item.get("idCode") or item.get("id")
            if not nid:
                raise ChaoxingResponseError("学习通通知缺少稳定 ID，已停止同步以免重复入库。")
            if self._clean(str(nid), cookie) != str(nid):
                raise ChaoxingResponseError("学习通通知标识包含异常凭据内容，已停止读取。")
            publication = _date(item.get("sendTime") or item.get("insertTime"), now) or now
            content = "\n".join(p for p in (_plain(item.get("title")), _plain(item.get("content"))) if p)
            record = {"msg_id": f"chaoxing:notice:{course['id']}:{nid}", "group_id": original_id, "group_name": course["name"], "sender": self._clean(_plain(item.get("sendName") or item.get("senderName") or item.get("createrName") or "超星通知"), cookie), "text": self._clean(content, cookie), "ts": _iso(publication)}
            deadline_match = re.search(r"(?:截止时间|结束时间|截至|deadline)\s*[:：]?\s*(" + _DATE.pattern + r")", content, re.I)
            deadline = _date(deadline_match.group(1), now) if deadline_match else None
            if deadline:
                record["deadline"] = _iso(deadline)
            records.append(record)
        return sorted(records, key=lambda r: (r["ts"], r["msg_id"]), reverse=True)

    def _works(self, cookie, course, original_id, now, seen):
        page = self._get(cookie, self.COURSE_PAGE, {"courseid": course["id"], "clazzid": course["clazz_id"], "cpi": course["cpi"], "ismooc2": "1", "v": "2"})
        signatures = {}
        for node in _HTML(page).root.walk():
            name = node.attrs.get("id") or node.attrs.get("name")
            if name in {"workEnc", "openc", "enc"} and node.attrs.get("value"):
                signatures[name] = node.attrs["value"]
        if set(signatures) != {"workEnc", "openc", "enc"}:
            raise ChaoxingResponseError("学习通作业签名缺失，请检查课程权限或更新来源适配器。")
        page = self._get(cookie, self.WORK_LIST, {"courseId": course["id"], "classId": course["clazz_id"], "cpi": course["cpi"], "ut": "s", "openc": signatures["openc"], "enc": signatures["workEnc"], "stuenc": signatures["enc"], "isdisplaytable": "2", "t": str(int(now.timestamp() * 1000))})
        rows = [n for n in _HTML(page).root.walk() if n.tag == "li" and "goTask" in (n.attrs.get("onclick") or "")]
        if not rows and not any(marker in page for marker in ("暂无作业", "没有作业", "暂无数据")):
            raise ChaoxingResponseError("学习通作业列表结构不兼容，请更新来源适配器。")
        records = []
        for row in rows:
            status = " ".join(n.text() for n in row.walk() if "status" in (n.attrs.get("class") or "").split())
            if any(word in status for word in ("已提交", "已完成", "已截止", "已过期")) or not any(word in status for word in ("未提交", "待提交", "未交", "进行中")):
                continue
            raw_url = unquote(row.attrs.get("data") or "")
            if not raw_url:
                raise ChaoxingResponseError("学习通作业详情地址缺失，请更新来源适配器。")
            detail_url = self._safe_url(urljoin(self.WORK_LIST, raw_url))
            query = parse_qs(urlsplit(detail_url).query)
            work_id = next((query[key][0] for key in ("workId", "workid", "workAnswerId") if query.get(key)), None)
            if not work_id:
                raise ChaoxingResponseError("学习通作业缺少稳定 ID，已停止同步以免重复入库。")
            msg_id = f"chaoxing:work:{course['id']}:{work_id}"
            if self._clean(msg_id, cookie) != msg_id:
                raise ChaoxingResponseError("学习通作业标识包含异常凭据内容，已停止读取。")
            if msg_id in seen:
                continue
            if len(records) >= self.MAX_RECORDS:
                break
            detail = _plain(self._get(cookie, detail_url))
            if any(word in detail for word in ("作业已提交", "提交状态：已提交", "提交状态:已提交")):
                continue
            marked = re.search(r"(?:截止时间|结束时间)\s*[:：]?\s*(" + _DATE.pattern + r")", detail)
            deadline = _date(marked.group(1), now) if marked else None
            if deadline is None:
                window = re.search(r"作答时间\s*[:：]\s*(" + _DATE.pattern + r")\s*至\s*(" + _DATE.pattern + r")", detail)
                if window:
                    # 用独立子匹配避免日期模式中的捕获组改变结束日期索引。
                    dates = list(_DATE.finditer(window.group(0)))
                    start, deadline = (_date(m.group(0), now) for m in dates[:2])
                    if start and deadline and deadline < start and not dates[1].group(1):
                        try:
                            deadline = deadline.replace(year=deadline.year + 1)
                        except ValueError:
                            deadline = None
            if deadline is None or deadline <= now:
                continue
            published = re.search(r"(?:发布时间|发布于)\s*[:：]?\s*(" + _DATE.pattern + r")", detail)
            publication = _date(published.group(1), now) if published else None
            title = next((n.text().strip() for n in row.walk() if "overHidden2" in (n.attrs.get("class") or "").split()), "课程作业")
            records.append({"msg_id": msg_id, "group_id": original_id, "group_name": course["name"], "sender": "超星作业", "text": self._clean(f"请完成作业：{title}\n截止时间：{_iso(deadline)}", cookie), "ts": _iso(publication or now), "deadline": _iso(deadline)})
        return records

    def read(self, config, cursor=None):
        """返回最多 200 条记录及候选断点；任一课程失败则整轮抛 SourceError。"""
        cookie, groups = self._config(config, allow_empty=True)
        if cursor is not None and not isinstance(cursor, dict):
            raise SourceError("学习通同步断点格式错误，请重置该来源断点。")
        cursor = cursor or {}
        if cursor.get("version", 1) != 1:
            raise SourceError("学习通同步断点版本不兼容，请重置该来源断点。")
        seen_ids = cursor.get("seen_ids", [])
        initialized = cursor.get("initialized_courses", [])
        if not isinstance(seen_ids, list) or not all(isinstance(x, str) for x in seen_ids) or not isinstance(initialized, list) or not all(isinstance(x, str) for x in initialized):
            raise SourceError("学习通同步断点格式错误，请重置该来源断点。")
        # 始终复制；来源从不修改调用方持有的已提交断点。
        seen, initialized_set = set(seen_ids), set(initialized)
        if not groups:
            return Batch([], {"version": 1, "seen_ids": list(seen_ids), "initialized_courses": list(initialized)})
        self._validate(cookie)
        now = self._clock()
        if now.tzinfo is not None:
            now = now.astimezone().replace(tzinfo=None)
        try:
            courses = self._courses(cookie)
            by_id = {row["id"]: row for row in courses}
            chosen = dict((str(g), g) for g in groups)
            if any(cid not in by_id for cid in chosen):
                raise ChaoxingPermissionError("订阅的学习通课程已不可见，请重新读取课程并保存订阅。")
            records = []
            for cid, original_id in chosen.items():
                course = by_id[cid]
                notices = self._notices(cookie, course, courses, original_id, now)
                if cid not in initialized_set:
                    # 首次只取最近有限通知，其余作为明确跳过的历史基线。
                    seen.update(r["msg_id"] for r in notices[self.INITIAL_NOTICES:])
                    notices = notices[:self.INITIAL_NOTICES]
                    initialized_set.add(cid)
                # 任一课程失败则整轮抛错，不返回任何候选断点。
                works = self._works(cookie, course, original_id, now, seen)
                for record in notices + works:
                    if record["msg_id"] in seen or len(records) >= self.MAX_RECORDS:
                        continue
                    records.append(record)
                    seen.add(record["msg_id"])
            return Batch(records, {"version": 1, "seen_ids": sorted(seen), "initialized_courses": sorted(initialized_set)})
        except _SiteLogin:
            self._site_failure(cookie)
