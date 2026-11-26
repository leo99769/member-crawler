"""断点续爬状态。

一个 JSON 文件记录：
    * 已完成的 (分类, 页码)
    * 待抓取的详情队列（列表页已发现但还没成功入库的）
    * 本次运行的统计快照
    * 是否已正常结束

写入用「临时文件 + os.replace」，进程被强杀也不会留下半个 JSON。
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Iterable

from .logger import get_logger, now_iso
from .models import ListingItem

VERSION = 1


class Checkpoint:
    def __init__(self, path: str | Path, run_id: str, mode: str, target: str = "*"):
        self.path = Path(path)
        self.log = get_logger("checkpoint")
        self._lock = threading.RLock()
        self.data: dict = {
            "version": VERSION,
            "run_id": run_id,
            "mode": mode,
            "target": target,
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "finished": False,
            "abort_reason": "",
            "done_pages": {},
            "pending_details": [],
            "stats": {},
        }

    # ------------------------------------------------------------ 生命周期
    @classmethod
    def load(cls, path: str | Path, mode: str, target: str) -> "Checkpoint | None":
        """尝试恢复；模式/目标不一致时返回 None，由调用方开新任务。"""
        path = Path(path)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            get_logger("checkpoint").warning("断点文件损坏，将重新开始：%s", exc)
            return None

        if data.get("version") != VERSION:
            return None
        if data.get("finished"):
            get_logger("checkpoint").info("上次任务已正常结束，本次按新任务处理")
            return None
        if data.get("mode") != mode or data.get("target") != target:
            get_logger("checkpoint").warning(
                "断点模式不匹配（文件 %s/%s，本次 %s/%s），将重新开始",
                data.get("mode"), data.get("target"), mode, target)
            return None

        obj = cls(path, data.get("run_id", ""), mode, target)
        obj.data = data
        obj.log.info("已加载断点：完成 %d 个分类页，待补详情 %d 条",
                     sum(len(v) for v in data.get("done_pages", {}).values()),
                     len(data.get("pending_details", [])))
        return obj

    def save(self) -> None:
        with self._lock:
            self.data["updated_at"] = now_iso()
            payload = json.dumps(self.data, ensure_ascii=False, indent=2)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, self.path)

    def finish(self, abort_reason: str = "") -> None:
        with self._lock:
            self.data["finished"] = not abort_reason
            self.data["abort_reason"] = abort_reason
        self.save()

    # ------------------------------------------------------------ 页码
    @property
    def done_pages(self) -> dict[str, list[int]]:
        return self.data.setdefault("done_pages", {})

    def is_page_done(self, category: str, page: int) -> bool:
        return page in self.done_pages.get(category, [])

    def mark_page(self, category: str, page: int, items: int, new_items: int) -> None:
        with self._lock:
            pages = self.done_pages.setdefault(category, [])
            if page not in pages:
                pages.append(page)
                pages.sort()
            self.data.setdefault("page_stats", {})[f"{category}:{page}"] = {
                "items": items, "new": new_items, "at": now_iso()}
        self.save()

    def completed_page_count(self) -> int:
        return sum(len(v) for v in self.done_pages.values())

    # ------------------------------------------------------------ 待补详情
    @property
    def pending(self) -> list[dict]:
        return self.data.setdefault("pending_details", [])

    def add_pending(self, items: Iterable[ListingItem]) -> None:
        with self._lock:
            known = {p.get("url") for p in self.pending}
            for item in items:
                if item.url in known:
                    continue
                self.pending.append({"url": item.url, "title": item.title,
                                     "category": item.category})
                known.add(item.url)
        # 立即落盘：列表页已解析但详情未抓时被中断，恢复后可以直接补详情
        self.save()

    def remove_pending(self, urls: Iterable[str]) -> None:
        with self._lock:
            drop = set(urls)
            if not drop:
                return
            self.data["pending_details"] = [p for p in self.pending if p.get("url") not in drop]

    def pending_items(self, category: str = "") -> list[ListingItem]:
        out = []
        for raw in self.pending:
            if category and raw.get("category") != category:
                continue
            out.append(ListingItem(url=raw.get("url", ""), title=raw.get("title", ""),
                                   category=raw.get("category", "")))
        return [item for item in out if item.url]

    # ------------------------------------------------------------ 统计
    def snapshot(self, stats: dict) -> None:
        self.data["stats"] = dict(stats)

    def summary(self) -> dict:
        return {
            "run_id": self.data.get("run_id"),
            "mode": self.data.get("mode"),
            "target": self.data.get("target"),
            "done_pages": self.completed_page_count(),
            "pending": len(self.pending),
            "finished": self.data.get("finished"),
        }
