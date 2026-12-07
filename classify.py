"""判定一条群消息是不是待办：关键词打分 + 截止时间抽取。纯函数，不读写任何东西。"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass

# 词表按「信号强弱」分档，后续按真实群消息调。
URGENT_WORDS = ("紧急", "务必", "尽快", "立即", "马上", "截止", "逾期", "最后期限")
ACTION_WORDS = ("提交", "填写", "报名", "缴费", "上交", "领取", "签到", "回复", "确认", "携带", "完成", "参加")
NOTICE_WORDS = ("通知", "请各位", "各位同学", "全体", "大家")
CHATTER_WORDS = ("哈哈", "吃啥", "吃什么", "笑死", "晚安", "早安", "表情")
ACK_ONLY = {"收到", "好的", "好", "嗯", "ok", "谢谢", "1", "来了"}

THRESHOLD = 3  # 总分达到它才进待办

_WEEKDAY = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
_DAY_WORDS = {"今天": 0, "今晚": 0, "明天": 1, "明晚": 1, "后天": 2}


@dataclass(frozen=True)
class Verdict:
    is_task: bool
    score: int
    reason: str  # 命中的信号，静默归档时靠它回头排查
    deadline: dt.datetime | None
    category: str  # urgent / action / info


def extract_deadline(text: str, now: dt.datetime) -> dt.datetime | None:
    """抽「今天/明天/后天/本周五/下周一/12月5日 + 几点」。没有日期也没有时间返回 None。"""
    today = now.date()
    day: dt.date | None = None

    m = re.search(r"(今天|今晚|明天|明晚|后天)", text)
    if m:
        day = today + dt.timedelta(days=_DAY_WORDS[m.group(1)])
    if day is None:
        m = re.search(r"(\d{1,2})月(\d{1,2})[日号]", text)
        if m:
            try:
                day = dt.date(today.year, int(m.group(1)), int(m.group(2)))
                if day < today:
                    day = day.replace(year=today.year + 1)
            except ValueError:
                day = None
    if day is None:
        m = re.search(r"(下周|下星期|本周|这周|周|星期)([一二三四五六日天])", text)
        if m:
            monday = today - dt.timedelta(days=today.weekday())
            if m.group(1) in ("下周", "下星期"):
                monday += dt.timedelta(days=7)
            day = monday + dt.timedelta(days=_WEEKDAY[m.group(2)])
            if m.group(1) in ("周", "星期") and day < today:
                day += dt.timedelta(days=7)

    hour = minute = None
    m = re.search(r"(\d{1,2})[:：点](\d{2})?", text)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2) or 0)
        if hour < 12 and re.search(r"(下午|晚上|今晚|明晚)", text):
            hour += 12
        if hour > 23 or minute > 59:
            hour = minute = None

    if day is None and hour is None:
        return None
    if day is None:
        day = today
    if hour is None:
        hour, minute = 23, 59  # 只有日期：算当天结束前
    return dt.datetime.combine(day, dt.time(hour, minute))


def classify(text: str, sender: str, now: dt.datetime) -> Verdict:
    body = text.strip()
    hits: list[str] = []
    score = 0

    def add(points: int, label: str) -> None:
        nonlocal score
        score += points
        hits.append(f"{label}{points:+d}")

    urgent = any(w in body for w in URGENT_WORDS)
    action = any(w in body for w in ACTION_WORDS)
    if urgent:
        add(3, "紧急词")
    if action:
        add(2, "动作词")
    if any(w in body for w in NOTICE_WORDS):
        add(1, "通知词")
    deadline = extract_deadline(body, now)
    if deadline:
        add(2, "截止时间")
    if len(body) >= 20:
        add(1, "长度")

    if body.lower() in ACK_ONLY or len(body) <= 3:
        add(-4, "确认/过短")
    if any(w in body for w in CHATTER_WORDS):
        add(-6, "闲聊词")
    if body.endswith(("?", "？", "吗")) and deadline is None:
        add(-3, "疑问句")

    category = "urgent" if urgent else "action" if action else "info"
    return Verdict(score >= THRESHOLD, score, " ".join(hits) or "无信号", deadline, category)
