"""OneBot v11 群消息解析与入库（NapCat 的「HTTP 客户端」往这里 POST）。

这里只负责「收」：过滤、规整、落库成 pending。是不是待办由摘要窗口到点后统一判定（pipeline.py）。
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Callable

from store import Store

LOG = logging.getLogger("noticehub")
MAX_TEXT = 4000  # 单条消息入库上限，防止超长内容撑爆库和模型请求


def flatten(message) -> str:
    """消息段 → 纯文本。非文本段留个占位，不丢信息也不假装是文字。"""
    if isinstance(message, str):
        return message.strip()
    parts = []
    for seg in message or []:
        if not isinstance(seg, dict):
            continue
        kind, data = seg.get("type"), seg.get("data") or {}
        if kind == "text":
            parts.append(str(data.get("text") or ""))
        elif kind == "at":
            parts.append(f"@{data.get('name') or data.get('qq') or ''}")
        elif kind != "reply":
            parts.append(f"[{kind}]")
    return "".join(parts).strip()


def handle_event(payload: dict, *, store: Store, groups: set[str] | frozenset[str],
                 now: Callable[[], dt.datetime] = dt.datetime.now) -> tuple[int, dict]:
    """一条上报 → (HTTP 状态码, 响应)。不是群消息、白名单外一律 204，不入库。"""
    if payload.get("post_type") != "message" or payload.get("message_type") != "group":
        return 204, {}
    group_id = str(payload.get("group_id") or "")
    user_id = str(payload.get("user_id") or "")
    if user_id and user_id == str(payload.get("self_id") or ""):
        return 204, {}  # 自己发的
    if group_id not in groups:  # fail-closed：白名单为空就什么都不收
        return 204, {}
    text = (flatten(payload.get("message")) or str(payload.get("raw_message") or "").strip())[:MAX_TEXT]
    if not text or not payload.get("message_id"):
        return 204, {}

    sender_info = payload.get("sender") or {}
    sender = str(sender_info.get("card") or sender_info.get("nickname") or user_id)[:100]
    moment = now()
    msg_id = f"{group_id}:{payload['message_id']}"
    inserted = store.add_message(
        msg_id=msg_id, group_id=group_id, sender=sender, text=text, ts=moment.isoformat(timespec="seconds"),
    )
    LOG.info("%s %s（%d 字，等窗口处理）", "收到" if inserted else "重复", msg_id, len(text))
    return 200, {"ok": True, "inserted": inserted}
