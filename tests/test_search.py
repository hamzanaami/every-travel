import datetime as dt

import pytest

from every_travel.models import Label, Mode, SearchRequest, TransferBuffers
from every_travel.pareto import dominates
from every_travel.providers.gateway import ProviderGateway
from every_travel.providers.mock import MockProvider
from every_travel.search import SearchEngine

DATE = dt.date(2027, 1, 15)


async def run(**overrides):
    provider = MockProvider()
    engine = SearchEngine([provider])
    result = await engine.search(SearchRequest(origin="PAR", destination="CAS", date=DATE, **overrides))
    return result, provider


def ids(option):
    return [leg.id.split("@")[0] for leg in option.route.legs]


def by_label(result, label):
    [opt] = [o for o in result.options if label in o.labels]
    return opt


async def test_paris_casablanca_front():
    result, _ = await run()
    fronts = {tuple(ids(o)) for o in result.options}
    assert fronts == {
        ("F-ORY-1830",),
        ("T-NORD-LIL-0716", "S-LIL-0900", "F-LIL-1130"),
        ("B-BERCY-LIL-0600", "S-LIL-0900", "F-LIL-1130"),
    }


async def test_includes_direct_and_via_lille():
    result, _ = await run()
    direct = [o for o in result.options if len(o.route.legs) == 1]
    via_lille = [o for o in result.options if "LIL" in o.route.node_path]
    assert direct and direct[0].route.legs[0].mode is Mode.FLIGHT
    assert via_lille
    assert all("LIL" in o.summary for o in via_lille)


async def test_labels():
    result, _ = await run()
    assert ids(by_label(result, Label.CHEAPEST)) == ["B-BERCY-LIL-0600", "S-LIL-0900", "F-LIL-1130"]
    assert ids(by_label(result, Label.FASTEST)) == ["F-ORY-1830"]
    assert ids(by_label(result, Label.BALANCED)) == ["T-NORD-LIL-0716", "S-LIL-0900", "F-LIL-1130"]


async def test_balanced_follows_value_of_time():
    # A traveller whose time is worth a lot should get the direct flight as "balanced".
    result, _ = await run(value_of_time_per_hour=100)
    assert ids(by_label(result, Label.BALANCED)) == ["F-ORY-1830"]


async def test_output_has_no_dominated_routes():
    result, _ = await run()
    vectors = [o.route.criteria for o in result.options]
    for v in vectors:
        assert not any(dominates(w, v) for w in vectors)
    assert result.stats.routes_considered > len(result.options)  # something was filtered


async def test_tight_brussels_self_transfer_is_rejected():
    result, _ = await run()
    used = {leg.id.split("@")[0] for o in result.options for leg in o.route.legs}
    assert "F-BRU-0940" not in used
    assert result.stats.connections_rejected > 0


async def test_relaxed_buffers_admit_brussels_airport_route():
    lax = TransferBuffers(self_to_flight=45)
    result, _ = await run(buffers=lax)
    # With a 45 min train->flight buffer, Eurostar + train to BRU + BRU flight becomes feasible.
    assert result.stats.routes_considered > (await run())[0].stats.routes_considered


async def test_warnings_present():
    result, _ = await run()
    cheapest = by_label(result, Label.CHEAPEST)
    text = " ".join(cheapest.warnings)
    assert "self-transfer" in text
    assert "Tight self-transfer at Lille Europe" in text
    assert "estimated ground fares" in text
    direct = by_label(result, Label.FASTEST)
    assert direct.warnings == ()


async def test_positioning_limit_excludes_far_hubs():
    result, provider = await run()
    assert "AMS" not in result.stats.candidate_nodes
    assert all("AMS" not in (o, d) for o, d, _ in provider.calls)
    # With a bigger limit Amsterdam is queried (its route is still dominated or infeasible here).
    wide, wide_provider = await run(max_positioning_minutes=240)
    assert "AMS" in wide.stats.candidate_nodes
    assert any(d == "AMS" for _, d, _ in wide_provider.calls)


async def test_zero_positioning_gives_only_direct_flights():
    result, _ = await run(max_positioning_minutes=0)
    assert result.stats.candidate_nodes == ()
    assert all(len(o.route.legs) == 1 for o in result.options)


async def test_quota_exhaustion_is_reported():
    provider = MockProvider()
    engine = SearchEngine([ProviderGateway(provider, max_calls=3)])
    result = await engine.search(SearchRequest(origin="PAR", destination="CAS", date=DATE))
    assert len(provider.calls) == 3
    assert result.providers[0].skipped_by_quota > 0
    assert any("incomplete" in w for w in result.warnings)


async def test_mixed_currencies_are_not_stitched():
    class TwoCurrencies(MockProvider):
        async def search_legs(self, origin, destination, date):
            legs = await super().search_legs(origin, destination, date)
            # Price the Lille shuttle in GBP: routes through it can no longer be totalled.
            return [lg.model_copy(update={"currency": "GBP"}) if lg.destination == "LIL" else lg for lg in legs]

    result = await SearchEngine([TwoCurrencies()]).search(
        SearchRequest(origin="PAR", destination="CAS", date=DATE)
    )
    assert all(len({lg.currency for lg in o.route.legs}) == 1 for o in result.options)
    assert all("LIL" not in o.route.node_path for o in result.options)


async def test_route_cap_truncates_and_warns():
    result, _ = await run(max_routes=2)
    assert result.stats.routes_considered == 2
    assert any("stopped at 2" in w for w in result.warnings)
    full, _ = await run()
    assert not any("stopped" in w for w in full.warnings)


async def test_unknown_city_group():
    engine = SearchEngine([MockProvider()])
    with pytest.raises(ValueError, match="unknown origin"):
        await engine.search(SearchRequest(origin="XXX", destination="CAS", date=DATE))


def test_cli_runs(capsys):
    from every_travel.cli import main

    assert main(["PAR", "CAS", "2027-01-15"]) == 0
    out = capsys.readouterr().out
    assert "PAR -> LIL -> CAS" in out and "[cheapest]" in out
