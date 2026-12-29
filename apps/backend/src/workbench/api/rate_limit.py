"""Bounded in-memory sliding-window rate limiter with stale-bucket eviction and Retry-After."""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Callable
from time import monotonic

from workbench.errors import AppError


class SlidingWindowRateLimiter:
    """Per-key sliding-window rate limiter with bounded memory via stale-key eviction."""

    def __init__(
        self,
        *,
        window_seconds: int,
        max_requests: int,
        max_keys: int = 10_000,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._window_seconds = float(window_seconds)
        self._max_requests = max_requests
        self._max_keys = max(max_keys, 1)
        self._clock = clock
        self._buckets: dict[str, deque[float]] = {}
        self._last_sweep = clock()

    @property
    def tracked_keys(self) -> int:
        return len(self._buckets)

    def check(self, key: str) -> None:
        now = self._clock()
        cutoff = now - self._window_seconds

        if (now - self._last_sweep) >= self._window_seconds or len(self._buckets) >= self._max_keys:
            self._evict_stale(cutoff)
            self._last_sweep = now

        bucket = self._buckets.get(key)
        if bucket is None:
            if len(self._buckets) >= self._max_keys:
                # Evict oldest inserted key as bounded-memory fallback under key-flooding.
                oldest_key = next(iter(self._buckets))
                self._buckets.pop(oldest_key, None)
            bucket = deque[float]()
            self._buckets[key] = bucket

        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

        if len(bucket) >= self._max_requests:
            retry_after = max(1, math.ceil((bucket[0] + self._window_seconds) - now))
            raise AppError("RATE_LIMITED", headers={"Retry-After": str(retry_after)})

        bucket.append(now)

    def _evict_stale(self, cutoff: float) -> None:
        empty_keys: list[str] = []
        for bucket_key, entries in self._buckets.items():
            while entries and entries[0] <= cutoff:
                entries.popleft()
            if not entries:
                empty_keys.append(bucket_key)
        for bucket_key in empty_keys:
            self._buckets.pop(bucket_key, None)

    def reset(self) -> None:
        self._buckets.clear()
        self._last_sweep = self._clock()
