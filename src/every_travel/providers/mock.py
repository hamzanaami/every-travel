"""Deterministic fake data for Paris -> Casablanca, with Lille and Brussels as alternative hubs.

All carriers, prices and times are invented. The timetable is the same for every date. Ground
fares are marked as estimates, mirroring reality: GTFS feeds give schedules but no fares.

Each leg is defined by its local departure time and its duration; the arrival is computed in the
destination's timezone. That keeps the data right whatever offset tzdata gives Africa/Casablanca
(it can differ from Paris and changes around Ramadan).

What the data is built to show (with default buffers):
- Direct Paris flights exist but cost more (ORY 18:30 is the fastest; CDG 13:00 / ORY 07:00 are dominated).
- TGV to Lille + airport shuttle + low-cost flight from Lille (LIL) is the balanced option.
- Bus to Lille + shuttle + the same flight is the cheapest, with a tight (flagged) bus->shuttle change.
- Eurostar to Brussels + train to BRU airport only leaves 60 min before the BRU flight on separate
  tickets, so the buffer rule rejects it; the Charleroi (CRL) variant is valid but dominated.
- Amsterdam is beyond the default 180 min positioning limit and must not be queried.
"""

from __future__ import annotations

import collections
import datetime as dt
from decimal import Decimal
from zoneinfo import ZoneInfo

from every_travel.models import Leg, Mode, Node, NodeKind

PARIS = "Europe/Paris"
BRUSSELS = "Europe/Brussels"
AMSTERDAM = "Europe/Amsterdam"
CASABLANCA = "Africa/Casablanca"

NODES: tuple[Node, ...] = (
    Node(id="PAR_NORD", name="Paris Gare du Nord", kind=NodeKind.STATION, lat=48.8809, lon=2.3553, city_group="PAR", timezone=PARIS),
    Node(id="PAR_BERCY", name="Paris Bercy Seine bus station", kind=NodeKind.BUS_STATION, lat=48.8386, lon=2.3826, city_group="PAR", timezone=PARIS),
    Node(id="CDG", iata="CDG", name="Paris Charles de Gaulle", kind=NodeKind.AIRPORT, lat=49.0097, lon=2.5479, city_group="PAR", timezone=PARIS),
    Node(id="ORY", iata="ORY", name="Paris Orly", kind=NodeKind.AIRPORT, lat=48.7262, lon=2.3652, city_group="PAR", timezone=PARIS),
    Node(id="LIL_EUR", name="Lille Europe", kind=NodeKind.STATION, lat=50.6392, lon=3.0755, city_group="LIL", timezone=PARIS),
    Node(id="LIL", iata="LIL", name="Lille Lesquin airport", kind=NodeKind.AIRPORT, lat=50.5633, lon=3.0869, city_group="LIL", timezone=PARIS),
    Node(id="BRU_MIDI", name="Bruxelles-Midi", kind=NodeKind.STATION, lat=50.8357, lon=4.3363, city_group="BRU", timezone=BRUSSELS),
    Node(id="BRU", iata="BRU", name="Brussels Airport", kind=NodeKind.AIRPORT, lat=50.9010, lon=4.4844, city_group="BRU", timezone=BRUSSELS),
    Node(id="CRL", iata="CRL", name="Brussels South Charleroi", kind=NodeKind.AIRPORT, lat=50.4592, lon=4.4538, city_group="BRU", timezone=BRUSSELS),
    Node(id="AMS", iata="AMS", name="Amsterdam Schiphol", kind=NodeKind.AIRPORT, lat=52.3105, lon=4.7683, city_group="AMS", timezone=AMSTERDAM),
    Node(id="CMN", iata="CMN", name="Casablanca Mohammed V", kind=NodeKind.AIRPORT, lat=33.3675, lon=-7.5898, city_group="CAS", timezone=CASABLANCA),
)

# Display names of the city groups.
CITY_NAMES: dict[str, str] = {
    "PAR": "Paris",
    "LIL": "Lille",
    "BRU": "Brussels",
    "AMS": "Amsterdam",
    "CAS": "Casablanca",
}

# Typical fastest reach time (minutes) from a city group to nodes outside it.
REACH: dict[str, dict[str, int]] = {
    "PAR": {"LIL_EUR": 62, "BRU_MIDI": 82, "LIL": 100, "BRU": 115, "CRL": 150, "AMS": 200},
    "CAS": {},
}

# (id, origin, destination, mode, carrier, local departure "HH:MM", duration minutes, price EUR, estimate)
_TIMETABLE: tuple[tuple[str, str, str, Mode, str, str, int, str, bool], ...] = (
    # Direct flights from Paris
    ("F-ORY-0700", "ORY", "CMN", Mode.FLIGHT, "Mock Atlas Air", "07:00", 180, "260", False),
    ("F-CDG-1300", "CDG", "CMN", Mode.FLIGHT, "Mock Atlas Air", "13:00", 185, "190", False),
    ("F-ORY-1830", "ORY", "CMN", Mode.FLIGHT, "Mock Budget Air", "18:30", 180, "175", False),
    # Flights from alternative hubs
    ("F-LIL-1130", "LIL", "CMN", Mode.FLIGHT, "Mock Budget Air", "11:30", 185, "59", False),
    ("F-CRL-1200", "CRL", "CMN", Mode.FLIGHT, "Mock Budget Air", "12:00", 195, "49", False),
    ("F-BRU-0940", "BRU", "CMN", Mode.FLIGHT, "Mock Atlas Air", "09:40", 200, "120", False),
    ("F-AMS-1000", "AMS", "CMN", Mode.FLIGHT, "Mock Budget Air", "10:00", 210, "35", False),
    # Positioning: Paris -> Lille
    ("T-NORD-LIL-0716", "PAR_NORD", "LIL_EUR", Mode.TRAIN, "Mock Rail", "07:16", 62, "29", True),
    ("T-NORD-LIL-0816", "PAR_NORD", "LIL_EUR", Mode.TRAIN, "Mock Rail", "08:16", 62, "35", True),
    ("B-BERCY-LIL-0600", "PAR_BERCY", "LIL_EUR", Mode.BUS, "Mock Coach", "06:00", 150, "12", True),
    # Lille Europe -> Lille airport shuttle
    ("S-LIL-0830", "LIL_EUR", "LIL", Mode.GROUND_TRANSFER, "Mock Shuttle", "08:30", 25, "8", True),
    ("S-LIL-0900", "LIL_EUR", "LIL", Mode.GROUND_TRANSFER, "Mock Shuttle", "09:00", 25, "8", True),
    ("S-LIL-0930", "LIL_EUR", "LIL", Mode.GROUND_TRANSFER, "Mock Shuttle", "09:30", 25, "8", True),
    ("S-LIL-1000", "LIL_EUR", "LIL", Mode.GROUND_TRANSFER, "Mock Shuttle", "10:00", 25, "8", True),
    # Positioning: Paris -> Brussels, then to BRU (too tight) or CRL
    ("T-NORD-BRU-0625", "PAR_NORD", "BRU_MIDI", Mode.TRAIN, "Mock Rail", "06:25", 82, "45", True),
    ("T-MIDI-BRU-0805", "BRU_MIDI", "BRU", Mode.TRAIN, "Mock Rail BE", "08:05", 20, "10", True),
    ("T-MIDI-BRU-0820", "BRU_MIDI", "BRU", Mode.TRAIN, "Mock Rail BE", "08:20", 20, "10", True),
    ("B-MIDI-CRL-0830", "BRU_MIDI", "CRL", Mode.GROUND_TRANSFER, "Mock Shuttle", "08:30", 60, "17", True),
    # Paris -> Amsterdam (out of positioning range by default)
    ("T-NORD-AMS-0613", "PAR_NORD", "AMS", Mode.TRAIN, "Mock Rail", "06:13", 197, "39", True),
)


class MockProvider:
    """In-memory provider over the fixed timetable above. Records calls for cache/quota tests.

    With `include_flights=False` it serves only nodes and ground legs, so a real flight provider
    (Duffel) can supply the flights.
    """

    name = "mock"
    modes = frozenset(Mode)

    def __init__(self, *, include_flights: bool = True) -> None:
        self._nodes = {n.id: n for n in NODES}
        self.include_flights = include_flights
        # Recent calls, for tests. Bounded: the web app keeps one provider for the process lifetime.
        self.calls: collections.deque[tuple[str, str, dt.date]] = collections.deque(maxlen=1000)

    def supports(self, origin: Node, destination: Node) -> bool:
        return origin.id in self._nodes and destination.id in self._nodes

    async def get_node(self, node_id: str) -> Node | None:
        return self._nodes.get(node_id)

    async def nodes_in_group(self, city_group: str) -> list[Node]:
        return [n for n in NODES if n.city_group == city_group]

    async def nodes_near(self, city_group: str, max_minutes: int) -> list[tuple[Node, int]]:
        reach = REACH.get(city_group, {})
        return [(self._nodes[nid], m) for nid, m in reach.items() if m <= max_minutes]

    async def search_legs(self, origin: Node, destination: Node, date: dt.date) -> list[Leg]:
        self.calls.append((origin.id, destination.id, date))
        legs = []
        for lid, o, d, mode, carrier, dep, minutes, price, estimate in _TIMETABLE:
            if (o, d) != (origin.id, destination.id):
                continue
            if mode is Mode.FLIGHT and not self.include_flights:
                continue
            hour, minute = (int(x) for x in dep.split(":"))
            depart = dt.datetime.combine(date, dt.time(hour, minute), tzinfo=ZoneInfo(origin.timezone))
            # Aware arithmetic is wall-clock in Python; go via UTC to add elapsed time exactly.
            arrive = (depart.astimezone(dt.UTC) + dt.timedelta(minutes=minutes)).astimezone(
                ZoneInfo(destination.timezone)
            )
            legs.append(
                Leg(
                    id=f"{lid}@{date.isoformat()}",
                    origin=o,
                    destination=d,
                    mode=mode,
                    carrier=carrier,
                    depart=depart,
                    arrive=arrive,
                    price=Decimal(price),
                    currency="EUR",
                    provider=self.name,
                    fare_is_estimate=estimate,
                )
            )
        return legs
