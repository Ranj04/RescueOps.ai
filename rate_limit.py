"""Small per-warm-container sliding-window rate limiter.

Limits are intentionally local to one warm process; there is no external store, so
deploy-wide enforcement is approximate. The bounded key map prevents untrusted client
identifiers from growing container memory without limit.
"""

import threading
import time
from collections import OrderedDict, deque


_MAX_KEYS = 1024
_LOCK = threading.Lock()
_WINDOWS = OrderedDict()


def allow(bucket: str, key: str, limit: int, window_s: float) -> bool:
    """Return whether this hit fits in the bucket/key sliding window."""
    now = time.monotonic()
    identity = (bucket, key)
    with _LOCK:
        hits = _WINDOWS.pop(identity, deque())
        cutoff = now - window_s
        while hits and hits[0] <= cutoff:
            hits.popleft()
        allowed = len(hits) < limit
        if allowed:
            hits.append(now)
        _WINDOWS[identity] = hits
        while len(_WINDOWS) > _MAX_KEYS:
            _WINDOWS.popitem(last=False)
        return allowed
