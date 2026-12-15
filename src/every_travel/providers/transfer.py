"""Estimated ground transfers between two nodes of the same city (station <-> airport, ...).

No feed has the airport shuttles, metro or taxis, so without these a train can never connect to a
flight in a hub city. Times and prices are rough estimates (constants from Gemini input #9) and
always flagged `fare_is_estimate`.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from zoneinfo import ZoneInfo

from ..data.places import haversine_km
from ..models import Leg, Mode, Node

FIRST = dt.time(5, 0)
LAST = dt.time(23, 30)
EVERY_MINUTES = 15
BASE_MINUTES = 20
SPEED_KMH = 25.0  # first CITY_KM: streets
CITY_KM = 10.0
HIGHWAY_KMH = 70.0  # beyond: a port or airport outside town (Tanger Med is ~30 km out)
BASE_PRICE = 3.0
PRICE_PER_KM = 0.60
MAX_KM = 100.0  # beyond this it isn't a city transfer


def transfer_minutes(km: float) -> int:
    city = min(km, CITY_KM)
    return round(BASE_MINUTES + city / SPEED_KMH * 60 + (km - city) / HIGHWAY_KMH * 60)


class CityTransferProvider:
    name = "transfer"
    modes = frozenset({Mode.GROUND_TRANSFER})

    def supports(self, origin: Node, destination: Node) -> bool:
        return (
            origin.id != destination.id
            and origin.city_group == destination.city_group
            and haversine_km(origin.lat, origin.lon, destination.lat, destination.lon) <= MAX_KM
        )

    async def get_node(self, node_id: str) -> Node | None:
        return None

    async def nodes_in_group(self, city_group: str) -> list[Node]:
        return []

    async def nodes_near(self, city_group: str, max_minutes: int) -> list[tuple[Node, int]]:
        return []

    async def search_legs(self, origin: Node, destination: Node, date: dt.date) -> list[Leg]:
        if not self.supports(origin, destination):
            return []
        km = haversine_km(origin.lat, origin.lon, destination.lat, destination.lon)
        duration = dt.timedelta(minutes=transfer_minutes(km))
        price = Decimal(max(1, round(BASE_PRICE + PRICE_PER_KM * km)))
        tz = ZoneInfo(origin.timezone)
        legs = []
        t = dt.datetime.combine(date, FIRST, tzinfo=tz)
        last = dt.datetime.combine(date, LAST, tzinfo=tz)
        while t <= last:
            legs.append(Leg(
                id=f"xfer:{origin.id}:{destination.id}:{t:%Y%m%d%H%M}",
                origin=origin.id, destination=destination.id, mode=Mode.GROUND_TRANSFER,
                carrier="Shuttle/taxi (estimate)", depart=t,
                arrive=(t.astimezone(dt.UTC) + duration).astimezone(ZoneInfo(destination.timezone)),
                price=price, currency="EUR", provider=self.name, fare_is_estimate=True,
            ))
            t = (t.astimezone(dt.UTC) + dt.timedelta(minutes=EVERY_MINUTES)).astimezone(tz)
        return legs
