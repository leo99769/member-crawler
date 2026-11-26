"""清洗层单元测试。"""

from __future__ import annotations

from datetime import datetime

from crawler.cleaner import (canonical_url, clean_text, human_size, md5_id,
                            parse_datetime, truncate, url_ext)


def test_canonical_url_strips_tracking_and_normalizes():
    raw = "HTTP://Example.COM:80/a//b/?utm_source=x&id=7&spm=abc&utm_medium=y#top"
    assert canonical_url(raw) == "http://example.com/a/b?id=7"


def test_canonical_url_keeps_business_params_and_sorts():
    assert canonical_url("https://x.com/p?b=2&a=1") == "https://x.com/p?a=1&b=2"


def test_canonical_url_keeps_root_slash():
    assert canonical_url("https://x.com") == "https://x.com/"


def test_md5_is_stable_and_32_hex():
    value = md5_id("https://x.com/a")
    assert value == md5_id("https://x.com/a")
    assert len(value) == 32 and all(c in "0123456789abcdef" for c in value)


def test_clean_text_collapses_blank_and_duplicate_lines():
    raw = "第一行\n\n\n第一行\n  第二行  \n\u00a0\n第三行"
    assert clean_text(raw) == "第一行\n第二行\n第三行"


def test_truncate_adds_ellipsis():
    assert truncate("abcdef", 3) == "abc…"
    assert truncate("ab", 10) == "ab"


def test_parse_datetime_iso_and_chinese():
    assert parse_datetime("2025-03-04T10:20:30") == "2025-03-04T10:20:30"
    assert parse_datetime("2025年3月4日 10:20") == "2025-03-04T10:20:00"
    assert parse_datetime("2025/3/4") == "2025-03-04T00:00:00"
    assert parse_datetime("发布时间：2025-03-04") == "2025-03-04T00:00:00"


def test_parse_datetime_relative():
    now = datetime(2025, 3, 10, 12, 0, 0)
    assert parse_datetime("3天前", now=now) == "2025-03-07T12:00:00"
    assert parse_datetime("2小时前", now=now) == "2025-03-10T10:00:00"
    assert parse_datetime("昨天 08:30", now=now) == "2025-03-09T08:30:00"


def test_parse_datetime_invalid_returns_empty():
    assert parse_datetime("不是时间") == ""
    assert parse_datetime("") == ""


def test_url_ext_and_human_size():
    assert url_ext("https://x.com/a/b.PDF?x=1") == "pdf"
    assert url_ext("https://x.com/a/b") == ""
    assert human_size(2048) == "2.0 KB"
