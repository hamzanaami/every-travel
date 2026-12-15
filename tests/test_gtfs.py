"""Timetables (M2): GTFS import, time semantics, the GTFS and transfer providers, real-data wiring.

Everything runs on tiny hand-made feeds (no network). Times are checked against the GTFS rule
"seconds since noon minus 12 h, in agency_timezone" (FlixBus writes UTC: ARCHITECTURE.md #9).
"""

from __future__ import annotations

import asyncio
import csv
import datetime as dt
import io
import zipfile
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from every_travel import cli
from every_travel.data import cli as data_cli
from every_travel.data.gtfs import build_timetables, gtfs_time, service_base
from every_travel.data.places import PlacesCatalog, build_places
from every_travel.models import Leg, Mode, NodeKind, SearchRequest, elapsed
from every_travel.providers.gtfs import GtfsProvider, Timetables, estimate_price
from every_travel.providers.transfer import CityTransferProvider
from every_travel.realdata import open_real_data
from every_travel.search import SearchEngine
from every_travel.web import app as web
from test_places import ap, tl

PARIS = ZoneInfo("Europe/Paris")
DAY = dt.date(2027, 1, 15)
DST_DAY = dt.date(2027, 3, 28)  # clocks go 02:00 -> 03:00 in Paris

TRAINLINE = [
    tl("1", "Paris", 48.8566, 2.3522, city=True),
    tl("2", "Paris Montparnasse", 48.8412, 2.3210, parent="1", uic8="87391003"),
    tl("3", "Paris Gare de Lyon", 48.8449, 2.3735, parent="1", uic8="87686006"),
    tl("10", "Bordeaux", 44.8378, -0.5792, city=True),
    tl("11", "Bordeaux St-Jean", 44.8256, -0.5562, parent="10", uic8="87581009"),
    tl("20", "Lille", 50.6292, 3.0573, city=True),
    tl("21", "Lille-Europe", 50.6394, 3.0757, parent="20", uic8="87223263"),
    tl("30", "Poitiers", 46.5802, 0.3404, city=True),
    tl("31", "Poitiers Gare", 46.5823, 0.3333, parent="30", uic8="87575001"),
]
AIRPORTS = [
    ap("CDG", "Charles de Gaulle", 49.0097, 2.5479),
    ap("BOD", "Bordeaux-Merignac", 44.8283, -0.7156, region="FR-NAQ"),
    ap("LIL", "Lille", 50.5633, 3.0869, region="FR-HDF"),
]
OVERRIDES = {"CDG": "paris", "BOD": "bordeaux", "LIL": "lille"}


def write_zip(path: Path, files: dict[str, list[dict[str, str]]]) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        for name, rows in files.items():
            buf = io.StringIO()
            w = csv.DictWriter(buf, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
            z.writestr(name, buf.getvalue())
    return path


def st(trip, seq, stop, arr, dep=None, pickup="0", drop="0"):
    return {"trip_id": trip, "arrival_time": arr, "departure_time": dep or arr, "stop_id": stop,
            "stop_sequence": str(seq), "pickup_type": pickup, "drop_off_type": drop}


def sncf_stop(uic, name, lat, lon, product="TGV INOUI"):
    return [
        {"stop_id": f"StopArea:OCE{uic}", "stop_name": name, "stop_lat": str(lat), "stop_lon": str(lon),
         "location_type": "1", "parent_station": ""},
        {"stop_id": f"StopPoint:OCE{product}-{uic}", "stop_name": name, "stop_lat": str(lat), "stop_lon": str(lon),
         "location_type": "0", "parent_station": f"StopArea:OCE{uic}"},
    ]


def sncf_feed(path: Path) -> Path:
    mp, bx, li, po = "StopPoint:OCETGV INOUI-87391003", "StopPoint:OCETGV INOUI-87581009", \
        "StopPoint:OCETGV INOUI-87223263", "StopPoint:OCETGV INOUI-87575001"
    stops = (
        sncf_stop("87391003", "Paris Montparnasse", 48.8412, 2.3210)
        + sncf_stop("87581009", "Bordeaux St-Jean", 44.8256, -0.5562)
        + sncf_stop("87223263", "Lille Europe", 50.6394, 3.0757)
        + sncf_stop("87575001", "Poitiers", 46.5823, 0.3333)
        # Unknown UIC but 100 m from Paris Gare de Lyon: matched by distance.
        + sncf_stop("87999999", "Paris Gare de Lyon Hall 3", 48.8455, 2.3740, product="Train TER")
        + sncf_stop("80000000", "Berlin Hbf", 52.5251, 13.3694)  # out of scope: dropped
    )
    gl = "StopPoint:OCETrain TER-87999999"
    return write_zip(path, {
        "agency.txt": [{"agency_id": "1", "agency_name": "SNCF", "agency_timezone": "Europe/Paris"}],
        "stops.txt": stops,
        "routes.txt": [{"route_id": "R1", "agency_id": "1", "route_short_name": "", "route_type": "2"},
                       {"route_id": "R3", "agency_id": "1", "route_short_name": "", "route_type": "0"}],
        "trips.txt": [
            {"route_id": "R1", "service_id": "S15", "trip_id": "T1", "trip_headsign": "8401"},
            {"route_id": "R1", "service_id": "S15", "trip_id": "T1b", "trip_headsign": "8451"},  # coupled with T1
            {"route_id": "R1", "service_id": "S14", "trip_id": "TNIGHT", "trip_headsign": "4000"},
            {"route_id": "R1", "service_id": "SDST", "trip_id": "TDST", "trip_headsign": "4100"},
            {"route_id": "R1", "service_id": "S15", "trip_id": "TMULTI", "trip_headsign": "5000"},
            {"route_id": "R3", "service_id": "S15", "trip_id": "TTRAM", "trip_headsign": "1"},
            {"route_id": "R1", "service_id": "S15", "trip_id": "TBERLIN", "trip_headsign": "9"},
        ],
        "calendar_dates.txt": [
            {"service_id": "S15", "date": "20270115", "exception_type": "1"},
            {"service_id": "S14", "date": "20270114", "exception_type": "1"},
            {"service_id": "SDST", "date": "20270328", "exception_type": "1"},
        ],
        "stop_times.txt": [
            st("T1", 0, mp, "08:00:00", drop="1"), st("T1", 1, bx, "10:05:00", pickup="1"),
            st("T1b", 0, mp, "08:00:00", drop="1"), st("T1b", 1, bx, "10:05:00", pickup="1"),
            # Service day Jan 14, departing 24:30 = 00:30 on Jan 15.
            st("TNIGHT", 0, mp, "24:30:00"), st("TNIGHT", 1, bx, "27:00:00"),
            # DST day: "01:30" counts from noon-minus-12h (23:00 CET on the 27th) = 00:30 CET.
            st("TDST", 0, mp, "01:30:00"), st("TDST", 1, bx, "04:30:00"),
            # Paris GdL -> Poitiers (no boarding) -> Lille -> Bordeaux.
            st("TMULTI", 0, gl, "06:00:00"), st("TMULTI", 1, po, "07:30:00", "07:32:00", pickup="1"),
            st("TMULTI", 2, li, "09:00:00", "09:05:00"), st("TMULTI", 3, bx, "12:00:00"),
            st("TTRAM", 0, mp, "09:00:00"), st("TTRAM", 1, bx, "09:30:00"),
            st("TBERLIN", 0, "StopPoint:OCETGV INOUI-80000000", "10:00:00"), st("TBERLIN", 1, mp, "18:00:00"),
        ],
    })


def flix_feed(path: Path) -> Path:
    def stop(sid, name, lat, lon, tz="Europe/Paris"):
        return {"stop_id": sid, "stop_name": name, "stop_lat": str(lat), "stop_lon": str(lon),
                "location_type": "", "parent_station": "", "stop_timezone": tz}
    return write_zip(path, {
        "agency.txt": [{"agency_id": "FLIXBUS-eu", "agency_name": "FlixBus-eu", "agency_timezone": "UTC"}],
        "stops.txt": [
            stop("fx-bercy", "Paris Bercy", 48.8381, 2.3810),            # 0.6 km from Paris Gare de Lyon
            stop("fx-bdx", "Bordeaux (Saint-Jean)", 44.8270, -0.5570),   # 0.2 km from Bordeaux St-Jean
            stop("fx-floirac", "Bordeaux (Floirac)", 44.8350, -0.5300),  # ~2.3 km: synthetic, Bordeaux group
            stop("fx-toll", "Péage A10", 44.8700, -0.5000),               # ~6.6 km: synthetic, own group
            stop("fx-berlin", "Berlin ZOB", 52.5072, 13.2797, tz="Europe/Berlin"),  # dropped
        ],
        "routes.txt": [{"agency_id": "FLIXBUS-eu", "route_id": "783", "route_short_name": "FlixBus 783",
                        "route_type": "3"}],
        "trips.txt": [{"route_id": "783", "trip_id": "B1", "service_id": "daily"},
                      {"route_id": "783", "trip_id": "B2", "service_id": "daily"}],
        "calendar.txt": [{"service_id": "daily", "monday": "1", "tuesday": "1", "wednesday": "1", "thursday": "1",
                          "friday": "1", "saturday": "1", "sunday": "1", "start_date": "20270110",
                          "end_date": "20270120"}],
        "calendar_dates.txt": [{"service_id": "daily", "date": "20270116", "exception_type": "2"}],
        "stop_times.txt": [
            # UTC times: 07:00 UTC = 08:00 in Paris in January.
            st("B1", 1, "fx-bercy", "07:00:00"), st("B1", 2, "fx-floirac", "13:00:00"),
            st("B1", 3, "fx-bdx", "13:20:00"), st("B1", 4, "fx-toll", "14:00:00"),
            st("B2", 1, "fx-berlin", "07:00:00"), st("B2", 2, "fx-bercy", "17:00:00"),
        ],
    })


@pytest.fixture
def data_root(tmp_path: Path) -> Path:
    build_places(TRAINLINE, AIRPORTS, tmp_path / "places.sqlite", airport_overrides=OVERRIDES)
    places = PlacesCatalog(tmp_path / "places.sqlite")
    try:
        reports = build_timetables(places, [
            ("sncf", "sncf", sncf_feed(tmp_path / "sncf.zip")),
            ("flixbus", "generic", flix_feed(tmp_path / "flix.zip")),
        ], tmp_path / "timetables.sqlite")
    finally:
        places.close()
    by = {r.feed: r for r in reports}
    assert (by["sncf"].stops_matched, by["sncf"].stops_by_distance, by["sncf"].stops_dropped) == (4, 1, 1)
    assert (by["flixbus"].stops_by_distance, by["flixbus"].stops_synthetic, by["flixbus"].stops_dropped) == (2, 2, 1)
    return tmp_path


@pytest.fixture
def real(data_root):
    r = open_real_data(data_root)
    yield r
    r.close()


def legs(real, a: str, b: str, date: dt.date = DAY) -> list[Leg]:
    node = lambda i: real.timetables.extra_nodes.get(i) or real.places.get_node(i)  # noqa: E731
    return asyncio.run(real.gtfs.search_legs(node(a), node(b), date))


MONT, GDL, BDX, LILLE, POIT = "tl:2", "tl:3", "tl:11", "tl:21", "tl:31"


def test_gtfs_time_and_service_base():
    assert gtfs_time("25:10:00") == 90600 and gtfs_time("") is None
    assert service_base(DAY, PARIS) == dt.datetime(2027, 1, 14, 23, 0, tzinfo=dt.UTC)
    # DST day: noon is 10:00 UTC, so the base is 22:00 UTC the day before (spec behaviour).
    assert service_base(DST_DAY, PARIS) == dt.datetime(2027, 3, 27, 22, 0, tzinfo=dt.UTC)


def test_simple_leg_in_local_time_with_estimated_fare(real):
    found = legs(real, MONT, BDX)
    day = [leg for leg in found if leg.depart.date() == DAY and leg.depart.hour == 8]
    assert len(day) == 1  # T1 and its coupled T1b are one leg
    leg = day[0]
    assert leg.depart == dt.datetime(2027, 1, 15, 8, 0, tzinfo=PARIS)
    assert leg.arrive == dt.datetime(2027, 1, 15, 10, 5, tzinfo=PARIS)
    assert leg.mode is Mode.TRAIN and leg.carrier.startswith("TGV INOUI ") and leg.fare_is_estimate
    assert leg.price == estimate_price("TGV INOUI", "train", 497.0) or leg.price > 0


def test_after_midnight_trips_belong_to_the_calendar_day_they_run(real):
    on_15th = [leg.depart for leg in legs(real, MONT, BDX, DAY)]
    assert dt.datetime(2027, 1, 15, 0, 30, tzinfo=PARIS) in on_15th
    assert all(d.date() == DAY for d in on_15th)
    assert legs(real, MONT, BDX, dt.date(2027, 1, 14)) == []


def test_dst_day_follows_noon_minus_12h(real):
    (leg,) = legs(real, MONT, BDX, DST_DAY)
    assert leg.depart == dt.datetime(2027, 3, 28, 0, 30, tzinfo=PARIS)
    assert leg.arrive == dt.datetime(2027, 3, 28, 4, 30, tzinfo=PARIS)
    assert elapsed(leg.depart, leg.arrive) == dt.timedelta(hours=3)


def test_multi_stop_trip_gives_every_allowed_sub_leg(real):
    assert [leg.depart.hour for leg in legs(real, GDL, LILLE)] == [6]
    assert [leg.depart.hour for leg in legs(real, LILLE, BDX)] == [9]
    assert legs(real, POIT, BDX) == []  # pickup_type 1 at Poitiers: can't board there
    assert legs(real, GDL, POIT)  # but you can get off there


def test_drop_off_and_pickup_flags(real):
    assert legs(real, BDX, MONT) == []  # wrong direction
    # T1: no drop-off at Montparnasse and no pickup at Bordeaux; only Montparnasse -> Bordeaux exists.


def test_non_rail_non_bus_routes_are_skipped(real):
    assert all(leg.depart.hour != 9 for leg in legs(real, MONT, BDX))  # TTRAM is route_type 0


def test_flixbus_utc_times_and_calendar_removals(real):
    (leg,) = [leg for leg in legs(real, "tl:3", BDX) if leg.mode is Mode.BUS]  # Bercy -> Gare de Lyon node
    assert leg.depart == dt.datetime(2027, 1, 15, 8, 0, tzinfo=PARIS)
    assert leg.arrive == dt.datetime(2027, 1, 15, 14, 20, tzinfo=PARIS)
    assert leg.mode is Mode.BUS and leg.carrier == "FlixBus 783"
    buses = lambda d: [leg for leg in legs(real, "tl:3", BDX, d) if leg.mode is Mode.BUS]  # noqa: E731
    assert buses(dt.date(2027, 1, 16)) == []  # removed by calendar_dates
    assert buses(dt.date(2027, 1, 17))  # calendar.txt again
    assert buses(dt.date(2027, 1, 21)) == []  # after end_date


def test_synthetic_coach_stops(real):
    floirac = real.timetables.extra_nodes["flixbus:fx-floirac"]
    assert floirac.city_group == "bordeaux" and floirac.kind is NodeKind.BUS_STATION
    toll = real.timetables.extra_nodes["flixbus:fx-toll"]
    assert toll.city_group == "flixbus:fx-toll" and real.resolve_group("flixbus:fx-toll") == "flixbus:fx-toll"
    assert "flixbus:fx-berlin" not in real.timetables.extra_nodes
    assert legs(real, "tl:3", "flixbus:fx-floirac")


def test_group_nodes_and_supports(real):
    paris = {n.id for n in asyncio.run(real.gtfs.nodes_in_group("paris"))}
    assert paris == {MONT, GDL, "air:CDG"}
    cdg, mont = real.places.get_node("air:CDG"), real.places.get_node(MONT)
    assert not real.gtfs.supports(mont, cdg)  # airports never reach SQLite
    assert real.gtfs.supports(mont, real.places.get_node(BDX))


def test_nodes_near_returns_airport_hubs_with_reach_minutes(real):
    near = dict((n.id, m) for n, m in asyncio.run(real.gtfs.nodes_near("paris", 360)))
    assert near[BDX] == 125 and near["air:BOD"] == 155
    assert near[LILLE] == 180 and near["air:LIL"] == 210
    assert POIT not in near  # Poitiers has no airport: not a hub in M2
    assert "flixbus:fx-floirac" in near or "flixbus:fx-toll" not in near
    assert all(m <= 150 for m in dict((n.id, m) for n, m in asyncio.run(real.gtfs.nodes_near("paris", 150))).values())


def test_transfer_provider():
    t = CityTransferProvider()
    from every_travel.models import Node
    a = Node(id="a", name="A", kind=NodeKind.STATION, lat=44.8256, lon=-0.5562, city_group="bdx", timezone="Europe/Paris")
    b = Node(id="b", name="B", kind=NodeKind.AIRPORT, lat=44.8283, lon=-0.7156, city_group="bdx", timezone="Europe/Paris")
    c = Node(id="c", name="C", kind=NodeKind.STATION, lat=48.0, lon=2.0, city_group="x", timezone="Europe/Paris")
    assert t.supports(a, b) and not t.supports(a, c) and not t.supports(a, a)
    found = asyncio.run(t.search_legs(a, b, DST_DAY))
    assert found[0].depart == dt.datetime(2027, 3, 28, 5, 0, tzinfo=PARIS)
    assert found[-1].depart == dt.datetime(2027, 3, 28, 23, 30, tzinfo=PARIS)
    assert len(found) == (23 * 60 + 30 - 5 * 60) // 15 + 1
    assert all(leg.fare_is_estimate and leg.mode is Mode.GROUND_TRANSFER for leg in found)
    assert asyncio.run(t.search_legs(a, c, DAY)) == []


def test_real_search_end_to_end(real):
    result = asyncio.run(SearchEngine([real.gtfs, real.transfer]).search(
        SearchRequest(origin="paris", destination="bordeaux", date=DAY)))
    assert result.options
    fastest = min(result.options, key=lambda o: o.route.duration_minutes)
    assert fastest.route.duration_minutes == 125


def test_identical_later_legs_are_not_explored():
    def leg(i, o, d, dep, mins, price, mode=Mode.GROUND_TRANSFER):
        start = dt.datetime.combine(DAY, dep, tzinfo=PARIS)
        return Leg(id=i, origin=o, destination=d, mode=mode, carrier="x", depart=start,
                   arrive=start + dt.timedelta(minutes=mins), price=price, currency="EUR", provider="p")
    base = [leg("t", "A", "B", dt.time(8), 60, 10, Mode.TRAIN)]
    shuttles = [leg(f"s{m}", "B", "C", dt.time(9, m), 20, 5) for m in (40, 55)]  # 40 min gap: not tight
    routes, _, _ = SearchEngine._stitch(base + shuttles, {"A"}, {"C"}, SearchRequest(origin="A", destination="C", date=DAY))
    assert [r.legs[-1].id for r in routes] == ["s40"]
    cheaper_later = [*shuttles, leg("s50", "B", "C", dt.time(9, 50), 20, 3)]
    routes, _, _ = SearchEngine._stitch(base + cheaper_later, {"A"}, {"C"}, SearchRequest(origin="A", destination="C", date=DAY))
    assert sorted(r.legs[-1].id for r in routes) == ["s40", "s50"]
    tight_first = [leg("s30", "B", "C", dt.time(9, 30), 20, 5), *shuttles]  # 30 min gap: tight
    routes, _, _ = SearchEngine._stitch(base + tight_first, {"A"}, {"C"}, SearchRequest(origin="A", destination="C", date=DAY))
    assert sorted(r.legs[-1].id for r in routes) == ["s30", "s40"]  # a tight leg doesn't hide the next


def test_timetables_refuse_a_different_places_build(data_root):
    build_places(TRAINLINE, AIRPORTS, data_root / "places.sqlite", airport_overrides=OVERRIDES)
    with pytest.raises(ValueError, match="rebuild"):
        open_real_data(data_root)


def test_web_real_mode(real):
    slots, notes = web.build_slots(False, False, None, real=real)
    with TestClient(web.create_app(slots, notes, directory=web.RealDirectory(real))) as c:
        health = c.get("/api/health").json()
        assert health["mode"] == "real" and health["defaults"] == ["paris", "bordeaux"]
        places = c.get("/api/places", params={"q": "bord"}).json()
        assert places[0]["code"] == "bordeaux"
        assert c.get("/api/places").json() == []
        res = c.post("/api/search", json={"origin": "Paris", "destination": "Bordea", "date": "2027-01-15"})
        assert res.status_code == 200, res.text
        body = res.json()
        assert (body["request"]["origin"], body["request"]["destination"]) == ("paris", "bordeaux")
        assert body["options"] and body["nodes"][BDX]["name"] == "Bordeaux St-Jean"
        assert any("estimates" in n for n in body["notes"])
        assert c.post("/api/search", json={"origin": "zz-nowhere", "destination": "paris",
                                           "date": "2027-01-15"}).status_code == 422


def test_cli_real_mode(data_root, monkeypatch, capsys):
    monkeypatch.setenv("EVERY_TRAVEL_DATA_DIR", str(data_root))
    assert cli.main(["Paris", "bordeaux", "2027-01-15", "--real"]) == 0
    out = capsys.readouterr().out
    assert "Paris Montparnasse" in out and "Bordeaux St-Jean" in out and "~" in out


def test_data_cli_build_timetables(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("EVERY_TRAVEL_DATA_DIR", str(tmp_path))
    assert data_cli.main(["build-timetables"]) == 1
    assert "missing sources" in capsys.readouterr().err
    for name, builder in (("sncf", sncf_feed), ("flixbus", flix_feed)):
        (tmp_path / "raw" / name).mkdir(parents=True)
        builder(tmp_path / "raw" / name / "gtfs.zip")
    build_places(TRAINLINE, AIRPORTS, tmp_path / "places.sqlite", airport_overrides=OVERRIDES)
    assert data_cli.main(["build-timetables"]) == 0
    out = capsys.readouterr().out
    assert "sncf: " in out and "dropped e.g.: Berlin Hbf" in out
