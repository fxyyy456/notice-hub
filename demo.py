"""离线演示：虚构消息、临时数据库、仅本机访问，不读取真实配置或调用模型。"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import secrets
import tempfile
import threading
import urllib.request
import webbrowser
from pathlib import Path

from pipeline import Engine
from server import App, make_server
from store import Store


def seed_demo(store: Store, moment: dt.datetime) -> None:
    """固定消息 ID 防止重复种入；相对时间让演示内容始终有今天和本周事项。"""
    samples = [
        ("report", "通知：请各位同学于今天20:00前提交数据结构实验报告。", "课程助教"),
        ("meeting", "请全体同学明天15:00参加小组项目答辩，提前确认材料。", "班长"),
        ("chat", "哈哈今天吃什么", "同学甲"),
        ("ack", "收到", "同学乙"),
        ("review", "周末复习资料已整理，请大家参考。", "课代表"),
    ]
    for key, text, sender in samples:
        store.add_message(msg_id="demo:" + key, group_id="10001", sender=sender, text=text,
                          ts=moment.isoformat(timespec="seconds"))
    Engine(store, None, 10, clock=lambda: moment).tick(force=True)
    tasks = store.tasks("all")
    report = next((task for task in tasks if task["msg_id"] == "demo:report"), None)
    if report and report["status"] == "open":
        store.pin_task(report["id"], True)


def seed_multisource_demo(store: Store, moment: dt.datetime) -> None:
    """三源均用虚构消息，只验证后续整理链路，不冒称已连到真实客户端。"""
    for source, name, text, hour in (
        ('wechat', '班级微信群', '请各位同学明天18:00前提交班会回执。', 18),
        ('dingtalk', '项目讨论群', '通知：请明天17:00前完成项目进度登记。', 17),
        ('chaoxing', '高等数学', '作业通知：请完成第三章练习并在明天20:00前提交。', 20),
    ):
        deadline = (moment + dt.timedelta(days=1)).replace(hour=hour, minute=0, second=0).isoformat(timespec='seconds')
        store.commit_source_batch(source, [{'msg_id': source + ':demo:1', 'group_id': source + ':demo-course',
                                          'source': source, 'group_name': name, 'sender': '演示发送者', 'text': text,
                                          'ts': moment.isoformat(timespec='seconds'), 'deadline_hint': deadline}], {'demo': True})
    Engine(store, None, 10, clock=lambda: moment).tick(force=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="noticehub 离线演示，不需要 QQ 或 API Key")
    parser.add_argument("--port", type=int, default=9766, help="仅本机演示端口，默认 9766")
    parser.add_argument("--no-open", action="store_true", help="只打印地址，不自动打开浏览器")
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("端口必须在 0 到 65535 之间")
    # 显式指定本目录可写临时区，避开部分 Windows 机器不可写的用户 TEMP。
    temporary_root = Path(__file__).resolve().parent / ".demo"
    temporary_root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="session-", dir=temporary_root) as directory:
        store = Store(Path(directory) / "demo.sqlite3")
        server = None
        thread = None
        try:
            moment = dt.datetime.now().replace(microsecond=0)
            seed_demo(store, moment)
            seed_multisource_demo(store, moment)
            token = secrets.token_urlsafe(24)
            app = App(token=secrets.token_urlsafe(24), web_token=token, groups=frozenset(), store=store,
                      engine=Engine(store, None, 10), window_minutes=10, bind_host="127.0.0.1", demo_mode=True,
                      qq_enabled=False)
            server = make_server("127.0.0.1", args.port, app)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"
            url = base + "/?token=" + token
            # 先观察真实响应再宣告就绪；临时网页凭据只打印在当前演示终端。
            with urllib.request.urlopen(base + "/health", timeout=5) as response:
                if not json.load(response).get("ok"):
                    raise RuntimeError("健康检查未通过")
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
            with opener.open(url, timeout=5) as response:
                if response.status != 200 or b"/static/app.js" not in response.read():
                    raise RuntimeError("演示网页检查未通过")
            print("noticehub 离线演示已就绪。所有消息均为虚构，退出后清除临时数据库。", flush=True)
            print(url, flush=True)
            print("按 Ctrl+C 结束演示；不会停止正常服务。", flush=True)
            if not args.no_open:
                webbrowser.open(url)
            threading.Event().wait()
        except KeyboardInterrupt:
            print("演示已结束。", flush=True)
        except (OSError, RuntimeError) as error:
            print(f"演示启动失败：{error}。如端口被占用，可运行 python demo.py --port 9767。", flush=True)
            return 1
        finally:
            if server:
                if thread and thread.is_alive():
                    server.shutdown()
                    thread.join(timeout=5)
                server.server_close()
            store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
