"""Per-IP limit on failed restock authentications."""
import time
from collections import defaultdict, deque


class AuthRateLimiter:
    """Blocks an IP once it has `limit` failures within the last `window` seconds."""

    def __init__(self, limit=5, window=60.0, clock=time.monotonic):
        self._limit = limit
        self._window = window
        self._clock = clock
        self._failures = defaultdict(deque)

    def _trim(self, ip):
        q = self._failures[ip]
        cutoff = self._clock() - self._window
        while q and q[0] <= cutoff:
            q.popleft()
        if not q:
            del self._failures[ip]
        return q

    def blocked(self, ip):
        return len(self._trim(ip)) >= self._limit

    def prune(self):
        """Forgets addresses whose failures have all expired (called from the relay tick)."""
        for ip in list(self._failures):
            self._trim(ip)

    def tracked(self):
        """How many addresses currently have failures recorded."""
        return len(self._failures)

    def fail(self, ip):
        self._trim(ip)
        self._failures[ip].append(self._clock())
