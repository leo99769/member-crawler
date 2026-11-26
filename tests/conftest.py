"""pytest 公共夹具。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from crawler.app import CrawlerApp  # noqa: E402
from demo.mock_site import DemoServer  # noqa: E402

CONFIG = ROOT / "config" / "config.yaml"
SELECTORS = ROOT / "config" / "selectors.yaml"


@pytest.fixture
def demo_server():
    server = DemoServer()
    server.start()
    yield server
    server.stop()


@pytest.fixture
def app_factory(tmp_path, demo_server, monkeypatch):
    """构造一个指向演示站点、数据落在临时目录的 CrawlerApp。"""
    monkeypatch.setenv("CRAWLER_USERNAME", "demo")
    monkeypatch.setenv("CRAWLER_PASSWORD", "demo1234")
    created: list[CrawlerApp] = []

    def _make(**overrides) -> CrawlerApp:
        data_dir = tmp_path / "data"
        config = {
            "site": {"base_url": demo_server.base_url, "verify_ssl": False},
            "auth": {
                "mode": "form",
                "cookie_file": str(data_dir / "state" / "cookies.json"),
                "credentials_file": "",
            },
            "http": {
                "delay_min": 0.0,
                "delay_max": 0.0,
                "jitter": False,
                "concurrency": 4,
                "max_retries": 2,
                "rate_limit": {"requests_per_minute": 6000, "burst": 80},
                "ban": {"cooldown_seconds": 1, "max_consecutive": 5},
            },
            "crawl": {"max_pages": 6, "incremental_overlap_pages": 2},
            "storage": {
                "download_media": False,
                "db_path": str(data_dir / "crawler.db"),
                "raw_dir": str(data_dir / "raw"),
                "media_dir": str(data_dir / "media"),
                "state_dir": str(data_dir / "state"),
            },
            "logging": {"dir": str(tmp_path / "logs"), "level": "WARNING", "console": False},
        }
        for key, value in overrides.items():
            config.setdefault(key, {}).update(value)
        app = CrawlerApp(CONFIG, SELECTORS, config)
        created.append(app)
        return app

    yield _make

    for app in created:
        try:
            app.close()
        except Exception:
            pass
    os.environ.pop("CRAWLER_USERNAME", None)
