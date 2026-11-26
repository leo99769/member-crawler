"""配置加载、合并、校验。

配置分两份：
    config/config.yaml     行为参数（延迟、并发、页码、Headers、账号来源）
    config/selectors.yaml  站点选择器（换站只改这一份，代码不动）

账号密码**不写入仓库**：默认从环境变量读取，或放在被 .gitignore 忽略的本地文件里。
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml

from .exceptions import ConfigError

#: 缺省值，config.yaml 中未写的键会落在这里，避免到处写 get(default)
DEFAULTS: dict[str, Any] = {
    "site": {
        "name": "site",
        "base_url": "",
        "encoding": "utf-8",
        "verify_ssl": True,
        "respect_robots": True,
        "robots_user_agent": "MemberCrawler/1.0",
        "robots_on_error": "allow",
        "default_referer": "",
    },
    "auth": {
        "mode": "none",                 # form | cookie_file | none
        "login_path": "/login",
        "login_method": "POST",
        "username_field": "username",
        "password_field": "password",
        "extra_fields": {},
        "csrf_field": "",
        "csrf_regex": "",
        "success_marker": "",
        "failure_marker": "",
        "username_env": "CRAWLER_USERNAME",
        "password_env": "CRAWLER_PASSWORD",
        "credentials_file": "",
        "cookie_file": "data/state/cookies.json",
        "check_path": "",
        "check_marker": "",
        "logged_out_marker": "",
        "recheck_every_requests": 0,
        "auto_relogin": True,
    },
    "http": {
        "user_agents": ["Mozilla/5.0 (Windows NT 10.0; Win64; x64) MemberCrawler/1.0"],
        "headers": {},
        "timeout": 15,
        "connect_timeout": 8,
        "max_retries": 3,
        "backoff_base": 1.6,
        "backoff_max": 20,
        "delay_min": 1.0,
        "delay_max": 2.5,
        "jitter": True,
        "rate_limit": {"requests_per_minute": 40, "burst": 4},
        "concurrency": 2,
        "ban": {
            "status_codes": [403, 429],
            "keywords": ["访问过于频繁", "人机验证", "验证码", "captcha", "blocked"],
            "cooldown_seconds": 60,
            "max_consecutive": 4,
        },
        "max_bytes": 8 * 1024 * 1024,
    },
    "crawl": {
        "listing_path": "",
        "keyword_path": "",
        "page_size": 0,
        "first_page": 1,
        "max_pages": 200,
        "max_items": 0,
        "stop_when_next_missing": True,
        "max_consecutive_page_failures": 3,
        "incremental_overlap_pages": 2,
        "max_media_per_item": 30,
        "max_content_chars": 200000,
    },
    "storage": {
        "db_path": "data/crawler.db",
        "raw_dir": "data/raw",
        "media_dir": "data/media",
        "state_dir": "data/state",
        "soft_delete": True,
        "download_media": True,
        "download_kinds": ["image", "file"],
        "max_media_bytes": 10 * 1024 * 1024,
    },
    "logging": {
        "level": "INFO",
        "dir": "logs",
        "file": "crawler.log",
        "max_bytes": 5 * 1024 * 1024,
        "backup_count": 5,
        "console": True,
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    """递归合并，override 优先；list 整体替换（不做元素级合并）。"""
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


class Config:
    """轻量配置容器，支持点号路径访问。"""

    def __init__(self, data: dict, root: Path):
        self._data = data
        self.root = Path(root)

    # ---------------------------------------------------------- 读
    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self._data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def require(self, dotted: str) -> Any:
        sentinel = object()
        value = self.get(dotted, sentinel)
        if value is sentinel:
            raise ConfigError(f"缺少必填配置项: {dotted}")
        return value

    # ---------------------------------------------------------- 写
    def set(self, dotted: str, value: Any) -> None:
        parts = dotted.split(".")
        node = self._data
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value

    def update(self, override: dict) -> None:
        self._data = _deep_merge(self._data, override)

    # ---------------------------------------------------------- 路径
    def path(self, relative: str) -> Path:
        p = Path(relative)
        return p if p.is_absolute() else (self.root / p)

    def ensure_dirs(self) -> None:
        for key in ("storage.db_path",):
            self.path(self.get(key)).parent.mkdir(parents=True, exist_ok=True)
        for key in ("storage.raw_dir", "storage.media_dir", "storage.state_dir", "logging.dir"):
            self.path(self.get(key)).mkdir(parents=True, exist_ok=True)

    def as_dict(self) -> dict:
        return copy.deepcopy(self._data)

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"Config(root={self.root})"


def _read_yaml(path: Path, label: str) -> dict:
    if not path.exists():
        raise ConfigError(f"{label} 不存在: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{label} YAML 解析失败: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{label} 顶层必须是字典: {path}")
    return data


def load_config(config_path: str | Path, selectors_path: str | Path,
                root: str | Path | None = None) -> tuple[Config, Config]:
    """加载主配置与选择器配置，返回 ``(cfg, sel)``。"""
    config_path = Path(config_path).resolve()
    selectors_path = Path(selectors_path).resolve()

    raw = _read_yaml(config_path, "主配置")
    sel_raw = _read_yaml(selectors_path, "选择器配置")

    if root is None:
        root = config_path.parent.parent if config_path.parent.name == "config" else Path.cwd()
    cfg = Config(_deep_merge(DEFAULTS, raw), Path(root))
    sel = Config(sel_raw, Path(root))

    validate(cfg, sel)
    return cfg, sel


def validate(cfg: Config, sel: Config) -> None:
    """尽早暴露配置错误，而不是等到跑了半小时才炸。"""
    base_url = str(cfg.get("site.base_url", "")).strip()
    if not base_url.startswith(("http://", "https://")):
        raise ConfigError("site.base_url 必须是 http(s):// 开头的完整地址")

    listing = str(cfg.get("crawl.listing_path", ""))
    if "{slug}" not in listing or "{page}" not in listing:
        raise ConfigError("crawl.listing_path 必须同时包含 {slug} 与 {page} 占位符")

    keyword_path = str(cfg.get("crawl.keyword_path", "") or "")
    if keyword_path:
        if "{keyword}" not in keyword_path:
            raise ConfigError("crawl.keyword_path 必须包含 {keyword} 占位符")
        if "{page}" not in keyword_path and "{offset}" not in keyword_path:
            raise ConfigError("crawl.keyword_path 必须包含 {page} 或 {offset} 占位符")
        if "{offset}" in keyword_path and int(cfg.get("crawl.page_size", 0) or 0) <= 0:
            raise ConfigError("keyword_path 使用 {offset} 时必须设置 crawl.page_size（每页条数）")
    if int(cfg.get("crawl.page_size", 0) or 0) < 0:
        raise ConfigError("crawl.page_size 不能为负数")

    categories = sel.get("categories") or []
    if not isinstance(categories, list) or not categories:
        raise ConfigError("selectors.yaml 的 categories 不能为空")
    for idx, cat in enumerate(categories):
        if not isinstance(cat, dict) or not cat.get("slug"):
            raise ConfigError(f"categories[{idx}] 缺少 slug")
        cat.setdefault("name", cat["slug"])

    detail = sel.get("detail") or {}
    if not detail.get("content"):
        raise ConfigError("selectors.yaml 缺少 detail.content（正文容器选择器）")

    mode = str(cfg.get("auth.mode", "none")).lower()
    if mode not in ("form", "cookie_file", "none"):
        raise ConfigError("auth.mode 只能是 form / cookie_file / none")

    delay_min = float(cfg.get("http.delay_min", 1))
    delay_max = float(cfg.get("http.delay_max", 1))
    if delay_min < 0 or delay_max < delay_min:
        raise ConfigError("http.delay_min/max 非法：需要 0 <= delay_min <= delay_max")

    if int(cfg.get("http.concurrency", 1)) < 1:
        raise ConfigError("http.concurrency 至少为 1")
    if int(cfg.get("http.rate_limit.requests_per_minute", 0)) <= 0:
        raise ConfigError("http.rate_limit.requests_per_minute 必须大于 0")
    if int(cfg.get("crawl.max_pages", 0)) < 1:
        raise ConfigError("crawl.max_pages 至少为 1")
    if int(cfg.get("crawl.max_items", 0) or 0) < 0:
        raise ConfigError("crawl.max_items 不能为负数（0 表示不限制）")

    on_error = str(cfg.get("site.robots_on_error", "allow")).lower()
    if on_error not in ("allow", "deny"):
        raise ConfigError("site.robots_on_error 只能是 allow / deny")


def parse_page_spec(spec: str | None, first_page: int = 1,
                    max_pages: int = 200) -> tuple[int, int]:
    """把 ``"1-5"`` / ``"3"`` / ``""`` 解析成闭区间 ``(start, end)``。"""
    if spec is None or str(spec).strip() == "":
        return first_page, max_pages
    text = str(spec).strip()
    try:
        if "-" in text:
            start_s, end_s = text.split("-", 1)
            start, end = int(start_s), int(end_s)
        else:
            start = end = int(text)
    except ValueError as exc:
        raise ConfigError(f"页码参数非法: {spec}（示例：3 或 1-5）") from exc
    if start < 1 or end < start:
        raise ConfigError(f"页码区间非法: {spec}")
    return start, min(end, max_pages)
