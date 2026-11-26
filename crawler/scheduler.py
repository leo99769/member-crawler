"""任务调度：全量 / 增量 / 指定分类 / 指定页码 / 补爬。

稳定性设计：
    * 任何一个页面、任何一条详情失败，都只记录并继续，不中断整体任务
    * 登录态失效、连续风控封禁属于「全局不可继续」，此时保存断点后安全停止
    * 每翻完一页就落一次断点，进程被 kill 也能 --resume 接着跑
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urljoin

from .checkpoint import Checkpoint
from .cleaner import short_hash
from .config import parse_page_spec
from .exceptions import (BanDetected, ConfigError, CrawlerError, FetchError,
                         ParseError, RobotsDisallowed, SessionExpired)
from .logger import get_logger, today_stamp
from .models import DetailOutcome, ListingItem, Status
from .reporter import Reporter

#: 服务器返回这些状态码时，认为资源已下架
_GONE_STATUS = (404, 410, 451)


@dataclass
class RunResult:
    run_id: str
    status: str                 # done / session_expired / banned / error
    stats: dict
    report: str
    abort_reason: str = ""
    report_path: Path | None = None
    csv_path: Path | None = None

    @property
    def exit_code(self) -> int:
        return {"done": 0, "session_expired": 2, "banned": 3}.get(self.status, 1)


class Scheduler:
    def __init__(self, cfg, sel, client, session_mgr, storage, archiver, parser,
                 event_log=None):
        self.cfg = cfg
        self.sel = sel
        self.http = client
        self.session_mgr = session_mgr
        self.storage = storage
        self.archiver = archiver
        self.parser = parser
        self.event = event_log
        self.log = get_logger("scheduler")

        self.base_url = str(cfg.get("site.base_url", "")).rstrip("/")
        self.concurrency = max(1, int(cfg.get("http.concurrency", 2)))
        self.first_page = int(cfg.get("crawl.first_page", 1))
        self.max_pages = int(cfg.get("crawl.max_pages", 200))
        self.page_size = int(cfg.get("crawl.page_size", 0) or 0)
        self.max_items = int(cfg.get("crawl.max_items", 0) or 0)
        self._detail_budget = self.max_items
        self.limit_reached = False
        self.stop_when_next_missing = bool(cfg.get("crawl.stop_when_next_missing", True))
        self.max_page_failures = max(1, int(cfg.get("crawl.max_consecutive_page_failures", 3)))
        self.overlap = max(1, int(cfg.get("crawl.incremental_overlap_pages", 2)))
        self.checkpoint_path = cfg.path(cfg.get("storage.state_dir", "data/state")) / "checkpoint.json"

        self.run_id = ""
        self.reporter: Reporter | None = None
        self.checkpoint: Checkpoint | None = None
        self.aborted = False
        self.abort_reason = ""

    # ============================================================ 入口
    def run(self, mode: str = "full", category: str | None = None,
            pages: str | None = None, resume: bool = False,
            refresh: bool = False, limit: int = 0,
            keyword: str | None = None) -> RunResult:
        if mode == "keyword":
            if not keyword or not str(keyword).strip():
                raise ConfigError("关键词模式必须提供 --keyword")
            keyword = str(keyword).strip()
            target = f"kw:{keyword}"
        else:
            target = category or "*"
        self.run_id = f"{today_stamp()}-{short_hash(mode + target, 4)}"
        self.reporter = Reporter(self.run_id, mode, target,
                                 self.cfg.path(self.cfg.get("logging.dir", "logs")))
        self.stats = self.reporter.stats
        self.storage.start_run(self.run_id, mode, target)
        self._init_checkpoint(mode, target, resume)
        self.log.info("开始采集：mode=%s target=%s run_id=%s%s",
                      mode, target, self.run_id, "（断点续爬）" if resume else "")

        try:
            if resume:
                self._drain_pending()

            if mode == "retry":
                self._retry_pending(limit or 200)
            else:
                for cat, start, end, incremental in self._build_tasks(mode, category, pages, keyword):
                    if self.aborted or self.limit_reached:
                        break
                    self._crawl_category(cat, start, end, incremental, refresh)
        except ConfigError:
            raise
        except SessionExpired as exc:
            self._abort("session_expired", exc)
        except BanDetected as exc:
            self._abort("banned", exc)
        except CrawlerError as exc:
            self._abort("error", exc)
        except Exception as exc:  # 兜底：绝不让未预期异常吞掉断点
            self.log.exception("未预期异常，任务中止")
            self._abort("error", exc)

        status = "done" if not self.aborted else self.abort_reason.split(":", 1)[0]
        return self._finalize(status)

    # ============================================================ 任务编排
    def _build_tasks(self, mode: str, category: str | None, pages: str | None,
                     keyword: str | None = None):
        categories = self.sel.get("categories") or []

        if mode == "keyword":
            start, end = parse_page_spec(pages, self.first_page, self.max_pages)
            return [({"slug": f"kw:{keyword}", "name": f"关键词「{keyword}」",
                      "keyword": keyword}, start, end, False)]

        if mode in ("category", "pages"):
            if not category:
                raise ConfigError("该模式必须指定 --category（分类 slug 或名称）")
            matched = [c for c in categories
                       if str(c.get("slug")) == category or str(c.get("name")) == category]
            if not matched:
                names = ", ".join(str(c.get("slug")) for c in categories)
                raise ConfigError(f"未找到分类「{category}」，可用分类：{names}")
            start, end = parse_page_spec(pages, self.first_page, self.max_pages)
            return [(matched[0], start, end, False)]

        if mode == "incremental":
            return [(c, self.first_page, self.max_pages, True) for c in categories]

        if mode == "full":
            return [(c, self.first_page, self.max_pages, False) for c in categories]

        raise ConfigError(f"未知的采集模式：{mode}")

    def _init_checkpoint(self, mode: str, target: str, resume: bool) -> None:
        loaded = Checkpoint.load(self.checkpoint_path, mode, target) if resume else None
        if loaded is not None:
            loaded.data["run_id"] = self.run_id
            self.checkpoint = loaded
            self.log.info("断点续爬：已完成 %d 页，遗留待补详情 %d 条",
                          loaded.completed_page_count(), len(loaded.pending))
        else:
            self.checkpoint = Checkpoint(self.checkpoint_path, self.run_id, mode, target)
            self.checkpoint.save()

    # ============================================================ 分类遍历
    def _crawl_category(self, cat: dict, start: int, end: int,
                        incremental: bool, refresh: bool) -> None:
        slug = str(cat.get("slug") or "")
        name = str(cat.get("name") or slug)
        page = start
        prev_signature = ""
        consecutive_known = 0
        fail_streak = 0

        while page <= end and not self.aborted and not self.limit_reached:
            if self.checkpoint.is_page_done(slug, page):
                self.log.debug("跳过已完成页：%s p%d", slug, page)
                page += 1
                continue

            page_url = self._page_url(cat, page)
            started = time.monotonic()
            try:
                resp = self.http.get(page_url, referer=self.base_url)
            except RobotsDisallowed as exc:
                self.log.warning("分类页被 robots.txt 禁止，跳过分类 %s：%s", slug, exc)
                return
            except SessionExpired:
                raise
            except BanDetected as exc:
                self.reporter.page_failed(slug, page, str(exc))
                self._record_failure(page_url, "listing", exc)
                if exc.fatal:
                    raise
                page += 1
                continue
            except FetchError as exc:
                self.reporter.page_failed(slug, page, str(exc))
                self._record_failure(page_url, "listing", exc, exc.status, exc.retries)
                if exc.status in _GONE_STATUS:
                    self.log.info("分类 %s 第 %d 页已不存在，视为末页", slug, page)
                    return
                fail_streak += 1
                if fail_streak >= self.max_page_failures:
                    self.log.error("分类 %s 连续 %d 页请求失败，跳过该分类", slug, fail_streak)
                    return
                page += 1
                continue

            fail_streak = 0
            if resp.status in _GONE_STATUS:
                self.log.info("分类 %s 第 %d 页返回 %d，视为末页", slug, page, resp.status)
                return
            if not resp.ok or not (resp.text or "").strip():
                self.reporter.page_failed(slug, page, f"空响应 HTTP {resp.status}")
                return

            try:
                result = self.parser.parse_listing(
                    resp.text, resp.url,
                    profile="search" if cat.get("keyword") else None)
            except ParseError as exc:
                self.reporter.page_failed(slug, page, f"解析失败：{exc}")
                self._record_failure(page_url, "listing_parse", exc)
                return

            if not result.items:
                self.log.info("分类 %s 第 %d 页无条目，判定末页", slug, page)
                return
            if result.signature and result.signature == prev_signature:
                self.log.warning("分类 %s 第 %d 页内容与上页完全重复（分页可能失效），停止翻页", slug, page)
                return
            prev_signature = result.signature

            for item in result.items:
                item.category = name
            new_count, existing = self.storage.upsert_listings(
                result.items, source=f"{slug}:p{page}")
            self.stats.items_existing += existing
            self.checkpoint.add_pending(result.items)

            counts = self._process_details(result.items, slug, name, refresh=refresh)
            self.checkpoint.mark_page(slug, page, len(result.items), new_count)
            self.reporter.page_done(
                slug, page, len(result.items), new_count, counts,
                self.checkpoint.completed_page_count(), time.monotonic() - started)
            if self.event:
                self.event.write("page", category=slug, page=page, items=len(result.items),
                                 new=new_count, **counts)

            # 增量模式：连续 N 页没有新 URL，认定已经追上历史数据
            if incremental:
                consecutive_known = consecutive_known + 1 if new_count == 0 else 0
                if consecutive_known >= self.overlap:
                    self.log.info("增量模式：连续 %d 页无新增，停止分类 %s",
                                  consecutive_known, slug)
                    return

            # 配置了「下一页」选择器且页面明确没有下一页 → 末页
            next_selector = str(self.sel.get("listing.next_page", "") or "").strip()
            if next_selector and self.stop_when_next_missing and not result.has_next:
                self.log.info("分类 %s 第 %d 页没有下一页链接，结束", slug, page)
                return

            page += 1

    def _page_url(self, cat: dict, page: int) -> str:
        """按分类或关键词生成列表页 URL。"""
        keyword = str(cat.get("keyword") or "")
        if keyword:
            template = str(self.cfg.get("crawl.keyword_path") or "")
            if not template:
                raise ConfigError("关键词模式需要在 config 中配置 crawl.keyword_path")
            values = {
                "keyword": quote(keyword, safe=""),
                "page": page,
                "offset": (page - self.first_page) * max(1, self.page_size),
            }
        else:
            template = str(self.cfg.get("crawl.listing_path", ""))
            values = {"slug": str(cat.get("slug") or ""), "page": page}
        try:
            path = template.format(**values)
        except KeyError as exc:
            raise ConfigError(f"列表 URL 模板缺少占位符：{exc}") from exc
        return urljoin(self.base_url + "/", path)

    # ============================================================ 详情处理
    def _process_details(self, items: list[ListingItem], category_slug: str,
                         category_name: str, refresh: bool = False) -> dict:
        counts = {"ok": 0, "invalid": 0, "skipped": 0, "failed": 0}
        if not items:
            return counts

        if not refresh:
            done = self.storage.done_urls([i.url for i in items])
            targets = [i for i in items if i.url not in done]
            if len(targets) != len(items):
                self.log.debug("%s：跳过 %d 条已爬记录", category_slug, len(items) - len(targets))
        else:
            targets = list(items)
        if not targets:
            return counts

        # 总量限制：先小流量验证时用，达到上限后停止后续分类
        if self.max_items:
            if self._detail_budget <= 0:
                self.limit_reached = True
                return counts
            if len(targets) > self._detail_budget:
                targets = targets[:self._detail_budget]
            self._detail_budget -= len(targets)
            if self._detail_budget <= 0:
                self.limit_reached = True
                self.log.info("已达到 max_items=%d 上限，停止后续采集", self.max_items)

        total = len(targets)
        success_urls: list[str] = []
        fatal: tuple[str, Exception] | None = None
        workers = max(1, min(self.concurrency, total))

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="detail") as pool:
            futures = {pool.submit(self._process_detail, item, category_name): item
                       for item in targets}
            finished = 0
            for future in as_completed(futures):
                finished += 1
                try:
                    outcome = future.result()
                except SessionExpired as exc:
                    fatal = fatal or ("session_expired", exc)
                    for pending in futures:
                        pending.cancel()
                    continue
                except BanDetected as exc:
                    fatal = fatal or ("banned", exc)
                    continue
                except Exception as exc:     # 理论上不会到这里，双保险
                    item = futures[future]
                    self.log.exception("详情处理异常：%s", item.url)
                    self.storage.mark_pending(item.url, f"未预期异常：{exc}")
                    self._record_failure(item.url, "detail", exc)
                    counts["failed"] += 1
                    continue

                self._apply_outcome(outcome, counts, success_urls)
                self.reporter.detail_tick(finished, total, category_slug)

        if success_urls:
            self.checkpoint.remove_pending(success_urls)
            self.checkpoint.save()
        if fatal:
            self._abort(*fatal)
        return counts

    def _process_detail(self, item: ListingItem, category_name: str) -> DetailOutcome:
        """单条详情：任何异常都在这里收敛成 DetailOutcome，不向外抛（除全局性异常）。"""
        url = item.url
        try:
            resp = self.http.get(url, referer=self.base_url)
        except RobotsDisallowed:
            self.storage.mark_skipped(url, "robots.txt 禁止抓取")
            return DetailOutcome(url, "skipped", "robots.txt")
        except SessionExpired:
            raise
        except BanDetected as exc:
            if exc.fatal:
                raise
            self.storage.mark_pending(url, str(exc))
            return DetailOutcome(url, "failed", str(exc))
        except FetchError as exc:
            if exc.status in _GONE_STATUS:
                self.storage.mark_invalid(url, exc.status, f"HTTP {exc.status}")
                return DetailOutcome(url, "invalid", f"HTTP {exc.status}", exc.status)
            self.storage.mark_pending(url, str(exc), exc.status)
            self._record_failure(url, "detail", exc, exc.status, exc.retries)
            return DetailOutcome(url, "failed", str(exc), exc.status)

        if resp.status in _GONE_STATUS:
            self.storage.mark_invalid(url, resp.status, f"HTTP {resp.status}")
            return DetailOutcome(url, "invalid", f"HTTP {resp.status}", resp.status)
        if not resp.ok or not (resp.text or "").strip():
            message = f"HTTP {resp.status} 或空响应"
            self.storage.mark_pending(url, message, resp.status)
            self._record_failure(url, "detail", CrawlerError(message), resp.status)
            return DetailOutcome(url, "failed", message, resp.status)

        # 原始页面归档：即使后面解析失败也留下证据
        raw_path = ""
        try:
            raw_path = self.archiver.save_raw(item.category or category_name,
                                              item.resource_id, resp.text, url)
        except Exception as exc:          # 归档失败不影响入库
            self.log.warning("归档失败（忽略）：%s %s", url, exc)

        try:
            resource = self.parser.parse_detail(
                resp.text, url, category=item.category or category_name,
                fallback_title=item.title)
        except ParseError as exc:
            self.storage.mark_pending(url, f"解析失败：{exc}", resp.status)
            self._record_failure(url, "parse", exc, resp.status)
            return DetailOutcome(url, "failed", f"解析失败：{exc}", resp.status)

        resource.http_status = resp.status
        resource.raw_path = raw_path
        resource.source = category_name

        # 媒体下载（失败只记日志，资源本身仍然入库）
        try:
            downloaded = self.archiver.archive_media(resource)
            self.stats.media_downloaded += downloaded
            self.stats.media_bytes += sum(m.size for m in resource.media if m.size)
        except Exception as exc:
            self.log.warning("媒体归档异常（忽略）：%s %s", url, exc)

        try:
            result = self.storage.upsert_detail(resource)
        except Exception as exc:
            self.storage.mark_pending(url, f"入库失败：{exc}", resp.status)
            self._record_failure(url, "storage", exc, resp.status)
            return DetailOutcome(url, "failed", f"入库失败：{exc}", resp.status)

        if result == "updated":
            self.stats.details_updated += 1
        elif result == "unchanged":
            self.stats.details_unchanged += 1
        return DetailOutcome(url, result, "", resp.status)

    def _apply_outcome(self, outcome: DetailOutcome, counts: dict,
                       success_urls: list[str]) -> None:
        kind = outcome.kind
        if kind in ("inserted", "updated", "unchanged"):
            counts["ok"] += 1
            self.stats.details_ok += 1
            success_urls.append(outcome.url)
        elif kind == "invalid":
            counts["invalid"] += 1
            self.stats.details_invalid += 1
            success_urls.append(outcome.url)      # 已明确失效，无需再补爬
        elif kind == "skipped":
            counts["skipped"] += 1
            self.stats.details_skipped += 1
            success_urls.append(outcome.url)
        else:
            counts["failed"] += 1
            self.stats.details_failed += 1

    # ============================================================ 断点 / 补爬
    def _drain_pending(self) -> None:
        pending = self.checkpoint.pending_items() if self.checkpoint else []
        if not pending:
            return
        self.log.info("断点续爬：先处理上轮遗留详情 %d 条", len(pending))
        for start in range(0, len(pending), 100):
            if self.aborted or self.limit_reached:
                break
            batch = pending[start:start + 100]
            self.log.info("遗留详情 %d/%d", min(start + len(batch), len(pending)), len(pending))
            self._process_details(batch, "resume", "", refresh=True)

    def _retry_pending(self, limit: int) -> None:
        items = self.storage.pending_items(limit)
        if not items:
            self.log.info("没有待补爬记录")
            return
        self.log.info("补爬模式：待处理 %d 条", len(items))
        for start in range(0, len(items), 50):
            if self.aborted or self.limit_reached:
                break
            batch = items[start:start + 50]
            self._process_details(batch, "retry", "", refresh=True)
            self.log.info("补爬进度 %d/%d", min(start + len(batch), len(items)), len(items))

    # ============================================================ 收尾
    def _abort(self, kind: str, exc: Exception) -> None:
        self.aborted = True
        self.abort_reason = f"{kind}: {exc}"
        self.log.error("任务中止：%s", self.abort_reason)
        if self.event:
            self.event.write("abort", kind=kind, reason=str(exc))

    def _record_failure(self, url: str, stage: str, exc: Exception,
                        status_code: int | None = None, retries: int = 0) -> None:
        try:
            self.storage.log_failure(self.run_id, url, stage, str(exc), status_code, retries)
        except Exception:                 # 记录失败不能反过来搞挂任务
            self.log.debug("失败记录写入异常（忽略）", exc_info=True)

    def _finalize(self, status: str) -> RunResult:
        assert self.reporter and self.checkpoint
        stats_dict = self.reporter.stats.as_dict()

        # 结束前刷新一次统计快照
        self.checkpoint.snapshot(stats_dict)
        self.checkpoint.finish(self.abort_reason if self.aborted else "")

        storage_stats = self.storage.stats()
        per_category = self.storage.per_category()
        failures = self.storage.failures(self.run_id, 500)
        http_stats = self.http.stats.as_dict()
        archive_summary = self.archiver.summary()

        summary = self.reporter.build_summary(
            storage_stats, per_category, failures, http_stats, archive_summary,
            abort_reason=self.abort_reason if self.aborted else "",
            db_path=str(self.storage.db_path),
            limit_note=(f"已达到 max_items={self.max_items} 上限，"
                        f"其余列表记录保留为「待补爬」" if self.limit_reached else ""))

        report_path, csv_path = self.reporter.write_reports(
            summary, storage_stats, per_category, failures, http_stats)

        self.storage.finish_run(self.run_id, stats_dict, status=status,
                                note=self.abort_reason)
        if self.event:
            self.event.write("run_end", run_id=self.run_id, status=status,
                             stats=stats_dict, abort=self.abort_reason)

        return RunResult(
            run_id=self.run_id,
            status=status,
            stats=stats_dict,
            report=summary,
            abort_reason=self.abort_reason,
            report_path=report_path,
            csv_path=csv_path,
        )
