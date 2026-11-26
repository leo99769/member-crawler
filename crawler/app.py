"""组件装配：把配置、日志、限流、登录、HTTP、解析、存储、调度接成一个可运行对象。

CLI 与 demo 都通过这里构建，避免两套初始化逻辑跑偏。
"""

from __future__ import annotations

from pathlib import Path

from .archive import Archiver
from .auth import SessionManager
from .config import Config, load_config, validate
from .http_client import HttpClient
from .logger import EventLog, get_logger, setup_logging, today_stamp
from .parser import Parser
from .ratelimit import Pacer
from .robots import RobotsPolicy
from .scheduler import Scheduler
from .storage import Storage


class CrawlerApp:
    def __init__(self, config_path: str | Path, selectors_path: str | Path,
                 overrides: dict | None = None, verbose: bool = False):
        self.cfg, self.sel = load_config(config_path, selectors_path)
        if overrides:
            self.cfg.update(overrides)
            validate(self.cfg, self.sel)
        self.cfg.ensure_dirs()

        self.stamp = today_stamp()
        log_dir = self.cfg.path(self.cfg.get("logging.dir", "logs"))
        setup_logging(
            log_dir,
            level=str(self.cfg.get("logging.level", "INFO")),
            filename=str(self.cfg.get("logging.file", "crawler.log")),
            max_bytes=int(self.cfg.get("logging.max_bytes", 5 * 1024 * 1024)),
            backup_count=int(self.cfg.get("logging.backup_count", 5)),
            console=bool(self.cfg.get("logging.console", True)),
            run_id=self.stamp,
            verbose=verbose,
        )
        self.log = get_logger("app")
        self.event = EventLog(log_dir / f"events-{self.stamp}.jsonl")

        # 网络层
        self.pacer = Pacer(
            requests_per_minute=int(self.cfg.get("http.rate_limit.requests_per_minute", 40)),
            burst=int(self.cfg.get("http.rate_limit.burst", 4)),
            delay_min=float(self.cfg.get("http.delay_min", 1.0)),
            delay_max=float(self.cfg.get("http.delay_max", 2.5)),
            jitter=bool(self.cfg.get("http.jitter", True)),
        )
        self.session_mgr = SessionManager(self.cfg, pacer=self.pacer)
        self.robots = RobotsPolicy(
            user_agent=str(self.cfg.get("site.robots_user_agent", "MemberCrawler/1.0")),
            timeout=float(self.cfg.get("http.timeout", 15)),
            on_error=str(self.cfg.get("site.robots_on_error", "allow")),
            verify_ssl=bool(self.cfg.get("site.verify_ssl", True)),
            session=self.session_mgr.session,
        )
        self.client = HttpClient(self.cfg, self.session_mgr, self.pacer, self.robots,
                                 event_log=self.event)

        # 数据层
        self.storage = Storage(self.cfg.path(self.cfg.get("storage.db_path", "data/crawler.db")))
        self.archiver = Archiver(self.cfg, self.client)
        self.parser = Parser(self.sel, str(self.cfg.get("site.base_url", "")), self.cfg)

        # 调度层
        self.scheduler = Scheduler(self.cfg, self.sel, self.client, self.session_mgr,
                                   self.storage, self.archiver, self.parser,
                                   event_log=self.event)

        self.log.info("工程初始化完成：站点=%s 数据库=%s",
                      self.cfg.get("site.base_url"), self.cfg.get("storage.db_path"))

    # ------------------------------------------------------------ 行为
    def ensure_login(self, force: bool = False) -> bool:
        if str(self.cfg.get("auth.mode", "none")).lower() == "none":
            self.log.info("auth.mode=none，跳过登录")
            return True
        ok = self.session_mgr.login(force=force)
        self.session_mgr.ensure_valid()
        return ok

    def crawl(self, **kwargs):
        return self.scheduler.run(**kwargs)

    def close(self) -> None:
        try:
            self.storage.close()
        finally:
            self.client.close()

    def __enter__(self) -> "CrawlerApp":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
