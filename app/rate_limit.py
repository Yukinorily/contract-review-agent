"""Tiny in-process fixed-window rate limiter (single process only)."""
from __future__ import annotations

import threading
import time
from collections import defaultdict


class RateLimiter:
    """Per-key sliding window. In-memory only; use Redis/API gateway for multi-worker."""

    def __init__(self) -> None:
        self._events: dict[str, list[float]] = defaultdict(list)
        self._lock = threading.Lock()

    def allow(self, key: str, limit: int, window_seconds: float = 60.0) -> tuple[bool, float]:
        """Return (allowed, retry_after_seconds). ``limit <= 0`` disables limiting."""
        if limit <= 0:
            return True, 0.0
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            events = [stamp for stamp in self._events.get(key, []) if stamp > cutoff]
            if len(events) >= limit:
                self._events[key] = events
                retry_after = max(0.0, events[0] + window_seconds - now)
                return False, retry_after
            events.append(now)
            self._events[key] = events
        return True, 0.0

    def reset(self) -> None:
        with self._lock:
            self._events.clear()
