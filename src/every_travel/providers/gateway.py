"""Wraps a Provider with a cache, call budgets, a concurrency limit and stats.

Real providers (Duffel, Navitia) charge or throttle per call, so every engine call goes through a
gateway. A gateway's stats and ``max_calls`` budget belong to one search. The cache (with in-flight
de-duplication) and an optional windowed ``CallBudget`` can be shared, so the web app builds a fresh
gateway per request on top of state that lives as long as the process. Both are in-process: a
shared cache (Redis) and a cross-process rate limiter come with several workers.
"""

from __future__ import annotations

import asyncio
import collections
import datetime as dt
import logging
import time
from collections.abc import Callable

from every_travel.models import Leg, Node, ProviderStats
from every_travel.providers.base import Provider, ProviderError, QuotaExceeded

log = logging.getLogger(__name__)

CacheKey = tuple[str, str, dt.date]


class _BudgetRefused(Exception):
    """Internal: the shared CallBudget refused a call after the semaphore was acquired."""
Clock = Callable[[], float]


class LegCache:
    """TTL cache of provider answers plus the calls in flight, shareable across gateways."""

    def __init__(self, ttl_seconds: float = 900.0, *, max_entries: int = 10_000, clock: Clock = time.monotonic) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._clock = clock
        self._entries: collections.OrderedDict[CacheKey, tuple[float, list[Leg]]] = collections.OrderedDict()
        self.inflight: dict[CacheKey, asyncio.Future[list[Leg]]] = {}

    def get(self, key: CacheKey) -> list[Leg] | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        if self._clock() - entry[0] >= self.ttl_seconds:
            del self._entries[key]
            return None
        return list(entry[1])  # a copy: callers must not be able to change the cache

    def put(self, key: CacheKey, legs: list[Leg]) -> None:
        self._entries[key] = (self._clock(), list(legs))
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_entries:  # bounded: a long-running server must not grow forever
            self._entries.popitem(last=False)

    def __len__(self) -> int:
        return len(self._entries)


class CallBudget:
    """At most ``limit`` provider calls per sliding ``window_seconds``, shared across searches."""

    def __init__(self, limit: int, window_seconds: float, *, clock: Clock = time.monotonic) -> None:
        if limit < 0 or window_seconds <= 0:
            raise ValueError("limit must be >= 0 and window_seconds > 0")
        self.limit = limit
        self.window_seconds = window_seconds
        self._clock = clock
        self._calls: collections.deque[float] = collections.deque()

    def _prune(self) -> None:
        cutoff = self._clock() - self.window_seconds
        while self._calls and self._calls[0] <= cutoff:
            self._calls.popleft()

    def remaining(self) -> int:
        self._prune()
        return max(0, self.limit - len(self._calls))

    def try_take(self) -> bool:
        self._prune()
        if len(self._calls) >= self.limit:
            return False
        self._calls.append(self._clock())
        return True


class ProviderGateway:
    def __init__(
        self,
        provider: Provider,
        *,
        max_calls: int | None = None,
        max_concurrency: int = 8,
        cache_ttl_seconds: float = 900.0,
        clock: Clock = time.monotonic,
        cache: LegCache | None = None,
        budget: CallBudget | None = None,
        semaphore: asyncio.Semaphore | None = None,
    ) -> None:
        self.provider = provider
        self.max_calls = max_calls
        self.cache = cache if cache is not None else LegCache(cache_ttl_seconds, clock=clock)
        self.budget = budget
        self._semaphore = semaphore if semaphore is not None else asyncio.Semaphore(max_concurrency)
        self.queries = 0
        self.cache_hits = 0
        self.skipped_by_quota = 0
        self.errors = 0
        self.legs = 0
        self.last_error: str | None = None

    @property
    def cache_ttl_seconds(self) -> float:
        return self.cache.ttl_seconds

    @property
    def name(self) -> str:
        return self.provider.name

    def stats(self) -> ProviderStats:
        return ProviderStats(
            provider=self.name,
            queries=self.queries,
            cache_hits=self.cache_hits,
            skipped_by_quota=self.skipped_by_quota,
            errors=self.errors,
            legs=self.legs,
            last_error=self.last_error,
        )

    async def search_legs(self, origin: Node, destination: Node, date: dt.date) -> list[Leg]:
        """Legs from the provider, or [] if unsupported, over quota, or failed (counted in stats)."""
        if not self.provider.supports(origin, destination):
            return []
        key: CacheKey = (origin.id, destination.id, date)
        while True:
            cached = self.cache.get(key)
            if cached is not None:
                self.cache_hits += 1
                return cached
            shared = self.cache.inflight.get(key)
            if shared is None:
                break
            # An identical call is already running (maybe for another search): share it, don't pay twice.
            try:
                legs = await asyncio.shield(shared)
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if not shared.cancelled() or (task is not None and task.cancelling()):
                    raise  # we are the ones being cancelled
                continue  # the owner was cancelled (e.g. its client went away): fetch it ourselves
            self.cache_hits += 1
            return list(legs)

        if self.max_calls is not None and self.queries >= self.max_calls:
            self.skipped_by_quota += 1
            return []

        self.queries += 1  # reserves this search's own cap; the shared budget is charged later
        future: asyncio.Future[list[Leg]] = asyncio.get_running_loop().create_future()
        self.cache.inflight[key] = future
        try:
            async with self._semaphore:
                # Charge the shared budget only once a slot is held: a search cancelled or timed out
                # while queued must not spend budget on a call it never made.
                if self.budget is not None and not self.budget.try_take():
                    raise _BudgetRefused
                legs = await self.provider.search_legs(origin, destination, date)
        except _BudgetRefused:
            self.queries -= 1  # no call was made
            self.skipped_by_quota += 1
            self.last_error = "call budget for this period is used up"
            log.warning("%s: shared call budget used up, skipped %s -> %s", self.name, origin.id, destination.id)
            self.cache.inflight.pop(key, None)
            future.cancel()  # waiters re-check the budget themselves (and count their own skip)
            return []
        except QuotaExceeded as exc:
            self.skipped_by_quota += 1
            self.last_error = str(exc) or "quota exceeded"
            log.warning("%s: quota exceeded for %s -> %s: %s", self.name, origin.id, destination.id, self.last_error)
            legs = []
        except (ProviderError, TimeoutError) as exc:
            self.errors += 1
            self.last_error = str(exc) or type(exc).__name__
            log.warning("%s: error for %s -> %s: %s", self.name, origin.id, destination.id, self.last_error)
            legs = []
        except asyncio.CancelledError:
            future.cancel()
            raise
        except Exception as exc:  # a bug, not a provider hiccup: surface it to every waiter
            log.exception("%s: unexpected error for %s -> %s", self.name, origin.id, destination.id)
            future.set_exception(exc)
            future.exception()  # mark retrieved so asyncio doesn't log it when nobody else waits
            raise
        else:
            self.cache.put(key, legs)
            self.legs += len(legs)
        finally:
            self.cache.inflight.pop(key, None)
        future.set_result(legs)
        return list(legs)
