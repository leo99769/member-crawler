"""限流：令牌桶 + 固定/随机间隔 + 封禁后的冷却闸门。

三种机制叠加，保证「不会因为跑得太快被封」：
    1. 令牌桶   控制每分钟总请求数（跨线程共享）
    2. 随机间隔 模拟人类浏览节奏，避免固定间隔的特征
    3. 冷却闸门 一旦命中风控，全局暂停一段时间，而不是继续硬撞
"""

from __future__ import annotations

import random
import threading
import time
from typing import Callable

from .logger import get_logger


class TokenBucket:
    """线程安全的令牌桶。"""

    def __init__(self, rate_per_second: float, burst: int = 1,
                 clock: Callable[[], float] = time.monotonic,
                 sleeper: Callable[[float], None] = time.sleep):
        if rate_per_second <= 0:
            raise ValueError("rate_per_second 必须大于 0")
        self.rate = float(rate_per_second)
        self.burst = max(1, int(burst))
        self._tokens = float(self.burst)
        self._last = clock()
        self._lock = threading.Lock()
        self._clock = clock
        self._sleep = sleeper

    def acquire(self, tokens: float = 1.0) -> None:
        """取不到令牌就等，直到能取到为止。"""
        while True:
            with self._lock:
                now = self._clock()
                elapsed = max(0.0, now - self._last)
                self._last = now
                self._tokens = min(self.burst, self._tokens + elapsed * self.rate)
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return
                deficit = tokens - self._tokens
                wait = deficit / self.rate
            # 睡在锁外，避免阻塞其他线程补充令牌
            self._sleep(min(wait, 1.0))


class Pacer:
    """请求节拍器：所有网络请求都要先过这里。"""

    def __init__(self, requests_per_minute: int, burst: int, delay_min: float,
                 delay_max: float, jitter: bool = True,
                 logger=None):
        self.log = logger or get_logger("pacer")
        self._bucket = TokenBucket(requests_per_minute / 60.0, max(1, burst))
        self.delay_min = max(0.0, float(delay_min))
        self.delay_max = max(self.delay_min, float(delay_max))
        self.jitter = jitter
        self._cooldown_until = 0.0
        self._cooldown_reason = ""
        self._lock = threading.Lock()
        self.waited_total = 0.0
        self.cooldown_count = 0

    # ------------------------------------------------------------ 对外
    def wait(self) -> float:
        """在发起请求前调用；返回本次实际等待秒数。"""
        started = time.monotonic()
        self._cooldown_gate()
        self._bucket.acquire()

        delay = random.uniform(self.delay_min, self.delay_max) if self.jitter \
            else (self.delay_min + self.delay_max) / 2
        # 取整到 10ms，减少无意义的高精度 sleep
        delay = round(delay, 2)
        if delay > 0:
            time.sleep(delay)

        elapsed = time.monotonic() - started
        self.waited_total += elapsed
        return elapsed

    def cooldown(self, seconds: float, reason: str = "") -> None:
        """触发全局冷静期；多个线程只会延长，不会互相缩短。"""
        if seconds <= 0:
            return
        with self._lock:
            until = time.monotonic() + seconds
            if until > self._cooldown_until:
                self._cooldown_until = until
                self._cooldown_reason = reason
                self.cooldown_count += 1
                self.log.warning("触发冷却：%.0f 秒内暂停所有请求（原因：%s）", seconds, reason or "风控")

    def set_delay_floor(self, seconds: float) -> None:
        """robots.txt 的 Crawl-delay 可以抬高最小间隔。"""
        if seconds and seconds > self.delay_min:
            self.log.info("按 robots.txt Crawl-delay 调整最小间隔：%.2fs", seconds)
            self.delay_min = float(seconds)
            self.delay_max = max(self.delay_max, self.delay_min)

    # ------------------------------------------------------------ 内部
    def _cooldown_gate(self) -> None:
        while True:
            with self._lock:
                remaining = self._cooldown_until - time.monotonic()
                reason = self._cooldown_reason
            if remaining <= 0:
                return
            time.sleep(min(remaining, 1.0))
            if remaining > 3:
                self.log.debug("冷却中，剩余 %.0fs（%s）", remaining, reason)

    @property
    def in_cooldown(self) -> bool:
        return time.monotonic() < self._cooldown_until
