"""HTTP 客户端：请求头模拟、限流、重试、封禁识别、编码兜底。

所有外部请求都必须经过这里 —— 这样「延迟/频率/重试/robots/登录态」只有一处实现，
不会出现某个模块偷偷裸奔 requests 的情况。
"""

from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import requests

from .exceptions import BanDetected, FetchError, RobotsDisallowed, SessionExpired
from .logger import get_logger


@dataclass
class HttpResponse:
    url: str
    status: int
    content: bytes
    headers: dict
    elapsed: float
    text: str = ""

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    @property
    def content_type(self) -> str:
        return str(self.headers.get("content-type", "")).lower()

    @property
    def is_html(self) -> bool:
        return "html" in self.content_type or "xml" in self.content_type

    def header(self, name: str, default: str = "") -> str:
        for key, value in self.headers.items():
            if key.lower() == name.lower():
                return value
        return default


@dataclass
class HttpStats:
    requests: int = 0
    retries: int = 0
    failures: int = 0
    bans: int = 0
    bytes_in: int = 0
    seconds: float = 0.0

    def as_dict(self) -> dict:
        return {
            "requests": self.requests,
            "retries": self.retries,
            "failures": self.failures,
            "bans": self.bans,
            "bytes_in": self.bytes_in,
            "seconds": round(self.seconds, 2),
        }


class HttpClient:
    def __init__(self, cfg, session_mgr, pacer, robots, event_log=None):
        self.cfg = cfg
        self.log = get_logger("http")
        self.session_mgr = session_mgr
        self.pacer = pacer
        self.robots = robots
        self.event = event_log
        self.stats = HttpStats()

        self.session = session_mgr.session
        self.user_agents: list[str] = list(cfg.get("http.user_agents", []) or [])
        self.base_headers: dict[str, str] = dict(cfg.get("http.headers", {}) or {})
        self.default_referer = str(cfg.get("site.default_referer", "") or "")
        self.timeout = (float(cfg.get("http.connect_timeout", 8)),
                        float(cfg.get("http.timeout", 15)))
        self.max_retries = int(cfg.get("http.max_retries", 3))
        self.backoff_base = float(cfg.get("http.backoff_base", 1.6))
        self.backoff_max = float(cfg.get("http.backoff_max", 20))
        self.verify_ssl = bool(cfg.get("site.verify_ssl", True))
        self.respect_robots = bool(cfg.get("site.respect_robots", True))
        self.max_bytes = int(cfg.get("http.max_bytes", 8 * 1024 * 1024))
        self.encoding = str(cfg.get("site.encoding", "utf-8"))

        self.ban_status = {int(s) for s in cfg.get("http.ban.status_codes", [403, 429]) or []}
        self.ban_keywords = [str(k).lower() for k in cfg.get("http.ban.keywords", []) or []]
        self.ban_cooldown = float(cfg.get("http.ban.cooldown_seconds", 60))
        self.ban_max_consecutive = int(cfg.get("http.ban.max_consecutive", 4))
        self._ban_streak = 0

    # ============================================================ 页面
    def get(self, url: str, referer: str = "", check_robots: bool = True,
            allow_redirects: bool = True, _relogin: bool = False) -> HttpResponse:
        """GET 一个页面。404/410 原样返回（由调用方判为失效），其余异常抛 FetchError。"""
        self._guard_robots(url, check_robots)
        self._periodic_login_check()

        attempts = self.max_retries + 1
        started = time.monotonic()

        for attempt in range(attempts):
            if attempt > 0:
                self.stats.retries += 1
            self.pacer.wait()

            try:
                resp = self.session.get(
                    url,
                    headers=self._headers(referer),
                    timeout=self.timeout,
                    allow_redirects=allow_redirects,
                    verify=self.verify_ssl,
                )
            except requests.RequestException as exc:
                self.log.warning("网络异常（%d/%d）%s：%s", attempt + 1, attempts, url, exc)
                if attempt < attempts - 1:
                    self._backoff(attempt)
                    continue
                self.stats.failures += 1
                raise FetchError(url, f"网络异常：{exc.__class__.__name__}",
                                 transient=True, retries=attempt) from exc

            self._after_response(resp)
            status = resp.status_code

            # 1) 未登录 / 登录态失效
            if self._looks_logged_out(resp):
                self.log.warning("页面显示未登录：%s", url)
                if _relogin:
                    raise SessionExpired("自动重登后仍返回未登录页面")
                self.session_mgr.ensure_valid()
                return self.get(url, referer=referer, check_robots=False,
                                allow_redirects=allow_redirects, _relogin=True)

            # 2) 成功
            if status == 200:
                reason = self._body_ban_reason(resp)
                if reason:
                    self._trip_ban(url, f"响应正文命中风控关键词「{reason}」")
                self._ban_streak = 0
                self.stats.seconds += time.monotonic() - started
                return self._to_response(resp)

            # 3) 明确的失效资源
            if status in (404, 410, 451):
                self.stats.seconds += time.monotonic() - started
                return self._to_response(resp)

            # 4) 429：优先按 Retry-After 等待后重试
            if status == 429:
                wait = self._retry_after(resp, attempt)
                if attempt < attempts - 1:
                    self.log.warning("429 限流，%.1fs 后重试（%d/%d）：%s",
                                     wait, attempt + 1, attempts, url)
                    time.sleep(wait)
                    continue
                self._trip_ban(url, "HTTP 429 且重试耗尽", wait)

            # 5) 403/401：区分「风控」与「权限不足」
            if status in (401, 403):
                reason = self._body_ban_reason(resp) or (
                    f"HTTP {status}" if status in self.ban_status else "")
                if reason:
                    self._trip_ban(url, reason)
                self.stats.failures += 1
                raise FetchError(url, f"HTTP {status}（无权限或需要更高会员等级）",
                                 status=status, retries=attempt)

            # 6) 5xx：退避重试
            if 500 <= status < 600:
                if attempt < attempts - 1:
                    self.log.warning("%d 服务端错误，退避重试：%s", status, url)
                    self._backoff(attempt, resp)
                    continue
                self.stats.failures += 1
                raise FetchError(url, f"HTTP {status}（服务端错误，重试耗尽）",
                                 status=status, transient=True, retries=attempt)

            # 7) 其它 3xx/2xx：交给调用方判断
            self.log.debug("非预期状态码 %s：%s", status, url)
            self.stats.seconds += time.monotonic() - started
            return self._to_response(resp)

        raise FetchError(url, "重试次数耗尽", retries=self.max_retries)  # pragma: no cover

    # ============================================================ 下载
    def download(self, url: str, max_bytes: int, referer: str = "",
                 check_robots: bool = True) -> tuple[bytes, str]:
        """流式下载，超过上限立即中断，避免磁盘被拖爆。"""
        self._guard_robots(url, check_robots)
        self.pacer.wait()
        try:
            resp = self.session.get(url, headers=self._headers(referer), stream=True,
                                    timeout=self.timeout, verify=self.verify_ssl)
        except requests.RequestException as exc:
            raise FetchError(url, f"下载失败：{exc.__class__.__name__}") from exc

        with resp:
            self._after_response(resp)
            if resp.status_code != 200:
                raise FetchError(url, f"下载返回 HTTP {resp.status_code}", status=resp.status_code)

            declared = resp.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise FetchError(url, f"文件超过大小限制（{declared} > {max_bytes}）")

            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise FetchError(url, f"文件超过大小限制（>{max_bytes} 字节）")
                chunks.append(chunk)
            self.stats.bytes_in += total
            ctype = str(resp.headers.get("content-type", "")).split(";")[0].strip().lower()
            return b"".join(chunks), ctype

    # ============================================================ 内部
    def _guard_robots(self, url: str, check: bool) -> None:
        if not (self.respect_robots and check):
            return
        if not self.robots.can_fetch(url):
            raise RobotsDisallowed(url)
        delay = self.robots.crawl_delay(url)
        if delay:
            self.pacer.set_delay_floor(delay)

    def _periodic_login_check(self) -> None:
        if self.session_mgr.needs_periodic_check():
            self.log.info("达到登录态巡检间隔，校验一次…")
            self.session_mgr.ensure_valid()

    def _headers(self, referer: str) -> dict[str, str]:
        headers = dict(self.base_headers)
        if self.user_agents:
            headers["User-Agent"] = random.choice(self.user_agents)
        ref = referer or self.default_referer
        if ref:
            headers["Referer"] = ref
        return headers

    def _after_response(self, resp: requests.Response) -> None:
        body_len = len(resp.content or b"")
        self.stats.requests += 1
        self.stats.bytes_in += body_len
        self.session_mgr.note_request()
        if self.event:
            self.event.write("http", url=resp.url, status=resp.status_code, bytes=body_len)

    def _looks_logged_out(self, resp: requests.Response) -> bool:
        if self.session_mgr.mode == "none":
            return False
        marker = str(self.cfg.get("auth.logged_out_marker", "")).strip()
        ctype = str(resp.headers.get("content-type", "")).lower()
        if marker and "html" in ctype and marker in (resp.text or ""):
            return True
        login_path = str(self.cfg.get("auth.login_path", "")).strip()
        if login_path and login_path != "/":
            final_path = urlsplit(resp.url).path.rstrip("/")
            if final_path == login_path.rstrip("/"):
                return True
        return False

    def _body_ban_reason(self, resp: requests.Response) -> str:
        if not self.ban_keywords:
            return ""
        ctype = str(resp.headers.get("content-type", "")).lower()
        if "html" not in ctype:
            return ""
        if resp.status_code == 200 and len(resp.content or b"") > 8000:
            return ""                     # 正常长页面不做正文关键词误判
        sample = (resp.text or "")[:20000].lower()
        for keyword in self.ban_keywords:
            if keyword and keyword in sample:
                return keyword
        return ""

    def _retry_after(self, resp: requests.Response, attempt: int) -> float:
        raw = resp.headers.get("Retry-After", "").strip()
        if raw.isdigit():
            return min(float(raw), 300.0)
        return self._backoff_seconds(attempt)

    def _backoff_seconds(self, attempt: int) -> float:
        base = min(self.backoff_max, self.backoff_base ** max(0, attempt))
        return round(base * random.uniform(0.9, 1.15), 2)

    def _backoff(self, attempt: int, resp: requests.Response | None = None) -> None:
        wait = self._retry_after(resp, attempt) if resp is not None else self._backoff_seconds(attempt)
        self.log.debug("退避 %.2fs 后重试", wait)
        time.sleep(wait)

    def _trip_ban(self, url: str, reason: str, retry_after: float = 0) -> None:
        """命中风控：记录、冷静、必要时整体停止。"""
        self.stats.bans += 1
        self._ban_streak += 1
        if self.event:
            self.event.write("ban", url=url, reason=reason, streak=self._ban_streak)
        self.log.error("疑似封禁/风控：%s（连续 %d 次）", reason, self._ban_streak)

        if self._ban_streak >= self.ban_max_consecutive:
            raise BanDetected(url, reason, fatal=True)

        cooldown = max(float(retry_after or 0), self.ban_cooldown)
        self.pacer.cooldown(cooldown, reason)
        raise BanDetected(url, reason, cooldown=int(cooldown))

    def _to_response(self, resp: requests.Response) -> HttpResponse:
        content = resp.content or b""
        text = ""
        ctype = str(resp.headers.get("content-type", "")).lower()
        if "html" in ctype or "json" in ctype or "text" in ctype or not ctype:
            text = content.decode(self._guess_encoding(resp, content), errors="replace")
        return HttpResponse(
            url=resp.url,
            status=resp.status_code,
            content=content,
            headers=dict(resp.headers),
            elapsed=resp.elapsed.total_seconds() if resp.elapsed else 0.0,
            text=text,
        )

    def _guess_encoding(self, resp: requests.Response, content: bytes) -> str:
        ctype = str(resp.headers.get("content-type", "")).lower()
        m = re.search(r"charset=([\w\-]+)", ctype)
        if m:
            return m.group(1)
        m = re.search(rb"charset=[\"']?\s*([\w\-]+)", content[:4096], re.I)
        if m:
            try:
                return m.group(1).decode("ascii")
            except UnicodeDecodeError:  # pragma: no cover
                pass
        return self.encoding or "utf-8"

    def close(self) -> None:
        try:
            self.session.close()
        except Exception:  # pragma: no cover
            pass
