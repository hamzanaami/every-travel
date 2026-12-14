"""Wraps a Provider with a cache, a per-gateway call budget, a concurrency limit and stats.

Real providers (Duffel, Navitia) charge or throttle per call, so every engine call goes through a
gateway. The cache is in-process and keyed by (origin, destination, date); a shared cache (Redis)
and a cross-process rate limiter are the obvious next step once there are several workers.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import time

from every_travel.models import Leg, Node, ProviderStats
from every_travel.providers.base import Provider, ProviderError, QuotaExceeded

CacheKey = tuple[str, str, dt.date]


class ProviderGateway:
    def __init__(
        self,
        provider: Provider,
        *,
        max_calls: int | None = None,
        max_concurrency: int = 8,
        cache_ttl_seconds: float = 900.0,
        clock=time.monotonic,
    ) -> None:
        self.provider = provider
        self.max_calls = max_calls
        self.cache_ttl_seconds = cache_ttl_seconds
        self._clock = clock
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._cache: dict[CacheKey, tuple[float, list[Leg]]] = {}
        self._inflight: dict[CacheKey, asyncio.Future[list[Leg]]] = {}
        self.queries = 0
        self.cache_hits = 0
        self.skipped_by_quota = 0
        self.errors = 0
        self.legs = 0
        self.last_error: str | None = None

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
        cached = self._cache.get(key)
        if cached is not None and self._clock() - cached[0] < self.cache_ttl_seconds:
            self.cache_hits += 1
            return list(cached[1])
        if key in self._inflight:  # identical concurrent request: share it, don't pay twice
            self.cache_hits += 1
            return list(await asyncio.shield(self._inflight[key]))
        if self.max_calls is not None and self.queries >= self.max_calls:
            self.skipped_by_quota += 1
            return []

        self.queries += 1
        future: asyncio.Future[list[Leg]] = asyncio.get_running_loop().create_future()
        self._inflight[key] = future
        try:
            async with self._semaphore:
                legs = await self.provider.search_legs(origin, destination, date)
        except QuotaExceeded as exc:
            self.skipped_by_quota += 1
            self.last_error = str(exc) or "quota exceeded"
            legs = []
        except (ProviderError, TimeoutError) as exc:
            self.errors += 1
            self.last_error = str(exc) or type(exc).__name__
            legs = []
        except asyncio.CancelledError:
            future.cancel()
            raise
        except Exception as exc:  # a bug, not a provider hiccup: surface it to every waiter
            future.set_exception(exc)
            future.exception()  # mark retrieved so asyncio doesn't log it when nobody else waits
            raise
        else:
            self._cache[key] = (self._clock(), legs)
            self.legs += len(legs)
        finally:
            self._inflight.pop(key, None)
        future.set_result(legs)
        return list(legs)
