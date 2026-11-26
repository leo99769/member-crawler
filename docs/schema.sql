-- ============================================================================
-- member-crawler 数据库表结构（SQLite）
-- 该文件由 crawler/storage.py 的 SCHEMA 常量生成，改结构请改代码后重新生成：
--   python -m crawler db schema > docs/schema.sql
-- ============================================================================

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
