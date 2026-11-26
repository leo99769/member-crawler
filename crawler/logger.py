"""日志系统。

三个通道，满足「日志可追溯」：
    1. 控制台          人看进度
    2. 轮转日志        logs/crawler.log，长期留档
    3. 单次运行日志    logs/run-<run_id>.log，一次任务一份
    4. JSONL 事件流    logs/events-<run_id>.jsonl，机器可读，便于事后复盘
"""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

LOGGER_NAME = "crawler"
_FORMAT = "%(asctime)s | %(levelname)-7s | %(name)-22s | %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"

_SECRET_PATTERN = re.compile(
    r"(password|passwd|pwd|cookie|token|sessionid|authorization)([\"']?\s*[:=]\s*[\"']?)([^&\"'\s,;]+)",
    re.I,
)


def mask_secret(text: str) -> str:
    """日志里永不出现明文口令 / Cookie。"""
    if not text:
        return text
    return _SECRET_PATTERN.sub(lambda m: f"{m.group(1)}{m.group(2)}***", str(text))


def get_logger(name: str = "") -> logging.Logger:
    return logging.getLogger(f"{LOGGER_NAME}.{name}" if name else LOGGER_NAME)


def setup_logging(log_dir: str | Path, *, level: str = "INFO", filename: str = "crawler.log",
                  max_bytes: int = 5 * 1024 * 1024, backup_count: int = 5,
                  console: bool = True, run_id: str = "", verbose: bool = False) -> logging.Logger:
    """初始化日志，可重复调用（会先清掉旧 handler，方便测试与 demo）。"""
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger(LOGGER_NAME)
    root.setLevel(logging.DEBUG)
    root.propagate = False
    for handler in list(root.handlers):
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:  # pragma: no cover - 关闭失败不影响业务
            pass

    formatter = logging.Formatter(_FORMAT, _DATEFMT)
    level_value = getattr(logging, str(level).upper(), logging.INFO)

    rotating = RotatingFileHandler(log_dir / filename, maxBytes=max_bytes,
                                   backupCount=backup_count, encoding="utf-8")
    rotating.setLevel(logging.DEBUG)
    rotating.setFormatter(formatter)
    root.addHandler(rotating)

    if run_id:
        run_handler = logging.FileHandler(log_dir / f"run-{run_id}.log", encoding="utf-8")
        run_handler.setLevel(logging.DEBUG)
        run_handler.setFormatter(formatter)
        root.addHandler(run_handler)

    if console:
        stream = logging.StreamHandler(sys.stdout)
        stream.setLevel(logging.DEBUG if verbose else level_value)
        stream.setFormatter(formatter)
        root.addHandler(stream)

    # 第三方库降噪
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("requests").setLevel(logging.WARNING)
    return root


class EventLog:
    """JSONL 事件流：一行一个事件，方便 grep / 导表 / 复盘。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def write(self, event: str, **fields: Any) -> None:
        record = {"ts": datetime.now().astimezone().isoformat(timespec="seconds"), "event": event}
        record.update(fields)
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def today_stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")
