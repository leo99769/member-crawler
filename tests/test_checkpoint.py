"""断点状态与限流器单元测试。"""

from __future__ import annotations

import time

from crawler.checkpoint import Checkpoint
from crawler.models import ListingItem
from crawler.ratelimit import Pacer, TokenBucket


def test_checkpoint_roundtrip(tmp_path):
    path = tmp_path / "checkpoint.json"
    cp = Checkpoint(path, "run-1", "full", "*")
    cp.mark_page("tech", 1, items=6, new_items=6)
    cp.mark_page("tech", 2, items=6, new_items=4)
    cp.add_pending([ListingItem(url="https://x.com/a"),
                    ListingItem(url="https://x.com/a"),   # 重复应被忽略
                    ListingItem(url="https://x.com/b")])
    assert cp.is_page_done("tech", 1)
    assert len(cp.pending) == 2

    loaded = Checkpoint.load(path, "full", "*")
    assert loaded is not None
    assert loaded.is_page_done("tech", 2)
    assert len(loaded.pending) == 2

    loaded.remove_pending(["https://x.com/a"])
    assert [p["url"] for p in loaded.pending] == ["https://x.com/b"]


def test_checkpoint_mode_mismatch_and_finish(tmp_path):
    path = tmp_path / "checkpoint.json"
    cp = Checkpoint(path, "run-1", "full", "*")
    cp.mark_page("tech", 1, 1, 1)

    assert Checkpoint.load(path, "incremental", "*") is None
    assert Checkpoint.load(path, "full", "design") is None

    cp.finish()
    assert Checkpoint.load(path, "full", "*") is None


def test_token_bucket_rate():
    fake = {"now": 0.0}

    def clock() -> float:
        return fake["now"]

    def sleep(seconds: float) -> None:
        fake["now"] += seconds

    bucket = TokenBucket(rate_per_second=1.0, burst=1, clock=clock, sleeper=sleep)
    bucket.acquire()
    assert fake["now"] == 0.0
    bucket.acquire()
    assert fake["now"] >= 0.99


def test_pacer_cooldown_blocks():
    pacer = Pacer(requests_per_minute=6000, burst=20, delay_min=0.0, delay_max=0.0, jitter=False)
    pacer.cooldown(0.2, "测试")
    started = time.monotonic()
    pacer.wait()
    assert time.monotonic() - started >= 0.18
