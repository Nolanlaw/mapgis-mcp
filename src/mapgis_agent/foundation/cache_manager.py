"""Coordinate independently locked LRUs. Acquire manager before member locks."""
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from threading import RLock
from typing import Callable


@dataclass(frozen=True)
class _Cache:
    clear: Callable
    stats: Callable
    evict: Callable
    max_bytes: int | None


class UnifiedCacheManager:
    def __init__(self, global_limit_bytes=192 * 1024**2):
        self._lock = RLock()
        self._generation = 0
        self._members = OrderedDict()
        self.global_limit_bytes = global_limit_bytes

    def generation(self) -> int:
        with self._lock:
            return self._generation

    def bump_generation(self) -> int:
        with self._lock:
            self._generation += 1
            return self._generation

    def register(self, name, *, clear_fn, stats_fn, evict_fn, max_bytes=None):
        with self._lock:
            self._members[name] = _Cache(clear_fn, stats_fn, evict_fn, max_bytes)

    def touch(self, name):
        with self._lock:
            self._members.move_to_end(name)

    @contextmanager
    def publishing(self, started_generation):
        """Check and publish under the same fence as clear_all()."""
        with self._lock:
            yield started_generation == self._generation

    def clear(self, name):
        with self._lock:
            self.bump_generation()
            self._members[name].clear()

    def clear_all(self):
        with self._lock:
            self.bump_generation()
            for member in self._members.values():
                member.clear()

    def stats(self) -> dict:
        with self._lock:
            caches = {name: {"max_bytes": entry.max_bytes, **entry.stats()}
                      for name, entry in self._members.items()}
            entries = sum(item["entries"] for item in caches.values())
            size = sum(item["bytes"] for item in caches.values())
            return dict(generation=self._generation, caches=caches, entries=entries, bytes=size,
                        total_entries=entries, total_bytes=size, global_limit_bytes=self.global_limit_bytes)

    def enforce_global_budget(self, global_limit_bytes=None):
        """Ask each cache, oldest first, to release at least target_bytes."""
        with self._lock:
            if global_limit_bytes is not None:
                if type(global_limit_bytes) is not int or global_limit_bytes < 0:
                    raise ValueError("Invalid cache budget")
                self.global_limit_bytes = global_limit_bytes
            total = self.stats()["bytes"]
            initial = total
            for member in tuple(self._members.values()):
                if total <= self.global_limit_bytes:
                    break
                size = member.stats()["bytes"]
                while size and total > self.global_limit_bytes:
                    member.evict(min(size, total - self.global_limit_bytes))
                    remaining = member.stats()["bytes"]
                    total += remaining - size
                    if remaining >= size:
                        break
                    size = remaining
            return initial - total


CACHE_MANAGER = UnifiedCacheManager()
