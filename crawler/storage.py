"""SQLite 存储层。

要点：
    * ``url`` 与 ``resource_id`` 双唯一索引 —— 列表页重复抓取也不会产生脏数据
    * 列表页先写「待补爬」占位（批量），详情页成功后再升级为「已爬」（单条 upsert）
    * 软删除：只置 ``deleted_at``，数据仍在，可 restore
    * 所有写操作串行化（一条连接 + 线程锁），避免并发下 database is locked
"""

from __future__ import annotations

import csv
import json
import sqlite3
import threading
from pathlib import Path
from typing import Iterable, Sequence

from .cleaner import canonical_url, md5_id
from .logger import get_logger, now_iso
from .models import ListingItem, MediaItem, Resource, Status

SCHEMA = """
CREATE TABLE IF NOT EXISTS resources (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    resource_id   TEXT    NOT NULL,
    url           TEXT    NOT NULL,
    title         TEXT    NOT NULL DEFAULT '',
    summary       TEXT    NOT NULL DEFAULT '',
    author        TEXT    NOT NULL DEFAULT '',
    category      TEXT    NOT NULL DEFAULT '',
    tags          TEXT    NOT NULL DEFAULT '[]',
    published_at  TEXT    NOT NULL DEFAULT '',
    content_text  TEXT    NOT NULL DEFAULT '',
    content_html  TEXT    NOT NULL DEFAULT '',
    media_count   INTEGER NOT NULL DEFAULT 0,
    status        TEXT    NOT NULL DEFAULT '待补爬',
    http_status   INTEGER,
    error         TEXT    NOT NULL DEFAULT '',
    raw_path      TEXT    NOT NULL DEFAULT '',
    content_hash  TEXT    NOT NULL DEFAULT '',
    source        TEXT    NOT NULL DEFAULT '',
    crawl_count   INTEGER NOT NULL DEFAULT 0,
    first_seen_at TEXT    NOT NULL,
    last_seen_at  TEXT    NOT NULL,
    crawled_at    TEXT    NOT NULL DEFAULT '',
    updated_at    TEXT    NOT NULL,
    deleted_at    TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_resources_url ON resources(url);
CREATE UNIQUE INDEX IF NOT EXISTS ux_resources_rid ON resources(resource_id);
CREATE INDEX IF NOT EXISTS ix_resources_category ON resources(category);
CREATE INDEX IF NOT EXISTS ix_resources_status ON resources(status);
CREATE INDEX IF NOT EXISTS ix_resources_published ON resources(published_at);
CREATE INDEX IF NOT EXISTS ix_resources_deleted ON resources(deleted_at);

CREATE TABLE IF NOT EXISTS media (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    resource_id TEXT    NOT NULL,
    kind        TEXT    NOT NULL,
    url         TEXT    NOT NULL,
    local_path  TEXT    NOT NULL DEFAULT '',
    size        INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT    NOT NULL,
    UNIQUE(resource_id, url)
);
CREATE INDEX IF NOT EXISTS ix_media_resource ON media(resource_id);

CREATE TABLE IF NOT EXISTS crawl_runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        TEXT    NOT NULL UNIQUE,
    mode          TEXT    NOT NULL,
    target        TEXT    NOT NULL DEFAULT '',
    started_at    TEXT    NOT NULL,
    finished_at   TEXT    NOT NULL DEFAULT '',
    pages_ok      INTEGER NOT NULL DEFAULT 0,
    pages_failed  INTEGER NOT NULL DEFAULT 0,
    items_seen    INTEGER NOT NULL DEFAULT 0,
    items_new     INTEGER NOT NULL DEFAULT 0,
    items_updated INTEGER NOT NULL DEFAULT 0,
    details_ok    INTEGER NOT NULL DEFAULT 0,
    details_failed INTEGER NOT NULL DEFAULT 0,
    status        TEXT    NOT NULL DEFAULT 'running',
    note          TEXT    NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS failures (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT    NOT NULL,
    url         TEXT    NOT NULL,
    stage       TEXT    NOT NULL,
    error       TEXT    NOT NULL DEFAULT '',
    status_code INTEGER,
    retries     INTEGER NOT NULL DEFAULT 0,
    resolved    INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_failures_run ON failures(run_id);
CREATE INDEX IF NOT EXISTS ix_failures_url ON failures(url);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class Storage:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.log = get_logger("storage")
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self.init_schema()

    # ============================================================ 建表
    def init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()
        self.log.info("数据库就绪：%s", self.db_path)

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def get_meta(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    # ============================================================ 写入：列表页
    def upsert_listings(self, items: Sequence[ListingItem], source: str = "") -> tuple[int, int]:
        """批量写入列表页占位记录，返回 ``(新增, 已存在)``。"""
        if not items:
            return 0, 0
        now = now_iso()
        urls = [it.url for it in items]
        existing = self._existing_urls(urls)

        rows = []
        for item in items:
            rows.append((
                md5_id(item.url), item.url, item.title[:300], item.summary[:500], "",
                item.category, "[]", item.published_at, Status.PENDING,
                source, now, now, now,
            ))
        sql = (
            "INSERT INTO resources (resource_id, url, title, summary, author, category, tags,"
            " published_at, status, source, first_seen_at, last_seen_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(url) DO UPDATE SET"
            "   last_seen_at = excluded.last_seen_at,"
            "   summary = CASE WHEN resources.summary = '' THEN excluded.summary ELSE resources.summary END,"
            "   category = CASE WHEN resources.category = '' THEN excluded.category ELSE resources.category END,"
            "   published_at = CASE WHEN resources.published_at = '' THEN excluded.published_at ELSE resources.published_at END"
        )
        with self._lock, self._conn:
            self._conn.executemany(sql, rows)

        new_count = sum(1 for u in urls if u not in existing)
        return new_count, len(urls) - new_count

    def _existing_urls(self, urls: Sequence[str]) -> set[str]:
        found: set[str] = set()
        with self._lock:
            for chunk in _chunks(list(urls), 400):
                placeholders = ",".join("?" * len(chunk))
                rows = self._conn.execute(
                    f"SELECT url FROM resources WHERE url IN ({placeholders})", chunk).fetchall()
                found.update(r["url"] for r in rows)
        return found

    # ============================================================ 写入：详情
    def upsert_detail(self, res: Resource) -> str:
        """写入详情，返回 ``inserted`` / ``updated`` / ``unchanged``。"""
        now = now_iso()
        with self._lock:
            row = self._conn.execute(
                "SELECT id, content_hash, status, crawl_count FROM resources WHERE url=?",
                (res.url,)).fetchone()

            if row is None:
                with self._conn:
                    self._conn.execute(
                        "INSERT INTO resources (resource_id, url, title, summary, author, category,"
                        " tags, published_at, content_text, content_html, media_count, status,"
                        " http_status, error, raw_path, content_hash, source, crawl_count,"
                        " first_seen_at, last_seen_at, crawled_at, updated_at)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?)",
                        (res.resource_id, res.url, res.title[:300], res.summary[:500], res.author[:100],
                         res.category, json.dumps(res.tags, ensure_ascii=False), res.published_at,
                         res.content_text, res.content_html, res.media_count, res.status,
                         res.http_status, res.error[:500], res.raw_path, res.content_hash,
                         res.source, now, now, now, now))
                self._replace_media(res)
                return "inserted"

            unchanged = (row["status"] == Status.DONE and row["content_hash"]
                         and row["content_hash"] == res.content_hash)
            with self._conn:
                self._conn.execute(
                    "UPDATE resources SET title=?, summary=?, author=?, category=?, tags=?,"
                    " published_at=?, content_text=?, content_html=?, media_count=?, status=?,"
                    " http_status=?, error=?, raw_path=?, content_hash=?,"
                    " crawl_count=crawl_count+1, last_seen_at=?, crawled_at=?, updated_at=?,"
                    " deleted_at=NULL"
                    " WHERE url=?",
                    (res.title[:300], res.summary[:500], res.author[:100], res.category,
                     json.dumps(res.tags, ensure_ascii=False), res.published_at,
                     res.content_text, res.content_html, res.media_count, res.status,
                     res.http_status, res.error[:500], res.raw_path, res.content_hash,
                     now, now, now, res.url))
            self._replace_media(res)
            return "unchanged" if unchanged else "updated"

    def _replace_media(self, res: Resource) -> None:
        """媒体表按 (resource_id,url) 幂等写入，保留已下载的 local_path。"""
        now = now_iso()
        with self._conn:
            self._conn.execute("DELETE FROM media WHERE resource_id=?", (res.resource_id,))
            if res.media:
                self._conn.executemany(
                    "INSERT OR IGNORE INTO media (resource_id, kind, url, local_path, size, created_at)"
                    " VALUES (?,?,?,?,?,?)",
                    [(res.resource_id, m.kind, m.url, m.local_path, m.size, now) for m in res.media])

    def update_media_local(self, resource_id: str, url: str, local_path: str, size: int,
                           content_type: str = "") -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE media SET local_path=?, size=? WHERE resource_id=? AND url=?",
                (local_path, size, resource_id, url))

    # ============================================================ 状态流转
    def mark_status(self, url: str, status: str, error: str = "",
                    http_status: int | None = None) -> None:
        now = now_iso()
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE resources SET status=?, error=?, http_status=COALESCE(?, http_status),"
                " updated_at=?, last_seen_at=? WHERE url=?",
                (status, error[:500], http_status, now, now, url))

    def mark_invalid(self, url: str, http_status: int | None = None, error: str = "页面不存在") -> None:
        self.mark_status(url, Status.INVALID, error, http_status)

    def mark_pending(self, url: str, error: str = "", http_status: int | None = None) -> None:
        self.mark_status(url, Status.PENDING, error, http_status)

    def mark_skipped(self, url: str, reason: str = "robots 禁止") -> None:
        self.mark_status(url, Status.SKIPPED, reason)

    # ============================================================ 查询
    def is_done(self, url: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT status, deleted_at FROM resources WHERE url=?", (url,)).fetchone()
        return bool(row and row["status"] == Status.DONE and not row["deleted_at"])

    def done_urls(self, urls: Sequence[str]) -> set[str]:
        """返回「无需再抓」的 URL：已爬、已确认失效、robots 跳过。

        注意：待补爬不在其中，所以失败条目下次仍会被重试。
        """
        if not urls:
            return set()
        terminal = (Status.DONE, Status.INVALID, Status.SKIPPED)
        found: set[str] = set()
        with self._lock:
            for chunk in _chunks(list(urls), 400):
                placeholders = ",".join("?" * len(chunk))
                rows = self._conn.execute(
                    f"SELECT url FROM resources WHERE deleted_at IS NULL"
                    f" AND status IN (?,?,?) AND url IN ({placeholders})",
                    [*terminal, *chunk]).fetchall()
                found.update(r["url"] for r in rows)
        return found

    def get(self, identifier: str) -> sqlite3.Row | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM resources WHERE url=? OR resource_id=?",
                (identifier, identifier)).fetchone()
        return row

    def pending_items(self, limit: int = 500) -> list[ListingItem]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT url, title, summary, category, published_at FROM resources"
                " WHERE status=? AND deleted_at IS NULL ORDER BY id LIMIT ?",
                (Status.PENDING, limit)).fetchall()
        return [ListingItem(url=r["url"], title=r["title"], summary=r["summary"],
                            category=r["category"], published_at=r["published_at"]) for r in rows]

    def failures(self, run_id: str = "", limit: int = 200) -> list[sqlite3.Row]:
        sql = "SELECT * FROM failures"
        params: list = []
        if run_id:
            sql += " WHERE run_id=?"
            params.append(run_id)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    # ============================================================ 软删除
    def soft_delete(self, identifier: str, reason: str = "manual") -> bool:
        now = now_iso()
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE resources SET deleted_at=?, status=?, error=? "
                "WHERE (url=? OR resource_id=?) AND deleted_at IS NULL",
                (now, Status.INVALID, reason, identifier, identifier))
        return cur.rowcount > 0

    def soft_delete_by_status(self, status: str, reason: str = "bulk") -> int:
        now = now_iso()
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE resources SET deleted_at=?, error=? "
                "WHERE status=? AND deleted_at IS NULL", (now, reason, status))
        return cur.rowcount

    def restore(self, identifier: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE resources SET deleted_at=NULL WHERE url=? OR resource_id=?",
                (identifier, identifier))
        return cur.rowcount > 0

    # ============================================================ 任务记录
    def start_run(self, run_id: str, mode: str, target: str = "") -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO crawl_runs (run_id, mode, target, started_at, status)"
                " VALUES (?,?,?,?, 'running')", (run_id, mode, target, now_iso()))

    def finish_run(self, run_id: str, stats: dict, status: str = "done", note: str = "") -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE crawl_runs SET finished_at=?, pages_ok=?, pages_failed=?, items_seen=?,"
                " items_new=?, items_updated=?, details_ok=?, details_failed=?, status=?, note=?"
                " WHERE run_id=?",
                (now_iso(), stats.get("pages_ok", 0), stats.get("pages_failed", 0),
                 stats.get("items_seen", 0), stats.get("items_new", 0),
                 stats.get("items_updated", 0), stats.get("details_ok", 0),
                 stats.get("details_failed", 0), status, note[:1000], run_id))

    def log_failure(self, run_id: str, url: str, stage: str, error: str,
                    status_code: int | None = None, retries: int = 0) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO failures (run_id, url, stage, error, status_code, retries, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (run_id, url, stage, error[:1000], status_code, retries, now_iso()))

    # ============================================================ 统计
    def stats(self) -> dict:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS c FROM resources WHERE deleted_at IS NULL"
                " GROUP BY status").fetchall()
            by_status = {r["status"]: r["c"] for r in rows}
            total = sum(by_status.values())
            deleted = self._conn.execute(
                "SELECT COUNT(*) AS c FROM resources WHERE deleted_at IS NOT NULL").fetchone()["c"]
            media_files = self._conn.execute(
                "SELECT COUNT(*) AS c, COALESCE(SUM(size),0) AS s FROM media").fetchone()
            downloaded = self._conn.execute(
                "SELECT COUNT(*) AS c FROM media WHERE local_path <> ''").fetchone()["c"]
            open_failures = self._conn.execute(
                "SELECT COUNT(*) AS c FROM failures WHERE resolved=0").fetchone()["c"]
        return {
            "total": total,
            "by_status": by_status,
            "deleted": deleted,
            "media_linked": media_files["c"],
            "media_downloaded": downloaded,
            "media_bytes": media_files["s"],
            "open_failures": open_failures,
        }

    def per_category(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT category, status, COUNT(*) AS c FROM resources"
                " WHERE deleted_at IS NULL GROUP BY category, status ORDER BY category").fetchall()
        bucket: dict[str, dict] = {}
        for row in rows:
            bucket.setdefault(row["category"] or "(未分类)", {})[row["status"]] = row["c"]
        return [{"category": k, **v, "total": sum(v.values())} for k, v in bucket.items()]

    # ============================================================ 导出
    def export(self, path: str | Path, fmt: str = "csv", include_html: bool = False) -> int:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        columns = ["resource_id", "url", "title", "summary", "author", "category", "tags",
                   "published_at", "status", "media_count", "crawled_at", "updated_at"]
        if include_html:
            columns += ["content_text", "content_html"]
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {', '.join(columns)} FROM resources WHERE deleted_at IS NULL"
                " ORDER BY category, id").fetchall()

        if fmt == "jsonl":
            with path.open("w", encoding="utf-8") as fh:
                for row in rows:
                    data = dict(row)
                    data["tags"] = json.loads(data.get("tags") or "[]")
                    fh.write(json.dumps(data, ensure_ascii=False) + "\n")
        else:
            with path.open("w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(columns)
                for row in rows:
                    writer.writerow([row[c] for c in columns])
        return len(rows)

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:  # pragma: no cover
                pass


def _chunks(seq: list, size: int):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]
