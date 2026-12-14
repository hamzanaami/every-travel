import datetime as dt
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from every_travel.models import ConnectionKind, Leg, Mode, Route, TransferBuffers, elapsed
from every_travel.search import check_connection, required_buffer

BUF = TransferBuffers()


def test_leg_rejects_naive_datetimes():
    with pytest.raises(ValidationError):
        Leg(
            id="x", origin="A", destination="B", mode=Mode.TRAIN, carrier="c",
            depart=dt.datetime(2027, 1, 15, 8, 0), arrive=dt.datetime(2027, 1, 15, 9, 0),
            price=Decimal(1), currency="EUR", provider="p",
        )


def test_leg_rejects_arrival_before_departure(leg):
    with pytest.raises(ValidationError):
        leg("x", "A", "B", "09:00", "08:00")


def test_duration_across_timezones(leg):
    # 10:00 Paris (UTC+1) -> 10:00 London (UTC+0) is one hour.
    a = leg("a", "PAR", "LON", "10:00", "10:00", arrive_tz=ZoneInfo("Europe/London"))
    assert a.duration == dt.timedelta(hours=1)


def test_elapsed_is_exact_across_dst_change():
    # Spring forward in Paris on 2027-03-28: 01:30 -> 03:30 local is one real hour.
    paris = ZoneInfo("Europe/Paris")
    start = dt.datetime(2027, 3, 28, 1, 30, tzinfo=paris)
    end = dt.datetime(2027, 3, 28, 3, 30, tzinfo=paris)
    assert end - start == dt.timedelta(hours=2)  # Python's wall-clock arithmetic
    assert elapsed(start, end) == dt.timedelta(hours=1)


def test_buffer_kinds(leg):
    train = leg("t", "A", "B", "08:00", "09:00")
    train2 = leg("t2", "B", "C", "10:00", "11:00")
    flight = leg("f", "B", "C", "12:00", "14:00", mode=Mode.FLIGHT)
    flight2 = leg("f2", "C", "D", "16:00", "18:00", mode=Mode.FLIGHT)
    assert required_buffer(train, train2, BUF) == (ConnectionKind.SELF_TRANSFER, 20)
    assert required_buffer(train, flight, BUF) == (ConnectionKind.SELF_TRANSFER, 120)
    assert required_buffer(flight, flight2, BUF) == (ConnectionKind.SELF_TRANSFER, 120)  # max of both
    landed = leg("f3", "X", "B", "06:00", "07:00", mode=Mode.FLIGHT)
    assert required_buffer(landed, train2, BUF) == (ConnectionKind.SELF_TRANSFER, 90)


def test_same_ticket_is_protected(leg):
    a = leg("a", "A", "B", "08:00", "09:00", mode=Mode.FLIGHT, ticket_id="PNR1")
    b = leg("b", "B", "C", "09:40", "11:00", mode=Mode.FLIGHT, ticket_id="PNR1")
    conn = check_connection(a, b, BUF)
    assert conn is not None and conn.kind is ConnectionKind.PROTECTED and not conn.tight


def test_self_transfer_to_flight_needs_two_hours(leg):
    train = leg("t", "A", "AIR", "06:00", "08:00")
    too_soon = leg("f1", "AIR", "Z", "09:59", "12:00", mode=Mode.FLIGHT)
    just_ok = leg("f2", "AIR", "Z", "10:00", "12:00", mode=Mode.FLIGHT)
    comfy = leg("f3", "AIR", "Z", "11:00", "13:00", mode=Mode.FLIGHT)
    assert check_connection(train, too_soon, BUF) is None
    ok = check_connection(train, just_ok, BUF)
    assert ok is not None and ok.tight and ok.gap_minutes == 120
    relaxed = check_connection(train, comfy, BUF)
    assert relaxed is not None and not relaxed.tight


def test_connection_must_share_node_and_not_go_back_in_time(leg):
    a = leg("a", "A", "B", "08:00", "09:00")
    assert check_connection(a, leg("b", "C", "D", "10:00", "11:00"), BUF) is None
    assert check_connection(a, leg("c", "B", "D", "08:30", "11:00"), BUF) is None


def test_route_validation(leg):
    a = leg("a", "A", "B", "08:00", "09:00")
    with pytest.raises(ValidationError):
        Route(legs=(a, leg("b", "C", "D", "10:00", "11:00")))
    with pytest.raises(ValidationError):
        Route(legs=(a, leg("c", "B", "D", "08:30", "11:00")))


def test_route_totals(leg):
    a = leg("a", "A", "B", "08:00", "09:00", price="10.50")
    b = leg("b", "B", "C", "09:30", "11:00", price="20")
    conn = check_connection(a, b, BUF)
    r = Route(legs=(a, b), connections=(conn,))
    assert r.total_price == Decimal("30.50")
    assert r.duration_minutes == 180
    assert r.tickets == 2 and r.self_transfers == 1
    assert r.criteria == (Decimal("30.50"), 180, 1)
