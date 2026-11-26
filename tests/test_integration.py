"""端到端集成测试：真实起本地站点，跑完整采集链路。"""

from __future__ import annotations

import pytest

from crawler.exceptions import ConfigError
from crawler.models import Status
from crawler.reporter import Reporter


def test_full_crawl_end_to_end(app_factory):
    app = app_factory()
    app.ensure_login()
    result = app.crawl(mode="full")

    assert result.status == "done"
    stats = app.storage.stats()
    assert stats["total"] == 63          # 3 分类 × 4 页 × 5 条 + 3 条 robots 链接
    assert stats["by_status"][Status.DONE] == 57
    assert stats["by_status"][Status.INVALID] == 3
    assert stats["by_status"][Status.SKIPPED] == 3
    assert stats["by_status"].get(Status.PENDING, 0) == 0
    assert stats["open_failures"] == 0

    # 429 重试成功，说明重试链路生效
    assert app.client.stats.retries >= 1
    row = app.storage.get(app.cfg.get("site.base_url") + "/resource/r-tech-1-1")
    assert row is not None and row["status"] == Status.DONE


def test_incremental_stops_early(app_factory):
    app = app_factory()
    app.ensure_login()
    first = app.crawl(mode="full")
    assert first.stats["items_new"] == 63

    second = app.crawl(mode="incremental")
    assert second.stats["items_new"] == 0
    assert second.stats["pages_ok"] == 6      # 每个分类连续 2 页无新增即停


def test_single_page_mode(app_factory):
    app = app_factory()
    app.ensure_login()
    result = app.crawl(mode="pages", category="tech", pages="2")
    assert result.stats["pages_ok"] == 1
    assert result.stats["items_seen"] == 5


def test_resume_after_abrupt_exit(app_factory):
    """模拟进程被 SystemExit 打断（等价于 Ctrl+C），再用 --resume 续爬。"""
    app = app_factory()
    app.ensure_login()

    original = Reporter.page_done
    counter = {"n": 0}

    def patched(self, *args, **kwargs):
        original(self, *args, **kwargs)
        counter["n"] += 1
        if counter["n"] >= 4:
            raise SystemExit("模拟中断")

    Reporter.page_done = patched
    try:
        with pytest.raises(SystemExit):
            app.crawl(mode="full")
    finally:
        Reporter.page_done = original

    done_pages = app.scheduler.checkpoint.completed_page_count()
    assert done_pages == 4
    app.close()

    resumed = app_factory()
    resumed.ensure_login()
    result = resumed.crawl(mode="full", resume=True)

    assert result.stats["pages_ok"] == 8          # 剩余 design/video 各 4 页
    stats = resumed.storage.stats()
    assert stats["total"] == 63
    assert stats["by_status"][Status.DONE] == 57
    assert resumed.scheduler.checkpoint.completed_page_count() == 12


def test_robots_blocks_private_path(app_factory, demo_server):
    app = app_factory()
    assert app.robots.can_fetch(f"{demo_server.base_url}/category/tech/page/1") is True
    assert app.robots.can_fetch(f"{demo_server.base_url}/private/hidden-tech") is False


def test_keyword_mode(app_factory):
    app = app_factory(crawl={"keyword_path": "/search?q={keyword}&page={page}", "page_size": 5})
    app.ensure_login()

    result = app.crawl(mode="keyword", keyword="设计", pages="1-2")

    assert result.status == "done"
    assert result.stats["pages_ok"] == 2
    assert result.stats["items_seen"] == 10

    stats = app.storage.stats()
    assert stats["total"] == 10
    assert stats["by_status"][Status.DONE] == 9      # 其中 1 条命中演示站的 404
    assert stats["by_status"][Status.INVALID] == 1
    rows = app.storage._conn.execute(  # noqa: SLF001 - 测试内直查
        "SELECT title FROM resources").fetchall()
    assert all("设计" in row["title"] for row in rows)


def test_keyword_mode_requires_keyword(app_factory):
    app = app_factory(crawl={"keyword_path": "/search?q={keyword}&page={page}", "page_size": 5})
    with pytest.raises(ConfigError):
        app.crawl(mode="keyword")


def test_keyword_mode_respects_robots(app_factory):
    """搜索页被 robots 禁止时，一页都不抓，也不写库。"""
    app = app_factory(crawl={"keyword_path": "/private/search?q={keyword}&page={page}",
                             "page_size": 5})
    app.ensure_login()
    result = app.crawl(mode="keyword", keyword="设计", pages="1")

    assert result.status == "done"
    assert result.stats["pages_ok"] == 0
    assert app.storage.stats()["total"] == 0
