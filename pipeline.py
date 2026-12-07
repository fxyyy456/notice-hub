"""摘要窗口：到点后把待处理消息成批判定，写出摘要和待办。

判定顺序：规则先给每条打分；分数明显偏低的（闲聊、确认）直接记为「不是待办」，不送模型；
其余按批送大模型。模型失败或某条结果不合格时，这些消息回落到规则判定，并在记录里标成 rules-fallback。
"""

from __future__ import annotations

import datetime as dt
import logging
import threading
from typing import Any, Callable

from classify import Verdict, classify
from llm import LlmClient, LlmError
from store import Store

LOG = logging.getLogger("noticehub")

PREFILTER = 0     # 规则分低于它的不送模型
BATCH = 30        # 每次模型请求最多带几条
MAX_PENDING = 200  # 一个窗口最多处理几条，其余留给下一轮


class Busy(Exception):
    """上一轮窗口还没处理完。"""


def _iso(moment: dt.datetime) -> str:
    return moment.isoformat(timespec="seconds")


class Engine:
    def __init__(self, store: Store, llm: LlmClient | None, window_minutes: int,
                 clock: Callable[[], dt.datetime] = dt.datetime.now,
                 llm_source: Callable[[], LlmClient | None] | None = None) -> None:
        self.store = store
        # llm_source 在每轮判定前调用一次，网页改了大模型设置，下一轮就用新的；不传则固定用 llm
        self._llm_now: Callable[[], LlmClient | None] = llm_source or (lambda: llm)
        self.window = dt.timedelta(minutes=window_minutes)
        self.clock = clock
        self.last_llm_error = ""
        self._run_lock = threading.Lock()

    @property
    def llm(self) -> LlmClient | None:
        return self._llm_now()

    # ---- 调度判断 ----

    def next_due(self) -> str:
        """最早一条待处理消息 + 窗口长度；没有待处理消息返回空串。"""
        oldest = self.store.oldest_pending_ts()
        return _iso(dt.datetime.fromisoformat(oldest) + self.window) if oldest else ""

    def due(self, now: dt.datetime | None = None) -> bool:
        due_at = self.next_due()
        return bool(due_at) and dt.datetime.fromisoformat(due_at) <= (now or self.clock())

    # ---- 执行 ----

    def tick(self, *, force: bool = False) -> dict[str, Any] | None:
        """处理一个窗口。没到点（且非 force）或没有待处理消息返回 None。"""
        if not self._run_lock.acquire(blocking=False):
            raise Busy("上一轮窗口还在处理中。")
        try:
            now = self.clock()
            if not force and not self.due(now):
                return None
            return self._run(now)
        finally:
            self._run_lock.release()

    def _run(self, now: dt.datetime) -> dict[str, Any] | None:
        rows = self.store.pending(MAX_PENDING)
        if not rows:
            return None
        sent = {r["msg_id"]: dt.datetime.fromisoformat(r["ts"]) for r in rows}
        # 相对日期（「明天」）要按消息发送时间推算，不是按处理时间
        verdicts = {r["msg_id"]: classify(r["text"], r["sender"], sent[r["msg_id"]]) for r in rows}

        # 整个窗口用同一份大模型设置，中途在网页改设置只影响下一个窗口
        llm = self.llm
        judged: dict[str, dict[str, Any]] = {}
        asked = [r for r in rows if verdicts[r["msg_id"]].score >= PREFILTER] if llm else []
        errors: list[str] = []
        for start in range(0, len(asked), BATCH):
            chunk = asked[start:start + BATCH]
            try:
                judged.update(llm.judge(  # type: ignore[union-attr]
                    [{"msg_id": r["msg_id"], "sender": r["sender"], "text": r["text"], "sent_at": sent[r["msg_id"]]}
                     for r in chunk],
                    now,
                ))
            except LlmError as error:
                LOG.warning("大模型判定失败，这 %d 条回落规则：%s", len(chunk), error)
                errors.append(str(error))
        if asked:
            self.last_llm_error = "；".join(dict.fromkeys(errors))

        asked_ids = {r["msg_id"] for r in asked}
        results = []
        for r in rows:
            mid = r["msg_id"]
            verdict = verdicts[mid]
            if mid in judged:
                results.append(self._from_llm(mid, verdict, judged[mid]))
            else:
                method = "rules-fallback" if mid in asked_ids else "rules"
                results.append(self._from_rules(r, verdict, method))

        for result in results:
            original = next(row for row in rows if row['msg_id'] == result['msg_id'])
            if result['is_task'] and original.get('deadline_hint'):
                # 学习平台提供的确定时刻优先于模型猜测，不重新按处理日期推算。
                result['deadline'] = original['deadline_hint']

        method = self._digest_method(asked_ids, {r["msg_id"] for r in results if r["method"] == "llm"})
        window_start = min(sent.values())
        body = self._body(window_start, now, results, method)
        digest_id = self.store.commit_digest(
            window_start=_iso(window_start), window_end=_iso(now), method=method, body=body,
            results=results, now=_iso(now),
        )
        tasks = sum(1 for r in results if r["is_task"])
        LOG.info("摘要 #%d：%d 条消息 → %d 条待办（%s）", digest_id, len(results), tasks, method)
        return {"digest_id": digest_id, "messages": len(results), "tasks": tasks,
                "method": method, "llm_error": self.last_llm_error if asked else ""}

    # ---- 结果组装 ----

    @staticmethod
    def _from_rules(row: dict[str, Any], v: Verdict, method: str) -> dict[str, Any]:
        return {
            "msg_id": row["msg_id"], "is_task": v.is_task, "summary": row["text"].strip()[:100],
            "deadline": _iso(v.deadline) if v.deadline else "", "category": v.category if v.is_task else "info",
            "method": method, "score": v.score, "reason": v.reason,
        }

    @staticmethod
    def _from_llm(msg_id: str, v: Verdict, j: dict[str, Any]) -> dict[str, Any]:
        return {
            "msg_id": msg_id, "is_task": j["is_task"], "summary": j["summary"],
            "deadline": _iso(j["deadline"]) if j["deadline"] else "", "category": j["category"],
            "method": "llm", "score": v.score, "reason": j["reason"] or "模型判定",
        }

    def _digest_method(self, asked: set[str], ok: set[str]) -> str:
        if not asked:
            return "rules"
        if ok >= asked:
            return "llm"
        return "llm+fallback" if ok else "rules-fallback"

    @staticmethod
    def _body(start: dt.datetime, end: dt.datetime, results: list[dict[str, Any]], method: str) -> str:
        tasks = [r for r in results if r["is_task"]]
        label = {"llm": "大模型", "rules": "规则", "llm+fallback": "大模型（部分回落规则）",
                 "rules-fallback": "规则（大模型失败回落）"}[method]
        lines = [f"{start:%m-%d %H:%M} ~ {end:%H:%M}：{len(results)} 条消息，{len(tasks)} 条待办，判定方式：{label}"]
        for i, r in enumerate(tasks, start=1):
            due = f"（截止 {r['deadline'][5:16].replace('T', ' ')}）" if r["deadline"] else ""
            lines.append(f"{i}. {r['summary']}{due}")
        if len(results) > len(tasks):
            lines.append(f"另有 {len(results) - len(tasks)} 条判定为非待办，已归档可查。")
        return "\n".join(lines)


class Scheduler(threading.Thread):
    """后台线程：每隔 poll_seconds 看一次窗口是否到点。异常只记日志，线程不退出。"""

    def __init__(self, engine: Engine, poll_seconds: int) -> None:
        super().__init__(name="noticehub-scheduler", daemon=True)
        self.engine = engine
        self.poll = poll_seconds
        self._stop_event = threading.Event()

    def run(self) -> None:
        while not self._stop_event.wait(self.poll):
            try:
                self.engine.tick()
            except Busy:
                pass
            except Exception:  # noqa: BLE001 - 一轮失败不能让调度线程死掉
                LOG.exception("窗口处理失败，下一轮重试（消息仍是 pending）")

    def stop(self) -> None:
        self._stop_event.set()
