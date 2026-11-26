"""数据模型与状态常量。"""

from __future__ import annotations

from dataclasses import dataclass, field

from .cleaner import md5_id


class Status:
    """资源状态机。

    待补爬 -> 已爬      详情解析成功
    待补爬 -> 失效      详情页 404/410，或明确下架
    待补爬 -> 已跳过    robots.txt 禁止 / 被规则过滤
    已爬   -> 失效      复查时发现页面消失（软删除前会保留记录）
    """

    DONE = "已爬"
    PENDING = "待补爬"
    INVALID = "失效"
    SKIPPED = "已跳过"

    ALL = (DONE, PENDING, INVALID, SKIPPED)


class MediaKind:
    IMAGE = "image"
    VIDEO = "video"
    FILE = "file"
    EMBED = "embed"

    ALL = (IMAGE, VIDEO, FILE, EMBED)


@dataclass
class MediaItem:
    """详情页中发现的媒体 / 附件 / 内嵌地址。"""

    kind: str
    url: str
    local_path: str = ""
    size: int = 0
    content_type: str = ""

    def as_row(self) -> tuple:
        return (self.kind, self.url, self.local_path, self.size)


@dataclass
class ListingItem:
    """列表页的一条摘要，详情抓取前先落库为「待补爬」占位。"""

    url: str
    title: str = ""
    summary: str = ""
    cover: str = ""
    published_at: str = ""
    category: str = ""

    @property
    def resource_id(self) -> str:
        return md5_id(self.url)


@dataclass
class Resource:
    """一条完整资源记录。"""

    url: str
    title: str
    resource_id: str = ""
    summary: str = ""
    author: str = ""
    category: str = ""
    tags: list[str] = field(default_factory=list)
    published_at: str = ""
    content_text: str = ""
    content_html: str = ""
    media: list[MediaItem] = field(default_factory=list)
    status: str = Status.PENDING
    http_status: int | None = None
    error: str = ""
    raw_path: str = ""
    content_hash: str = ""
    crawled_at: str = ""
    source: str = ""

    def __post_init__(self) -> None:
        if not self.resource_id:
            self.resource_id = md5_id(self.url)
        self.tags = list(self.tags)

    @property
    def media_count(self) -> int:
        return len(self.media)


@dataclass
class PageResult:
    """列表页解析结果。"""

    items: list[ListingItem] = field(default_factory=list)
    next_url: str = ""
    has_next: bool = False
    signature: str = ""

    def __len__(self) -> int:
        return len(self.items)


@dataclass
class DetailOutcome:
    """单条详情抓取的结果分类，用于统计与失败汇总。"""

    url: str
    kind: str          # ok / unchanged / invalid / failed / skipped / ban
    message: str = ""
    status_code: int | None = None
