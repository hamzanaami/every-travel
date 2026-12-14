import asyncio
import datetime as dt

import pytest

from every_travel.models import Mode
from every_travel.providers.base import Provider, ProviderError, QuotaExceeded
from every_travel.providers.gateway import ProviderGateway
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
    assert provider.calls == [] and gw.queries == 0
