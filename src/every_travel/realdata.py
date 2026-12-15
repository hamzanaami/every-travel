"""Open the real-data providers (places + timetables) for the CLI and the web app."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .data.places import Group, PlacesCatalog, normalize
from .data.sources import SOURCES, data_dir
from .providers.gtfs import GtfsProvider, Timetables
from .models import Node, NodeKind
from .providers.transfer import CityTransferProvider

CANDIDATES = 200  # prefix matches ranked before keeping the served ones


@dataclass
class RealData:
    places: PlacesCatalog
    timetables: Timetables
    gtfs: GtfsProvider
    transfer: CityTransferProvider

    def search_cities(self, query: str, limit: int = 10) -> list[tuple[Group, list[Node]]]:
        """Served cities (trains, buses or an airport) whose name starts with `query`, best first.

        Ranking: exact name or code first, then cities with an airport, then the most served
        stations. "cas" gives Casablanca, not the village with the most (unserved) stations.
        """
        q = query.strip()
        if len(q) < 2:
            return []
        candidates = self.places.search_groups(q, limit=CANDIDATES)
        exact = self.places.group(q)
        if exact is not None and all(g.id != exact.id for g in candidates):
            candidates.insert(0, exact)
        wanted = normalize(q)
        ranked = []
        for g in candidates:
            nodes = self.gtfs._group_nodes(g.id)
            if not nodes:
                continue
            airports = sum(1 for n in nodes if n.kind is NodeKind.AIRPORT)
            key = (g.id != q, normalize(g.name) != wanted, airports == 0, -(len(nodes) - airports), g.name)
            ranked.append((key, g, nodes))
        ranked.sort(key=lambda r: r[0])
        return [(g, nodes) for _, g, nodes in ranked[:limit]]

    def resolve_group(self, query: str) -> str:
        """A group id as typed ('paris'), else the best served city whose name starts with `query`."""
        q = query.strip()
        if q in self.timetables.extra_groups:
            return q
        found = self.search_cities(q, limit=1)
        if not found:
            raise ValueError(f"no city with trains, buses or an airport matches {query!r}")
        return found[0][0].id

    def node_name(self, node_id: str) -> str:
        node = self.timetables.extra_nodes.get(node_id) or self.places.get_node(node_id)
        return node.name if node else node_id

    def notes(self) -> list[str]:
        feeds = self.timetables.feed_range
        ranges = ", ".join(f"{feed} {s} to {e}" for feed, (s, e) in sorted(feeds.items()) if feed != "estimated")
        notes = [
            f"Real timetables ({ranges}). Train, bus and transfer prices are distance-based estimates.",
        ]
        if "estimated" in feeds:
            notes.append("Strait of Gibraltar ferries and Moroccan trains use ESTIMATED timetables, not "
                         "official ones: check the operator before travelling.")
        notes.append("Data: " + " ".join(SOURCES[n].attribution for n in ("trainline", "ourairports", "sncf", "flixbus")))
        return notes

    def close(self) -> None:
        self.timetables.close()
        self.places.close()


def open_real_data(root: Path | None = None) -> RealData:
    root = root or data_dir()
    places = PlacesCatalog(root / "places.sqlite")
    try:
        timetables = Timetables(root / "timetables.sqlite", places)
    except Exception:
        places.close()
        raise
    return RealData(places, timetables, GtfsProvider(timetables, places), CityTransferProvider())
