"""待办 → iCalendar（RFC 5545）。只导出未完成且有截止时间的待办，每条一个 30 分钟事件，提前 1 小时提醒。

时间一律换成 UTC（带 Z）：库里存的是本机本地时间，用本机时区换算，日历 App 在任何时区都显示正确。
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _escape(text: str) -> str:
    text = _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    return text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _fold(line: str) -> list[str]:
    """每行不超过 75 字节（按 UTF-8 算），续行以一个空格开头，不拆开多字节字符。"""
    out: list[str] = []
    current: list[str] = []
    size = 0
    for ch in line:
        n = len(ch.encode("utf-8"))
        if size + n > 75:
            out.append("".join(current))
            current, size = [" "], 1
        current.append(ch)
        size += n
    out.append("".join(current))
    return out


def _utc(local_iso: str) -> str:
    # naive 时间 .astimezone() 按本机时区解释
    return dt.datetime.fromisoformat(local_iso).astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def render(tasks: list[dict[str, Any]], now: dt.datetime | None = None, name: str = "noticehub 待办") -> str:
    stamp = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//noticehub//待办//ZH", "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH", f"X-WR-CALNAME:{_escape(name)}",
    ]
    for task in tasks:
        if task.get("status") != "open" or not task.get("deadline"):
            continue
        start = _utc(task["deadline"])
        end = (dt.datetime.fromisoformat(task["deadline"]) + dt.timedelta(minutes=30)).astimezone(
            dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        source_name = {'qq': 'QQ 群', 'wechat': '微信群', 'dingtalk': '钉钉群', 'chaoxing': '学习通课程', 'manual': '手动记录'}.get(task.get('source', 'qq'), '群')
        origin = f"来自{source_name} {task.get('group_name') or task.get('group_id', '')}，发送者 {task.get('sender', '')}"
        lines += [
            "BEGIN:VEVENT",
            # 历史 UID 继续沿用，防止已订阅的日历在项目更名后出现重复事件。
            f"UID:task-{task['id']}@qctd",
            f"DTSTAMP:{stamp}",
            f"DTSTART:{start}",
            f"DTEND:{end}",
            f"SUMMARY:{_escape('【截止】' + task['summary'])}",
            f"DESCRIPTION:{_escape(origin)}",
            "BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{_escape(task['summary'])}", "TRIGGER:-PT1H", "END:VALARM",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    folded = [piece for line in lines for piece in _fold(line)]
    return "\r\n".join(folded) + "\r\n"
