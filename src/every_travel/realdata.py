"""Open the real-data providers (places + timetables) for the CLI and the web app."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .data.places import PlacesCatalog
from .data.sources import SOURCES, data_dir
from .providers.gtfs import GtfsProvider, Timetables
from .providers.transfer import CityTransferProvider


@dataclass
class RealData:
    places: PlacesCatalog
    timetables: Timetables
    gtfs: GtfsProvider
    transfer: CityTransferProvider

    def resolve_group(self, query: str) -> str:
        """A group id as typed ('paris'), else the biggest city whose name starts with `query`."""
        q = query.strip()
        if self.places.group(q) is not None or q in self.timetables.extra_groups:
            return q
        found = self.places.search_groups(q, limit=1)
        if not found:
            raise ValueError(f"no city matches {query!r}")
        return found[0].id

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
