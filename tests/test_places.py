"""Places database: grouping rules, catalog queries and the data CLI (no network)."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from every_travel.data import cli as data_cli
from every_travel.data.places import PlacesCatalog, build_places, normalize, read_airport_overrides
from every_travel.models import NodeKind

TL_COLS = ["id", "name", "slug", "uic", "uic8_sncf", "latitude", "longitude", "parent_station_id",
           "country", "time_zone", "is_city", "is_airport", "is_suggestable"]


def tl(id, name, lat, lon, *, slug=None, parent="", country="FR", city=False, airport=False,
       suggestable=True, uic8="", tz="Europe/Paris"):
    return {
        "id": id, "name": name, "slug": slug or normalize(name).replace(" ", "-"), "uic": uic8[:7],
        "uic8_sncf": uic8, "latitude": str(lat), "longitude": str(lon), "parent_station_id": parent,
        "country": country, "time_zone": tz, "is_city": "t" if city else "f",
        "is_airport": "t" if airport else "f", "is_suggestable": "t" if suggestable else "f",
    }


def ap(iata, name, lat, lon, *, country="FR", region="FR-IDF", type_="large_airport", scheduled="yes", city=""):
    return {"iata_code": iata, "name": name, "latitude_deg": str(lat), "longitude_deg": str(lon),
            "iso_country": country, "iso_region": region, "type": type_, "scheduled_service": scheduled,
            "municipality": city}


TRAINLINE = [
    tl("1", "Paris", 48.8566, 2.3522, city=True),
    tl("2", "Paris Gare de Lyon", 48.8449, 2.3735, parent="1", uic8="87686006"),
    tl("3", "Paris Gare du Nord", 48.8809, 2.3553, parent="1", uic8="87271007"),
    tl("4", "Paris Gare du Nord 2", 48.8809, 2.3553, parent="3"),  # grandchild: walks up to Paris
    tl("5", "Aéroport CDG TGV", 49.0040, 2.5710, airport=True),  # no parent: joins Paris via CDG
    tl("6", "Roissy-en-France", 49.0040, 2.5160, city=True),  # suburb city near CDG, 1 station
    tl("7", "Roissy Mairie", 49.0045, 2.5170, parent="6"),
    tl("10", "Beauvais", 49.4270, 2.0890, city=True),
    tl("11", "Beauvais Centre", 49.4300, 2.0800, parent="10"),
    tl("12", "Beauvais Lycée", 49.4400, 2.1000),  # orphan, 3 km from BVA but not an airport station
    tl("20", "Bayonne", 43.4965, -1.4704),  # orphan with no city nearby: own group
    tl("21", "Bayonne Gare Routière", 43.4970, -1.4710),  # joins the Bayonne group
    tl("30", "Casablanca", 33.5731, -7.5898, city=True, country="MA", tz="Africa/Casablanca"),
    tl("40", "Hidden", 48.0, 2.0, suggestable=False),
    tl("41", "Bruxelles-Midi", 50.8357, 4.3363, country="BE", tz="Europe/Brussels"),  # out of scope
]
AIRPORTS = [
    ap("CDG", "Charles de Gaulle", 49.0097, 2.5479),
    ap("ORY", "Orly", 48.7262, 2.3652),
    ap("BVA", "Beauvais-Tillé", 49.4544, 2.1128),
    ap("CMN", "Mohammed V", 33.3675, -7.5898, country="MA", region="MA-06"),
    ap("TFN", "Tenerife North", 28.4827, -16.3415, country="ES", region="ES-CN", city="Tenerife"),
    ap("XXX", "Heliport", 48.0, 2.0, type_="heliport"),
    ap("NOS", "No service", 48.1, 2.1, scheduled="no"),
]
OVERRIDES = {"CDG": "paris", "ORY": "paris", "BVA": "paris", "CMN": "casablanca"}


@pytest.fixture
def catalog(tmp_path: Path):
    path = tmp_path / "places.sqlite"
    counts = build_places(TRAINLINE, AIRPORTS, path, countries=("FR", "MA", "ES"),
                          airport_overrides=OVERRIDES, attributions=["test attribution"])
    assert counts["airports"] == 5
    cat = PlacesCatalog(path)
    yield cat
    cat.close()


def group_of(catalog: PlacesCatalog, node_id: str) -> str:
    node = catalog.get_node(node_id)
    assert node is not None, node_id
    return node.city_group


def test_stations_walk_up_to_their_city(catalog):
    assert group_of(catalog, "tl:2") == "paris"
    assert group_of(catalog, "tl:4") == "paris"


def test_airports_follow_curated_links(catalog):
    for iata in ("CDG", "ORY", "BVA"):
        assert group_of(catalog, f"air:{iata}") == "paris"
    cdg = catalog.get_node("air:CDG")
    assert cdg.kind is NodeKind.AIRPORT and cdg.iata == "CDG" and cdg.timezone == "Europe/Paris"


def test_airport_without_override_picks_the_biggest_city_nearby(tmp_path):
    path = tmp_path / "p.sqlite"
    build_places(TRAINLINE, AIRPORTS, path, countries=("FR",), airport_overrides={})
    cat = PlacesCatalog(path)
    try:
        # Roissy-en-France is nearer to CDG, but Paris has more stations within 30 km.
        assert group_of(cat, "air:CDG") == "paris"
        # BVA is 70 km from Paris: without the curated link it belongs to Beauvais.
        assert group_of(cat, "air:BVA") == "beauvais"
    finally:
        cat.close()


def test_airport_station_joins_its_airport_city(catalog):
    assert group_of(catalog, "tl:5") == "paris"


def test_town_stop_near_an_airport_does_not_join_the_airport_city(catalog):
    assert group_of(catalog, "tl:12") == "beauvais"


def test_orphan_stations_cluster_into_their_own_group(catalog):
    assert group_of(catalog, "tl:20") == "bayonne"
    assert group_of(catalog, "tl:21") == "bayonne"
    assert {n.id for n in catalog.nodes_in_group("bayonne")} == {"tl:20", "tl:21"}


def test_city_without_stations_becomes_a_node_even_with_an_airport(catalog):
    ids = {n.id: n for n in catalog.nodes_in_group("casablanca")}
    assert set(ids) == {"tl:30", "air:CMN"}
    assert ids["tl:30"].kind is NodeKind.CITY and ids["tl:30"].timezone == "Africa/Casablanca"


def test_region_timezone_and_own_group_for_far_airports(catalog):
    tfn = catalog.get_node("air:TFN")
    assert tfn.timezone == "Atlantic/Canary"
    assert tfn.city_group == "airport-tfn"
    assert catalog.group("airport-tfn").name == "Tenerife"


def test_filters(catalog):
    assert catalog.get_node("tl:40") is None  # not suggestable
    assert catalog.get_node("tl:41") is None  # country out of scope
    assert catalog.get_node("air:XXX") is None and catalog.get_node("air:NOS") is None


def test_uic_lookup_and_search(catalog):
    assert catalog.node_by_uic8("87686006").id == "tl:2"
    assert catalog.node_by_uic8("00000000") is None
    assert [g.id for g in catalog.search_groups("PARI")] == ["paris"]
    assert [g.id for g in catalog.search_groups("casa")] == ["casablanca"]
    assert catalog.search_groups("   ") == []
    assert catalog.meta()["attribution"] == "test attribution"


def test_nodes_near(catalog):
    near = list(catalog.nodes_near(48.8809, 2.3553, 1.0))
    assert [n.id for n, _ in near][:2] in (["tl:3", "tl:4"], ["tl:4", "tl:3"])
    assert all(d <= 1.0 for _, d in near)


def test_rebuild_replaces_the_file(tmp_path):
    path = tmp_path / "p.sqlite"
    build_places(TRAINLINE, AIRPORTS, path, airport_overrides=OVERRIDES)
    build_places(TRAINLINE[:3], [], path, airport_overrides={})
    cat = PlacesCatalog(path)
    try:
        assert cat.get_node("air:CDG") is None and cat.get_node("tl:2") is not None
    finally:
        cat.close()


def test_missing_database_message(tmp_path):
    with pytest.raises(FileNotFoundError, match="build-places"):
        PlacesCatalog(tmp_path / "nope.sqlite")


def test_bundled_overrides_are_valid():
    overrides = read_airport_overrides()
    assert overrides["CDG"] == "paris" and overrides["CMN"] == "casablanca"
    assert all(len(k) == 3 and k.isupper() and v for k, v in overrides.items())


def test_cli_build_and_search(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("EVERY_TRAVEL_DATA_DIR", str(tmp_path))
    assert data_cli.main(["build-places"]) == 1
    assert "missing sources" in capsys.readouterr().err

    for name, rows, delim in (("trainline/stations.csv", TRAINLINE, ";"), ("ourairports/airports.csv", AIRPORTS, ",")):
        target = tmp_path / "raw" / name
        target.parent.mkdir(parents=True)
        with target.open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]), delimiter=delim)
            w.writeheader()
            w.writerows(rows)
    assert data_cli.main(["build-places", "--countries", "FR,MA"]) == 0
    assert "cities" in capsys.readouterr().out
    assert data_cli.main(["places", "paris", "--nodes"]) == 0
    out = capsys.readouterr().out
    assert "Paris Gare de Lyon" in out and "air:CDG" in out


def test_cli_rejects_unknown_source(capsys):
    with pytest.raises(SystemExit):
        data_cli.main(["fetch", "nope"])


def test_search_matches_names_that_continue_past_the_prefix(tmp_path):
    rows = [tl("1", "Paris", 48.85, 2.35, city=True), tl("2", "Paris Nord", 48.88, 2.35, parent="1"),
            tl("3", "Parisot", 44.26, 1.85, city=True), tl("4", "Parisot Gare", 44.26, 1.85, parent="3")]
    path = tmp_path / "p.sqlite"
    build_places(rows, [], path, airport_overrides={})
    cat = PlacesCatalog(path)
    try:
        assert [g.id for g in cat.search_groups("paris")] == ["paris", "parisot"]
        assert [g.id for g in cat.search_groups("pariso")] == ["parisot"]
    finally:
        cat.close()


def test_failed_download_leaves_no_partial_file(tmp_path, monkeypatch):
    import contextlib

    import httpx

    from every_travel.data import fetch as fetch_mod
    from every_travel.data.sources import SOURCES, raw_path

    class Broken:
        def raise_for_status(self):
            pass

        def iter_bytes(self, size):
            yield b"half"
            raise httpx.ReadTimeout("boom")

    @contextlib.contextmanager
    def fake_stream(*args, **kwargs):
        yield Broken()

    monkeypatch.setattr(fetch_mod.httpx, "stream", fake_stream)
    with pytest.raises(httpx.ReadTimeout):
        fetch_mod.fetch(SOURCES["trainline"], root=tmp_path)
    target = raw_path(SOURCES["trainline"], tmp_path)
    assert not target.exists() and not list(target.parent.iterdir())


def test_rebuild_while_open_fails_cleanly_or_succeeds(tmp_path):
    """Windows refuses to replace a file another handle has open: the error must say why,
    and no temp file may be left behind. POSIX replaces it fine."""
    path = tmp_path / "p.sqlite"
    build_places(TRAINLINE, AIRPORTS, path, airport_overrides=OVERRIDES)
    cat = PlacesCatalog(path)
    try:
        assert cat.get_node("tl:2") is not None
        try:
            build_places(TRAINLINE, [], path, airport_overrides={})
        except PermissionError as exc:
            assert "stop the web app" in str(exc)
        assert not (tmp_path / "p.sqlite.tmp").exists()
    finally:
        cat.close()
