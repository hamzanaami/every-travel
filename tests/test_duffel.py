"""DuffelProvider tests: no network. HTTP is served by httpx.MockTransport from fixture JSON."""

import datetime as dt
import email.utils
import json
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from every_travel.models import Mode, SearchRequest
from every_travel.providers.base import ProviderError, QuotaExceeded
from every_travel.providers.duffel import (
    DuffelConfigError,
    DuffelProvider,
    is_test_token,
    offers_to_legs,
    token_from_env,
)
from every_travel.providers.gateway import ProviderGateway
from every_travel.providers.mock import NODES, MockProvider
from every_travel.search import SearchEngine

N = {n.id: n for n in NODES}
DATE = dt.date(2027, 1, 15)
FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "duffel_offer_request_ory_cmn.json").read_text())
TOKEN = "duffel_test_not_a_real_token"
NOW = dt.datetime(2027, 1, 1, 10, 0, tzinfo=dt.UTC)


def make_provider(handler, **kwargs):
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    client = httpx.AsyncClient(base_url="https://api.duffel.com", transport=httpx.MockTransport(handler))
    provider = DuffelProvider(TOKEN, client=client, sleep=fake_sleep, now=lambda: NOW, **kwargs)
    return provider, sleeps


def ok(_request):
    return httpx.Response(201, json=FIXTURE)


def error(status, code, *, headers=None):
    body = {"errors": [{"type": "x", "code": code, "title": "t", "message": f"{code} happened"}], "meta": {"status": status}}
    return httpx.Response(status, json=body, headers=headers or {})


# -- mapping -----------------------------------------------------------------------------------


def test_offers_map_to_legs_one_ticket_per_offer():
    legs = offers_to_legs(FIXTURE["data"]["offers"], origin=N["ORY"], destination=N["CMN"], limit=50)
    by_ticket: dict[str, list] = {}
    for leg in legs:
        by_ticket.setdefault(leg.ticket_id, []).append(leg)
    # The wrong-airport and malformed offers are skipped; cheapest first.
    assert list(by_ticket) == ["off_via_mad", "off_direct"]

    direct = by_ticket["off_direct"][0]
    assert (direct.origin, direct.destination, direct.mode) == ("ORY", "CMN", Mode.FLIGHT)
    assert direct.price == Decimal("120.50") and direct.currency == "EUR"
    assert direct.depart == dt.datetime(2027, 1, 15, 18, 30, tzinfo=ZoneInfo("Europe/Paris"))
    assert direct.arrive == dt.datetime(2027, 1, 15, 20, 30, tzinfo=ZoneInfo("Africa/Casablanca"))
    assert direct.carrier == "Duffel Airways ZZ101"
    assert (direct.ticket_seq, direct.ticket_legs) == (0, 1)

    first, second = by_ticket["off_via_mad"]
    assert (first.origin, first.destination, second.origin, second.destination) == ("ORY", "MAD", "MAD", "CMN")
    assert first.price == Decimal("89.00") and second.price == Decimal(0)  # offer priced as a whole
    assert (first.ticket_seq, second.ticket_seq, second.ticket_legs) == (0, 1, 2)
    assert first.provider == "duffel" and not first.fare_is_estimate


def test_limit_keeps_cheapest_offers():
    legs = offers_to_legs(FIXTURE["data"]["offers"], origin=N["ORY"], destination=N["CMN"], limit=1)
    assert {leg.ticket_id for leg in legs} == {"off_via_mad"}


def test_supports_only_airport_pairs_across_groups():
    provider, _ = make_provider(ok)
    assert provider.supports(N["ORY"], N["CMN"])
    assert not provider.supports(N["PAR_NORD"], N["CMN"])  # station
    assert not provider.supports(N["ORY"], N["CDG"])  # same city group


def test_token_helpers():
    assert token_from_env({"DUFFEL_ACCESS_TOKEN": "  "}) is None
    assert token_from_env({"DUFFEL_ACCESS_TOKEN": TOKEN}) == TOKEN
    assert is_test_token(TOKEN) and not is_test_token("duffel_live_x")
    with pytest.raises(DuffelConfigError):
        DuffelProvider("")


# -- HTTP --------------------------------------------------------------------------------------


async def test_request_shape():
    seen = {}

    def handler(request: httpx.Request):
        seen["request"] = request
        return ok(request)

    provider, _ = make_provider(handler)
    legs = await provider.search_legs(N["ORY"], N["CMN"], DATE)
    req = seen["request"]
    assert req.method == "POST" and req.url.path == "/air/offer_requests"
    assert req.url.params["return_offers"] == "true" and req.url.params["supplier_timeout"] == "20000"
    assert req.headers["Authorization"] == f"Bearer {TOKEN}"
    assert req.headers["Duffel-Version"] == "v2"
    assert req.headers["Accept"] == "application/json"
    body = json.loads(req.content)["data"]
    assert body["slices"] == [{"origin": "ORY", "destination": "CMN", "departure_date": "2027-01-15"}]
    assert body["passengers"] == [{"type": "adult"}]
    assert len(legs) == 3


async def test_429_retries_when_reset_is_soon():
    calls = []
    reset = email.utils.format_datetime(NOW + dt.timedelta(seconds=3), usegmt=True)

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return error(429, "rate_limit_exceeded", headers={"ratelimit-reset": reset})
        return ok(request)

    provider, sleeps = make_provider(handler)
    assert await provider.search_legs(N["ORY"], N["CMN"], DATE)
    assert len(calls) == 2 and sleeps == [3.0]


async def test_429_with_distant_reset_raises_quota():
    reset = email.utils.format_datetime(NOW + dt.timedelta(minutes=5), usegmt=True)
    provider, sleeps = make_provider(lambda r: error(429, "rate_limit_exceeded", headers={"ratelimit-reset": reset}))
    with pytest.raises(QuotaExceeded, match="rate_limit_exceeded"):
        await provider.search_legs(N["ORY"], N["CMN"], DATE)
    assert sleeps == []


async def test_401_is_a_config_error_with_readable_message():
    provider, _ = make_provider(lambda r: error(401, "invalid_authorization_header"))
    with pytest.raises(DuffelConfigError, match="invalid_authorization_header"):
        await provider.search_legs(N["ORY"], N["CMN"], DATE)


async def test_503_then_success_is_retried():
    calls = []

    def handler(request):
        calls.append(request)
        return error(503, "service_unavailable") if len(calls) == 1 else ok(request)

    provider, sleeps = make_provider(handler)
    assert await provider.search_legs(N["ORY"], N["CMN"], DATE)
    assert len(calls) == 2 and len(sleeps) == 1


async def test_502_is_not_retried():
    calls = []

    def handler(request):
        calls.append(request)
        return error(502, "airline_internal")

    provider, _ = make_provider(handler)
    with pytest.raises(ProviderError, match="HTTP 502"):
        await provider.search_legs(N["ORY"], N["CMN"], DATE)
    assert len(calls) == 1


async def test_timeout_becomes_provider_error():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    provider, _ = make_provider(handler)
    with pytest.raises(ProviderError, match="timed out"):
        await provider.search_legs(N["ORY"], N["CMN"], DATE)


async def test_gateway_surfaces_auth_error_in_search_warnings():
    provider, _ = make_provider(lambda r: error(401, "expired_access_token"))
    engine = SearchEngine([MockProvider(include_flights=False), ProviderGateway(provider)])
    result = await engine.search(SearchRequest(origin="PAR", destination="CAS", date=DATE))
    assert any("expired_access_token" in w for w in result.warnings)


# -- search integration ------------------------------------------------------------------------


def _routes_handler(request: httpx.Request):
    """Serve the fixture for ORY->CMN; no offers for any other airport pair."""
    s = json.loads(request.content)["data"]["slices"][0]
    if (s["origin"], s["destination"]) == ("ORY", "CMN"):
        return ok(request)
    return httpx.Response(201, json={"data": {"offers": []}})


async def test_search_with_duffel_flights_and_mock_ground_legs():
    provider, _ = make_provider(_routes_handler)
    gateway = ProviderGateway(provider)
    engine = SearchEngine([MockProvider(include_flights=False), gateway])
    result = await engine.search(SearchRequest(origin="PAR", destination="CAS", date=DATE))

    tickets = [tuple(leg.ticket_id for leg in o.route.legs) for o in result.options]
    assert ("off_direct",) in tickets
    assert ("off_via_mad", "off_via_mad") in tickets  # used in full, as one ticket
    via_mad = next(o for o in result.options if o.route.legs[0].ticket_id == "off_via_mad")
    assert via_mad.route.self_transfers == 0 and via_mad.route.tickets == 1
    assert via_mad.route.total_price == Decimal("89.00")
    # Duffel is only asked about airport pairs; the ground legs stay with the mock.
    assert gateway.queries > 0
    assert all(leg.mode is Mode.FLIGHT for o in result.options for leg in o.route.legs if leg.provider == "duffel")


# -- pacing ------------------------------------------------------------------------------------


def _limited(remaining, reset_in_s):
    reset = email.utils.format_datetime(NOW + dt.timedelta(seconds=reset_in_s), usegmt=True)
    return {"ratelimit-limit": "60", "ratelimit-remaining": str(remaining), "ratelimit-reset": reset}


async def test_waits_for_reset_when_no_request_is_left():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(201, json=FIXTURE, headers=_limited(0, 4))

    provider, sleeps = make_provider(handler)
    await provider.search_legs(N["ORY"], N["CMN"], DATE)
    assert sleeps == []  # the first request goes straight out
    await provider.search_legs(N["ORY"], N["CMN"], DATE)
    assert sleeps == [4.0] and len(calls) == 2  # paused instead of earning a 429


async def test_distant_reset_reports_quota_without_sending():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(201, json=FIXTURE, headers=_limited(0, 300))

    provider, sleeps = make_provider(handler)
    await provider.search_legs(N["ORY"], N["CMN"], DATE)
    with pytest.raises(QuotaExceeded, match="resets in 300 s"):
        await provider.search_legs(N["ORY"], N["CMN"], DATE)
    assert len(calls) == 1 and sleeps == []


async def test_requests_left_are_sent_without_waiting():
    provider, sleeps = make_provider(lambda r: httpx.Response(201, json=FIXTURE, headers=_limited(5, 30)))
    for _ in range(3):
        await provider.search_legs(N["ORY"], N["CMN"], DATE)
    assert sleeps == []


async def test_at_most_two_requests_in_flight():
    import asyncio

    active = peak = 0

    async def handler(request):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return httpx.Response(201, json={"data": {"offers": []}})

    provider, _ = make_provider(handler)
    pairs = [(N[a], N["CMN"]) for a in ("ORY", "CDG", "LIL", "BRU")]
    await asyncio.gather(*(provider.search_legs(a, b, DATE) for a, b in pairs * 2))
    assert peak == 2


async def test_duffel_is_only_asked_about_main_hops():
    asked = []

    def handler(request):
        s = json.loads(request.content)["data"]["slices"][0]
        asked.append((s["origin"], s["destination"]))
        return _routes_handler(request)

    provider, _ = make_provider(handler)
    engine = SearchEngine([MockProvider(include_flights=False), ProviderGateway(provider)])
    await engine.search(SearchRequest(origin="PAR", destination="CAS", date=DATE))
    assert ("ORY", "CMN") in asked and ("LIL", "CMN") in asked  # main hops, from hubs too
    # Positioning hops (Paris airports -> a hub near Paris) are left to ground transport.
    assert not [(o, d) for o, d in asked if o in ("CDG", "ORY") and d in ("LIL", "BRU", "CRL", "AMS")]
