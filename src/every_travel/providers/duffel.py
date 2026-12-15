"""Duffel flight provider (https://duffel.com/docs/api).

Verified against Duffel's docs (December 2026):
- ``POST https://api.duffel.com/air/offer_requests?return_offers=true&supplier_timeout=<ms>``
  (supplier_timeout 2000-60000, default 20000), body nested under ``data``.
- Headers: ``Authorization: Bearer <token>``, ``Duffel-Version: v2``, ``Accept: application/json``,
  ``Content-Type: application/json``, ``Accept-Encoding: gzip`` (recommended).
- Errors: ``{"errors": [{"type", "code", "title", "message", ...}], "meta": {...}}``.
- Rate limit: ``ratelimit-limit`` / ``ratelimit-remaining`` / ``ratelimit-reset`` (an HTTP date);
  HTTP 429 with code ``rate_limit_exceeded`` means retry after ``ratelimit-reset``.
- Test tokens start with ``duffel_test_``; test mode returns the fake airline Duffel Airways (ZZ).

Mapping: one offer = one ticket. Each segment becomes a Leg with ``ticket_id`` = offer id, its
position in ``ticket_seq``, and the offer's total price on the first leg (0 on the others), so the
search uses the offer in full or not at all.

Assumption to confirm with a live test-mode call: segment ``departing_at`` / ``arriving_at`` are
local times at the segment's airports (no offset in the docs' samples), so they are localized with
``origin.time_zone`` / ``destination.time_zone`` from the same segment.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import email.utils
import os
from collections.abc import Callable, Mapping
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from every_travel.models import Leg, Mode, Node, NodeKind
from every_travel.providers.base import ProviderError, QuotaExceeded

BASE_URL = "https://api.duffel.com"
DUFFEL_VERSION = "v2"
TOKEN_ENV = "DUFFEL_ACCESS_TOKEN"
TEST_TOKEN_PREFIX = "duffel_test_"


class DuffelConfigError(ProviderError):
    """Missing or rejected credentials: fix the configuration, retrying won't help."""


def token_from_env(env: Mapping[str, str] | None = None) -> str | None:
    value = (env if env is not None else os.environ).get(TOKEN_ENV, "").strip()
    return value or None


def is_test_token(token: str) -> bool:
    return token.startswith(TEST_TOKEN_PREFIX)


class DuffelProvider:
    """Flights only, airport to airport. Nodes come from other providers (e.g. the mock catalog)."""

    name = "duffel"
    modes = frozenset({Mode.FLIGHT})

    def __init__(
        self,
        token: str,
        *,
        max_connections: int = 1,
        max_offers_per_pair: int = 50,
        supplier_timeout_ms: int = 20_000,
        max_retries: int = 3,
        max_retry_wait_s: float = 20.0,
        max_in_flight: int = 2,
        client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Any] = asyncio.sleep,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
    ) -> None:
        if not token:
            raise DuffelConfigError(f"{TOKEN_ENV} is not set")
        if not 2_000 <= supplier_timeout_ms <= 60_000:
            raise ValueError("supplier_timeout_ms must be between 2000 and 60000 (Duffel's range)")
        self.max_connections = max_connections
        self.max_offers_per_pair = max_offers_per_pair
        self.supplier_timeout_ms = supplier_timeout_ms
        self.max_retries = max_retries
        self.max_retry_wait_s = max_retry_wait_s
        # Duffel's rate limit is per token, so pacing lives here, shared by every search:
        # few requests in flight, and a pause when Duffel says none are left (see _wait_for_quota).
        self._in_flight = asyncio.Semaphore(max_in_flight)
        self._remaining: int | None = None
        self._reset_at: dt.datetime | None = None
        self.test_mode = is_test_token(token)
        self._sleep = sleep
        self._now = now
        # Our HTTP timeout must outlast Duffel's own supplier timeout.
        timeout = httpx.Timeout(supplier_timeout_ms / 1000 + 15, connect=10)
        self._client = client or httpx.AsyncClient(base_url=BASE_URL, timeout=timeout)
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Duffel-Version": DUFFEL_VERSION,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Accept-Encoding": "gzip",
        }

    async def aclose(self) -> None:
        await self._client.aclose()

    # -- Provider protocol ---------------------------------------------------------------------

    def supports(self, origin: Node, destination: Node) -> bool:
        return (
            origin.kind is NodeKind.AIRPORT
            and destination.kind is NodeKind.AIRPORT
            and bool(origin.iata)
            and bool(destination.iata)
            and origin.city_group != destination.city_group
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
        body = {
            "data": {
                "slices": [{"origin": origin.iata, "destination": destination.iata, "departure_date": date.isoformat()}],
                "passengers": [{"type": "adult"}],
                "cabin_class": "economy",
                "max_connections": self.max_connections,
            }
        }
        payload = await self._post(
            "/air/offer_requests",
            params={"return_offers": "true", "supplier_timeout": str(self.supplier_timeout_ms)},
            json=body,
        )
        offers = (payload.get("data") or {}).get("offers") or []
        return offers_to_legs(offers, origin=origin, destination=destination, limit=self.max_offers_per_pair)

    # -- HTTP ----------------------------------------------------------------------------------

    async def _post(self, path: str, *, params: dict[str, str], json: dict[str, Any]) -> dict[str, Any]:
        async with self._in_flight:
            return await self._post_paced(path, params=params, json=json)

    async def _wait_for_quota(self) -> None:
        """Pause until the reset when Duffel's last answer said no request is left.

        Waiting a few seconds beats sending a request that is sure to get a 429. A reset too far
        away is reported as a quota problem straight away instead of blocking the search.
        """
        if self._remaining is None or self._remaining > 0 or self._reset_at is None:
            return
        wait = max(0.0, (self._reset_at - self._now()).total_seconds())
        if wait > self.max_retry_wait_s:
            raise QuotaExceeded(f"Duffel rate limit reached; it resets in {wait:.0f} s")
        if wait > 0:
            await self._sleep(wait)
        self._remaining = None  # a new window: unknown until the next answer

    def _note_rate_limit(self, resp: httpx.Response) -> None:
        raw = resp.headers.get("ratelimit-remaining")
        reset = self._reset_time(resp)
        if raw is None or reset is None:
            return
        try:
            self._remaining = int(raw)
        except ValueError:
            return
        self._reset_at = reset

    async def _post_paced(self, path: str, *, params: dict[str, str], json: dict[str, Any]) -> dict[str, Any]:
        attempt = 0
        while True:
            await self._wait_for_quota()
            try:
                resp = await self._client.post(path, params=params, json=json, headers=self._headers)
            except httpx.TimeoutException as exc:
                raise ProviderError(f"Duffel timed out ({type(exc).__name__})") from exc
            except httpx.HTTPError as exc:
                raise ProviderError(f"Duffel request failed: {type(exc).__name__}") from exc
            self._note_rate_limit(resp)

            if resp.status_code < 400:
                try:
                    return resp.json()
                except ValueError as exc:
                    raise ProviderError("Duffel returned a non-JSON response") from exc

            message = _error_message(resp)
            if resp.status_code in (401, 403):
                raise DuffelConfigError(f"Duffel rejected the access token: {message}")
            if resp.status_code == 429:
                wait = self._seconds_until_reset(resp)
                if attempt < self.max_retries and wait is not None and wait <= self.max_retry_wait_s:
                    attempt += 1
                    await self._sleep(wait)
                    self._remaining = None  # waited for the reset already
                    continue
                raise QuotaExceeded(f"Duffel rate limit exceeded: {message}")
            if resp.status_code in (503, 504) and attempt < self.max_retries:
                attempt += 1
                await self._sleep(min(2.0**attempt, self.max_retry_wait_s))
                continue
            raise ProviderError(f"Duffel HTTP {resp.status_code}: {message}")

    @staticmethod
    def _reset_time(resp: httpx.Response) -> dt.datetime | None:
        raw = resp.headers.get("ratelimit-reset")
        if not raw:
            return None
        try:
            reset = email.utils.parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            return None
        return reset if reset.tzinfo is not None else reset.replace(tzinfo=dt.UTC)

    def _seconds_until_reset(self, resp: httpx.Response) -> float | None:
        reset = self._reset_time(resp)
        return None if reset is None else max(0.0, (reset - self._now()).total_seconds())


def _error_message(resp: httpx.Response) -> str:
    try:
        errors = resp.json().get("errors") or []
    except (ValueError, AttributeError):
        return resp.reason_phrase or "unknown error"
    if not errors:
        return resp.reason_phrase or "unknown error"
    first = errors[0]
    parts = [first.get("code"), first.get("message") or first.get("title")]
    return ": ".join(str(p) for p in parts if p)


def _localize(naive: str, tz_name: str | None) -> dt.datetime:
    value = dt.datetime.fromisoformat(naive)
    if value.tzinfo is not None:  # tolerate an offset if Duffel ever sends one
        return value
    if not tz_name:
        raise ValueError("segment time has no offset and its airport has no time_zone")
    return value.replace(tzinfo=ZoneInfo(tz_name))


def offers_to_legs(
    offers: list[dict[str, Any]], *, origin: Node, destination: Node, limit: int
) -> list[Leg]:
    """Map Duffel offers to Legs. Malformed offers are skipped, not fatal.

    The first and last segment endpoints are mapped to the requested node ids (offers starting or
    ending at another airport are skipped); intermediate airports keep their IATA code as node id. Only the ``limit`` cheapest offers are kept: the
    search needs departure-time diversity, so no Pareto pre-pruning happens here.
    """
    parsed: list[tuple[Decimal, list[Leg]]] = []
    for offer in offers:
        try:
            parsed.append(_offer_to_legs(offer, origin, destination))
        except (KeyError, TypeError, ValueError, InvalidOperation, ZoneInfoNotFoundError):
            continue
    parsed.sort(key=lambda pl: pl[0])
    return [leg for _, legs in parsed[:limit] for leg in legs]


def _offer_to_legs(offer: dict[str, Any], origin: Node, destination: Node) -> tuple[Decimal, list[Leg]]:
    offer_id = offer["id"]
    total = Decimal(offer["total_amount"])
    currency = offer["total_currency"]
    slices = offer["slices"]
    if len(slices) != 1:
        raise ValueError("only one-way offers are supported")
    segments = slices[0]["segments"]
    if not segments:
        raise ValueError("offer has no segments")
    if segments[0]["origin"]["iata_code"] != origin.iata:
        raise ValueError("offer departs from another airport")
    if segments[-1]["destination"]["iata_code"] != destination.iata:
        raise ValueError("offer arrives at another airport")
    legs: list[Leg] = []
    for i, seg in enumerate(segments):
        orig, dest = seg["origin"], seg["destination"]
        carrier = (seg.get("marketing_carrier") or offer.get("owner") or {}).get("name", "unknown")
        number = seg.get("marketing_carrier_flight_number") or ""
        code = (seg.get("marketing_carrier") or {}).get("iata_code") or ""
        legs.append(
            Leg(
                id=f"duffel:{offer_id}:{i}",
                origin=origin.id if i == 0 else orig["iata_code"],
                destination=destination.id if i == len(segments) - 1 else dest["iata_code"],
                mode=Mode.FLIGHT,
                carrier=f"{carrier} {code}{number}".strip(),
                depart=_localize(seg["departing_at"], orig.get("time_zone")),
                arrive=_localize(seg["arriving_at"], dest.get("time_zone")),
                price=total if i == 0 else Decimal(0),
                currency=currency,
                provider=DuffelProvider.name,
                ticket_id=offer_id,
                ticket_seq=i,
                ticket_legs=len(segments),
            )
        )
    return total, legs
