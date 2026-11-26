"""登录态管理：Cookie 持久化、有效期检测、自动重登、手工导入。

安全约定：
    * 账号密码只从环境变量或本地未跟踪文件读取，绝不写进代码与仓库
    * Cookie 文件权限收紧（POSIX 下 0600），日志里只打印 Cookie 名称
    * 登录失败 / 登录态失效不静默重试到底，而是抛出 SessionExpired 让任务安全停下
"""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import requests
import yaml

from .exceptions import ConfigError, SessionExpired
from .logger import get_logger, now_iso


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


class SessionManager:
    """封装一个 requests.Session，负责登录与登录态。"""

    def __init__(self, cfg, pacer=None):
        self.cfg = cfg
        self.log = get_logger("auth")
        self.pacer = pacer
        self.base_url = str(cfg.get("site.base_url", "")).rstrip("/")
        self.mode = str(cfg.get("auth.mode", "none")).lower()
        self.verify_ssl = bool(cfg.get("site.verify_ssl", True))
        self.timeout = (float(cfg.get("http.connect_timeout", 8)),
                        float(cfg.get("http.timeout", 15)))
        self.cookie_file = cfg.path(cfg.get("auth.cookie_file", "data/state/cookies.json"))

        self.session = requests.Session()
        self.session.headers.update(self._base_headers())

        self._lock = threading.Lock()
        self._request_count = 0
        self._relogin_count = 0
        self._checked_at: str = ""

    # ------------------------------------------------------------ 基础
    def _base_headers(self) -> dict:
        headers = dict(self.cfg.get("http.headers", {}) or {})
        agents = self.cfg.get("http.user_agents", []) or []
        if agents:
            headers["User-Agent"] = agents[0]
        return headers

    def _abs(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        return f"{self.base_url}/{path.lstrip('/')}"

    def host(self) -> str:
        return urlsplit(self.base_url).hostname or ""

    # ------------------------------------------------------------ Cookie 持久化
    def load_cookies(self) -> bool:
        if not self.cookie_file.exists():
            return False
        try:
            data = json.loads(self.cookie_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            self.log.warning("Cookie 文件读取失败：%s", exc)
            return False

        cookies = data.get("cookies") if isinstance(data, dict) else data
        if not cookies:
            return False
        count = 0
        for item in cookies:
            try:
                self.session.cookies.set(
                    item["name"], item.get("value", ""),
                    domain=item.get("domain") or self.host(),
                    path=item.get("path", "/"),
                )
                count += 1
            except (KeyError, TypeError):
                continue
        self.log.info("已加载 %d 条 Cookie（保存于 %s）", count, data.get("saved_at", "未知时间"))
        return count > 0

    def save_cookies(self) -> None:
        cookies = []
        for c in self.session.cookies:
            cookies.append({
                "name": c.name,
                "value": c.value,
                "domain": c.domain,
                "path": c.path or "/",
                "secure": bool(c.secure),
                "expires": c.expires,
            })
        payload = {
            "saved_at": now_iso(),
            "base_url": self.base_url,
            "cookies": cookies,
        }
        _atomic_write(self.cookie_file, json.dumps(payload, ensure_ascii=False, indent=2))
        try:                       # 仅 POSIX 生效，Windows 上忽略
            os.chmod(self.cookie_file, 0o600)
        except OSError:            # pragma: no cover
            pass
        self.log.info("已保存 %d 条 Cookie 到 %s", len(cookies), self.cookie_file)

    def cookie_summary(self) -> str:
        """只暴露 Cookie 名称，不泄露值。"""
        names = sorted({c.name for c in self.session.cookies})
        return f"{len(names)} 个：{', '.join(names[:8])}{'…' if len(names) > 8 else ''}"

    def import_cookie_string(self, raw: str) -> int:
        """导入浏览器里复制的 ``k=v; k2=v2`` 形式 Cookie。"""
        if not raw:
            raise ConfigError("Cookie 字符串为空")
        count = 0
        for pair in re.split(r";\s*", raw.strip()):
            if "=" not in pair:
                continue
            name, _, value = pair.partition("=")
            name, value = name.strip(), value.strip()
            if not name:
                continue
            self.session.cookies.set(name, value, domain=self.host(), path="/")
            count += 1
        if count == 0:
            raise ConfigError("未能从字符串中解析出 Cookie")
        self.save_cookies()
        self.log.info("手工导入 %d 条 Cookie", count)
        return count

    # ------------------------------------------------------------ 登录态校验
    def is_valid(self) -> bool:
        """访问受保护页面判断登录态。网络故障时按「未知」处理，不误判失效。"""
        check_path = str(self.cfg.get("auth.check_path", "")).strip()
        if not check_path:
            return True                     # 没配检查页，只能信任现有 Cookie

        url = self._abs(check_path)
        try:
            resp = self.session.get(url, allow_redirects=False,
                                    timeout=self.timeout, verify=self.verify_ssl)
        except requests.RequestException as exc:
            self.log.warning("登录态校验请求失败（%s），暂按有效处理", exc)
            return True

        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("Location", "")
            self.log.info("登录态校验：被重定向到 %s", location or "(空)")
            return False
        if resp.status_code in (401, 403):
            self.log.info("登录态校验：HTTP %s", resp.status_code)
            return False
        if resp.status_code != 200:
            self.log.warning("登录态校验返回 %s，暂按有效处理", resp.status_code)
            return True

        text = resp.text or ""
        logged_out_marker = str(self.cfg.get("auth.logged_out_marker", ""))
        check_marker = str(self.cfg.get("auth.check_marker", ""))
        if logged_out_marker and logged_out_marker in text:
            self.log.info("登录态校验：页面出现未登录标记")
            return False
        if check_marker and check_marker not in text:
            self.log.info("登录态校验：页面缺少会员标记")
            return False
        return True

    def ensure_valid(self) -> bool:
        """确保登录态可用；能自动重登就重登，否则抛 SessionExpired。"""
        if self.mode == "none":
            return True
        if self.is_valid():
            self._checked_at = now_iso()
            return True

        self.log.warning("登录态失效，尝试恢复…")
        if self.mode == "cookie_file":
            if self.load_cookies() and self.is_valid():
                self._checked_at = now_iso()
                return True
            raise SessionExpired(
                "Cookie 已失效。请重新登录站点后执行：python -m crawler auth import-cookie --cookie \"...\""
            )

        if not bool(self.cfg.get("auth.auto_relogin", True)):
            raise SessionExpired("登录态失效且未开启自动重登（auth.auto_relogin=false）")

        self.login(force=True)
        if not self.is_valid():
            raise SessionExpired("自动重登后仍无法通过登录态校验，请人工确认账号状态")
        self._checked_at = now_iso()
        return True

    def login(self, force: bool = False) -> bool:
        """表单登录。Cookie 已在且有效时默认不重复登录。"""
        if self.mode == "none":
            return True
        if self.mode == "cookie_file":
            if self.load_cookies() and self.is_valid():
                return True
            if not force:
                raise SessionExpired("未找到有效 Cookie，请先导入")
            raise SessionExpired("Cookie 无效，请重新导入")

        if not force:
            if self.load_cookies() and self.is_valid():
                self.log.info("复用本地 Cookie，跳过登录")
                return True

        username, password = self._credentials()
        login_url = self._abs(str(self.cfg.get("auth.login_path", "/login")))

        # 1) 先取登录页，处理 CSRF token
        csrf_value = ""
        try:
            if self.pacer:
                self.pacer.wait()
            page = self.session.get(login_url, timeout=self.timeout, verify=self.verify_ssl)
            page.raise_for_status()
            csrf_field = str(self.cfg.get("auth.csrf_field", "")).strip()
            csrf_regex = str(self.cfg.get("auth.csrf_regex", "")).strip()
            if csrf_field and csrf_regex:
                m = re.search(csrf_regex, page.text or "")
                if m:
                    csrf_value = m.group(1)
                    self.log.debug("已获取 CSRF token（%s）", csrf_field)
        except requests.RequestException as exc:
            raise SessionExpired(f"登录页无法访问：{exc}") from exc

        # 2) 提交账号
        payload = {
            str(self.cfg.get("auth.username_field", "username")): username,
            str(self.cfg.get("auth.password_field", "password")): password,
        }
        payload.update(self.cfg.get("auth.extra_fields", {}) or {})
        csrf_field = str(self.cfg.get("auth.csrf_field", "")).strip()
        if csrf_field and csrf_value:
            payload[csrf_field] = csrf_value

        headers = {"Referer": login_url, "Origin": self.base_url}
        try:
            if self.pacer:
                self.pacer.wait()
            resp = self.session.post(login_url, data=payload, headers=headers,
                                     timeout=self.timeout, verify=self.verify_ssl,
                                     allow_redirects=True)
        except requests.RequestException as exc:
            raise SessionExpired(f"登录请求失败：{exc}") from exc

        text = resp.text or ""
        failure_marker = str(self.cfg.get("auth.failure_marker", ""))
        if failure_marker and failure_marker in text:
            raise SessionExpired("登录失败：账号或密码不正确（或触发站点风控）")
        if resp.status_code >= 400:
            raise SessionExpired(f"登录失败：HTTP {resp.status_code}")

        if not self.is_valid():
            raise SessionExpired("登录提交完成，但登录态校验未通过，请检查 csrf/字段名配置")

        self.save_cookies()
        with self._lock:
            self._relogin_count += 1
        self.log.info("登录成功，Cookie：%s", self.cookie_summary())
        return True

    def _credentials(self) -> tuple[str, str]:
        username_env = str(self.cfg.get("auth.username_env", "CRAWLER_USERNAME"))
        password_env = str(self.cfg.get("auth.password_env", "CRAWLER_PASSWORD"))
        username = os.environ.get(username_env, "").strip()
        password = os.environ.get(password_env, "")

        if not username or not password:
            cred_file = str(self.cfg.get("auth.credentials_file", "")).strip()
            if cred_file:
                path = self.cfg.path(cred_file)
                if path.exists():
                    try:
                        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                        username = username or str(data.get("username", "")).strip()
                        password = password or str(data.get("password", ""))
                        self.log.info("已从本地凭据文件读取账号：%s", path.name)
                    except (yaml.YAMLError, OSError) as exc:
                        self.log.warning("凭据文件读取失败：%s", exc)

        if not username or not password:
            raise ConfigError(
                "缺少登录凭据。请设置环境变量 "
                f"{username_env} / {password_env}，"
                "或写入 config/credentials.local.yaml（已在 .gitignore 中），"
                "或改用 auth.mode=cookie_file + auth import-cookie"
            )
        return username, password

    # ------------------------------------------------------------ 请求计数
    def note_request(self) -> None:
        with self._lock:
            self._request_count += 1

    def needs_periodic_check(self) -> bool:
        every = int(self.cfg.get("auth.recheck_every_requests", 0) or 0)
        if every <= 0 or self.mode == "none":
            return False
        with self._lock:
            return self._request_count > 0 and self._request_count % every == 0

    @property
    def stats(self) -> dict:
        return {
            "requests": self._request_count,
            "relogin": self._relogin_count,
            "checked_at": self._checked_at,
        }
