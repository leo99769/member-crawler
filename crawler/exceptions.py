"""异常体系。

设计原则：只有「全局不可继续」的情况才向上冒泡（登录失效、连续封禁、配置错误），
单条资源的错误一律在调度层被捕获并记录，保证整体任务不中断。
"""

from __future__ import annotations


class CrawlerError(Exception):
    """所有采集器异常的基类。"""


class ConfigError(CrawlerError):
    """配置缺失或字段非法。"""


class SessionExpired(CrawlerError):
    """登录态失效且自动重登失败 —— 需要人工介入，任务应安全停止。"""


class RobotsDisallowed(CrawlerError):
    """robots.txt 明确禁止抓取该 URL。"""

    def __init__(self, url: str, reason: str = ""):
        self.url = url
        self.reason = reason
        super().__init__(f"robots.txt 禁止抓取: {url} {reason}".strip())


class FetchError(CrawlerError):
    """网络层失败（重试耗尽 / 不可恢复状态码）。"""

    def __init__(self, url: str, message: str, status: int | None = None,
                 transient: bool = False, retries: int = 0):
        self.url = url
        self.status = status
        self.transient = transient
        self.retries = retries
        super().__init__(f"{message} [url={url} status={status} retries={retries}]")


class BanDetected(CrawlerError):
    """识别到封禁 / 风控页面。"""

    def __init__(self, url: str, reason: str, cooldown: int = 0, fatal: bool = False):
        self.url = url
        self.reason = reason
        self.cooldown = cooldown
        self.fatal = fatal
        super().__init__(f"疑似被封禁/限流: {reason} [url={url}]")


class ParseError(CrawlerError):
    """页面结构不符合预期，无法提取必要字段。"""
