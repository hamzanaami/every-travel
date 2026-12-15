"""Build and query the places database: real stations and airports grouped into cities.

Inputs: Trainline `stations.csv` (stations, cities, UIC codes) and OurAirports `airports.csv`.
Output: one SQLite file with two tables, `groups` (searchable cities) and `nodes` (stations and
airports, each in exactly one group).

How a node finds its group, in order (deterministic; no fuzzy name matching):
1. Trainline station: walk `parent_station_id` up to an `is_city` row; that city is the group.
2. Airport: the curated table `curated/airport_groups.csv` (IATA -> city slug) if it lists it;
   else the city with the most stations within AIRPORT_RADIUS_KM (ties: nearest); else the
   airport is its own group.
3. Trainline station with no city: an airport station joins the group of an airport within
   ORPHAN_RADIUS_KM (the CDG TGV station joins Paris through CDG); any station otherwise joins the
   nearest city (or earlier station group) within that radius, else starts its own group.
A Trainline city with no station of its own becomes a node itself (kind `city`), so cities like
Casablanca, which Trainline lists without stations, can be reached by ground legs.
"""

from __future__ import annotations

import csv
import datetime as dt
import math
import sqlite3
import threading
import unicodedata
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

from ..models import Node, NodeKind

DEFAULT_COUNTRIES = ("FR", "BE", "ES", "MA")
AIRPORT_RADIUS_KM = 30.0
ORPHAN_RADIUS_KM = 3.0
AIRPORT_TYPES = ("large_airport", "medium_airport")

COUNTRY_TZ = {
    "FR": "Europe/Paris",
    "BE": "Europe/Brussels",
    "ES": "Europe/Madrid",
    "MA": "Africa/Casablanca",
    "PT": "Europe/Lisbon",
    "NL": "Europe/Amsterdam",
    "DE": "Europe/Berlin",
    "IT": "Europe/Rome",
    "CH": "Europe/Zurich",
    "GB": "Europe/London",
    "LU": "Europe/Luxembourg",
}
# Regions whose timezone differs from their country's default.
REGION_TZ = {"ES-CN": "Atlantic/Canary", "PT-20": "Atlantic/Azores", "PT-30": "Atlantic/Madeira"}

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE groups (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, name_norm TEXT NOT NULL, country TEXT NOT NULL,
    lat REAL NOT NULL, lon REAL NOT NULL, node_count INTEGER NOT NULL
);
CREATE TABLE nodes (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL,
    city_group TEXT NOT NULL REFERENCES groups(id), timezone TEXT NOT NULL, iata TEXT,
    country TEXT NOT NULL, uic8 TEXT, source TEXT NOT NULL
);
CREATE INDEX nodes_group ON nodes(city_group);
CREATE INDEX nodes_uic8 ON nodes(uic8);
CREATE INDEX nodes_lat ON nodes(lat);
CREATE INDEX groups_name ON groups(name_norm);
"""


def normalize(text: str) -> str:
    """Lowercase, strip accents and punctuation: 'Bruxelles-Midi' -> 'bruxelles midi'."""
    decomposed = unicodedata.normalize("NFKD", text)
    plain = "".join(c for c in decomposed if not unicodedata.combining(c)).lower()
    return " ".join("".join(c if c.isalnum() else " " for c in plain).split())


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(a))


def _coords(row: dict[str, str], lat_key: str, lon_key: str) -> tuple[float, float] | None:
    try:
        lat, lon = float(row[lat_key]), float(row[lon_key])
    except (KeyError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return None
    return lat, lon


def read_trainline(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f, delimiter=";"))


def read_ourairports(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def read_airport_overrides(path: Path | None = None) -> dict[str, str]:
    """Curated IATA -> Trainline city slug (airports Trainline doesn't attach to their city)."""
    if path is None:
        text = resources.files(__package__).joinpath("curated/airport_groups.csv").read_text(encoding="utf-8")
    else:
        text = path.read_text(encoding="utf-8")
    rows = csv.DictReader(line for line in text.splitlines() if line.strip() and not line.startswith("#"))
    return {r["iata"].strip().upper(): r["city_slug"].strip() for r in rows}


class _Grid:
    """Bucketed points for radius queries (a linear scan of ~10k cities per station is too slow)."""

    CELL = 0.05  # degrees, ~5.5 km of latitude

    def __init__(self) -> None:
        self._cells: dict[tuple[int, int], list[tuple[float, float, str]]] = {}

    def add(self, lat: float, lon: float, key: str) -> None:
        cell = (math.floor(lat / self.CELL), math.floor(lon / self.CELL))
        self._cells.setdefault(cell, []).append((lat, lon, key))

    def within(self, lat: float, lon: float, radius_km: float) -> list[tuple[float, str]]:
        """(distance km, key) of points within `radius_km`, nearest first."""
        klat = math.ceil(radius_km / 111.0 / self.CELL)
        klon = math.ceil(radius_km / (111.0 * max(math.cos(math.radians(lat)), 0.01)) / self.CELL)
        clat, clon = math.floor(lat / self.CELL), math.floor(lon / self.CELL)
        found = []
        for i in range(clat - klat, clat + klat + 1):
            for j in range(clon - klon, clon + klon + 1):
                for plat, plon, key in self._cells.get((i, j), ()):
                    d = haversine_km(lat, lon, plat, plon)
                    if d <= radius_km:
                        found.append((d, key))
        return sorted(found)


@dataclass
class _Group:
    id: str
    name: str
    country: str
    lat: float
    lon: float
    nodes: int = 0


def build_places(
    trainline_rows: list[dict[str, str]],
    airport_rows: list[dict[str, str]],
    db_path: Path,
    *,
    countries: Iterable[str] = DEFAULT_COUNTRIES,
    airport_overrides: dict[str, str] | None = None,
    attributions: Iterable[str] = (),
) -> dict[str, int]:
    """Build the places SQLite file at `db_path` (replaced if present). Returns counts."""
    scope = {c.upper() for c in countries}
    overrides = read_airport_overrides() if airport_overrides is None else airport_overrides
    by_id = {r["id"]: r for r in trainline_rows}

    groups: dict[str, _Group] = {}
    group_grid = _Grid()
    city_of: dict[str, str] = {}  # trainline city id -> group id
    for r in trainline_rows:
        c = _coords(r, "latitude", "longitude")
        if r.get("is_city") == "t" and r["country"] in scope and c:
            gid = _unique_id(r["slug"] or f"tl-{r['id']}", r["id"], groups)
            groups[gid] = _Group(gid, r["name"], r["country"], *c)
            group_grid.add(*c, gid)
            city_of[r["id"]] = gid

    def city_group(row: dict[str, str]) -> str | None:
        seen: set[str] = set()
        parent = row.get("parent_station_id", "")
        while parent and parent not in seen:
            seen.add(parent)
            if parent in city_of:
                return city_of[parent]
            parent = by_id.get(parent, {}).get("parent_station_id", "")
        return None

    nodes: list[Node] = []
    airport_country: dict[str, str] = {}
    orphans: list[tuple[dict[str, str], tuple[float, float]]] = []
    for r in trainline_rows:
        c = _coords(r, "latitude", "longitude")
        if r.get("is_city") == "t" or r.get("is_suggestable") != "t" or r["country"] not in scope or not c:
            continue
        group = city_group(r)
        if group is None:
            orphans.append((r, c))
            continue
        nodes.append(_station_node(r, c, group))

    # Station counts per city, used to pick the main city near an airport.
    station_count: dict[str, int] = {}
    for n in nodes:
        station_count[n.city_group] = station_count.get(n.city_group, 0) + 1

    airports: list[Node] = []
    for a in airport_rows:
        iata = (a.get("iata_code") or "").strip().upper()
        c = _coords(a, "latitude_deg", "longitude_deg")
        if (
            a.get("iso_country") not in scope
            or a.get("type") not in AIRPORT_TYPES
            or a.get("scheduled_service") != "yes"
            or len(iata) != 3
            or not c
        ):
            continue
        tz = REGION_TZ.get(a.get("iso_region", ""), COUNTRY_TZ.get(a["iso_country"], "UTC"))
        group = overrides.get(iata)
        if group not in groups:
            near = [(station_count.get(gid, 0), -d, gid) for d, gid in group_grid.within(*c, AIRPORT_RADIUS_KM)]
            group = max(near)[2] if near else None
        if group is None:
            group = f"airport-{iata.lower()}"
            groups[group] = _Group(group, a.get("municipality") or a["name"], a["iso_country"], *c)
        airports.append(
            Node(id=f"air:{iata}", name=a["name"], kind=NodeKind.AIRPORT, lat=c[0], lon=c[1],
                 city_group=group, timezone=tz, iata=iata)
        )
        airport_country[f"air:{iata}"] = a["iso_country"]
    nodes += airports
    airport_grid = _Grid()
    for a in airports:
        airport_grid.add(a.lat, a.lon, a.city_group)

    # Airport stations (the CDG TGV station) join their airport's city; other stations join the
    # nearest city or earlier orphan group within ORPHAN_RADIUS_KM, else start their own group.
    for r, c in orphans:
        near = airport_grid.within(*c, ORPHAN_RADIUS_KM) if r.get("is_airport") == "t" else []
        near = near or group_grid.within(*c, ORPHAN_RADIUS_KM)
        if near:
            group = near[0][1]
        else:
            group = _unique_id(r["slug"] or f"tl-{r['id']}", r["id"], groups)
            groups[group] = _Group(group, r["name"], r["country"], *c)
            group_grid.add(*c, group)
        nodes.append(_station_node(r, c, group))

    # Cities without any station (Trainline lists Moroccan cities that way) become nodes
    # themselves, so ground legs can reach them even when the city has an airport.
    for n in nodes:
        groups[n.city_group].nodes += 1
    has_station = {n.city_group for n in nodes if n.kind is NodeKind.STATION}
    for city_id, slug in city_of.items():
        g = groups[slug]
        if slug not in has_station:
            r = by_id[city_id]
            nodes.append(
                Node(id=f"tl:{city_id}", name=r["name"], kind=NodeKind.CITY, lat=g.lat, lon=g.lon,
                     city_group=slug, timezone=r.get("time_zone") or COUNTRY_TZ.get(r["country"], "UTC"))
            )
            g.nodes += 1

    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = db_path.with_name(db_path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(tmp)
    try:
        con.executescript(SCHEMA)
        con.executemany(
            "INSERT INTO groups VALUES (?,?,?,?,?,?,?)",
            [(g.id, g.name, normalize(g.name), g.country, g.lat, g.lon, g.nodes) for g in groups.values() if g.nodes],
        )
        rows = []
        for n in nodes:
            if n.id in airport_country:
                country, uic8, source = airport_country[n.id], None, "ourairports"
            else:
                r = by_id[n.id.removeprefix("tl:")]
                country, uic8, source = r["country"], r.get("uic8_sncf") or None, "trainline"
            rows.append((n.id, n.name, n.kind.value, n.lat, n.lon, n.city_group, n.timezone, n.iata,
                         country, uic8, source))
        con.executemany("INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
        meta = {
            "built_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            "build_id": uuid.uuid4().hex,  # timetables check they were built from this exact file
            "countries": ",".join(sorted(scope)),
            "attribution": "\n".join(attributions),
        }
        con.executemany("INSERT INTO meta VALUES (?,?)", meta.items())
        con.commit()
    finally:
        con.close()
    try:
        tmp.replace(db_path)
    except PermissionError as exc:  # Windows: a running app still has the old file open
        tmp.unlink(missing_ok=True)
        raise PermissionError(
            f"cannot replace {db_path}: it is open in another process (stop the web app and rebuild)"
        ) from exc
    return {"groups": sum(1 for g in groups.values() if g.nodes), "nodes": len(nodes), "airports": len(airports)}


def _unique_id(slug: str, row_id: str, taken: dict[str, _Group]) -> str:
    """Trainline slugs are not quite unique; disambiguate a clash with the row id."""
    return slug if slug not in taken else f"{slug}-{row_id}"


def _station_node(r: dict[str, str], c: tuple[float, float], group: str) -> Node:
    return Node(
        id=f"tl:{r['id']}", name=r["name"], kind=NodeKind.STATION, lat=c[0], lon=c[1], city_group=group,
        timezone=r.get("time_zone") or COUNTRY_TZ.get(r["country"], "UTC"),
    )


@dataclass(frozen=True)
class Group:
    id: str
    name: str
    country: str
    lat: float
    lon: float
    node_count: int


class PlacesCatalog:
    """Read-only access to a built places database."""

    def __init__(self, path: Path) -> None:
        if not path.exists():
            raise FileNotFoundError(f"places database not found: {path} (run `every-travel-data build-places`)")
        self.path = path
        self._con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
        self._con.row_factory = sqlite3.Row
        # One read-only connection, shared; the lock keeps threads (e.g. FastAPI's thread pool)
        # from interleaving on it. Queries are index lookups, so contention is negligible.
        self._lock = threading.Lock()

    def close(self) -> None:
        with self._lock:
            self._con.close()

    def _rows(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._con.execute(sql, params).fetchall()

    def meta(self) -> dict[str, str]:
        return {r["key"]: r["value"] for r in self._rows("SELECT key, value FROM meta")}

    @staticmethod
    def _node(r: sqlite3.Row) -> Node:
        return Node(id=r["id"], name=r["name"], kind=NodeKind(r["kind"]), lat=r["lat"], lon=r["lon"],
                    city_group=r["city_group"], timezone=r["timezone"], iata=r["iata"])

    def get_node(self, node_id: str) -> Node | None:
        rows = self._rows("SELECT * FROM nodes WHERE id = ?", (node_id,))
        return self._node(rows[0]) if rows else None

    def nodes_in_group(self, group_id: str) -> list[Node]:
        rows = self._rows("SELECT * FROM nodes WHERE city_group = ? ORDER BY id", (group_id,))
        return [self._node(r) for r in rows]

    def node_by_uic8(self, uic8: str) -> Node | None:
        rows = self._rows("SELECT * FROM nodes WHERE uic8 = ? ORDER BY id LIMIT 1", (uic8,))
        return self._node(rows[0]) if rows else None

    def group(self, group_id: str) -> Group | None:
        rows = self._rows("SELECT * FROM groups WHERE id = ?", (group_id,))
        return self._group(rows[0]) if rows else None

    @staticmethod
    def _group(r: sqlite3.Row) -> Group:
        return Group(r["id"], r["name"], r["country"], r["lat"], r["lon"], r["node_count"])

    def search_groups(self, query: str, limit: int = 10) -> list[Group]:
        """Cities whose name starts with `query` (accents and case ignored), biggest first."""
        q = normalize(query)
        if not q:
            return []
        # Prefix range: U+10FFFF sorts after anything SQLite can store after q.
        rows = self._rows(
            "SELECT * FROM groups WHERE name_norm >= ? AND name_norm < ? ORDER BY node_count DESC, name LIMIT ?",
            (q, q + "\U0010ffff", limit),
        )
        return [self._group(r) for r in rows]

    def nodes_near(self, lat: float, lon: float, radius_km: float) -> Iterator[tuple[Node, float]]:
        """Nodes within `radius_km`, nearest first."""
        dlat = radius_km / 111.0
        rows = self._rows("SELECT * FROM nodes WHERE lat BETWEEN ? AND ?", (lat - dlat, lat + dlat))
        found = [(self._node(r), haversine_km(lat, lon, r["lat"], r["lon"])) for r in rows]
        yield from sorted(((n, d) for n, d in found if d <= radius_km), key=lambda nd: nd[1])
