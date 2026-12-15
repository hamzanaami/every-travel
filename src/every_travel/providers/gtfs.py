"""Train and bus legs from the local timetables database (SNCF, FlixBus GTFS).

Nodes come from the places database plus the synthetic coach stops the importer created. Prices
are estimates from distance (GTFS feeds carry no fares), always flagged `fare_is_estimate`.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import sqlite3
import threading
from collections import defaultdict
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from ..data.gtfs import service_base
from ..data.places import PlacesCatalog, haversine_km
from ..models import Leg, Mode, Node, NodeKind, elapsed

DETOUR = 1.25  # track/road distance vs straight line
# Rough average advance fares, EUR per km (placeholders, see ARCHITECTURE.md): (per km, base).
RATES: dict[str, tuple[float, float]] = {
    "TGV INOUI": (0.12, 0.0),
    "OUIGO": (0.06, 0.0),
    "INTERCITES": (0.09, 0.0),
    "INTERCITES de nuit": (0.09, 0.0),
    "Lyria": (0.12, 0.0),
    "Train TER": (0.11, 0.0),
    "Car TER": (0.08, 0.0),
    "FlixBus": (0.05, 3.0),
    "FlixTrain": (0.05, 3.0),
    # Estimated feed: Al Boraq 99-224 MAD Tanger-Casablanca (seat61), Strait ferry ~EUR 40 one way.
    "Al Boraq": (0.045, 0.0),
    "Ferry": (0.0, 40.0),
}
DEFAULT_RATES = {"train": (0.11, 0.0), "bus": (0.08, 0.0), "ferry": (0.0, 40.0)}
AIRPORT_REACH_EXTRA_MINUTES = 30  # station -> airport inside the reached city
MAX_GROUND_NODES_PER_GROUP = 2
# Hubs are for positioning to a flight (M2): only cities with an airport, and not the suburbs a
# transfer already covers. Ground routes through intermediate cities need the M3 search.
MIN_HUB_MINUTES = 20

LEGS_SQL = """
SELECT t.trip_id, t.mode, t.carrier, t.product, a.seq, a.dep_s, b.seq, b.arr_s
FROM stop_times a
JOIN stop_times b ON b.node_id = :dest AND b.trip_idx = a.trip_idx AND b.seq > a.seq
JOIN trips t ON t.idx = a.trip_idx
JOIN active s ON s.service_idx = t.service_idx AND s.date = :service_date
WHERE a.node_id = :origin AND a.dep_s >= :lo AND a.dep_s < :hi AND b.arr_s IS NOT NULL AND t.feed = :feed
"""


@lru_cache(maxsize=64)
def _zone(name: str) -> ZoneInfo:
    return ZoneInfo(name)


def estimate_price(product: str, mode: str, km: float) -> Decimal:
    per_km, base = RATES.get(product, DEFAULT_RATES.get(mode, (0.1, 0.0)))
    return Decimal(max(1, round(base + per_km * km * DETOUR)))


class Timetables:
    """Read-only access to `timetables.sqlite` (thread-safe through one lock)."""

    def __init__(self, path: Path, places: PlacesCatalog) -> None:
        if not path.exists():
            raise FileNotFoundError(f"timetables database not found: {path} (run `every-travel-data build-timetables`)")
        self._con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
        self._lock = threading.Lock()
        meta = dict(self._rows("SELECT key, value FROM meta"))
        if meta.get("places_build_id") != places.meta().get("build_id"):
            raise ValueError("timetables were built from another places database: rebuild them "
                             "(`every-travel-data build-timetables`)")
        self.feed_tz = {feed: tz for feed, tz in self._rows("SELECT feed, timezone FROM feeds")}
        self.feed_range = {f: (s, e) for f, s, e in self._rows("SELECT feed, start_date, end_date FROM feeds")}
        self.extra_nodes = {
            r[0]: Node(id=r[0], name=r[1], kind=NodeKind(r[2]), lat=r[3], lon=r[4], city_group=r[5], timezone=r[6])
            for r in self._rows("SELECT id, name, kind, lat, lon, city_group, timezone FROM extra_nodes")
        }
        self.extra_groups = {r[0]: r[1] for r in self._rows("SELECT id, name FROM extra_groups")}
        self.served = {r[0] for r in self._rows("SELECT DISTINCT node_id FROM stop_times")}

    def _rows(self, sql: str, params: dict | tuple = ()) -> list[tuple]:
        with self._lock:
            return self._con.execute(sql, params).fetchall()

    def close(self) -> None:
        with self._lock:
            self._con.close()

    def legs(self, feed: str, origin: str, dest: str, service_date: dt.date, lo: int, hi: int) -> list[tuple]:
        return self._rows(LEGS_SQL, {
            "origin": origin, "dest": dest, "feed": feed, "lo": lo, "hi": hi,
            "service_date": int(service_date.strftime("%Y%m%d")),
        })

    def all_reach(self) -> list[tuple[str, str, int]]:
        return self._rows("SELECT from_node, to_node, minutes FROM reach")

    def reach(self, node_ids: list[str]) -> dict[str, int]:
        """Fastest direct trip in either direction between any of `node_ids` and other nodes."""
        if not node_ids:
            return {}
        marks = ",".join("?" * len(node_ids))
        best: dict[str, int] = {}
        for sql in (
            f"SELECT to_node, MIN(minutes) FROM reach WHERE from_node IN ({marks}) GROUP BY to_node",
            f"SELECT from_node, MIN(minutes) FROM reach WHERE to_node IN ({marks}) GROUP BY from_node",
        ):
            for node, minutes in self._rows(sql, tuple(node_ids)):
                best[node] = min(minutes, best.get(node, minutes))
        return best


class GtfsProvider:
    name = "gtfs"
    modes = frozenset({Mode.TRAIN, Mode.BUS, Mode.FERRY})

    def __init__(self, timetables: Timetables, places: PlacesCatalog) -> None:
        self.tt = timetables
        self.places = places
        self._ground: tuple[dict, dict, dict] | None = None
        self._ground_lock = threading.Lock()

    def supports(self, origin: Node, destination: Node) -> bool:
        return origin.id in self.tt.served and destination.id in self.tt.served

    async def get_node(self, node_id: str) -> Node | None:
        return self.tt.extra_nodes.get(node_id) or self.places.get_node(node_id)

    def _group_nodes(self, city_group: str) -> list[Node]:
        nodes = [n for n in self.places.nodes_in_group(city_group)
                 if n.id in self.tt.served or n.kind is NodeKind.AIRPORT]
        nodes += [n for n in self.tt.extra_nodes.values() if n.city_group == city_group and n.id in self.tt.served]
        return nodes

    async def nodes_in_group(self, city_group: str) -> list[Node]:
        """Served stations and coach stops of the group, plus its airports (for flight providers)."""
        return await asyncio.to_thread(self._group_nodes, city_group)

    async def nodes_near(self, city_group: str, max_minutes: int) -> list[tuple[Node, int]]:
        return await asyncio.to_thread(self._near, city_group, max_minutes)

    def _near(self, city_group: str, max_minutes: int) -> list[tuple[Node, int]]:
        own = [n.id for n in self._group_nodes(city_group) if n.id in self.tt.served]
        per_group: dict[str, list[tuple[int, Node]]] = defaultdict(list)
        for node_id, minutes in self.tt.reach(own).items():
            if minutes > max_minutes:
                continue
            node = self.tt.extra_nodes.get(node_id) or self.places.get_node(node_id)
            if node is None or node.city_group == city_group:
                continue
            per_group[node.city_group].append((minutes, node))
        out: list[tuple[Node, int]] = []
        for group, found in per_group.items():
            found.sort(key=lambda mn: (mn[0], mn[1].id))
            airports = [n for n in self.places.nodes_in_group(group) if n.kind is NodeKind.AIRPORT]
            if not airports or found[0][0] < MIN_HUB_MINUTES:
                continue
            out += [(n, m) for m, n in found[:MAX_GROUND_NODES_PER_GROUP]]
            airport_minutes = found[0][0] + AIRPORT_REACH_EXTRA_MINUTES
            if airport_minutes <= max_minutes:
                out += [(n, airport_minutes) for n in airports]
        return out

    # -- corridor search support (multi-hub ground trips) ----------------------------------------

    def _build_ground(self) -> tuple[dict, dict, dict]:
        """City graph from the reach table: group -> group -> fastest direct minutes, group
        coordinates, and the node pairs with a direct trip for each group pair."""
        with self._ground_lock:
            if self._ground is not None:
                return self._ground
            nodes: dict[str, Node | None] = {}

            def node(node_id: str) -> Node | None:
                if node_id not in nodes:
                    nodes[node_id] = self.tt.extra_nodes.get(node_id) or self.places.get_node(node_id)
                return nodes[node_id]

            graph: dict[str, dict[str, int]] = defaultdict(dict)
            coords: dict[str, tuple[float, float]] = {}
            pairs: dict[tuple[str, str], list[tuple[Node, Node]]] = defaultdict(list)
            for a, b, minutes in self.tt.all_reach():
                na, nb = node(a), node(b)
                if na is None or nb is None or na.city_group == nb.city_group:
                    continue
                ga, gb = na.city_group, nb.city_group
                if minutes < graph[ga].get(gb, minutes + 1):
                    graph[ga][gb] = minutes
                pairs[(ga, gb)].append((na, nb))
                coords.setdefault(ga, (na.lat, na.lon))
                coords.setdefault(gb, (nb.lat, nb.lon))
            self._ground = (dict(graph), coords, dict(pairs))
            return self._ground

    async def ground_graph(self) -> tuple[dict[str, dict[str, int]], dict[str, tuple[float, float]]]:
        graph, coords, _ = await asyncio.to_thread(self._build_ground)
        return graph, coords

    async def linked_pairs(self, from_group: str, to_group: str) -> list[tuple[Node, Node]]:
        """(origin node, destination node) pairs with at least one direct trip between the groups."""
        _, _, pairs = await asyncio.to_thread(self._build_ground)
        return list(pairs.get((from_group, to_group), ()))

    async def search_legs(self, origin: Node, destination: Node, date: dt.date) -> list[Leg]:
        return await asyncio.to_thread(self._legs, origin, destination, date)

    def _legs(self, origin: Node, destination: Node, date: dt.date) -> list[Leg]:
        tz = _zone(origin.timezone)
        day_start = dt.datetime.combine(date, dt.time(0), tzinfo=tz)
        day_end = dt.datetime.combine(date + dt.timedelta(days=1), dt.time(0), tzinfo=tz)
        km = haversine_km(origin.lat, origin.lon, destination.lat, destination.lon)
        legs: dict[tuple, Leg] = {}
        for feed, feed_tz in self.tt.feed_tz.items():
            for service_date in (date - dt.timedelta(days=1), date):
                base = service_base(service_date, _zone(feed_tz))
                # The local day at the origin, as a range of GTFS seconds for this service date:
                # exact for any agency timezone (FlixBus writes UTC) and still uses the index.
                lo = int(elapsed(base, day_start).total_seconds())
                hi = int(elapsed(base, day_end).total_seconds())
                for trip_id, mode, carrier, product, seq_a, dep_s, seq_b, arr_s in self.tt.legs(
                    feed, origin.id, destination.id, service_date, lo, hi
                ):
                    depart = (base + dt.timedelta(seconds=dep_s)).astimezone(tz)
                    arrive = (base + dt.timedelta(seconds=arr_s)).astimezone(_zone(destination.timezone))
                    if elapsed(depart, arrive) <= dt.timedelta(0):
                        continue  # bad feed row
                    # Coupled trains (two TGV numbers running as one) share times and product.
                    key = (depart.astimezone(dt.UTC), arrive.astimezone(dt.UTC), product)
                    if key in legs:
                        continue
                    legs[key] = Leg(
                        id=f"{feed}:{trip_id}:{service_date:%Y%m%d}:{seq_a}-{seq_b}",
                        origin=origin.id, destination=destination.id, mode=Mode(mode), carrier=carrier,
                        depart=depart, arrive=arrive, price=estimate_price(product, mode, km),
                        currency="EUR", provider=self.name, fare_is_estimate=True,
                    )
        return sorted(legs.values(), key=lambda leg: leg.depart.astimezone(dt.UTC))
