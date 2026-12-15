"""Core domain models.

Conventions:
- All datetimes are timezone-aware (pydantic ``AwareDatetime``). Elapsed time always goes through
  ``elapsed()`` (via UTC), which is exact across timezones and DST changes.
- Money is ``Decimal`` plus an ISO 4217 currency code. A route only totals legs in one currency;
  currency conversion is out of scope for the skeleton.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


def elapsed(start: dt.datetime, end: dt.datetime) -> dt.timedelta:
    """Exact elapsed time between two aware datetimes.

    Python subtracts datetimes that share a tzinfo object by wall clock, ignoring DST changes
    (e.g. a 01:30 -> 03:30 trip on the spring-forward night would count 2h, not 1h). Converting
    to UTC first makes it exact.
    """
    return end.astimezone(dt.UTC) - start.astimezone(dt.UTC)


class Mode(StrEnum):
    TRAIN = "train"
    BUS = "bus"
    FLIGHT = "flight"
    FERRY = "ferry"
    GROUND_TRANSFER = "ground_transfer"  # shuttle, metro, taxi between stations/airports


# Modes a traveller can choose; GROUND_TRANSFER only links two of them inside a city.
RIDE_MODES = frozenset({Mode.TRAIN, Mode.BUS, Mode.FLIGHT, Mode.FERRY})


class NodeKind(StrEnum):
    CITY = "city"
    STATION = "station"
    BUS_STATION = "bus_station"
    AIRPORT = "airport"
    PORT = "port"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Node(_Frozen):
    """A place a leg can start or end at."""

    id: str
    name: str
    kind: NodeKind
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    city_group: str = Field(description="Metro area code, e.g. PAR groups Gare du Nord, CDG and ORY.")
    timezone: str = Field(description="IANA timezone, e.g. Europe/Paris.")
    iata: str | None = Field(default=None, description="IATA code for airports, used by flight APIs.")


class Leg(_Frozen):
    """One timetabled movement between two nodes, bought from one provider."""

    id: str
    origin: str = Field(description="Node id")
    destination: str = Field(description="Node id")
    mode: Mode
    carrier: str
    depart: AwareDatetime
    arrive: AwareDatetime
    price: Decimal = Field(ge=0)
    currency: str = Field(min_length=3, max_length=3)
    provider: str
    ticket_id: str | None = Field(
        default=None,
        description="Legs sharing a ticket_id (same provider) are one booking with a protected "
        "connection. None means this leg is its own ticket.",
    )
    ticket_seq: int = Field(default=0, ge=0, description="Position of this leg within its ticket.")
    ticket_legs: int = Field(
        default=1,
        ge=1,
        description="Number of legs in the ticket. A multi-leg ticket is priced as a whole (price on "
        "its first leg, 0 on the others) and must be used in full, in order.",
    )
    fare_is_estimate: bool = False

    @model_validator(mode="after")
    def _check(self) -> Leg:
        if self.origin == self.destination:
            raise ValueError("leg origin and destination must differ")
        if self.ticket_seq >= self.ticket_legs:
            raise ValueError("ticket_seq must be lower than ticket_legs")
        if self.ticket_legs > 1 and self.ticket_id is None:
            raise ValueError("a multi-leg ticket needs a ticket_id")
        if elapsed(self.depart, self.arrive) <= dt.timedelta(0):
            raise ValueError("leg must arrive after it departs")
        return self

    @property
    def duration(self) -> dt.timedelta:
        return elapsed(self.depart, self.arrive)

    @property
    def ticket_key(self) -> tuple[str, str]:
        return (self.provider, self.ticket_id or f"leg:{self.id}")

    @property
    def starts_ticket(self) -> bool:
        return self.ticket_seq == 0

    @property
    def ends_ticket(self) -> bool:
        return self.ticket_seq == self.ticket_legs - 1

    def continues_ticket(self, prev: Leg) -> bool:
        """True if this leg is the next leg of ``prev``'s multi-leg ticket."""
        return self.ticket_key == prev.ticket_key and self.ticket_seq == prev.ticket_seq + 1


class ConnectionKind(StrEnum):
    PROTECTED = "protected"  # same ticket: the carrier rebooks a missed connection
    SELF_TRANSFER = "self_transfer"  # separate tickets: a missed connection is the traveller's loss


class Connection(_Frozen):
    at_node: str
    kind: ConnectionKind
    gap_minutes: int
    required_minutes: int
    tight: bool = False


class Route(_Frozen):
    """An ordered chain of legs from the origin group to the destination group."""

    legs: tuple[Leg, ...] = Field(min_length=1)
    connections: tuple[Connection, ...] = ()

    @model_validator(mode="after")
    def _check(self) -> Route:
        for a, b in zip(self.legs, self.legs[1:]):
            if a.destination != b.origin:
                raise ValueError(f"legs {a.id} and {b.id} do not meet at the same node")
            if elapsed(a.arrive, b.depart) < dt.timedelta(0):
                raise ValueError(f"leg {b.id} departs before {a.id} arrives")
            if not a.ends_ticket and not b.continues_ticket(a):
                raise ValueError(f"leg {a.id} is part of a multi-leg ticket that must be used in full")
            if a.ends_ticket and not b.starts_ticket:
                raise ValueError(f"leg {b.id} cannot be boarded mid-ticket")
        if not self.legs[0].starts_ticket or not self.legs[-1].ends_ticket:
            raise ValueError("a route must start and end on whole tickets")
        if len({leg.currency for leg in self.legs}) != 1:
            raise ValueError("all legs of a route must share one currency")
        if self.connections and len(self.connections) != len(self.legs) - 1:
            raise ValueError("need exactly one connection per pair of consecutive legs")
        return self

    @property
    def depart(self) -> AwareDatetime:
        return self.legs[0].depart

    @property
    def arrive(self) -> AwareDatetime:
        return self.legs[-1].arrive

    @property
    def duration(self) -> dt.timedelta:
        return elapsed(self.depart, self.arrive)

    @property
    def duration_minutes(self) -> int:
        return int(self.duration.total_seconds() // 60)

    @property
    def total_price(self) -> Decimal:
        return sum((leg.price for leg in self.legs), Decimal(0))

    @property
    def currency(self) -> str:
        return self.legs[0].currency

    @property
    def tickets(self) -> int:
        return len({leg.ticket_key for leg in self.legs})

    @property
    def self_transfers(self) -> int:
        return sum(1 for c in self.connections if c.kind is ConnectionKind.SELF_TRANSFER)

    @property
    def has_estimated_fares(self) -> bool:
        return any(leg.fare_is_estimate for leg in self.legs)

    @property
    def node_path(self) -> tuple[str, ...]:
        return (self.legs[0].origin, *(leg.destination for leg in self.legs))

    @property
    def criteria(self) -> tuple[Decimal, int, int]:
        """The vector minimized by the Pareto filter: (price, minutes, self-transfers)."""
        return (self.total_price, self.duration_minutes, self.self_transfers)


class TransferBuffers(_Frozen):
    """Minimum connection times, in minutes. Separate tickets need far more slack."""

    protected: int = Field(default=0, ge=0, description="Same ticket; the carrier's own MCT applies.")
    self_ground: int = Field(default=20, ge=0, description="Ground leg to ground leg, separate tickets.")
    self_to_flight: int = Field(default=120, ge=0, description="Any leg to a flight: check-in, security.")
    self_from_flight: int = Field(default=90, ge=0, description="Flight to any leg: deplaning, bags.")
    self_to_ferry: int = Field(default=60, ge=0, description="Any leg to a ferry: port check-in, passports.")
    tight_margin: int = Field(default=15, ge=0, description="Self-transfers within this of the minimum are flagged.")


class SearchRequest(_Frozen):
    origin: str = Field(description="City group code, e.g. PAR")
    destination: str = Field(description="City group code, e.g. CAS")
    date: dt.date
    max_positioning_minutes: int = Field(
        default=180, ge=0, description="Only consider alternative hubs reachable within this time."
    )
    max_candidates_per_side: int = Field(default=8, ge=0)
    max_legs: int = Field(
        default=6, ge=1, le=8,
        description="Most rides per trip: 1 = direct. Transfers inside a city (shuttle, taxi) don't count.",
    )
    modes: frozenset[Mode] = Field(
        default=RIDE_MODES,
        description="Allowed kinds of transport. Transfers inside a city are always allowed.",
    )
    max_days: int = Field(
        default=4, ge=1, le=7,
        description="Long ground trips (corridor search) may arrive up to this many days after `date`.",
    )
    max_routes: int = Field(
        default=5000, ge=1, description="Cap on stitched candidate routes before Pareto filtering."
    )
    buffers: TransferBuffers = TransferBuffers()
    value_of_time_per_hour: Decimal = Field(
        default=Decimal(15), ge=0, description="Used only to pick the 'balanced' label."
    )
    self_transfer_penalty: Decimal = Field(
        default=Decimal(0), ge=0, description="Added per self-transfer when picking 'balanced'."
    )

    @model_validator(mode="after")
    def _some_ride_mode(self) -> SearchRequest:
        if not self.modes & RIDE_MODES:
            raise ValueError("choose at least one kind of transport (train, bus, flight or ferry)")
        return self

    def allows(self, mode: Mode) -> bool:
        return mode is Mode.GROUND_TRANSFER or mode in self.modes


class Label(StrEnum):
    CHEAPEST = "cheapest"
    FASTEST = "fastest"
    BALANCED = "balanced"


class RouteOption(_Frozen):
    route: Route
    labels: frozenset[Label] = frozenset()
    warnings: tuple[str, ...] = ()
    summary: str


class ProviderStats(_Frozen):
    provider: str
    queries: int = 0
    cache_hits: int = 0
    skipped_by_quota: int = 0
    errors: int = 0
    legs: int = 0
    last_error: str | None = None


class SearchStats(_Frozen):
    candidate_nodes: tuple[str, ...] = ()
    routes_considered: int = 0
    connections_rejected: int = 0
    routes_on_front: int = 0
    corridors: tuple[str, ...] = Field(default=(), description="City chains tried by the multi-hub search.")


class SearchResult(_Frozen):
    request: SearchRequest
    options: tuple[RouteOption, ...]
    nearby_dates: tuple[dt.date, ...] = Field(
        default=(), description="When nothing is found: the closest days before and after that have a route.",
    )
    warnings: tuple[str, ...] = ()
    providers: tuple[ProviderStats, ...] = ()
    stats: SearchStats = SearchStats()
