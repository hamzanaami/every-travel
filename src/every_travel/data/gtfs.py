"""Import GTFS feeds (SNCF, FlixBus) into `timetables.sqlite`, mapped onto the places database.

Design decisions and their evidence: ARCHITECTURE.md, "Timetables database" and Gemini input #9.

- Stops map to place nodes by coordinates or codes, never by name:
  SNCF StopArea UIC8 -> `node_by_uic8`, else the nearest node within SNCF_RADIUS_KM;
  other feeds -> the nearest node within NEAR_KM, else a synthetic bus-station node
  (`<feed>:<stop_id>`) in the nearest node's group within GROUP_KM, else in its own group within
  OWN_GROUP_KM, else dropped (outside the places scope).
- Times are stored as GTFS writes them: seconds since the service day's "noon minus 12 h" in the
  feed's agency timezone (FlixBus: UTC). A stop with pickup_type 1 stores no departure, a stop with
  drop_off_type 1 stores no arrival, so legs never board or alight where the feed forbids it.
- Calendars are expanded at build time into `active(service, date)`.
- `reach(from_node, to_node, minutes)`: fastest direct trip between two nodes, <= MAX_REACH_MINUTES.
- The `estimated` feed (Strait ferries, Moroccan trains) comes from `estimated.py`, not GTFS.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import sqlite3
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from ..models import Node, NodeKind
from .estimated import FEED as ESTIMATED_FEED
from .estimated import Pattern, import_estimated
from .places import PlacesCatalog, haversine_km

SNCF_RADIUS_KM = 0.5
NEAR_KM = 1.0
GROUP_KM = 3.0
OWN_GROUP_KM = 10.0
# Long enough for an overnight coach (Bordeaux -> Algeciras ~15 h): the corridor search's group
# graph is built from this table. Hub expansion filters it by `max_positioning_minutes`.
MAX_REACH_MINUTES = 24 * 60

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE feeds (feed TEXT PRIMARY KEY, timezone TEXT NOT NULL, start_date TEXT, end_date TEXT);
CREATE TABLE extra_nodes (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL,
    city_group TEXT NOT NULL, timezone TEXT NOT NULL
);
CREATE TABLE extra_groups (id TEXT PRIMARY KEY, name TEXT NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL);
CREATE TABLE services (idx INTEGER PRIMARY KEY, feed TEXT NOT NULL, service_id TEXT NOT NULL);
CREATE TABLE active (service_idx INTEGER NOT NULL, date INTEGER NOT NULL, PRIMARY KEY (service_idx, date))
    WITHOUT ROWID;
CREATE TABLE trips (
    idx INTEGER PRIMARY KEY, feed TEXT NOT NULL, trip_id TEXT NOT NULL, service_idx INTEGER NOT NULL,
    mode TEXT NOT NULL, carrier TEXT NOT NULL, product TEXT NOT NULL
);
CREATE TABLE stop_times (
    node_id TEXT NOT NULL, trip_idx INTEGER NOT NULL, seq INTEGER NOT NULL, dep_s INTEGER, arr_s INTEGER
);
CREATE TABLE reach (from_node TEXT NOT NULL, to_node TEXT NOT NULL, minutes INTEGER NOT NULL,
    PRIMARY KEY (from_node, to_node)) WITHOUT ROWID;
CREATE TABLE match_report (feed TEXT, stop_id TEXT, stop_name TEXT, outcome TEXT, node_id TEXT, km REAL);
"""
INDEXES = """
CREATE INDEX stop_times_node ON stop_times(node_id, trip_idx, seq, dep_s, arr_s);
"""

# GTFS route_type -> our mode (basic and the extended 1xx/7xx ranges that feeds use).
def mode_for_route_type(route_type: str) -> str | None:
    try:
        t = int(route_type)
    except ValueError:
        return None
    if t == 2 or 100 <= t < 200:
        return "train"
    if t == 3 or 200 <= t < 300 or 700 <= t < 800:
        return "bus"
    if t == 4 or 1200 <= t < 1300:
        return "ferry"
    return None  # tram, metro, ... not imported


@dataclass
class FeedReport:
    feed: str
    stops_matched: int = 0
    stops_by_distance: int = 0
    stops_synthetic: int = 0
    stops_dropped: int = 0
    trips: int = 0
    stop_times: int = 0
    dropped_examples: list[str] = field(default_factory=list)


def gtfs_time(value: str) -> int | None:
    """'25:10:00' -> 90600 seconds; GTFS times can exceed 24:00."""
    value = value.strip()
    if not value:
        return None
    h, m, s = value.split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def service_base(service_date: dt.date, tz) -> dt.datetime:
    """GTFS 'noon minus 12h': the instant times on `service_date` count from (DST-safe)."""
    noon = dt.datetime.combine(service_date, dt.time(12), tzinfo=tz)
    return (noon.astimezone(dt.UTC) - dt.timedelta(hours=12))


def _rows(z: zipfile.ZipFile, name: str) -> Iterator[dict[str, str]]:
    if name not in z.namelist():
        return iter(())
    return csv.DictReader(io.TextIOWrapper(z.open(name), encoding="utf-8-sig", newline=""))


def _date(value: str) -> dt.date:
    return dt.date(int(value[:4]), int(value[4:6]), int(value[6:8]))


class _StopMapper:
    """Maps a feed's stops to node ids; creates synthetic nodes for nearby coach stops."""

    def __init__(self, feed: str, places: PlacesCatalog, kind: str, feed_tz: str) -> None:
        self.feed, self.places, self.kind, self.feed_tz = feed, places, kind, feed_tz
        self.extra_nodes: dict[str, Node] = {}
        self.extra_groups: dict[str, tuple[str, float, float]] = {}
        self.report_rows: list[tuple] = []

    def map_all(self, stops: list[dict[str, str]], report: FeedReport) -> dict[str, str]:
        by_id = {s["stop_id"]: s for s in stops}
        mapping: dict[str, str] = {}
        for s in stops:
            if s.get("location_type", "0") not in ("", "0"):
                continue  # stations/entrances: only boarding points appear in stop_times
            node = self._map(s, by_id, report)
            if node is not None:
                mapping[s["stop_id"]] = node
        return mapping

    def _coords(self, s: dict[str, str]) -> tuple[float, float] | None:
        try:
            return float(s["stop_lat"]), float(s["stop_lon"])
        except (KeyError, ValueError):
            return None

    def _nearest(self, c: tuple[float, float], radius: float) -> tuple[Node, float] | None:
        return next(self.places.nodes_near(*c, radius), None)

    def _map(self, s: dict[str, str], by_id: dict[str, dict[str, str]], report: FeedReport) -> str | None:
        name = s.get("stop_name", "")
        area = by_id.get(s.get("parent_station") or "", s)
        if self.kind == "sncf":
            uic8 = area["stop_id"].rsplit("OCE", 1)[-1][-8:]
            node = self.places.node_by_uic8(uic8) if uic8.isdigit() else None
            if node is not None:
                report.stops_matched += 1
                self.report_rows.append((self.feed, s["stop_id"], name, "uic8", node.id, 0.0))
                return node.id
            c = self._coords(area)
            near = self._nearest(c, SNCF_RADIUS_KM) if c else None
            if near is not None:
                report.stops_by_distance += 1
                self.report_rows.append((self.feed, s["stop_id"], name, "distance", near[0].id, near[1]))
                return near[0].id
            return self._drop(s, name, report)

        c = self._coords(s)
        if c is None:
            return self._drop(s, name, report)
        near = self._nearest(c, OWN_GROUP_KM)
        if near is not None and near[1] <= NEAR_KM:
            report.stops_by_distance += 1
            self.report_rows.append((self.feed, s["stop_id"], name, "distance", near[0].id, near[1]))
            return near[0].id
        if near is None:
            return self._drop(s, name, report)
        node_id = f"{self.feed}:{s['stop_id']}"
        if near[1] <= GROUP_KM:
            group = near[0].city_group
        else:
            group = node_id
            self.extra_groups[group] = (name, *c)
        self.extra_nodes[node_id] = Node(
            id=node_id, name=name, kind=NodeKind.BUS_STATION, lat=c[0], lon=c[1], city_group=group,
            timezone=s.get("stop_timezone") or near[0].timezone,
        )
        report.stops_synthetic += 1
        self.report_rows.append((self.feed, s["stop_id"], name, "synthetic", node_id, near[1]))
        return node_id

    def _drop(self, s: dict[str, str], name: str, report: FeedReport) -> None:
        report.stops_dropped += 1
        if len(report.dropped_examples) < 10:
            report.dropped_examples.append(name)
        self.report_rows.append((self.feed, s["stop_id"], name, "dropped", None, None))
        return None


def _product(feed_kind: str, stop_id: str, route: dict[str, str]) -> str:
    if feed_kind == "sncf":
        # 'StopPoint:OCETGV INOUI-87686006' -> 'TGV INOUI'
        head = stop_id.split(":", 1)[-1]
        return head.removeprefix("OCE").rsplit("-", 1)[0] or "SNCF"
    return route.get("route_short_name", "").split(" ")[0] or route.get("agency_id", "") or "bus"


def _carrier(feed_kind: str, product: str, trip: dict[str, str], route: dict[str, str]) -> str:
    if feed_kind == "sncf":
        number = trip.get("trip_headsign") or trip.get("trip_short_name") or ""
        return f"{product} {number}".strip()
    return route.get("route_short_name") or product


def build_timetables(
    places: PlacesCatalog,
    feeds: list[tuple[str, str, Path]],
    db_path: Path,
    *,
    estimated_window: tuple[dt.date, dt.date] | None = None,
    estimated_patterns: list[Pattern] | None = None,
    estimated_stops: list[dict[str, str]] | None = None,
) -> list[FeedReport]:
    """Build `db_path` from `feeds` = [(feed name, kind 'sncf'|'generic', zip path)].

    With `estimated_window`, also writes the estimated feed (curated CSVs unless patterns/stops
    are given, as in tests) for every date of the window.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = db_path.with_name(db_path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(tmp)
    reports: list[FeedReport] = []
    try:
        con.executescript(SCHEMA)
        next_trip = 0
        next_service = 0
        for feed, kind, path in feeds:
            report = FeedReport(feed)
            reports.append(report)
            next_trip, next_service = _import_feed(con, places, feed, kind, path, report, next_trip, next_service)
        if estimated_window is not None:
            report = FeedReport(ESTIMATED_FEED)
            reports.append(report)
            next_trip, next_service, report.trips = import_estimated(
                con, places, estimated_window, next_trip, next_service,
                patterns=estimated_patterns, stop_rows=estimated_stops, skipped=report.dropped_examples,
            )
        con.executescript(INDEXES)
        _build_reach(con)
        con.executemany(
            "INSERT INTO meta VALUES (?,?)",
            {
                "built_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
                "places_build_id": places.meta().get("build_id", ""),
            }.items(),
        )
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
    return reports


def _import_feed(
    con: sqlite3.Connection, places: PlacesCatalog, feed: str, kind: str, path: Path,
    report: FeedReport, next_trip: int, next_service: int,
) -> tuple[int, int]:
    with zipfile.ZipFile(path) as z:
        if "frequencies.txt" in z.namelist() and any(True for _ in _rows(z, "frequencies.txt")):
            raise ValueError(f"{feed}: frequencies.txt is not supported")
        agencies = list(_rows(z, "agency.txt"))
        zones = {a.get("agency_timezone", "") for a in agencies}
        if len(zones) != 1:
            raise ValueError(f"{feed}: expected one agency timezone, got {sorted(zones)}")
        feed_tz = zones.pop()

        mapper = _StopMapper(feed, places, kind, feed_tz)
        mapping = mapper.map_all(list(_rows(z, "stops.txt")), report)
        con.executemany(
            "INSERT OR REPLACE INTO extra_nodes VALUES (?,?,?,?,?,?,?)",
            [(n.id, n.name, n.kind.value, n.lat, n.lon, n.city_group, n.timezone) for n in mapper.extra_nodes.values()],
        )
        con.executemany("INSERT OR REPLACE INTO extra_groups VALUES (?,?,?,?)",
                        [(g, *v) for g, v in mapper.extra_groups.items()])
        con.executemany("INSERT INTO match_report VALUES (?,?,?,?,?,?)", mapper.report_rows)

        # Services: calendar.txt ranges, then calendar_dates.txt additions (1) and removals (2).
        active: dict[str, set[dt.date]] = {}
        weekdays = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
        for r in _rows(z, "calendar.txt"):
            days = active.setdefault(r["service_id"], set())
            flags = [r[w] == "1" for w in weekdays]
            d, end = _date(r["start_date"]), _date(r["end_date"])
            while d <= end:
                if flags[d.weekday()]:
                    days.add(d)
                d += dt.timedelta(days=1)
        for r in _rows(z, "calendar_dates.txt"):
            days = active.setdefault(r["service_id"], set())
            if r["exception_type"] == "1":
                days.add(_date(r["date"]))
            elif r["exception_type"] == "2":
                days.discard(_date(r["date"]))
        service_idx: dict[str, int] = {}
        for sid, days in active.items():
            if not days:
                continue
            service_idx[sid] = next_service
            con.execute("INSERT INTO services VALUES (?,?,?)", (next_service, feed, sid))
            con.executemany("INSERT INTO active VALUES (?,?)",
                            [(next_service, int(d.strftime("%Y%m%d"))) for d in days])
            next_service += 1
        all_days = [d for days in active.values() for d in days]
        con.execute("INSERT INTO feeds VALUES (?,?,?,?)", (
            feed, feed_tz,
            min(all_days).isoformat() if all_days else None, max(all_days).isoformat() if all_days else None,
        ))

        routes = {r["route_id"]: r for r in _rows(z, "routes.txt")}
        trips = {t["trip_id"]: t for t in _rows(z, "trips.txt")}

        def flush(trip_id: str, rows: list[dict[str, str]]) -> None:
            nonlocal next_trip
            trip = trips.get(trip_id)
            if trip is None or trip["service_id"] not in service_idx:
                return
            route = routes.get(trip["route_id"], {})
            mode = mode_for_route_type(route.get("route_type", ""))
            if mode is None:
                return
            mapped = []
            for r in sorted(rows, key=lambda r: int(r["stop_sequence"])):
                node = mapping.get(r["stop_id"])
                if node is None:
                    continue
                dep = None if r.get("pickup_type") == "1" else gtfs_time(r["departure_time"] or r["arrival_time"])
                arr = None if r.get("drop_off_type") == "1" else gtfs_time(r["arrival_time"] or r["departure_time"])
                mapped.append((node, int(r["stop_sequence"]), dep, arr))
            if len({m[0] for m in mapped}) < 2:
                return
            product = _product(kind, rows[0]["stop_id"], route)
            con.execute("INSERT INTO trips VALUES (?,?,?,?,?,?,?)", (
                next_trip, feed, trip_id, service_idx[trip["service_id"]], mode,
                _carrier(kind, product, trip, route), product,
            ))
            con.executemany("INSERT INTO stop_times VALUES (?,?,?,?,?)",
                            [(node, next_trip, seq, dep, arr) for node, seq, dep, arr in mapped])
            report.trips += 1
            report.stop_times += len(mapped)
            next_trip += 1

        current: str | None = None
        buffer: list[dict[str, str]] = []
        for r in _rows(z, "stop_times.txt"):  # grouped by trip in both feeds (checked)
            if r["trip_id"] != current:
                if current is not None:
                    flush(current, buffer)
                current, buffer = r["trip_id"], []
            buffer.append(r)
        if current is not None:
            flush(current, buffer)
    return next_trip, next_service


def _build_reach(con: sqlite3.Connection) -> None:
    """Fastest direct trip between every node pair, from distinct trip patterns."""
    best: dict[tuple[str, str], int] = {}
    seen: set[tuple] = set()
    cur = con.execute("SELECT trip_idx, node_id, dep_s, arr_s FROM stop_times ORDER BY trip_idx, seq")
    pattern: list[tuple[str, int | None, int | None]] = []
    current = None

    def consume(rows: list[tuple[str, int | None, int | None]]) -> None:
        if not rows:
            return
        t0 = next((d for _, d, _ in rows if d is not None), None)
        if t0 is None:
            return
        key = tuple((n, None if d is None else d - t0, None if a is None else a - t0) for n, d, a in rows)
        if key in seen:
            return
        seen.add(key)
        for i, (ni, di, _) in enumerate(rows):
            if di is None:
                continue
            for nj, _, aj in rows[i + 1:]:
                if aj is None or nj == ni:
                    continue
                minutes = (aj - di) // 60
                if minutes > MAX_REACH_MINUTES:
                    break
                k = (ni, nj)
                if minutes >= 0 and minutes < best.get(k, MAX_REACH_MINUTES + 1):
                    best[k] = minutes

    for trip_idx, node, dep, arr in cur:
        if trip_idx != current:
            consume(pattern)
            current, pattern = trip_idx, []
        pattern.append((node, dep, arr))
    consume(pattern)
    con.executemany("INSERT INTO reach VALUES (?,?,?)", [(a, b, m) for (a, b), m in best.items()])
