"""robots.txt 策略。

这是合规采集的第一道闸门：
    * 每次请求前校验目标 URL 是否被允许
    * 读取 Crawl-delay 并抬高全局最小间隔
    * robots.txt 404/410 视为「无限制」，5xx/超时按配置决定放行还是拒绝
"""

from __future__ import annotations

import threading
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import requests

from .logger import get_logger


class RobotsPolicy:
    def __init__(self, user_agent: str, timeout: float = 10.0,
                 on_error: str = "allow", verify_ssl: bool = True,
                 session: requests.Session | None = None):
        self.user_agent = user_agent
        self.timeout = timeout
        self.on_error = on_error.lower()
        self.verify_ssl = verify_ssl
        self.log = get_logger("robots")
        self._session = session or requests.Session()
        self._cache: dict[str, RobotFileParser | None] = {}
        self._lock = threading.Lock()
        self._crawl_delay: float = 0.0

    # ------------------------------------------------------------ 对外
    def can_fetch(self, url: str) -> bool:
        parser = self._parser_for(url)
        if parser is None:
            return self.on_error == "allow"
        try:
            allowed = parser.can_fetch(self.user_agent, url)
        except Exception as exc:  # pragma: no cover - 解析库罕见异常
            self.log.warning("robots 判定失败，按 %s 处理：%s (%s)", self.on_error, url, exc)
            return self.on_error == "allow"
        if not allowed:
            self.log.warning("robots.txt 不允许抓取：%s", url)
        return allowed

    def crawl_delay(self, url: str) -> float:
        parser = self._parser_for(url)
        if parser is None:
            return 0.0
        try:
            delay = parser.crawl_delay(self.user_agent)
        except Exception:
            return 0.0
        return float(delay) if delay else 0.0

    def summary(self) -> str:
        return f"robots 缓存 {len(self._cache)} 个主机"

    # ------------------------------------------------------------ 内部
    def _parser_for(self, url: str) -> RobotFileParser | None:
        parts = urlsplit(url)
        host_key = f"{parts.scheme}://{parts.netloc}"
        with self._lock:
            if host_key in self._cache:
                return self._cache[host_key]

        parser = self._fetch(host_key)
        with self._lock:
            self._cache[host_key] = parser
        if parser is not None:
            delay = parser.crawl_delay(self.user_agent)
            if delay:
                self._crawl_delay = max(self._crawl_delay, float(delay))
        return parser

    def _fetch(self, host_key: str) -> RobotFileParser | None:
        robots_url = f"{host_key}/robots.txt"
        try:
            resp = self._session.get(
                robots_url,
                headers={"User-Agent": self.user_agent, "Accept": "text/plain,*/*"},
                timeout=self.timeout,
                verify=self.verify_ssl,
                allow_redirects=True,
            )
        except requests.RequestException as exc:
            self.log.warning("robots.txt 获取失败（%s），按 %s 处理", exc, self.on_error)
            return None

        if resp.status_code in (404, 410):
            self.log.info("robots.txt 不存在（%s），视为无限制", robots_url)
            return None
        if resp.status_code >= 400:
            self.log.warning("robots.txt 返回 %s，按 %s 处理", resp.status_code, self.on_error)
            return None

        parser = RobotFileParser()
        parser.set_url(robots_url)
        try:
            parser.parse(resp.text.splitlines())
        except Exception as exc:  # pragma: no cover
            self.log.warning("robots.txt 解析失败：%s", exc)
            return None
        self.log.info("已加载 %s（Crawl-delay=%s）", robots_url,
                      parser.crawl_delay(self.user_agent) or "无")
        return parser
