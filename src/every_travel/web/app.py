"""Web app: a JSON API over the search engine plus a static single-page UI.

``every-travel-web [--duffel] [--allow-live] [--host 127.0.0.1] [--port 8000]``

Providers live as long as the process, and so do their caches (``LegCache``) and the Duffel
budget per hour (``CallBudget``). Each search gets fresh ``ProviderGateway`` objects on top of
them, so stats and the per-search call cap belong to that search alone.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import ipaddress
import logging
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from every_travel.cli import DUFFEL_CACHE_TTL_SECONDS, DUFFEL_MAX_CALLS, ConfigError
from every_travel.models import (
    Connection,
    Label,
    Leg,
    Node,
    ProviderStats,
    SearchRequest,
    SearchResult,
    SearchStats,
)
from every_travel.providers.base import Provider
from every_travel.providers.duffel import TOKEN_ENV, DuffelProvider, is_test_token, token_from_env
from every_travel.providers.gateway import CallBudget, LegCache, ProviderGateway
from every_travel.providers.mock import CITY_NAMES, NODES, MockProvider
from every_travel.search import SearchEngine

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

# Across all searches of one process. Each search is also capped at DUFFEL_MAX_CALLS.
DUFFEL_CALLS_PER_HOUR = 300
MOCK_CACHE_TTL_SECONDS = 900.0
SEARCH_TIMEOUT_SECONDS = 60.0

DOCS_PATHS = frozenset({"/docs", "/docs/oauth2-redirect", "/redoc"})

LABEL_ORDER = (Label.CHEAPEST, Label.FASTEST, Label.BALANCED)


# -- providers ------------------------------------------------------------------------------------


@dataclass
class ProviderSlot:
    """A provider plus the state shared by every search that uses it."""

    provider: Provider
    cache: LegCache
    semaphore: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(8))
    budget: CallBudget | None = None
    max_calls_per_search: int | None = None

    def gateway(self) -> ProviderGateway:
        return ProviderGateway(
            self.provider,
            cache=self.cache,
            budget=self.budget,
            semaphore=self.semaphore,
            max_calls=self.max_calls_per_search,
        )


def build_slots(use_duffel: bool, allow_live: bool, token: str | None) -> tuple[list[ProviderSlot], list[str]]:
    """Long-lived providers for the app, plus notes to show in the UI."""
    all_mock = "Demo data: every carrier, time and price is invented (Paris -> Casablanca scenario)."
    if not use_duffel:
        return [ProviderSlot(MockProvider(), LegCache(MOCK_CACHE_TTL_SECONDS))], [all_mock]
    if token is None:
        return [ProviderSlot(MockProvider(), LegCache(MOCK_CACHE_TTL_SECONDS))], [
            all_mock,
            f"{TOKEN_ENV} is not set: using mock flights.",
        ]
    if not is_test_token(token) and not allow_live:
        raise ConfigError(
            f"{TOKEN_ENV} is a live token. Live searches can incur Duffel fees; pass --allow-live to use it."
        )
    mode = "test mode (fake Duffel Airways data)" if is_test_token(token) else "LIVE mode"
    return [
        ProviderSlot(MockProvider(include_flights=False), LegCache(MOCK_CACHE_TTL_SECONDS)),
        ProviderSlot(
            DuffelProvider(token),
            LegCache(DUFFEL_CACHE_TTL_SECONDS),
            budget=CallBudget(DUFFEL_CALLS_PER_HOUR, 3600),
            max_calls_per_search=DUFFEL_MAX_CALLS,
        ),
    ], [
        "Demo data: trains, buses and their prices are invented.",
        f"Flights from Duffel, {mode}.",
    ]


# -- API models -----------------------------------------------------------------------------------


class _Out(BaseModel):
    model_config = ConfigDict(frozen=True)


class Place(_Out):
    code: str
    name: str
    nodes: list[Node]


class SearchQuery(BaseModel):
    """What the UI may set. Engine limits that guard the server (max_routes, candidates) stay fixed."""

    model_config = ConfigDict(extra="forbid")

    origin: str = Field(pattern=r"^[A-Za-z]{3}$")
    destination: str = Field(pattern=r"^[A-Za-z]{3}$")
    date: dt.date
    max_positioning_minutes: int = Field(default=180, ge=0, le=360)
    max_legs: int = Field(default=4, ge=1, le=6)
    value_of_time_per_hour: Decimal = Field(default=Decimal(15), ge=0, le=1000)
    self_transfer_penalty: Decimal = Field(default=Decimal(0), ge=0, le=1000)

    def to_request(self) -> SearchRequest:
        return SearchRequest(
            origin=self.origin.upper(),
            destination=self.destination.upper(),
            date=self.date,
            max_positioning_minutes=self.max_positioning_minutes,
            max_legs=self.max_legs,
            value_of_time_per_hour=self.value_of_time_per_hour,
            self_transfer_penalty=self.self_transfer_penalty,
        )


class OptionView(_Out):
    """One route option with the numbers the UI needs already computed (they are properties on Route)."""

    summary: str
    labels: list[Label]
    warnings: list[str]
    price: Decimal
    currency: str
    duration_minutes: int
    self_transfers: int
    tickets: int
    depart: AwareDatetime
    arrive: AwareDatetime
    has_estimated_fares: bool
    legs: list[Leg]
    connections: list[Connection]


class SearchResponse(_Out):
    request: SearchRequest
    options: list[OptionView]
    warnings: list[str]
    notes: list[str]
    providers: list[ProviderStats]
    stats: SearchStats
    nodes: dict[str, Node]


def to_response(result: SearchResult, nodes: dict[str, Node], notes: list[str]) -> SearchResponse:
    options = []
    for opt in result.options:
        r = opt.route
        options.append(
            OptionView(
                summary=opt.summary,
                labels=[label for label in LABEL_ORDER if label in opt.labels],
                warnings=list(opt.warnings),
                price=r.total_price,
                currency=r.currency,
                duration_minutes=r.duration_minutes,
                self_transfers=r.self_transfers,
                tickets=r.tickets,
                depart=r.depart,
                arrive=r.arrive,
                has_estimated_fares=r.has_estimated_fares,
                legs=list(r.legs),
                connections=list(r.connections),
            )
        )
    used = {n for o in result.options for leg in o.route.legs for n in (leg.origin, leg.destination)}
    used |= set(result.stats.candidate_nodes)
    return SearchResponse(
        request=result.request,
        options=options,
        warnings=list(result.warnings),
        notes=notes,
        providers=list(result.providers),
        stats=result.stats,
        nodes={nid: nodes[nid] for nid in sorted(used) if nid in nodes},
    )


# -- app ------------------------------------------------------------------------------------------


def places() -> list[Place]:
    groups: dict[str, list[Node]] = {}
    for node in NODES:
        groups.setdefault(node.city_group, []).append(node)
    return [
        Place(code=code, name=CITY_NAMES.get(code, code), nodes=nodes)
        for code, nodes in sorted(groups.items(), key=lambda kv: CITY_NAMES.get(kv[0], kv[0]))
    ]


def create_app(slots: list[ProviderSlot], notes: list[str] | None = None) -> FastAPI:
    notes = list(notes or [])
    node_index = {n.id: n for n in NODES}

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        for slot in slots:
            close = getattr(slot.provider, "aclose", None)
            if close is not None:
                await close()

    app = FastAPI(title="every-travel", version="0.1.0", lifespan=lifespan)

    @app.middleware("http")
    async def security_headers(request, call_next):
        response = await call_next(request)
        # FastAPI's /docs and /redoc pages load Swagger UI / ReDoc from a CDN and run an inline
        # script, which the strict policy would block (blank page). They get no CSP; our own
        # page and the API keep it.
        if request.url.path not in DOCS_PATHS:
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                "frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
            )
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    @app.get("/api/health")
    async def health() -> dict[str, object]:
        return {"status": "ok", "providers": [s.provider.name for s in slots], "notes": notes}

    @app.get("/api/places")
    async def get_places() -> list[Place]:
        return places()

    @app.post("/api/search")
    async def search(query: SearchQuery) -> SearchResponse:
        request = query.to_request()
        if request.origin == request.destination:
            raise HTTPException(422, "Origin and destination must differ.")
        engine = SearchEngine([slot.gateway() for slot in slots])
        try:
            async with asyncio.timeout(SEARCH_TIMEOUT_SECONDS):
                result = await engine.search(request)
        except ValueError as exc:  # unknown city group
            raise HTTPException(422, str(exc)) from exc
        except TimeoutError as exc:
            log.warning("search %s -> %s on %s timed out after %ss", request.origin, request.destination,
                        request.date, SEARCH_TIMEOUT_SECONDS)
            raise HTTPException(504, "The search took too long. Try again or narrow it.") from exc
        return to_response(result, node_index, notes)

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="every-travel-web", description="Run the every-travel web app.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--duffel", action="store_true", help=f"use Duffel for flights ({TOKEN_ENV})")
    parser.add_argument("--allow-live", action="store_true", help="allow a live (billable) Duffel token")
    args = parser.parse_args(argv)
    load_dotenv()  # .env in the working directory; never overrides variables already set
    logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(name)s: %(message)s")

    try:
        slots, notes = build_slots(args.duffel, args.allow_live, token_from_env())
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not _is_loopback(args.host):
        print(
            f"warning: listening on {args.host}, reachable from other machines. There is no "
            "authentication or rate limiting per client.",
            file=sys.stderr,
        )
    for note in notes:
        print(f"note: {note}")

    import uvicorn

    uvicorn.run(create_app(slots, notes), host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
