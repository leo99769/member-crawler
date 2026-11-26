"""一键演示：起本地站点 → 全量（模拟中断）→ 断点续爬 → 增量 → 校验。

这个模块存在的意义：不用碰任何真实站点，就能证明
「登录态 / 分页 / 去重 / 解析 / 归档 / 入库 / 断点 / 增量 / 错误处理」全链路可用。
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from .app import CrawlerApp
from .models import Status
from .reporter import Reporter
from .storage import Storage

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config" / "config.yaml"
SELECTORS = ROOT / "config" / "selectors.yaml"
DEMO_DIR = ROOT / "data" / "demo"

#: 演示站点固定数据量：3 分类 × 4 页 × 5 条
EXPECT_TOTAL = 63          # 60 条资源 + 3 条 robots 禁止链接
EXPECT_DONE = 57           # 60 - 3 条 404
EXPECT_INVALID = 3
EXPECT_SKIPPED = 3


def _clean_demo_dir() -> None:
    """只清理 data/demo，绝不碰其它目录。"""
    resolved = DEMO_DIR.resolve()
    if resolved.name != "demo" or resolved.parent != (ROOT / "data").resolve():
        raise RuntimeError(f"拒绝清理非演示目录：{resolved}")
    if resolved.exists():
        shutil.rmtree(resolved)


def _overrides(base_url: str) -> dict:
    return {
        "site": {"base_url": base_url, "name": "demo-site", "verify_ssl": False},
        "auth": {
            "mode": "form",
            "cookie_file": "data/demo/state/cookies.json",
            "credentials_file": "",          # 演示用环境变量，不读本地凭据
            "recheck_every_requests": 60,
        },
        "http": {
            "delay_min": 0.0,
            "delay_max": 0.01,
            "jitter": False,
            "concurrency": 4,
            "max_retries": 2,
            "rate_limit": {"requests_per_minute": 3000, "burst": 60},
            "ban": {"cooldown_seconds": 2, "max_consecutive": 5},
        },
        "crawl": {"max_pages": 10, "incremental_overlap_pages": 2},
        "storage": {
            "db_path": "data/demo/crawler.db",
            "raw_dir": "data/demo/raw",
            "media_dir": "data/demo/media",
            "state_dir": "data/demo/state",
        },
        "logging": {"dir": "logs/demo", "level": "INFO", "console": False},
    }


def _line(text: str = "") -> None:
    print(text, flush=True)


def run_demo() -> int:
    from demo.mock_site import DemoServer

    _clean_demo_dir()
    server = DemoServer()
    base_url = server.start()

    _line("=" * 66)
    _line(" 本地演示：会员站采集器全流程验证")
    _line("=" * 66)
    _line(f"演示站点：{base_url}")
    _line(f"账号：demo / demo1234    数据目录：{DEMO_DIR.relative_to(ROOT)}")
    _line("")

    old_env = {k: os.environ.get(k) for k in ("CRAWLER_USERNAME", "CRAWLER_PASSWORD")}
    os.environ["CRAWLER_USERNAME"] = "demo"
    os.environ["CRAWLER_PASSWORD"] = "demo1234"

    phase1 = phase2 = phase3 = None
    interrupted = False
    checks: list[tuple[str, bool, str]] = []

    try:
        # ---------------- 阶段 1：全量采集，第 4 页后模拟进程中断
        _line("[1/4] 全量采集（第 4 页完成后模拟 Ctrl+C，验证断点）…")
        app = CrawlerApp(CONFIG, SELECTORS, _overrides(base_url))
        try:
            app.ensure_login()
            original = Reporter.page_done
            counter = {"n": 0}

            def patched(self, *args, **kwargs):
                original(self, *args, **kwargs)
                counter["n"] += 1
                if counter["n"] >= 4:
                    raise KeyboardInterrupt("demo：模拟进程中断")

            Reporter.page_done = patched
            try:
                app.crawl(mode="full")
            except KeyboardInterrupt:
                interrupted = True
            finally:
                Reporter.page_done = original
        finally:
            app.close()

        checkpoint = app.scheduler.checkpoint
        done_pages = checkpoint.completed_page_count() if checkpoint else 0
        _line(f"      已中断：完成 {done_pages} 个列表页，断点已保存")
        checks.append(("阶段 1 确实被中断且保存了断点", interrupted and done_pages == 4,
                       f"done_pages={done_pages}"))

        # ---------------- 阶段 2：断点续爬
        _line("[2/4] 断点续爬（--resume，应跳过已完成页）…")
        app = CrawlerApp(CONFIG, SELECTORS, _overrides(base_url))
        try:
            app.ensure_login()
            phase2 = app.crawl(mode="full", resume=True)
        finally:
            app.close()
        _line(f"      本次完成 {phase2.stats['pages_ok']} 页，新增 {phase2.stats['items_new']} 条")
        checks.append(("续爬只处理剩余页面", phase2.stats["pages_ok"] == 8,
                       f"pages_ok={phase2.stats['pages_ok']}"))
        checks.append(("续爬补齐 42 条新资源", phase2.stats["items_new"] == 42,
                       f"items_new={phase2.stats['items_new']}"))

        # ---------------- 阶段 3：增量采集
        _line("[3/4] 增量采集（应连续 2 页无新增后自动停止）…")
        app = CrawlerApp(CONFIG, SELECTORS, _overrides(base_url))
        try:
            app.ensure_login()
            phase3 = app.crawl(mode="incremental")
        finally:
            app.close()
        _line(f"      本次完成 {phase3.stats['pages_ok']} 页，新增 {phase3.stats['items_new']} 条")
        checks.append(("增量模式提前停止", phase3.stats["pages_ok"] == 6,
                       f"pages_ok={phase3.stats['pages_ok']}"))
        checks.append(("增量模式不产生重复记录", phase3.stats["items_new"] == 0,
                       f"items_new={phase3.stats['items_new']}"))

        # ---------------- 阶段 4：数据库与归档校验
        _line("[4/4] 校验数据库、归档与状态机…")
        storage = Storage(DEMO_DIR / "crawler.db")
        try:
            stats = storage.stats()
            checks.append((f"资源总数 {EXPECT_TOTAL}", stats["total"] == EXPECT_TOTAL,
                           f"total={stats['total']}"))
            checks.append((f"已爬 {EXPECT_DONE}",
                           stats["by_status"].get(Status.DONE, 0) == EXPECT_DONE,
                           f"已爬={stats['by_status'].get(Status.DONE, 0)}"))
            checks.append((f"失效 {EXPECT_INVALID}",
                           stats["by_status"].get(Status.INVALID, 0) == EXPECT_INVALID,
                           f"失效={stats['by_status'].get(Status.INVALID, 0)}"))
            checks.append((f"已跳过 {EXPECT_SKIPPED}（robots）",
                           stats["by_status"].get(Status.SKIPPED, 0) == EXPECT_SKIPPED,
                           f"已跳过={stats['by_status'].get(Status.SKIPPED, 0)}"))
            checks.append(("待补爬清零", stats["by_status"].get(Status.PENDING, 0) == 0,
                           f"待补爬={stats['by_status'].get(Status.PENDING, 0)}"))
            checks.append(("媒体文件已落盘 228 个",
                           stats["media_downloaded"] == 228,
                           f"downloaded={stats['media_downloaded']}"))

            url_uniqueness = storage._conn.execute(  # noqa: SLF001 - demo 内部校验
                "SELECT COUNT(*) AS c, COUNT(DISTINCT url) AS u FROM resources").fetchone()
            checks.append(("URL 唯一索引无重复",
                           url_uniqueness["c"] == url_uniqueness["u"],
                           f"{url_uniqueness['c']} 行 / {url_uniqueness['u']} 个 URL"))

            sample = storage._conn.execute(  # noqa: SLF001
                "SELECT title, category, tags, media_count, length(content_text) AS n"
                " FROM resources WHERE status=? ORDER BY id LIMIT 1", (Status.DONE,)).fetchone()
            if sample:
                checks.append(("正文与媒体字段非空",
                               sample["n"] > 100 and sample["media_count"] >= 4,
                               f"正文 {sample['n']} 字 / 媒体 {sample['media_count']} 个"))

            # 软删除 → 恢复
            target = storage._conn.execute(  # noqa: SLF001
                "SELECT url FROM resources WHERE status=? LIMIT 1", (Status.DONE,)).fetchone()
            if target:
                storage.soft_delete(target["url"], "demo 验证")
                after_delete = storage.stats()
                storage.restore(target["url"])
                after_restore = storage.stats()
                checks.append(("软删除与恢复",
                               after_delete["deleted"] == 1 and after_restore["deleted"] == 0
                               and after_restore["total"] == EXPECT_TOTAL,
                               f"删除后 {after_delete['deleted']} / 恢复后 {after_restore['deleted']}"))

            raw_files = list((DEMO_DIR / "raw").rglob("*.html.gz"))
            media_files = list((DEMO_DIR / "media").rglob("*.*"))
            checks.append(("原始 HTML 归档存在", len(raw_files) >= EXPECT_DONE,
                           f"{len(raw_files)} 个"))
            checks.append(("媒体文件确实写盘", len(media_files) >= 200, f"{len(media_files)} 个"))

            if sample:
                _line("")
                _line("数据抽样：")
                _line(f"  标题：{sample['title']}")
                _line(f"  分类：{sample['category']}  标签：{sample['tags']}")
                _line(f"  正文：{sample['n']} 字  媒体：{sample['media_count']} 个")
        finally:
            storage.close()

        # ---------------- 汇总
        _line("")
        _line("-" * 66)
        passed = sum(1 for _, ok, _ in checks if ok)
        for name, ok, detail in checks:
            _line(f"  {'✓' if ok else '✗'} {name}（{detail}）")
        _line("-" * 66)
        _line(f" 结果：{passed}/{len(checks)} 项通过")
        if passed == len(checks):
            _line(" 全流程验证通过：登录态、分页、去重、解析、归档、入库、断点续爬、增量均正常。")
        _line("=" * 66)
        return 0 if passed == len(checks) else 1
    finally:
        server.stop()
        for key, value in old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
