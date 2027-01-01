import math
import time
from collections import deque

from models.exceptions import RateLimitedError

MAX_KEYS = 10_000


class SlidingWindowRateLimiter:
    """
    עד limit פעולות בכל חלון של window_s שניות, לכל מפתח (למשל כתובת לקוח).
    נשמר בזיכרון בלבד, ולכן מתאים לשרת של תהליך אחד כמו שלנו.
    """

    def __init__(self, limit: int, window_s: float, clock=time.monotonic):
        self._limit = limit
        self._window_s = window_s
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}

    def check(self, key: str) -> None:
        """רושם פעולה אחת, או זורק RateLimitedError כשהמכסה נוצלה."""
        now = self._clock()
        if len(self._hits) >= MAX_KEYS:
            self._forget_idle(now)
        hits = self._hits.setdefault(key, deque())
        while hits and now - hits[0] >= self._window_s:
            hits.popleft()
        if len(hits) >= self._limit:
            wait = max(1, math.ceil(hits[0] + self._window_s - now))
            raise RateLimitedError(f"יותר מדי בקשות. אפשר לנסות שוב בעוד {wait} שניות.", wait)
        hits.append(now)

    def _forget_idle(self, now: float) -> None:
        idle = [key for key, hits in self._hits.items() if not hits or now - hits[-1] >= self._window_s]
        for key in idle:
            del self._hits[key]
