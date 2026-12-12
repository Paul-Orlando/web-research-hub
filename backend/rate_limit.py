"""Per-visitor search limit for the public demo.

Counts accepted /research requests (one per search, at any depth) per visitor
in a sliding window. In memory, like session_store: it resets on redeploy and
assumes a single worker process.
"""
import math
import time
from collections import deque
from typing import Callable


class SearchRateLimiter:
    def __init__(
        self,
        limit: int,
        window_seconds: float = 3600,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.limit = limit  # 0 or less disables the limit
        self.window_seconds = window_seconds
        self._clock = clock
        self._hits: dict[str, deque] = {}

    @property
    def enabled(self) -> bool:
        return self.limit > 0

    def _prune(self, key: str, now: float) -> deque:
        hits = self._hits.get(key, deque())
        while hits and hits[0] <= now - self.window_seconds:
            hits.popleft()
        return hits

    def check(self, key: str) -> tuple[bool, int]:
        """Record a search for key if it is under the limit.

        Returns (allowed, retry_after_seconds); retry_after is 0 when allowed.
        """
        if not self.enabled:
            return True, 0
        now = self._clock()
        if len(self._hits) > 1000:  # drop visitors whose window has expired
            for k in list(self._hits):
                if not self._prune(k, now):
                    del self._hits[k]
        hits = self._prune(key, now)
        if len(hits) >= self.limit:
            retry_after = max(1, math.ceil(hits[0] + self.window_seconds - now))
            return False, retry_after
        hits.append(now)
        self._hits[key] = hits
        return True, 0

    def refund(self, key: str) -> None:
        """Give back the most recent search, e.g. when it failed server-side."""
        hits = self._hits.get(key)
        if hits:
            hits.pop()
