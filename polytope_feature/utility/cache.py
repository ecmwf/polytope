"""A small, process-wide, in-memory cache.

Used to avoid rebuilding expensive, purely grid-derived structures (e.g. the quadtree
built from a grid's point cloud, see :mod:`polytope_feature.engine.quadtree_slicer`)
across repeated ``Polytope(...)`` instantiations that target the same physical grid --
for example a long-running service that constructs a new ``Polytope`` object per
incoming request, but where most requests target one of a handful of known grids.

Not meant to compete with a general-purpose caching library: it only needs to support
"get/set keyed by a hashable grid identity", so a plain ``dict`` plus a lock is enough.
There is no eviction/size limit: the cache simply grows by one entry per distinct grid
ever seen by the process, which in practice is a small, fixed number of known grids.
"""

from threading import Lock
from typing import Any, Dict, Optional


class SimpleCache:
    """A tiny, thread-safe, unbounded cache that can be switched on or off.

    When ``enabled`` is ``False`` (the default), ``get`` always misses and ``set`` is a
    no-op, so caching is strictly opt-in and behaves exactly as if the cache didn't
    exist.
    """

    def __init__(self, enabled: bool = False):
        self.enabled = enabled
        self._data: Dict[Any, Any] = {}
        self._lock = Lock()

    def get(self, key) -> Optional[Any]:
        if not self.enabled or key is None:
            return None
        with self._lock:
            return self._data.get(key)

    def set(self, key, value) -> None:
        if not self.enabled or key is None:
            return
        with self._lock:
            self._data[key] = value

    def enable(self) -> None:
        self.enabled = True

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        return len(self._data)

    def __contains__(self, key) -> bool:
        with self._lock:
            return key in self._data
