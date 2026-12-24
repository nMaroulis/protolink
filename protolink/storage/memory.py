"""In-memory storage adapter with optional TTL cleanup."""

import heapq
import time
from collections.abc import Callable
from copy import deepcopy
from threading import RLock
from typing import Any, ClassVar

from protolink.storage.base import AtomicStorage

# Accept existing two-field heaps. New markers identify the touch that
# scheduled them, even when wrappers in the same store have different TTLs.
_Expiry = tuple[float, str] | tuple[float, str, float]


class InMemoryStorage(AtomicStorage):
    """In-memory storage implementation.

    A lightweight, dictionary-backed storage that lives entirely in RAM.
    Ideal for development, testing and short-lived agents that don't need disk persistence.
    Supports optional TTL-based expiration per entry.

    This implementation uses a min-heap to optimize proactive cleanup of expired entries.

    Attributes:
        namespace: Unique identifier for this storage instance's data.
        ttl: Optional time-to-live in seconds. Entries older than this are automatically evicted on access or during
            proactive cleanup. ``None`` means no expiration.

    Time Complexity:
        - save: O(log N) due to heap push
        - load: O(log N) due to heap push (touch)
        - delete: O(1)
        - cleanup_expired: O(M log N) where M is the number of expired items

    Space Complexity:
        - O(N) where N is the number of entries in the store.
    """

    # Class-level shared store, all InMemoryStorage instances see the same data unless a custom store is injected.
    # Separate instances may point to the same dict, including custom stores.
    _lock: ClassVar[RLock] = RLock()
    _global_store: ClassVar[dict[str, tuple[Any, float]]] = {}
    _global_ttl_heap: ClassVar[list[_Expiry]] = []

    def __init__(
        self,
        namespace: str = "default",
        ttl: int | None = None,
        store: dict[str, tuple[Any, float]] | None = None,
        ttl_heap: list[_Expiry] | None = None,
    ) -> None:
        """Initialize the in-memory storage.

        Args:
            namespace: Unique identifier for this storage instance's data.
            ttl: Optional time-to-live in seconds for stored entries.
                If ``None``, entries never expire.
            store: Optional custom backing dict. If not provided, the shared class-level store is used.
            ttl_heap: Optional heap shared by wrappers over the same store.
                Custom stores get a private heap by default.
        """
        self.namespace = namespace
        self.ttl = ttl
        self._store = store if store is not None else InMemoryStorage._global_store
        if ttl_heap is None:
            ttl_heap = [] if store is not None else InMemoryStorage._global_ttl_heap
        self._ttl_heap = ttl_heap

    def save(self, data: Any) -> None:
        """Save data to memory.

        Args:
            data: The data to store. Can be any Python object.

        Time: O(log N) due to heap insertion for TTL tracking.
        """
        with self._lock:
            self._store_value(data)

    def _store_value(self, data: Any) -> None:
        """Write or touch an entry under the caller's lock."""
        now = time.time()
        self._store[self.namespace] = (data, now)
        if self.ttl is not None:
            heapq.heappush(self._ttl_heap, (now + self.ttl, self.namespace, now))

    def _peek(self) -> tuple[Any, float] | None:
        """Read under the caller's lock without refreshing the idle timeout."""
        entry = self._store.get(self.namespace)
        if entry is not None and self.ttl is not None and time.time() - entry[1] > self.ttl:
            del self._store[self.namespace]
            return None
        return entry

    def load(self) -> Any:
        """Load data from memory.

        Returns:
            The stored data, or ``None`` if the key doesn't exist or has expired.

        Time: O(log N) if TTL is enabled, as access "touches" the entry and
              updates its expiration time in the heap.
        """
        with self._lock:
            entry = self._peek()
            if entry is None:
                return None
            self._store_value(entry[0])
            return entry[0]

    def update(self, data: Any) -> None:
        """Update existing data in memory.

        Functionally equivalent to ``save()`` for in-memory storage.

        Args:
            data: The new data to store.

        Time: O(log N)
        """
        self.save(data)

    def atomic_update(self, transform: Callable[[Any], Any]) -> Any:
        """Update a detached copy under the shared lock. Only a commit refreshes the TTL."""
        with self._lock:
            entry = self._peek()
            updated = transform(deepcopy(entry[0]) if entry is not None else None)
            self._store_value(deepcopy(updated))
            return updated

    def delete(self) -> None:
        """Delete data from memory.

        Time: O(1)
        """
        with self._lock:
            self._store.pop(self.namespace, None)

    def cleanup_expired(self) -> int:
        """Remove all expired entries from the backing store using a min-heap.

        This method proactively evicts all entries whose TTL has passed by inspecting the top of the min-heap.
        This is significantly more efficient than a linear scan of the entire dictionary.

        Returns:
            The number of entries removed.

        Time: O(M log N) where M is the number of expired items.
        (Improved from O(N) linear scan).
        """
        with self._lock:
            if not self._ttl_heap:
                return 0

            now = time.time()
            count = 0

            while self._ttl_heap and self._ttl_heap[0][0] < now:
                marker = heapq.heappop(self._ttl_heap)
                namespace = marker[1]
                entry = self._store.get(namespace)
                if entry is None:
                    continue
                if len(marker) == 3:
                    if marker[2] != entry[1]:
                        continue
                elif self.ttl is None or now - entry[1] <= self.ttl:
                    # A caller-supplied legacy marker has no touch timestamp.
                    continue
                del self._store[namespace]
                count += 1

            return count
