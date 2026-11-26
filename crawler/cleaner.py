"""数据清洗工具：URL 规范化、文本归一、时间解析、媒体类型判定。

这一层不依赖任何网络与数据库，可单独做单元测试。
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

# ---------------------------------------------------------------- URL 处理

#: 默认剔除的跟踪参数（精确匹配）
DEFAULT_DROP_PARAMS = {
    "fbclid", "gclid", "yclid", "msclkid", "dclid",
    "spm", "scm", "_ga", "_gl", "ref_src",
}

#: 默认剔除的跟踪参数前缀（前缀匹配）
DEFAULT_DROP_PREFIXES = ("utm_",)

#: 不当作资源链接的协议
_IGNORED_SCHEMES = ("javascript:", "mailto:", "tel:", "data:", "about:", "blob:")

_DEFAULT_PORTS = {"http": "80", "https": "443"}


def absolute_url(base: str, href: str | None) -> str:
    """把相对链接转成绝对链接；非法或不可点击的链接返回空串。"""
    if not href:
        return ""
    href = href.strip()
    if not href or href.startswith("#"):
        return ""
    low = href.lower()
    if low.startswith(_IGNORED_SCHEMES):
        return ""
    try:
        return urljoin(base, href)
    except ValueError:
        return ""


def canonical_url(url: str, drop_params: set[str] | None = None,
                  drop_prefixes: tuple[str, ...] | None = None) -> str:
    """生成用于去重与 MD5 资源 ID 的规范 URL。

    规则：协议/主机小写、去掉默认端口与 fragment、合并重复斜杠、
    去掉末尾斜杠、剔除跟踪参数、剩余 query 排序。
    注意：**不**删除业务参数（如 id / page），避免误伤。
    """
    if not url:
        return ""
    url = url.strip()
    drop_params = DEFAULT_DROP_PARAMS if drop_params is None else drop_params
    drop_prefixes = DEFAULT_DROP_PREFIXES if drop_prefixes is None else drop_prefixes

    parts = urlsplit(url)
    scheme = (parts.scheme or "http").lower()
    netloc = parts.netloc.lower()

    # 去掉默认端口
    if ":" in netloc:
        host, _, port = netloc.rpartition(":")
        if port == _DEFAULT_PORTS.get(scheme):
            netloc = host

    path = re.sub(r"/{2,}", "/", parts.path or "/")
    if len(path) > 1 and path.endswith("/"):
        path = path[:-1]

    kept = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key in drop_params:
            continue
        if any(key.startswith(p) for p in drop_prefixes):
            continue
        kept.append((key, value))
    kept.sort()

    return urlunsplit((scheme, netloc, path, urlencode(kept, doseq=True), ""))


def md5_id(text: str) -> str:
    """资源 ID：规范 URL 的 MD5（需求指定）。"""
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def short_hash(text: str, length: int = 12) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:length]


def url_ext(url: str) -> str:
    """取 URL 路径中的扩展名（小写，不带点）。"""
    path = urlsplit(url).path
    name = path.rsplit("/", 1)[-1]
    if "." not in name:
        return ""
    return name.rsplit(".", 1)[-1].lower()[:8]


def guess_media_kind(url: str, file_exts: set[str], image_exts: set[str]) -> str:
    ext = url_ext(url)
    if ext in image_exts:
        return "image"
    if ext in file_exts:
        return "file"
    return ""


# ---------------------------------------------------------------- 文本处理

_ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_SPACES = re.compile(r"[ \t\u00a0\u3000]+")


def clean_inline(text: str | None) -> str:
    """单行文本：去控制字符、压缩空白、去首尾空格。"""
    if not text:
        return ""
    text = _ZERO_WIDTH.sub("", str(text))
    text = text.replace("\r", " ").replace("\n", " ")
    return _SPACES.sub(" ", text).strip()


def clean_text(text: str | None, max_chars: int = 0) -> str:
    """多行正文：逐行清洗、删除空行、合并连续重复行。"""
    if not text:
        return ""
    text = _ZERO_WIDTH.sub("", str(text))
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    prev = None
    for raw in text.split("\n"):
        line = _SPACES.sub(" ", raw).strip()
        if not line:
            continue
        if line == prev:          # 去掉紧邻重复（常见的分页/水印重复）
            continue
        lines.append(line)
        prev = line
    out = "\n".join(lines)
    if max_chars and len(out) > max_chars:
        out = out[:max_chars].rstrip() + "…"
    return out


def truncate(text: str, limit: int) -> str:
    text = clean_inline(text)
    if limit and len(text) > limit:
        return text[:limit].rstrip() + "…"
    return text


def text_length(text: str) -> int:
    """中文按字符数统计（去掉所有空白）。"""
    return len(re.sub(r"\s", "", text or ""))


def join_tags(tags: list[str], limit: int = 20) -> list[str]:
    """标签去重、去空、限长。"""
    seen: set[str] = set()
    out: list[str] = []
    for tag in tags:
        t = clean_inline(tag).strip("#,，、 ")
        if not t or t in seen:
            continue
        seen.add(t)
        out.append(t)
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------- 时间解析

_DT_PREFIX = re.compile(r"^(发布(时间|于)?|更新(时间|于)?|发表(时间|于)?|时间|日期|posted\s*on|updated|taken\s*on|taken|created\s*on|created|uploaded\s*on|uploaded|published\s*on|published)\s*[:：]?\s*", re.I)

#: 英文月份 → 数字，避免依赖系统 locale
_EN_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8,
    "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}
_EN_DATE = re.compile(
    r"(\d{1,2})\s+([A-Za-z]{3,9})\.?\s+(\d{4})(?:[,\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?")

_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y.%m.%d %H:%M:%S",
    "%Y.%m.%d",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%Y/%m/%d",
    "%Y年%m月%d日 %H:%M",
    "%Y年%m月%d日",
    "%m-%d %H:%M",
    "%m月%d日 %H:%M",
    "%m-%d",
    "%m月%d日",
)

_REL_PATTERN = re.compile(r"(\d+)\s*(秒|分钟|分|小时|天|日|周|星期|个月|月|年)前")
_REL_UNITS = {
    "秒": "seconds", "分钟": "minutes", "分": "minutes", "小时": "hours",
    "天": "days", "日": "days", "周": "weeks", "星期": "weeks",
    "个月": "days", "月": "days", "年": "days",
}
_REL_FACTOR = {"个月": 30, "月": 30, "年": 365}
_DAY_WORDS = {"今天": 0, "昨天": -1, "前天": -2, "今日": 0, "昨日": -1}


def parse_datetime(text: str | None, now: datetime | None = None) -> str:
    """尽最大努力把各种时间文本归一成 ``YYYY-MM-DDTHH:MM:SS``。

    解析失败返回空串，由调用方决定是否保留原值 —— 绝不因为时间格式异常中断采集。
    """
    if not text:
        return ""
    raw = clean_inline(str(text))
    if not raw:
        return ""
    now = now or datetime.now()

    # 1) ISO 8601（含 Z / 时区偏移）
    iso_candidate = raw.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt.replace(microsecond=0).isoformat(timespec="seconds")
    except ValueError:
        pass

    # 2) 相对时间：3天前 / 2小时前 / 昨天 12:30
    raw_no_prefix = _DT_PREFIX.sub("", raw)
    m = _REL_PATTERN.search(raw_no_prefix)
    if m:
        amount = int(m.group(1))
        unit = m.group(2)
        if unit in ("个月", "月", "年"):
            delta = timedelta(days=amount * _REL_FACTOR[unit])
        else:
            delta = timedelta(**{_REL_UNITS[unit]: amount})
        return (now - delta).replace(microsecond=0).isoformat(timespec="seconds")
    for word, offset in _DAY_WORDS.items():
        if raw_no_prefix.startswith(word):
            dt = (now + timedelta(days=offset))
            hm = re.search(r"(\d{1,2}):(\d{2})", raw_no_prefix)
            if hm:
                dt = dt.replace(hour=int(hm.group(1)), minute=int(hm.group(2)), second=0)
            return dt.replace(microsecond=0).isoformat(timespec="seconds")

    # 3) 英文日期：23 May 2022, 11:00:14 / May 23, 2022
    m = _EN_DATE.search(raw_no_prefix)
    if m:
        month = _EN_MONTHS.get(m.group(2).lower())
        if month:
            try:
                dt = datetime(int(m.group(3)), month, int(m.group(1)),
                              int(m.group(4) or 0), int(m.group(5) or 0), int(m.group(6) or 0))
                return dt.isoformat(timespec="seconds")
            except ValueError:
                pass

    # 4) 常见格式（中文日期先归一）
    normalized = (
        raw_no_prefix.replace("年", "-").replace("月", "-").replace("日", " ")
        .replace("T", " ").strip()
    )
    normalized = re.sub(r"\s+", " ", normalized)
    normalized = re.sub(r"(\.\d+)?([+-]\d{2}:?\d{2})?$", "", normalized).strip()

    for fmt in _FORMATS:
        use_fmt, use_text = fmt, normalized
        if "%Y" not in fmt:
            # 显式补年份，避免 strptime 对「无年份」格式的歧义与弃用告警
            use_fmt, use_text = "%Y-" + fmt, f"{now.year}-{normalized}"
        try:
            dt = datetime.strptime(use_text, use_fmt)
        except ValueError:
            continue
        if "%Y" not in fmt and dt > now + timedelta(days=1):   # 跨年（12-31 出现在 1 月）
            dt = dt.replace(year=now.year - 1)
        return dt.replace(microsecond=0).isoformat(timespec="seconds")

    return ""


def human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(num) < 1024 or unit == "GB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} GB"
