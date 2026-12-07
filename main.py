"""noticehub：把群通知变成待办。完整说明见 README.md。

    python main.py run                启动：接收端 + 摘要窗口 + 网页
    python main.py tick               立刻处理一次窗口（不等到点）
    python main.py tasks [--all]      看待办
    python main.py done <id>          标记完成
    python main.py silent             看被判成「不是待办」的消息和依据
    python main.py export-ics [路径]  导出日历文件（默认 noticehub.ics）
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import sys

import ics
from config import Config, ConfigError, LlmConfig, from_env, llm_from_store, require_run
from llm import LlmClient
from pipeline import Engine, Scheduler
from server import App, make_server
from store import Store


def _engine(cfg: Config, store: Store) -> Engine:
    """大模型客户端按「当前生效的设置」取：网页设置变了，下一个窗口就用新的，不用重启。"""
    cache: dict[str, tuple[LlmConfig, LlmClient] | None] = {"pair": None}

    def source() -> LlmClient | None:
        wanted = llm_from_store(store, cfg.llm)
        if wanted is None:
            return None
        pair = cache["pair"]
        if pair is None or pair[0] != wanted:
            pair = (wanted, LlmClient(wanted))
            cache["pair"] = pair
        return pair[1]

    return Engine(store, None, cfg.window_minutes, llm_source=source)


def cmd_run(cfg: Config, _: argparse.Namespace) -> int:
    require_run(cfg)
    store = Store(cfg.db)
    web_token = cfg.web_token or store.web_token()
    if web_token == cfg.token:
        raise ConfigError("库里保存的网页令牌和 NOTICEHUB_TOKEN 相同，请设置一个不同的 NOTICEHUB_WEB_TOKEN。")
    engine = _engine(cfg, store)
    app = App(token=cfg.token, web_token=web_token, groups=cfg.groups, store=store, engine=engine,
              window_minutes=cfg.window_minutes, bind_host=cfg.host, env_llm=cfg.llm,
              qq_enabled=cfg.qq_enabled)
    server = make_server(cfg.host, cfg.port, app)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    shown = "127.0.0.1" if cfg.host in ("0.0.0.0", "::") else cfg.host
    if cfg.host not in ("127.0.0.1", "localhost", "::1"):
        logging.warning("监听 %s（非本机）：网页令牌通过明文 HTTP 传输，只在可信内网使用，或放到 HTTPS 反向代理后面。", cfg.host)
    logging.info("接收端  http://%s:%d/onebot/event?access_token=<NOTICEHUB_TOKEN>  白名单群=%s", shown, cfg.port, sorted(cfg.groups))
    logging.info("网页    http://%s:%d/?token=%s", shown, cfg.port, web_token)
    logging.info("日历    http://%s:%d/calendar.ics?token=%s", shown, cfg.port, web_token)
    logging.info("窗口 %d 分钟；判定：%s", cfg.window_minutes, f"大模型 {cfg.llm.model}" if cfg.llm else "仅规则")

    scheduler = Scheduler(engine, cfg.poll_seconds)
    scheduler.start()
    app.sources.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logging.info("已停止")
    finally:
        scheduler.stop()
        scheduler.join(timeout=5)
        sources_stopped = app.sources.stop()
        server.server_close()
        if sources_stopped and not scheduler.is_alive():
            store.close()
        else:
            logging.warning('仍有读取请求在退出中；由进程退出释放连接，不提前关闭正在使用的数据库。')
    return 0


def cmd_tick(cfg: Config, _: argparse.Namespace) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    result = _engine(cfg, Store(cfg.db)).tick(force=True)
    if result is None:
        print("没有待处理的消息。")
        return 0
    print(f"摘要 #{result['digest_id']}：{result['messages']} 条消息 → {result['tasks']} 条待办（{result['method']}）")
    if result["llm_error"]:
        print(f"大模型失败，已回落规则：{result['llm_error']}", file=sys.stderr)
    return 0


def cmd_tasks(cfg: Config, args: argparse.Namespace) -> int:
    rows = Store(cfg.db).tasks("all" if args.all else "open")
    if not rows:
        print("没有待办。")
    for r in rows:
        mark = "x" if r["status"] == "done" else " "
        due = r["deadline"].replace("T", " ")[:16] or "无截止时间"
        print(f"[{mark}] #{r['id']:<3} {due:<16} {r['group_id']} {r['sender']}: {r['summary']}")
    return 0


def cmd_done(cfg: Config, args: argparse.Namespace) -> int:
    if Store(cfg.db).set_task_status(args.id, "done", dt.datetime.now().isoformat(timespec="seconds")):
        print(f"#{args.id} 已完成。")
        return 0
    print(f"#{args.id} 不存在或已经完成。", file=sys.stderr)
    return 1


def cmd_silent(cfg: Config, _: argparse.Namespace) -> int:
    for r in Store(cfg.db).messages("silent", 30):
        print(f"{r['ts']} [{r['method']}:{r['reason']}] {r['sender']}: {r['text'][:50]}")
    return 0


def cmd_export_ics(cfg: Config, args: argparse.Namespace) -> int:
    tasks = Store(cfg.db).tasks("open")
    text = ics.render(tasks)
    with open(args.path, "w", encoding="utf-8", newline="") as handle:  # newline="" 保持 CRLF
        handle.write(text)
    print(f"已导出 {text.count('BEGIN:VEVENT')} 个事件 → {args.path}（只含有截止时间的未完成待办）")
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows 控制台默认 GBK，统一成 UTF-8
        stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="把群通知变成待办")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="启动服务").set_defaults(func=cmd_run)
    sub.add_parser("tick", help="立刻处理一次窗口").set_defaults(func=cmd_tick)
    tasks = sub.add_parser("tasks", help="看待办")
    tasks.add_argument("--all", action="store_true", help="包含已完成")
    tasks.set_defaults(func=cmd_tasks)
    done = sub.add_parser("done", help="标记完成")
    done.add_argument("id", type=int)
    done.set_defaults(func=cmd_done)
    sub.add_parser("silent", help="看被过滤的消息").set_defaults(func=cmd_silent)
    export = sub.add_parser("export-ics", help="导出日历文件")
    export.add_argument("path", nargs="?", default="noticehub.ics")
    export.set_defaults(func=cmd_export_ics)
    args = parser.parse_args(argv)
    try:
        return args.func(from_env(), args)
    except ConfigError as error:
        print(f"配置错误：{error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
