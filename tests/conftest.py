import datetime as dt
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from every_travel.models import Leg, Mode

PARIS = ZoneInfo("Europe/Paris")
DATE = dt.date(2027, 1, 15)


def make_leg(
    lid: str,
    origin: str,
    destination: str,
    depart: str,
    arrive: str,
    *,
    mode: Mode = Mode.TRAIN,
    price: str = "10",
    ticket_id: str | None = None,
    tz: dt.tzinfo = PARIS,
    arrive_tz: dt.tzinfo | None = None,
    date: dt.date = DATE,
) -> Leg:
    def at(hhmm: str, zone: dt.tzinfo = tz) -> dt.datetime:
        h, m = (int(x) for x in hhmm.split(":"))
        return dt.datetime.combine(date, dt.time(h, m), tzinfo=zone)

    return Leg(
        id=lid,
        origin=origin,
        destination=destination,
        mode=mode,
        carrier="Test",
        depart=at(depart),
        arrive=at(arrive, arrive_tz or tz),
        price=Decimal(price),
        currency="EUR",
        provider="test",
        ticket_id=ticket_id,
    )


@pytest.fixture
def leg():
    return make_leg
