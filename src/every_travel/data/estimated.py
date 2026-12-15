"""Estimated timetables (Strait ferries, Moroccan trains) imported as the `estimated` feed.

No usable open data exists for these yet (ARCHITECTURE.md, "Estimated timetables"), so a small
hand-written table of daily patterns stands in for them. Every carrier name says "estimated
timetable", and the search flags these legs like any estimated fare.

Times are written like FlixBus does (feed timezone UTC): each pattern's local departure times are
converted per date through the first stop's IANA timezone, so DST and Morocco's Ramadan clock
change (tzdata) shift the UTC times while the local times stay put. Dates are grouped into one
service per (timezone, UTC offset), which keeps the tables tiny.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from importlib import resources
from zoneinfo import ZoneInfo

from ..models import Node, NodeKind
from .places import PlacesCatalog

FEED = "estimated"
EARLIEST_DEPARTURE = 4 * 60  # minutes after local midnight


@dataclass(frozen=True)
class Pattern:
    id: str
    mode: str
    carrier: str
    product: str
    stops: tuple[tuple[str, int], ...]  # (stop id, minutes after departure)
    first: int  # minutes after local midnight
    last: int
    every: int


def _csv(name: str) -> list[dict[str, str]]:
    text = resources.files(__package__).joinpath(f"curated/{name}").read_text(encoding="utf-8")
    lines = [line for line in text.splitlines() if line.strip() and not line.startswith("#")]
    return list(csv.DictReader(io.StringIO("\n".join(lines))))


def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def load_patterns(rows: list[dict[str, str]] | None = None) -> list[Pattern]:
    out = []
    for r in rows if rows is not None else _csv("estimated_trips.csv"):
        stops = tuple((s.split("@")[0], int(s.split("@")[1])) for s in r["stops"].split())
        if len(stops) < 2 or any(b[1] <= a[1] for a, b in zip(stops, stops[1:])):
            raise ValueError(f"estimated trip {r['id']}: stops must have increasing times")
        if _minutes(r["first"]) < EARLIEST_DEPARTURE:
            # The UTC offset is taken at local noon: exact only away from the 01:00-03:00 clock changes.
            raise ValueError(f"estimated trip {r['id']}: departures before 04:00 are not supported")
        out.append(Pattern(r["id"], r["mode"], r["carrier"], r["product"], stops,
                           _minutes(r["first"]), _minutes(r["last"]), int(r["every_minutes"])))
    return out


def resolve_stops(places: PlacesCatalog, rows: list[dict[str, str]] | None = None) -> tuple[dict[str, Node], list[Node]]:
    """stop id -> node, plus the new nodes to store as extra nodes.

    Stops whose node or city isn't in the places database (built for other countries) are left
    out; patterns using them are then skipped and reported.
    """
    stops: dict[str, Node] = {}
    new: list[Node] = []
    for r in rows if rows is not None else _csv("estimated_stops.csv"):
        if r.get("node"):
            node = places.get_node(r["node"])
            if node is None:
                continue
        else:
            if places.group(r["group"]) is None:
                continue
            node = Node(id=f"{FEED}:{r['stop_id']}", name=r["name"], kind=NodeKind(r["kind"]),
                        lat=float(r["lat"]), lon=float(r["lon"]), city_group=r["group"], timezone=r["timezone"])
            new.append(node)
        stops[r["stop_id"]] = node
    return stops, new


def import_estimated(
    con: sqlite3.Connection,
    places: PlacesCatalog,
    window: tuple[dt.date, dt.date],
    next_trip: int,
    next_service: int,
    *,
    patterns: list[Pattern] | None = None,
    stop_rows: list[dict[str, str]] | None = None,
    skipped: list[str] | None = None,
) -> tuple[int, int, int]:
    """Write the estimated feed into `con`. Returns (next_trip, next_service, trips written).

    Patterns with a stop outside the places database are skipped; their ids go to `skipped`.
    """
    all_patterns = patterns if patterns is not None else load_patterns()
    stops, new_nodes = resolve_stops(places, stop_rows)
    patterns = [p for p in all_patterns if all(s in stops for s, _ in p.stops)]
    if skipped is not None:
        skipped += [p.id for p in all_patterns if p not in patterns]
    used = {stops[s].id for p in patterns for s, _ in p.stops}
    new_nodes = [n for n in new_nodes if n.id in used]
    con.executemany(
        "INSERT OR REPLACE INTO extra_nodes VALUES (?,?,?,?,?,?,?)",
        [(n.id, n.name, n.kind.value, n.lat, n.lon, n.city_group, n.timezone) for n in new_nodes],
    )

    start, end = window
    days = [start + dt.timedelta(days=i) for i in range((end - start).days + 1)]
    # One service per (timezone, UTC offset at local noon): no departure is near the night-time
    # clock changes, so one offset per day is exact for these patterns.
    services: dict[tuple[str, int], int] = {}
    for tz_name in sorted({stops[p.stops[0][0]].timezone for p in patterns}):
        tz = ZoneInfo(tz_name)
        by_offset: dict[int, list[dt.date]] = defaultdict(list)
        for d in days:
            offset = dt.datetime.combine(d, dt.time(12), tzinfo=tz).utcoffset()
            by_offset[int(offset.total_seconds())].append(d)
        for offset, dates in sorted(by_offset.items()):
            services[(tz_name, offset)] = next_service
            con.execute("INSERT INTO services VALUES (?,?,?)", (next_service, FEED, f"{tz_name}|{offset}"))
            con.executemany("INSERT INTO active VALUES (?,?)",
                            [(next_service, int(d.strftime("%Y%m%d"))) for d in dates])
            next_service += 1
    con.execute("INSERT INTO feeds VALUES (?,?,?,?)", (FEED, "UTC", start.isoformat(), end.isoformat()))

    written = 0
    for p in patterns:
        tz_name = stops[p.stops[0][0]].timezone
        for (zone, offset), service in services.items():
            if zone != tz_name:
                continue
            for depart in range(p.first, p.last + 1, p.every):
                trip_id = f"{p.id}:{depart // 60:02d}{depart % 60:02d}:{offset}"
                con.execute("INSERT INTO trips VALUES (?,?,?,?,?,?,?)",
                            (next_trip, FEED, trip_id, service, p.mode, p.carrier, p.product))
                t0 = depart * 60 - offset  # seconds since 00:00 UTC of the service date
                last = len(p.stops) - 1
                con.executemany("INSERT INTO stop_times VALUES (?,?,?,?,?)", [
                    (stops[s].id, next_trip, i,
                     None if i == last else t0 + m * 60, None if i == 0 else t0 + m * 60)
                    for i, (s, m) in enumerate(p.stops)
                ])
                next_trip += 1
                written += 1
    return next_trip, next_service, written
