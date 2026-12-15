"""Small per-warm-container sliding-window limiter for the function bundle.

There is deliberately no external store, so limits apply independently to each warm
container. The key map is bounded to avoid untrusted client IDs growing memory forever.
"""

import threading
import time
from collections import OrderedDict, deque


_MAX_KEYS = 1024
_LOCK = threading.Lock()
_WINDOWS = OrderedDict()


def allow(bucket, key, limit, window_s):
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
