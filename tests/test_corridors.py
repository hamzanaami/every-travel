"""M3: corridor search (chains of cities, several days), estimated feed, ferry buffer."""

from __future__ import annotations

import asyncio
import datetime as dt
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from every_travel.corridors import find_corridors
from every_travel.data.estimated import Pattern, load_patterns
from every_travel.data.gtfs import build_timetables
from every_travel.data.places import PlacesCatalog, build_places
from every_travel.models import Leg, Mode, Node, NodeKind, SearchRequest, TransferBuffers, elapsed
from every_travel.realdata import open_real_data
from every_travel.search import SearchEngine, required_buffer
from test_places import ap, tl

DAY = dt.date(2027, 1, 15)
UTC = dt.UTC

# -- corridor algorithm ------------------------------------------------------------------------

COORDS = {
    "paris": (48.85, 2.35), "bordeaux": (44.84, -0.58), "bayonne": (43.49, -1.47),
    "madrid": (40.42, -3.70), "algeciras": (36.13, -5.45), "tanger": (35.76, -5.83),
    "casablanca": (33.57, -7.59), "berlin": (52.52, 13.40), "pessac": (44.80, -0.63),
}
GRAPH = {
    "paris": {"bordeaux": 130, "bayonne": 240, "madrid": 600, "berlin": 480, "pessac": 140},
    "pessac": {"bordeaux": 10},
    "bordeaux": {"algeciras": 900, "bayonne": 100},
    "bayonne": {"algeciras": 840},
    "madrid": {"algeciras": 480},
    "algeciras": {"tanger": 90},
    "tanger": {"casablanca": 130},
    "berlin": {"casablanca": 100},  # fast but far off the way: outside the ellipse
}


def test_corridors_best_first_and_geographic_filter():
    found = find_corridors(GRAPH, COORDS, "paris", "casablanca")
    assert found[0] == ["paris", "bordeaux", "algeciras", "tanger", "casablanca"]
    assert all("berlin" not in c for c in found)
    assert all(c[0] == "paris" and c[-1] == "casablanca" for c in found)


def test_corridors_diversity_limits_shared_tails():
    found = find_corridors(GRAPH, COORDS, "paris", "casablanca", per_tail=2)
    tails = [tuple(c[-3:]) for c in found]
    assert max(tails.count(t) for t in tails) <= 2
    assert len(found) == 2  # every chain ends algeciras > tanger > casablanca


def test_corridors_hop_limit_and_detour_bound():
    assert find_corridors(GRAPH, COORDS, "paris", "casablanca", max_hops=3) == []
    tight = find_corridors(GRAPH, COORDS, "paris", "casablanca", detour=1.0, per_tail=5)
    assert tight == [["paris", "bordeaux", "algeciras", "tanger", "casablanca"]]


def test_corridors_unknown_or_unreachable():
    assert find_corridors(GRAPH, COORDS, "paris", "nowhere") == []
    assert find_corridors(GRAPH, COORDS, "casablanca", "paris") == []
    assert find_corridors(GRAPH, COORDS, "paris", "paris") == []


# -- ferry buffer ------------------------------------------------------------------------------

def _leg(id, o, d, mode, dep, arr, *, price=10, provider="t", tz="UTC"):
    zone = ZoneInfo(tz)
    return Leg(id=id, origin=o, destination=d, mode=mode, carrier=id, depart=dep.replace(tzinfo=zone),
               arrive=arr.replace(tzinfo=zone), price=Decimal(price), currency="EUR", provider=provider)


def test_ferry_needs_its_own_buffer():
    t = dt.datetime(2027, 1, 15, 10)
    bus = _leg("bus", "a", "b", Mode.BUS, t, t + dt.timedelta(hours=1))
    ferry = _leg("ferry", "b", "c", Mode.FERRY, t + dt.timedelta(hours=2), t + dt.timedelta(hours=3))
    train = _leg("train", "b", "c", Mode.TRAIN, t + dt.timedelta(hours=2), t + dt.timedelta(hours=3))
    buffers = TransferBuffers()
    assert required_buffer(bus, ferry, buffers)[1] == 60
    assert required_buffer(bus, train, buffers)[1] == 20


# -- estimated feed ----------------------------------------------------------------------------

TRAINLINE = [
    tl("1", "Algeciras", 36.1267, -5.4510, country="ES", tz="Europe/Madrid", uic8="71000001"),
    tl("2", "Tanger", 35.7595, -5.8340, country="MA", city=True, tz="Africa/Casablanca"),
    tl("3", "Casablanca", 33.5731, -7.5898, country="MA", city=True, tz="Africa/Casablanca"),
    # A village with more stations than Casablanca but no service: must never win "cas".
    tl("50", "Castagnede", 43.03, 1.04, city=True),
    tl("51", "Castagnede Nord", 43.031, 1.041, parent="50"),
    tl("52", "Castagnede Sud", 43.029, 1.039, parent="50"),
    tl("53", "Castagnede Est", 43.030, 1.043, parent="50"),
]
STOPS = [
    {"stop_id": "alg-port", "name": "Algeciras port", "kind": "port", "lat": "36.1305", "lon": "-5.4430",
     "node": "", "group": "algeciras", "timezone": "Europe/Madrid"},
    {"stop_id": "med-port", "name": "Tanger Med port", "kind": "port", "lat": "35.8777", "lon": "-5.5218",
     "node": "", "group": "tanger", "timezone": "Africa/Casablanca"},
    {"stop_id": "tanger", "name": "Tanger", "kind": "", "lat": "", "lon": "", "node": "tl:2", "group": "",
     "timezone": ""},
    {"stop_id": "casa", "name": "Casablanca", "kind": "", "lat": "", "lon": "", "node": "tl:3", "group": "",
     "timezone": ""},
    {"stop_id": "ghost", "name": "Nowhere", "kind": "", "lat": "", "lon": "", "node": "tl:999", "group": "",
     "timezone": ""},
]
PATTERNS = [
    Pattern("ferry", "ferry", "Ferry (estimated timetable)", "Ferry", (("alg-port", 0), ("med-port", 90)),
            7 * 60, 7 * 60, 180),
    Pattern("boraq", "train", "Al Boraq (estimated timetable)", "Al Boraq", (("tanger", 0), ("casa", 130)),
            6 * 60, 7 * 60, 60),
    Pattern("ghost", "train", "x", "x", (("ghost", 0), ("casa", 60)), 6 * 60, 6 * 60, 60),
]


@pytest.fixture
def estimated(tmp_path: Path):
    build_places(TRAINLINE, [ap("TNG", "Tangier", 35.7269, -5.9169, country="MA", region="MA-01")],
                 tmp_path / "places.sqlite", airport_overrides={"TNG": "tanger"})
    places = PlacesCatalog(tmp_path / "places.sqlite")
    try:
        reports = build_timetables(places, [], tmp_path / "timetables.sqlite",
                                   estimated_window=(dt.date(2027, 1, 1), dt.date(2027, 4, 30)),
                                   estimated_patterns=PATTERNS, estimated_stops=STOPS)
    finally:
        places.close()
    assert reports[0].dropped_examples == ["ghost"]  # stop not in the places database: skipped
    assert reports[0].trips == 2 * 1 + 2  # ferry: 2 Madrid offsets x 1 sailing; Al Boraq: 1 offset x 2
    real = open_real_data(tmp_path)
    yield real
    real.close()


def _legs(real, a, b, date):
    node = lambda i: real.timetables.extra_nodes.get(i) or real.places.get_node(i)  # noqa: E731
    return asyncio.run(real.gtfs.search_legs(node(a), node(b), date))


def test_estimated_ferry_keeps_local_times_across_clock_changes(estimated):
    for date, arrive_local in ((DAY, 7 * 60 + 30), (dt.date(2027, 4, 1), 6 * 60 + 30)):
        (leg,) = _legs(estimated, "estimated:alg-port", "estimated:med-port", date)
        assert leg.mode is Mode.FERRY and "estimated" in leg.carrier and leg.fare_is_estimate
        assert (leg.depart.hour, leg.depart.minute) == (7, 0)  # Madrid local, winter and summer
        assert leg.arrive.hour * 60 + leg.arrive.minute == arrive_local  # Morocco stays UTC+0 (tzdata)
        assert elapsed(leg.depart, leg.arrive) == dt.timedelta(minutes=90)
        assert leg.price == Decimal(40)


def test_estimated_train_and_port_nodes(estimated):
    legs = _legs(estimated, "tl:2", "tl:3", DAY)
    assert [(leg.depart.hour, leg.mode) for leg in legs] == [(6, Mode.TRAIN), (7, Mode.TRAIN)]
    port = estimated.timetables.extra_nodes["estimated:med-port"]
    assert port.kind is NodeKind.PORT and port.city_group == "tanger"
    assert _legs(estimated, "estimated:alg-port", "estimated:med-port", dt.date(2028, 1, 1)) == []  # outside window


def test_ground_graph_links_groups(estimated):
    graph, coords = asyncio.run(estimated.gtfs.ground_graph())
    assert graph["algeciras"]["tanger"] == 90 and graph["tanger"]["casablanca"] == 130
    pairs = asyncio.run(estimated.gtfs.linked_pairs("algeciras", "tanger"))
    assert [(a.id, b.id) for a, b in pairs] == [("estimated:alg-port", "estimated:med-port")]
    assert set(coords) >= {"algeciras", "tanger", "casablanca"}


# -- engine: multi-day corridors ---------------------------------------------------------------

def _node(id, group, lat, lon):
    return Node(id=id, name=id.upper(), kind=NodeKind.STATION, lat=lat, lon=lon, city_group=group, timezone="UTC")


class CorridorFake:
    """Three cities in a line: a -> b -> c, plus optional direct a -> c legs."""

    name = "fake"
    modes = frozenset({Mode.TRAIN, Mode.BUS, Mode.FLIGHT})

    def __init__(self, legs: list[Leg]) -> None:
        self.nodes = {n.id: n for n in (_node("a1", "a", 48.0, 2.0), _node("b1", "b", 45.0, 0.0),
                                        _node("c1", "c", 42.0, -2.0))}
        self.legs = legs

    def supports(self, origin, destination):
        return True

    async def get_node(self, node_id):
        return self.nodes.get(node_id)

    async def nodes_in_group(self, city_group):
        return [n for n in self.nodes.values() if n.city_group == city_group]

    async def nodes_near(self, city_group, max_minutes):
        return []  # the one-hub planner sees no hubs: only direct a -> c

    async def search_legs(self, origin, destination, date):
        return [leg for leg in self.legs
                if leg.origin == origin.id and leg.destination == destination.id and leg.depart.date() == date]

    async def ground_graph(self):
        return {"a": {"b": 180}, "b": {"c": 60}}, {g: (n.lat, n.lon) for n in self.nodes.values() for g in [n.city_group]}

    async def linked_pairs(self, from_group, to_group):
        return [(n, m) for n in self.nodes.values() for m in self.nodes.values()
                if n.city_group == from_group and m.city_group == to_group]


def _t(day, hour):
    return dt.datetime.combine(DAY + dt.timedelta(days=day), dt.time(hour))


def _search(legs, **kw):
    engine = SearchEngine([CorridorFake(legs)])
    return asyncio.run(engine.search(SearchRequest(origin="a", destination="c", date=DAY, **kw)))


EVENING = _leg("ab", "a1", "b1", Mode.BUS, _t(0, 20), _t(0, 23))
NEXT_MORNING = _leg("bc", "b1", "c1", Mode.TRAIN, _t(1, 9), _t(1, 10))


def test_corridor_route_spans_two_days():
    result = _search([EVENING, NEXT_MORNING])
    assert result.stats.corridors == ("a > b > c",)
    (opt,) = result.options
    assert [leg.id for leg in opt.route.legs] == ["ab", "bc"]
    assert opt.route.duration_minutes == 14 * 60


def test_long_waits_are_flagged_and_bounded_by_the_date_rule():
    next_night = _leg("bc1", "b1", "c1", Mode.TRAIN, _t(1, 23), _t(2, 1))  # 24 h after arrival
    (opt,) = _search([EVENING, next_night]).options
    assert any(w.startswith("Long wait at B1: 24h00") for w in opt.warnings)
    assert _search([EVENING, next_night], max_days=1).options == ()  # outside max_days
    # A hop is fetched on the previous hop's arrival day and the day after, never two days later.
    two_days = _leg("bc2", "b1", "c1", Mode.TRAIN, _t(2, 10), _t(2, 11))
    assert _search([EVENING, two_days]).options == ()


def test_corridors_skip_when_one_hub_found_a_ground_route():
    direct = _leg("ac", "a1", "c1", Mode.TRAIN, _t(0, 8), _t(0, 15), price=90)
    result = _search([EVENING, NEXT_MORNING, direct])
    assert result.stats.corridors == ()
    assert [o.route.legs[0].id for o in result.options] == ["ac"]


def test_corridors_still_run_when_only_flights_were_found():
    flight = _leg("fl", "a1", "c1", Mode.FLIGHT, _t(0, 8), _t(0, 10), price=200)
    result = _search([EVENING, NEXT_MORNING, flight])
    assert result.stats.corridors == ("a > b > c",)
    assert {o.route.legs[0].id for o in result.options} == {"fl", "ab"}


class FourCities(CorridorFake):
    """a -> b -> c -> d, for connections in the middle of a chain."""

    def __init__(self, legs: list[Leg]) -> None:
        super().__init__(legs)
        self.nodes["d1"] = _node("d1", "d", 39.0, -4.0)

    async def ground_graph(self):
        graph = {"a": {"b": 60}, "b": {"c": 120}, "c": {"d": 60}}
        return graph, {n.city_group: (n.lat, n.lon) for n in self.nodes.values()}


def test_a_later_equal_leg_is_kept_when_only_it_makes_the_next_connection():
    # Bus b -> c runs on day 0 and day 1 (same price); the only c -> d train is on day 2 at 12:00:
    # 50 h after the day-0 bus, 26 h after the day-1 bus. The day-1 bus must not be pruned.
    legs = [
        _leg("ab", "a1", "b1", Mode.BUS, _t(0, 6), _t(0, 7)),
        _leg("bc0", "b1", "c1", Mode.BUS, _t(0, 8), _t(0, 10)),
        _leg("bc1", "b1", "c1", Mode.BUS, _t(1, 8), _t(1, 10)),
        _leg("cd", "c1", "d1", Mode.TRAIN, _t(2, 12), _t(2, 13)),
    ]
    result = asyncio.run(SearchEngine([FourCities(legs)]).search(
        SearchRequest(origin="a", destination="d", date=DAY)))
    assert result.stats.corridors == ("a > b > c > d",)
    assert len(result.options) == 1


def test_estimated_patterns_refuse_night_departures():
    row = {"id": "x", "mode": "train", "carrier": "x", "product": "x", "stops": "a@0 b@60",
           "first": "02:30", "last": "05:00", "every_minutes": "60"}
    with pytest.raises(ValueError, match="before 04:00"):
        load_patterns([row])
    assert len(load_patterns()) == 6  # the shipped curated table loads


def test_corridors_respect_the_ride_limit_and_modes():
    assert _search([EVENING, NEXT_MORNING], max_legs=1).stats.corridors == ()  # a > b > c needs 2 rides
    assert _search([EVENING, NEXT_MORNING], max_legs=1).options == ()
    no_bus = _search([EVENING, NEXT_MORNING], modes=frozenset({Mode.TRAIN, Mode.FERRY}))
    assert no_bus.options == ()  # the a -> b leg is a bus


# -- city lookup and nearest working days ------------------------------------------------------

def test_lookup_prefers_served_cities(estimated):
    assert estimated.places.search_groups("cas", limit=1)[0].id == "castagnede"  # most stations
    assert estimated.resolve_group("cas") == "casablanca"  # but it has no service
    assert [g.id for g, _ in estimated.search_cities("cas")] == ["casablanca"]
    assert estimated.resolve_group("tan") == "tanger"
    with pytest.raises(ValueError, match="trains, buses or an airport"):
        estimated.resolve_group("castag")


def test_nearest_working_days_are_suggested(monkeypatch):
    import every_travel.search as search_mod

    monkeypatch.setattr(search_mod, "_today", lambda: DAY - dt.timedelta(days=10))
    before = _leg("ac-1", "a1", "c1", Mode.TRAIN, _t(-1, 8), _t(-1, 12))
    after = _leg("ac+2", "a1", "c1", Mode.TRAIN, _t(2, 8), _t(2, 12))
    far = _leg("ac+5", "a1", "c1", Mode.TRAIN, _t(5, 8), _t(5, 12))
    result = _search([before, after, far])
    assert result.options == ()
    assert result.nearby_dates == (DAY - dt.timedelta(days=1), DAY + dt.timedelta(days=2))
    assert any(w.startswith("Nearest days with a route") for w in result.warnings)

    monkeypatch.setattr(search_mod, "_today", lambda: DAY)  # yesterday is in the past now
    assert _search([before, after]).nearby_dates == (DAY + dt.timedelta(days=2),)
    assert _search([far]).nearby_dates == ()  # more than 3 days away


def test_suggesting_days_never_spends_a_paid_provider(monkeypatch):
    import every_travel.search as search_mod
    from every_travel.providers.gateway import ProviderGateway

    monkeypatch.setattr(search_mod, "_today", lambda: DAY)
    after = _leg("ac+1", "a1", "c1", Mode.TRAIN, _t(1, 8), _t(1, 12))
    paid = ProviderGateway(CorridorFake([after]), max_calls=30)
    result = asyncio.run(SearchEngine([paid]).search(SearchRequest(origin="a", destination="c", date=DAY)))
    assert result.nearby_dates == ()
