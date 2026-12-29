"""Small bounded TTL cache with explicit invalidation and no external dependency."""

from __future__ import annotations

import time
from collections import OrderedDict
from typing import Generic, TypeVar


T = TypeVar("T")


class TTLCache(Generic[T]):
    def __init__(self, *, ttl_seconds: float, max_entries: int = 1000) -> None:
        if ttl_seconds < 0 or max_entries < 1:
            raise ValueError("TTL must be non-negative and max_entries must be positive")
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._items: OrderedDict[str, tuple[float, T]] = OrderedDict()

    def _expired(self, expires_at: float) -> bool:
        return self.ttl_seconds == 0 or expires_at <= time.monotonic()

    def get(self, key: str, default: T | None = None) -> T | None:
        item = self._items.get(key)
        if item is None:
            return default
        expires_at, value = item
        if self._expired(expires_at):
            self._items.pop(key, None)
            return default
        self._items.move_to_end(key)
        return value

    def set(self, key: str, value: T) -> None:
        if self.ttl_seconds == 0:
            return
        self._items[key] = (time.monotonic() + self.ttl_seconds, value)
        self._items.move_to_end(key)
        self.prune()
        while len(self._items) > self.max_entries:
            self._items.popitem(last=False)

    def delete(self, key: str) -> None:
        self._items.pop(key, None)

    def clear(self) -> None:
        self._items.clear()

    def prune(self) -> None:
        expired = [key for key, (expires_at, _) in self._items.items() if self._expired(expires_at)]
        for key in expired:
            self._items.pop(key, None)

    def __len__(self) -> int:
        self.prune()
        return len(self._items)

