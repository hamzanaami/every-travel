import asyncio
import datetime as dt

import pytest

from every_travel.models import Mode
from every_travel.providers.base import Provider, ProviderError, QuotaExceeded
from every_travel.providers.gateway import CallBudget, LegCache, ProviderGateway
from every_travel.providers.mock import NODES, MockProvider

N = {n.id: n for n in NODES}
DATE = dt.date(2027, 1, 15)


def test_mock_satisfies_protocol():
    assert isinstance(MockProvider(), Provider)


async def test_cache_hits_do_not_call_provider():
    provider = MockProvider()
    gw = ProviderGateway(provider)
    first = await gw.search_legs(N["ORY"], N["CMN"], DATE)
    second = await gw.search_legs(N["ORY"], N["CMN"], DATE)
    assert first == second and len(first) == 2
    assert len(provider.calls) == 1 and gw.cache_hits == 1


async def test_cache_expires():
    now = [0.0]
    provider = MockProvider()
    gw = ProviderGateway(provider, cache_ttl_seconds=10, clock=lambda: now[0])
    await gw.search_legs(N["ORY"], N["CMN"], DATE)
    now[0] = 11
    await gw.search_legs(N["ORY"], N["CMN"], DATE)
    assert len(provider.calls) == 2


async def test_concurrent_identical_requests_share_one_call():
    class Slow(MockProvider):
        async def search_legs(self, origin, destination, date):
            await asyncio.sleep(0.01)
            return await super().search_legs(origin, destination, date)

    provider = Slow()
    gw = ProviderGateway(provider)
    results = await asyncio.gather(*(gw.search_legs(N["ORY"], N["CMN"], DATE) for _ in range(5)))
    assert len(provider.calls) == 1
    assert all(r == results[0] for r in results)


class Failing(MockProvider):
    def __init__(self, exc):
        super().__init__()
        self.exc = exc

    async def search_legs(self, origin, destination, date):
        raise self.exc


@pytest.mark.parametrize(
    ("exc", "field"),
    [(ProviderError("boom"), "errors"), (TimeoutError(), "errors"), (QuotaExceeded("429"), "skipped_by_quota")],
)
async def test_provider_failures_are_recorded_not_raised(exc, field):
    gw = ProviderGateway(Failing(exc))
    assert await gw.search_legs(N["ORY"], N["CMN"], DATE) == []
    assert getattr(gw.stats(), field) == 1


async def test_bugs_propagate():
    gw = ProviderGateway(Failing(KeyError("bug")))
    with pytest.raises(KeyError):
        await gw.search_legs(N["ORY"], N["CMN"], DATE)


async def test_unsupported_pairs_cost_nothing():
    class FlightsOnly(MockProvider):
        modes = frozenset({Mode.FLIGHT})

        def supports(self, origin, destination):
            return origin.kind == destination.kind == "airport"

    provider = FlightsOnly()
    gw = ProviderGateway(provider, max_calls=1)
    assert await gw.search_legs(N["PAR_NORD"], N["LIL_EUR"], DATE) == []
    assert list(provider.calls) == [] and gw.queries == 0


# -- shared state across gateways (the web app builds one gateway per search) ---------------------


async def test_shared_cache_serves_a_second_gateway():
    provider = MockProvider()
    cache = LegCache()
    first, second = ProviderGateway(provider, cache=cache), ProviderGateway(provider, cache=cache)
    await first.search_legs(N["ORY"], N["CMN"], DATE)
    await second.search_legs(N["ORY"], N["CMN"], DATE)
    assert len(provider.calls) == 1
    assert (first.queries, first.cache_hits) == (1, 0)
    assert (second.queries, second.cache_hits) == (0, 1)  # stats stay per gateway


async def test_cache_is_bounded():
    cache = LegCache(max_entries=2)
    for i in range(3):
        cache.put((f"O{i}", "D", DATE), [])
    assert len(cache) == 2 and cache.get(("O0", "D", DATE)) is None


async def test_waiter_refetches_when_the_shared_call_is_cancelled():
    gate = asyncio.Event()

    class Blocking(MockProvider):
        async def search_legs(self, origin, destination, date):
            if not self.calls:
                self.calls.append((origin.id, destination.id, date))
                await gate.wait()  # the first call hangs until cancelled
            return await super().search_legs(origin, destination, date)

    provider = Blocking()
    cache = LegCache()
    owner = asyncio.create_task(ProviderGateway(provider, cache=cache).search_legs(N["ORY"], N["CMN"], DATE))
    await asyncio.sleep(0)
    waiter_gw = ProviderGateway(provider, cache=cache)
    waiter = asyncio.create_task(waiter_gw.search_legs(N["ORY"], N["CMN"], DATE))
    await asyncio.sleep(0)
    owner.cancel()  # e.g. the first user closed the page
    legs = await waiter
    assert len(legs) == 2 and waiter_gw.queries == 1
    assert owner.cancelled()


async def test_shared_budget_spans_gateways_and_window():
    now = [0.0]
    budget = CallBudget(2, 60, clock=lambda: now[0])
    provider = MockProvider()
    a = ProviderGateway(provider, budget=budget)
    b = ProviderGateway(provider, budget=budget)
    await a.search_legs(N["ORY"], N["CMN"], DATE)
    await a.search_legs(N["CDG"], N["CMN"], DATE)
    assert await b.search_legs(N["LIL"], N["CMN"], DATE) == []
    assert b.skipped_by_quota == 1 and "budget" in b.last_error
    now[0] = 61
    assert len(await b.search_legs(N["LIL"], N["CMN"], DATE)) == 1


async def test_per_search_cap_does_not_spend_shared_budget():
    budget = CallBudget(5, 60)
    gw = ProviderGateway(MockProvider(), budget=budget, max_calls=1)
    await gw.search_legs(N["ORY"], N["CMN"], DATE)
    await gw.search_legs(N["CDG"], N["CMN"], DATE)
    assert budget.remaining() == 4


async def test_cancelled_waiter_does_not_break_the_shared_call():
    # Raised in Gemini's review: a waiter cancelled mid-wait must not leave a broken in-flight entry.
    gate = asyncio.Event()

    class Gated(MockProvider):
        async def search_legs(self, origin, destination, date):
            await gate.wait()
            return await super().search_legs(origin, destination, date)

    provider = Gated()
    cache = LegCache()
    owner = asyncio.create_task(ProviderGateway(provider, cache=cache).search_legs(N["ORY"], N["CMN"], DATE))
    await asyncio.sleep(0)
    waiter = asyncio.create_task(ProviderGateway(provider, cache=cache).search_legs(N["ORY"], N["CMN"], DATE))
    await asyncio.sleep(0)
    waiter.cancel()
    await asyncio.sleep(0)
    gate.set()
    assert len(await owner) == 2
    assert waiter.cancelled() and cache.inflight == {}
    late = ProviderGateway(provider, cache=cache)
    assert len(await late.search_legs(N["ORY"], N["CMN"], DATE)) == 2 and late.cache_hits == 1


async def test_queued_call_cancelled_before_its_slot_spends_no_budget():
    # Raised in Gemini's second review: charge the shared budget only once the semaphore is held.
    gate = asyncio.Event()

    class Gated(MockProvider):
        async def search_legs(self, origin, destination, date):
            await gate.wait()
            return await super().search_legs(origin, destination, date)

    budget = CallBudget(5, 3600)
    semaphore = asyncio.Semaphore(1)
    provider = Gated()
    running = asyncio.create_task(
        ProviderGateway(provider, budget=budget, semaphore=semaphore).search_legs(N["ORY"], N["CMN"], DATE)
    )
    await asyncio.sleep(0)
    queued = asyncio.create_task(
        ProviderGateway(provider, budget=budget, semaphore=semaphore).search_legs(N["CDG"], N["CMN"], DATE)
    )
    await asyncio.sleep(0)
    queued.cancel()  # e.g. the search timed out while waiting for a slot
    await asyncio.sleep(0)
    gate.set()
    await running
    assert queued.cancelled()
    assert budget.remaining() == 4  # only the call that really ran was charged


async def test_waiter_rechecks_budget_when_the_owner_is_refused(caplog):
    gate = asyncio.Event()

    class Gated(MockProvider):
        async def search_legs(self, origin, destination, date):
            await gate.wait()
            return await super().search_legs(origin, destination, date)

    budget = CallBudget(1, 3600)
    semaphore = asyncio.Semaphore(1)
    cache = LegCache()
    provider = Gated()
    blocker = asyncio.create_task(
        ProviderGateway(provider, budget=budget, semaphore=semaphore).search_legs(N["CDG"], N["CMN"], DATE)
    )
    await asyncio.sleep(0)  # blocker holds the slot and the only budget unit
    owner_gw = ProviderGateway(provider, cache=cache, budget=budget, semaphore=semaphore)
    waiter_gw = ProviderGateway(provider, cache=cache, budget=budget, semaphore=semaphore)
    owner = asyncio.create_task(owner_gw.search_legs(N["ORY"], N["CMN"], DATE))
    await asyncio.sleep(0)
    waiter = asyncio.create_task(waiter_gw.search_legs(N["ORY"], N["CMN"], DATE))
    await asyncio.sleep(0)
    gate.set()
    await blocker
    assert await owner == [] and await waiter == []
    for gw in (owner_gw, waiter_gw):  # each search records its own skip, none counts a fake call
        assert (gw.queries, gw.skipped_by_quota, gw.cache_hits) == (0, 1, 0)
    assert cache.inflight == {} and len(cache) == 0  # a refusal is never cached
    assert "budget" in caplog.text
