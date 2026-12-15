from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from every_travel.cli import ConfigError
from every_travel.providers.duffel import DuffelProvider
from every_travel.providers.mock import MockProvider
from every_travel.web import app as web

QUERY = {"origin": "PAR", "destination": "CAS", "date": "2027-01-15"}


@pytest.fixture
def client():
    slots, notes = web.build_slots(use_duffel=False, allow_live=False, token=None)
    with TestClient(web.create_app(slots, notes)) as c:
        yield c


def test_index_and_static_are_served_with_csp(client):
    page = client.get("/")
    assert page.status_code == 200 and "every<span>-</span>travel" in page.text
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/app.css").status_code == 200


def test_health(client):
    body = client.get("/api/health").json()
    assert body["status"] == "ok" and body["providers"] == ["mock"]


def test_places_list_city_groups(client):
    places = {p["code"]: p for p in client.get("/api/places").json()}
    assert places["PAR"]["name"] == "Paris" and places["CAS"]["name"] == "Casablanca"
    assert {n["id"] for n in places["PAR"]["nodes"]} == {"PAR_NORD", "PAR_BERCY", "CDG", "ORY"}


def test_search_returns_the_mock_pareto_front(client):
    res = client.post("/api/search", json=QUERY)
    assert res.status_code == 200
    body = res.json()
    got = [(Decimal(o["price"]), o["duration_minutes"], o["self_transfers"], o["labels"]) for o in body["options"]]
    assert got == [
        (Decimal(79), 515, 2, ["cheapest"]),
        (Decimal(96), 439, 2, ["balanced"]),
        (Decimal(175), 180, 0, ["fastest"]),
    ]
    assert body["notes"] and "invented" in body["notes"][0]
    # Every node a leg touches is in the lookup, so the UI can show names.
    used = {n for o in body["options"] for leg in o["legs"] for n in (leg["origin"], leg["destination"])}
    assert used <= set(body["nodes"])
    # Times keep their local offsets: the ORY flight leaves 18:30 Paris time.
    fastest = body["options"][2]
    assert fastest["depart"].startswith("2027-01-15T18:30:00+01:00")


def test_value_of_time_moves_the_balanced_label(client):
    body = client.post("/api/search", json={**QUERY, "value_of_time_per_hour": "100"}).json()
    labels = {tuple(o["labels"]) for o in body["options"]}
    assert ("fastest", "balanced") in labels


def test_shared_cache_across_requests_and_fresh_stats(client):
    first = client.post("/api/search", json=QUERY).json()["providers"][0]
    second = client.post("/api/search", json=QUERY).json()["providers"][0]
    assert first["queries"] > 0 and first["cache_hits"] == 0
    assert second["queries"] == 0 and second["cache_hits"] == first["queries"]


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        ({**QUERY, "origin": "XYZ"}, 422),  # unknown city group
        ({**QUERY, "destination": "PAR"}, 422),  # same as origin
        ({**QUERY, "max_positioning_minutes": 10_000}, 422),
        ({**QUERY, "max_routes": 10**9}, 422),  # server-side limits are not settable
        ({**QUERY, "modes": []}, 422),  # at least one way to travel
        ({**QUERY, "modes": ["ground_transfer"]}, 422),  # transfers are not a choice
        ({**QUERY, "modes": ["boat"]}, 422),
        ({**QUERY, "max_legs": 9}, 422),
        ({**QUERY, "origin": "PA R"}, 422),
    ],
)
def test_bad_queries_are_rejected(client, payload, status):
    res = client.post("/api/search", json=payload)
    assert res.status_code == status
    assert res.json()["detail"]


def test_unknown_group_message_is_readable(client):
    detail = client.post("/api/search", json={**QUERY, "origin": "XYZ"}).json()["detail"]
    assert detail == "unknown city: XYZ"


def test_build_slots_without_token_falls_back_to_mock():
    slots, notes = web.build_slots(use_duffel=True, allow_live=False, token=None)
    assert [type(s.provider) for s in slots] == [MockProvider]
    assert any("not set" in n for n in notes)


def test_build_slots_refuses_live_token():
    with pytest.raises(ConfigError, match="--allow-live"):
        web.build_slots(use_duffel=True, allow_live=False, token="duffel_live_abc")


def test_build_slots_with_test_token_shares_a_budget():
    slots, notes = web.build_slots(use_duffel=True, allow_live=False, token="duffel_test_abc")
    mock, duffel = slots
    assert not mock.provider.include_flights
    assert isinstance(duffel.provider, DuffelProvider) and duffel.budget is not None
    first, second = duffel.gateway(), duffel.gateway()
    assert first is not second and first.cache is second.cache and first.budget is second.budget
    assert first.max_calls == web.DUFFEL_MAX_CALLS
    assert any("test mode" in n for n in notes)


@pytest.mark.parametrize(("host", "loopback"), [("127.0.0.1", True), ("localhost", True), ("::1", True), ("0.0.0.0", False)])
def test_loopback_detection(host, loopback):
    assert web._is_loopback(host) is loopback


def test_search_timeout_returns_504_and_cancels_provider_calls(monkeypatch):
    # Raised in Gemini's review: provider calls must not keep running after the search times out.
    import asyncio

    running, cancelled = [], []

    class Hanging(MockProvider):
        async def search_legs(self, origin, destination, date):
            running.append(1)
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.append(1)
                raise
            return []

    monkeypatch.setattr(web, "SEARCH_TIMEOUT_SECONDS", 0.2)
    slot = web.ProviderSlot(Hanging(), web.LegCache())
    with TestClient(web.create_app([slot])) as c:
        res = c.post("/api/search", json=QUERY)
    assert res.status_code == 504
    assert running and len(cancelled) == len(running)
    assert slot.cache.inflight == {}


def test_api_docs_are_not_blocked_by_csp(client):
    # Swagger UI loads from a CDN with an inline script: the strict CSP made /docs a blank page.
    for path in ("/docs", "/redoc"):
        res = client.get(path)
        assert res.status_code == 200 and "content-security-policy" not in res.headers
    assert "script-src 'self'" in client.get("/api/health").headers["content-security-policy"]


def test_modes_and_ride_limit_reach_the_engine(client):
    direct = client.post("/api/search", json={**QUERY, "max_legs": 1}).json()
    assert direct["options"] and all(len(o["legs"]) == 1 for o in direct["options"])
    no_flights = client.post("/api/search", json={**QUERY, "modes": ["train", "bus"]}).json()
    assert all(leg["mode"] != "flight" for o in no_flights["options"] for leg in o["legs"])


def test_response_lists_nearby_dates(client):
    body = client.post("/api/search", json=QUERY).json()
    assert body["nearby_dates"] == []  # routes found: nothing to suggest
