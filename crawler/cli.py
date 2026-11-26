"""命令行入口。

用法示例：
    python -m crawler init
    python -m crawler auth login
    python -m crawler crawl --mode full
    python -m crawler crawl --mode incremental
    python -m crawler crawl --mode category --category tech --pages 1-3
    python -m crawler crawl --mode pages --category tech --pages 2
    python -m crawler crawl --mode retry --limit 200
    python -m crawler crawl --mode full --resume
    python -m crawler db stats
    python -m crawler demo
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .app import CrawlerApp
from .auth import SessionManager
from .cleaner import human_size
from .config import ConfigError
from .exceptions import CrawlerError, SessionExpired
from .models import Status


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m crawler",
        description="会员站资源合规采集器（仅限个人学习 / 本地归档）")
    parser.add_argument("-c", "--config", default="config/config.yaml", help="主配置文件")
    parser.add_argument("-s", "--selectors", default="config/selectors.yaml", help="选择器配置")
    parser.add_argument("-v", "--verbose", action="store_true", help="控制台输出 DEBUG 日志")

    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="初始化目录与数据库")
    sub.add_parser("demo", help="启动本地演示站点并跑通全流程")

    auth = sub.add_parser("auth", help="登录态管理")
    auth.add_argument("action", choices=["login", "check", "import-cookie"])
    auth.add_argument("--cookie", help="浏览器复制的 Cookie 字符串：k=v; k2=v2")
    auth.add_argument("--ask", action="store_true", help="交互输入账号密码（不落盘）")

    crawl = sub.add_parser("crawl", help="执行采集")
    crawl.add_argument("--mode", default="full",
                       choices=["full", "incremental", "category", "pages", "keyword", "retry"],
                       help="full=全量 incremental=增量 category=指定分类 pages=指定页码 keyword=关键词 retry=补爬")
    crawl.add_argument("--category", help="分类 slug 或名称")
    crawl.add_argument("--keyword", help="搜索关键词（配合 --mode keyword）")
    crawl.add_argument("--pages", help="页码，如 3 或 1-5")
    crawl.add_argument("--resume", action="store_true", help="从断点继续")
    crawl.add_argument("--refresh", action="store_true", help="已爬过的条目也重新抓取")
    crawl.add_argument("--limit", type=int, default=0, help="retry 模式最多补爬多少条")
    crawl.add_argument("--concurrency", type=int, help="覆盖并发数")
    crawl.add_argument("--delay-min", type=float, help="覆盖最小延迟（秒）")
    crawl.add_argument("--delay-max", type=float, help="覆盖最大延迟（秒）")
    crawl.add_argument("--max-pages", type=int, help="覆盖单分类最大页数")
    crawl.add_argument("--max-items", type=int, help="本次最多处理多少条详情（0 表示不限制）")
    crawl.add_argument("--no-media", action="store_true", help="只记录媒体地址，不下载文件")

    db = sub.add_parser("db", help="数据库查看与维护")
    db.add_argument("action", choices=["init", "schema", "stats", "failures", "export",
                                       "soft-delete", "restore", "pending"])
    db.add_argument("--url", help="资源 URL 或 resource_id")
    db.add_argument("--status", help="按状态批量软删除，如：失效")
    db.add_argument("--format", default="csv", choices=["csv", "jsonl"])
    db.add_argument("--out", default="", help="导出路径")
    db.add_argument("--limit", type=int, default=50)
    db.add_argument("--include-html", action="store_true", help="导出时包含正文与 HTML")

    return parser


def build_overrides(args) -> dict:
    """把命令行参数转成配置覆盖，保持「配置优先于代码」。"""
    overrides: dict[str, Any] = {}
    if getattr(args, "concurrency", None):
        overrides.setdefault("http", {})["concurrency"] = args.concurrency
    if getattr(args, "delay_min", None) is not None:
        overrides.setdefault("http", {})["delay_min"] = args.delay_min
    if getattr(args, "delay_max", None) is not None:
        overrides.setdefault("http", {})["delay_max"] = args.delay_max
    if getattr(args, "max_pages", None):
        overrides.setdefault("crawl", {})["max_pages"] = args.max_pages
    if getattr(args, "max_items", None) is not None:
        overrides.setdefault("crawl", {})["max_items"] = args.max_items
    if getattr(args, "no_media", False):
        overrides.setdefault("storage", {})["download_media"] = False
    return overrides


# ================================================================ 子命令
def cmd_auth(app: CrawlerApp, args) -> int:
    mgr: SessionManager = app.session_mgr

    if args.action == "import-cookie":
        if not args.cookie:
            print("请用 --cookie 传入 Cookie 字符串，例如：--cookie \"sid=xxx; uid=1\"")
            return 1
        count = mgr.import_cookie_string(args.cookie)
        valid = mgr.is_valid()
        print(f"已导入 {count} 条 Cookie，登录态校验：{'通过' if valid else '未通过'}")
        return 0 if valid else 2

    if args.action == "login":
        if args.ask:
            import getpass
            import os
            os.environ.setdefault(str(app.cfg.get("auth.username_env")), input("账号：").strip())
            os.environ.setdefault(str(app.cfg.get("auth.password_env")), getpass.getpass("密码："))
        mgr.login(force=True)
        print(f"登录成功，Cookie：{mgr.cookie_summary()}")
        print(f"登录态校验：{'通过' if mgr.is_valid() else '未通过'}")
        return 0

    valid = mgr.is_valid()
    print(f"登录态：{'有效' if valid else '已失效'}")
    print(f"Cookie：{mgr.cookie_summary()}")
    print(f"统计：{json.dumps(mgr.stats, ensure_ascii=False)}")
    return 0 if valid else 2


def cmd_crawl(app: CrawlerApp, args) -> int:
    if args.mode == "keyword" and not args.keyword:
        print("关键词模式需要 --keyword，例如：--mode keyword --keyword \"猫\"")
        return 1
    if args.keyword and args.mode != "keyword":
        print("--keyword 只能与 --mode keyword 一起使用")
        return 1

    app.ensure_login()
    result = app.crawl(
        mode=args.mode,
        category=args.category,
        pages=args.pages,
        resume=args.resume,
        refresh=args.refresh,
        limit=args.limit,
        keyword=args.keyword,
    )
    print(result.report)
    if result.report_path:
        print(f"报告已写入：{result.report_path}")
    return result.exit_code


def cmd_db(app: CrawlerApp, args) -> int:
    storage = app.storage
    action = args.action

    if action == "schema":
        from .storage import SCHEMA
        print(SCHEMA.strip())
        return 0

    if action in ("init", "stats"):
        stats = storage.stats()
        print(f"数据库：{storage.db_path}")
        print(f"资源总数：{stats['total']}（软删除 {stats['deleted']}）")
        for status in Status.ALL:
            print(f"  {status:<6}: {stats['by_status'].get(status, 0)}")
        print(f"媒体记录：{stats['media_linked']} 条，已下载 {stats['media_downloaded']} 个 / "
              f"{human_size(stats['media_bytes'])}")
        print(f"未解决失败：{stats['open_failures']} 条")
        if action == "stats":
            print("\n分类分布：")
            for row in storage.per_category():
                detail = " ".join(f"{k} {v}" for k, v in row.items()
                                  if k not in ("category", "total"))
                print(f"  {row['category']:<12} {row['total']:>4}  {detail}")
        return 0

    if action == "failures":
        rows = storage.failures(limit=args.limit)
        if not rows:
            print("没有失败记录")
            return 0
        for row in rows:
            print(f"[{row['created_at']}] {row['stage']:<12} {row['url']}")
            print(f"    HTTP {row['status_code'] or '-'} | {row['error'][:160]}")
        return 0

    if action == "pending":
        items = storage.pending_items(args.limit)
        print(f"待补爬 {len(items)} 条（最多显示 {args.limit} 条）")
        for item in items:
            print(f"  {item.category:<10} {item.url}")
        return 0

    if action == "export":
        out = args.out or f"data/export.{'jsonl' if args.format == 'jsonl' else 'csv'}"
        path = app.cfg.path(out)
        count = storage.export(path, args.format, include_html=args.include_html)
        print(f"已导出 {count} 条到 {path}")
        return 0

    if action == "soft-delete":
        if args.url:
            ok = storage.soft_delete(args.url)
            print("已软删除 1 条" if ok else "未找到该资源")
            return 0 if ok else 1
        if args.status:
            count = storage.soft_delete_by_status(args.status)
            print(f"已按状态「{args.status}」软删除 {count} 条")
            return 0
        print("请指定 --url 或 --status")
        return 1

    if action == "restore":
        if not args.url:
            print("请指定 --url 或 resource_id")
            return 1
        ok = storage.restore(args.url)
        print("已恢复" if ok else "未找到该资源")
        return 0 if ok else 1

    return 1


# ================================================================ 入口
def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.cmd == "demo":
        from .demo import run_demo
        return run_demo()

    app = None
    try:
        overrides = build_overrides(args)
        if args.cmd == "db" and not args.verbose:
            # 查库命令不需要一堆初始化 INFO 日志，保持输出干净
            overrides.setdefault("logging", {})["level"] = "WARNING"
        app = CrawlerApp(args.config, args.selectors, overrides, args.verbose)
        if args.cmd == "init":
            app.storage.set_meta("initialized_at", app.stamp)
            print(f"初始化完成：{app.cfg.path(app.cfg.get('storage.db_path'))}")
            print("接下来：先配置 config/config.yaml 的 base_url 与 selectors.yaml，再执行 auth login")
            return 0
        if args.cmd == "auth":
            return cmd_auth(app, args)
        if args.cmd == "crawl":
            return cmd_crawl(app, args)
        if args.cmd == "db":
            return cmd_db(app, args)
        parser.print_help()
        return 1
    except ConfigError as exc:
        print(f"[配置错误] {exc}", file=sys.stderr)
        return 1
    except SessionExpired as exc:
        print(f"[登录失效] {exc}", file=sys.stderr)
        return 2
    except CrawlerError as exc:
        print(f"[采集错误] {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已手动中断。进度已保存在断点文件中，可用 --resume 继续。", file=sys.stderr)
        return 130
    finally:
        if app is not None:
            app.close()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
