"""本地归档：原始 HTML（gzip）+ 媒体文件（按分类分目录）。

为什么保留原始 HTML：
    站点改版 / 页面下线后，解析规则可以重跑，原始证据还在。
归档路径即「本地分类归档」：
    data/raw/<分类>/<resource_id>.html.gz
    data/media/<分类>/<resource_id>/<短哈希>.<ext>
"""

from __future__ import annotations

import gzip
import mimetypes
import os
import re
from pathlib import Path

from .cleaner import short_hash, url_ext
from .exceptions import FetchError
from .logger import get_logger, now_iso
from .models import MediaItem, Resource

_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_CTYPE_EXT = {
    "image/jpeg": "jpg", "image/png": "png", "image/gif": "gif", "image/webp": "webp",
    "image/svg+xml": "svg", "application/pdf": "pdf", "application/zip": "zip",
    "application/x-rar-compressed": "rar", "application/x-7z-compressed": "7z",
    "video/mp4": "mp4", "video/webm": "webm", "audio/mpeg": "mp3",
    "application/msword": "doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.ms-excel": "xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.ms-powerpoint": "ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
}


def safe_segment(name: str, fallback: str = "uncategorized", limit: int = 60) -> str:
    cleaned = _ILLEGAL.sub("_", (name or "").strip()).strip(". ")
    cleaned = re.sub(r"\s+", "_", cleaned)
    return (cleaned[:limit] or fallback)


class Archiver:
    def __init__(self, cfg, client=None):
        self.cfg = cfg
        self.client = client
        self.log = get_logger("archive")
        self.raw_dir = cfg.path(cfg.get("storage.raw_dir", "data/raw"))
        self.media_dir = cfg.path(cfg.get("storage.media_dir", "data/media"))
        self.download_media = bool(cfg.get("storage.download_media", True))
        self.download_kinds = set(cfg.get("storage.download_kinds", ["image", "file"]) or [])
        self.max_media_bytes = int(cfg.get("storage.max_media_bytes", 10 * 1024 * 1024))
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.bytes_saved = 0
        self.files_saved = 0

    # ------------------------------------------------------------ 原始 HTML
    def save_raw(self, category: str, resource_id: str, html: str, url: str = "") -> str:
        if not html:
            return ""
        folder = self.raw_dir / safe_segment(category)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{resource_id}.html.gz"
        tmp = path.with_suffix(".gz.tmp")
        try:
            with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=6) as fh:
                fh.write(f"<!-- url: {url} -->\n")
                fh.write(f"<!-- archived_at: {now_iso()} -->\n")
                fh.write(html)
            os.replace(tmp, path)
        except OSError as exc:
            self.log.warning("原始页面归档失败（%s）：%s", resource_id, exc)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:  # pragma: no cover
                pass
            return ""
        self.files_saved += 1
        self.bytes_saved += path.stat().st_size
        return self._relative(path)

    def read_raw(self, category: str, resource_id: str) -> str:
        path = self.raw_dir / safe_segment(category) / f"{resource_id}.html.gz"
        if not path.exists():
            return ""
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return fh.read()

    # ------------------------------------------------------------ 媒体
    def archive_media(self, res: Resource) -> int:
        """下载资源里的图片/附件；失败只记日志，不影响入库。"""
        if not self.download_media or not self.client or not res.media:
            return 0

        folder = self.media_dir / safe_segment(res.category) / res.resource_id
        count = 0
        for item in res.media:
            if item.kind not in self.download_kinds:
                continue
            try:
                if self._already_saved(item, folder):
                    count += 1
                    continue
                data, ctype = self.client.download(item.url, self.max_media_bytes, referer=res.url)
                if not data:
                    continue
                folder.mkdir(parents=True, exist_ok=True)
                ext = url_ext(item.url) or _CTYPE_EXT.get(ctype, "") or \
                    (mimetypes.guess_extension(ctype) or "").lstrip(".") or "bin"
                filename = f"{short_hash(item.url)}.{ext[:8]}"
                path = folder / filename
                tmp = path.with_suffix(path.suffix + ".part")
                tmp.write_bytes(data)
                os.replace(tmp, path)

                item.local_path = self._relative(path)
                item.size = len(data)
                item.content_type = ctype
                self.bytes_saved += len(data)
                self.files_saved += 1
                count += 1
            except FetchError as exc:
                self.log.warning("媒体下载失败（跳过）：%s", exc)
            except OSError as exc:
                self.log.warning("媒体写入失败（跳过）：%s", exc)
        return count

    def _already_saved(self, item: MediaItem, folder: Path) -> bool:
        if item.local_path:
            path = self.cfg.path(item.local_path)
            if path.exists() and path.stat().st_size > 0:
                return True
        # 同一 URL 的旧文件（文件名前缀是固定短哈希）
        for candidate in folder.glob(f"{short_hash(item.url)}.*"):
            if candidate.is_file() and candidate.stat().st_size > 0:
                item.local_path = self._relative(candidate)
                item.size = candidate.stat().st_size
                return True
        return False

    # ------------------------------------------------------------ 工具
    def _relative(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.cfg.root.resolve()).as_posix()
        except ValueError:  # 目录不在工程内
            return str(path)

    def summary(self) -> str:
        return f"归档文件 {self.files_saved} 个 / {self.bytes_saved / 1024:.1f} KB"
