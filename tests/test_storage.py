"""存储层单元测试：唯一索引、状态流转、软删除、批量/单条写入。"""

from __future__ import annotations

from crawler.models import ListingItem, MediaItem, Resource, Status
from crawler.storage import Storage


def _storage(tmp_path) -> Storage:
    return Storage(tmp_path / "test.db")


def test_upsert_listings_is_idempotent(tmp_path):
    storage = _storage(tmp_path)
    items = [ListingItem(url="https://x.com/a", title="A"),
             ListingItem(url="https://x.com/b", title="B")]

    new, existing = storage.upsert_listings(items)
    assert (new, existing) == (2, 0)
    assert storage.stats()["by_status"][Status.PENDING] == 2

    new, existing = storage.upsert_listings(items)
    assert (new, existing) == (0, 2)
    assert storage.stats()["total"] == 2
    storage.close()


def test_detail_upsert_status_and_hash(tmp_path):
    storage = _storage(tmp_path)
    storage.upsert_listings([ListingItem(url="https://x.com/a", title="A")])

    resource = Resource(
        url="https://x.com/a", title="标题", status=Status.DONE,
        content_text="正文" * 50, content_hash="hash-1",
        media=[MediaItem(kind="image", url="https://x.com/1.jpg")])

    assert storage.upsert_detail(resource) == "updated"   # 列表页已建占位，这里升级
    assert storage.is_done("https://x.com/a")
    assert storage.stats()["by_status"][Status.DONE] == 1
    assert storage.stats()["media_linked"] == 1

    assert storage.upsert_detail(resource) == "unchanged"

    resource.content_hash = "hash-2"
    resource.title = "新标题"
    assert storage.upsert_detail(resource) == "updated"
    row = storage.get("https://x.com/a")
    assert row["title"] == "新标题"
    assert row["crawl_count"] >= 2
    storage.close()


def test_mark_invalid_and_soft_delete(tmp_path):
    storage = _storage(tmp_path)
    storage.upsert_listings([ListingItem(url="https://x.com/a"), ListingItem(url="https://x.com/b")])

    storage.mark_invalid("https://x.com/b", 404)
    assert storage.stats()["by_status"][Status.INVALID] == 1

    assert storage.soft_delete("https://x.com/a") is True
    assert storage.stats()["deleted"] == 1
    assert storage.stats()["total"] == 1

    assert storage.restore("https://x.com/a") is True
    assert storage.stats()["deleted"] == 0
    assert storage.stats()["total"] == 2
    storage.close()


def test_pending_items_and_export(tmp_path):
    storage = _storage(tmp_path)
    storage.upsert_listings([
        ListingItem(url="https://x.com/a", title="A", category="技术"),
        ListingItem(url="https://x.com/b", title="B", category="技术"),
    ])
    pending = storage.pending_items(10)
    assert len(pending) == 2

    csv_path = tmp_path / "export.csv"
    assert storage.export(csv_path) == 2
    assert csv_path.exists()
    text = csv_path.read_text(encoding="utf-8-sig")
    assert "https://x.com/a" in text

    jsonl_path = tmp_path / "export.jsonl"
    assert storage.export(jsonl_path, fmt="jsonl", include_html=True) == 2
    assert len(jsonl_path.read_text(encoding="utf-8").strip().splitlines()) == 2
    storage.close()


def test_done_urls(tmp_path):
    storage = _storage(tmp_path)
    storage.upsert_listings([ListingItem(url="https://x.com/a"), ListingItem(url="https://x.com/b")])
    storage.upsert_detail(Resource(url="https://x.com/a", title="A", status=Status.DONE,
                                   content_text="x" * 20, content_hash="h"))
    assert storage.done_urls(["https://x.com/a", "https://x.com/b"]) == {"https://x.com/a"}
    storage.close()
