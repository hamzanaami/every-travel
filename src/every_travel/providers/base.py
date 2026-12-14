"""Provider interface: every data source (Duffel, Navitia, GTFS, mock) implements this."""

from __future__ import annotations

import datetime as dt
from typing import Protocol, runtime_checkable

from every_travel.models import Leg, Mode, Node


class ProviderError(Exception):
    """A provider failed in a way the search can survive (it records it and moves on)."""


class QuotaExceeded(ProviderError):
    """The provider's call budget for this search (or period) is used up."""


@runtime_checkable
class Provider(Protocol):
    """A source of nodes and timetabled, priced legs.

    Implementations should be cheap to ask ``supports`` (no I/O): the engine uses it to avoid
    spending quota on pairs a provider can never serve (e.g. a flight API for two train stations).
    """

    name: str
    modes: frozenset[Mode]

    def supports(self, origin: Node, destination: Node) -> bool: ...

    async def get_node(self, node_id: str) -> Node | None: ...

    async def nodes_in_group(self, city_group: str) -> list[Node]: ...

    async def nodes_near(self, city_group: str, max_minutes: int) -> list[tuple[Node, int]]:
        """Nodes outside ``city_group`` reachable from it within ``max_minutes``.

        Returns (node, typical fastest reach time in minutes). Candidate expansion ranks by reach
        time, not distance: a hub 220 km away by TGV can beat one 60 km away by slow bus.
        """
        ...

    async def search_legs(self, origin: Node, destination: Node, date: dt.date) -> list[Leg]: ...
