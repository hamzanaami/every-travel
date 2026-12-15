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
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from every_travel.cli import DUFFEL_CACHE_TTL_SECONDS, DUFFEL_MAX_CALLS, ConfigError
from every_travel.models import (
    Connection,
    Label,
    RIDE_MODES,
    Leg,
    Mode,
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
from every_travel.realdata import RealData, open_real_data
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


def build_slots(
    use_duffel: bool, allow_live: bool, token: str | None, *, real: RealData | None = None
) -> tuple[list[ProviderSlot], list[str]]:
    """Long-lived providers for the app, plus notes to show in the UI."""
    if real is not None:
        slots = [
            ProviderSlot(real.gtfs, LegCache(MOCK_CACHE_TTL_SECONDS)),
            ProviderSlot(real.transfer, LegCache(MOCK_CACHE_TTL_SECONDS)),
        ]
        notes = real.notes()
        if not use_duffel or token is None:
            return slots, [*notes, "No flights: start with --duffel and DUFFEL_ACCESS_TOKEN set to add them."]
        if not is_test_token(token) and not allow_live:
            raise ConfigError(
                f"{TOKEN_ENV} is a live token. Live searches can incur Duffel fees; pass --allow-live to use it."
            )
        mode = "test mode (fake Duffel Airways data)" if is_test_token(token) else "LIVE mode"
        slots.append(ProviderSlot(
            DuffelProvider(token), LegCache(DUFFEL_CACHE_TTL_SECONDS),
            budget=CallBudget(DUFFEL_CALLS_PER_HOUR, 3600), max_calls_per_search=DUFFEL_MAX_CALLS,
        ))
        return slots, [*notes, f"Flights from Duffel, {mode}."]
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

    # A city code (mock: PAR; real: paris) or the start of a city name; the server resolves it.
    origin: str = Field(min_length=2, max_length=80, pattern=r"^[^\x00-\x1f]+$")
    destination: str = Field(min_length=2, max_length=80, pattern=r"^[^\x00-\x1f]+$")
    date: dt.date
    max_positioning_minutes: int = Field(default=180, ge=0, le=360)
    max_legs: int = Field(default=6, ge=1, le=8, description="Most rides per trip; 1 = direct.")
    modes: list[Mode] = Field(
        default_factory=lambda: sorted(RIDE_MODES), max_length=4,
        description="Allowed kinds of transport (train, bus, flight, ferry).",
    )
    value_of_time_per_hour: Decimal = Field(default=Decimal(15), ge=0, le=1000)
    self_transfer_penalty: Decimal = Field(default=Decimal(0), ge=0, le=1000)

    @field_validator("modes")
    @classmethod
    def _ride_modes(cls, modes: list[Mode]) -> list[Mode]:
        if not modes or not set(modes) <= RIDE_MODES:
            raise ValueError("choose one or more of: train, bus, flight, ferry")
        return modes

    def to_request(self, origin: str, destination: str) -> SearchRequest:
        return SearchRequest(
            origin=origin,
            destination=destination,
            date=self.date,
            max_positioning_minutes=self.max_positioning_minutes,
            max_legs=self.max_legs,
            modes=frozenset(self.modes),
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


class MockDirectory:
    """Places of the demo catalog: a handful of codes (PAR, CAS, ...)."""

    mode = "demo"
    defaults = ("PAR", "CAS")

    def __init__(self) -> None:
        self._nodes = {n.id: n for n in NODES}

    def search(self, q: str | None) -> list[Place]:
        return places()

    def resolve(self, text: str) -> str:
        t = text.strip()
        for p in places():
            if t.upper() == p.code or t.casefold() == p.name.casefold():
                return p.code
        raise ValueError(f"unknown city: {text}")

    def node(self, node_id: str) -> Node | None:
        return self._nodes.get(node_id)


class RealDirectory:
    """Places of the real database; only stations with service (plus airports) are listed."""

    mode = "real"
    defaults = ("paris", "bordeaux")

    def __init__(self, real: RealData) -> None:
        self.real = real

    def search(self, q: str | None) -> list[Place]:
        q = (q or "").strip()
        if len(q) < 2:
            return []
        groups = self.real.places.search_groups(q, limit=12)
        exact = self.real.places.group(q)
        if exact is not None and all(g.id != exact.id for g in groups):
            groups.insert(0, exact)
        out = []
        for g in groups:
            nodes = self.real.gtfs._group_nodes(g.id)
            if nodes:
                out.append(Place(code=g.id, name=f"{g.name} ({g.country})", nodes=nodes))
        return out[:10]

    def resolve(self, text: str) -> str:
        return self.real.resolve_group(text)

    def node(self, node_id: str) -> Node | None:
        return self.real.timetables.extra_nodes.get(node_id) or self.real.places.get_node(node_id)


def create_app(
    slots: list[ProviderSlot], notes: list[str] | None = None, *, directory: MockDirectory | RealDirectory | None = None
) -> FastAPI:
    notes = list(notes or [])
    directory = directory or MockDirectory()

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
        return {"status": "ok", "providers": [s.provider.name for s in slots], "notes": notes,
                "mode": directory.mode, "defaults": list(directory.defaults)}

    @app.get("/api/places")
    async def get_places(q: str | None = None) -> list[Place]:
        return await asyncio.to_thread(directory.search, q)

    @app.post("/api/search")
    async def search(query: SearchQuery) -> SearchResponse:
        try:
            request = query.to_request(directory.resolve(query.origin), directory.resolve(query.destination))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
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
        used = {n for o in result.options for leg in o.route.legs for n in (leg.origin, leg.destination)}
        used |= set(result.stats.candidate_nodes)
        node_index = {nid: node for nid in used if (node := directory.node(nid)) is not None}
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
    parser.add_argument("--real", action="store_true", help="real places and timetables (every-travel-data)")
    args = parser.parse_args(argv)
    load_dotenv()  # .env in the working directory; never overrides variables already set
    logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(name)s: %(message)s")

    real = None
    try:
        real = open_real_data() if args.real else None
        slots, notes = build_slots(args.duffel, args.allow_live, token_from_env(), real=real)
    except (ConfigError, FileNotFoundError, ValueError) as exc:
        if real is not None:
            real.close()
        print(f"error: {exc}", file=sys.stderr)
        return 2
    directory = RealDirectory(real) if real is not None else MockDirectory()
    if not _is_loopback(args.host):
        print(
            f"warning: listening on {args.host}, reachable from other machines. There is no "
            "authentication or rate limiting per client.",
            file=sys.stderr,
        )
    for note in notes:
        print(f"note: {note}")

    import uvicorn

    try:
        uvicorn.run(create_app(slots, notes, directory=directory), host=args.host, port=args.port)
    finally:
        if real is not None:
            real.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
