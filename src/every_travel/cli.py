"""Command line: ``every-travel PAR CAS 2027-01-15 [--duffel]`` or ``every-travel paris bordeaux 2027-01-15 --real``.

Without ``--real``, nodes and ground legs come from the mock provider (demo data). With ``--real``,
they come from the local places and timetables databases (``every-travel-data``). ``--duffel``
adds flights from Duffel (DUFFEL_ACCESS_TOKEN); without it, mock mode uses mock flights and real
mode has no flights.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import sys

from dotenv import load_dotenv

from every_travel.models import RIDE_MODES, Mode, SearchRequest, SearchResult
from every_travel.providers.base import Provider
from every_travel.providers.duffel import TOKEN_ENV, DuffelProvider, is_test_token, token_from_env
from every_travel.providers.gateway import ProviderGateway
from every_travel.providers.mock import MockProvider
from every_travel.realdata import RealData, open_real_data
from every_travel.search import SearchEngine

# Duffel offers expire after 15-30 minutes; keep cached searches well inside that window.
DUFFEL_CACHE_TTL_SECONDS = 600
# Every Duffel search counts toward the look-to-book ratio; cap calls per CLI run.
DUFFEL_MAX_CALLS = 30


class ConfigError(Exception):
    pass


def build_providers(
    use_duffel: bool, allow_live: bool, *, real: RealData | None = None
) -> tuple[list[Provider | ProviderGateway], list[str]]:
    """Providers for a run, plus notes for the user. Falls back to mock-only without a token."""
    if real is not None:
        ground: list[Provider | ProviderGateway] = [real.gtfs, real.transfer]
        notes = real.notes()
        token = token_from_env() if use_duffel else None
        if token is None:
            return ground, [*notes, "No flights: pass --duffel with DUFFEL_ACCESS_TOKEN set to add them."]
        if not is_test_token(token) and not allow_live:
            raise ConfigError(
                f"{TOKEN_ENV} is a live token. Live searches can incur Duffel fees; pass --allow-live to use it."
            )
        duffel = ProviderGateway(
            DuffelProvider(token), max_calls=DUFFEL_MAX_CALLS, cache_ttl_seconds=DUFFEL_CACHE_TTL_SECONDS
        )
        mode = "test mode (fake Duffel Airways data)" if is_test_token(token) else "LIVE mode"
        return [*ground, duffel], [*notes, f"Flights from Duffel, {mode}."]
    if not use_duffel:
        return [MockProvider()], []
    token = token_from_env()
    if token is None:
        return [MockProvider()], [f"{TOKEN_ENV} is not set: using mock flights."]
    if not is_test_token(token) and not allow_live:
        raise ConfigError(
            f"{TOKEN_ENV} is a live token. Live searches can incur Duffel fees; pass --allow-live to use it."
        )
    duffel = ProviderGateway(
        DuffelProvider(token), max_calls=DUFFEL_MAX_CALLS, cache_ttl_seconds=DUFFEL_CACHE_TTL_SECONDS
    )
    mode = "test mode (fake Duffel Airways data)" if is_test_token(token) else "LIVE mode"
    return [MockProvider(include_flights=False), duffel], [f"Flights from Duffel, {mode}."]


def format_result(result: SearchResult, name=lambda node_id: node_id) -> str:
    lines = [f"{result.request.origin} -> {result.request.destination} on {result.request.date}"]
    for opt in result.options:
        labels = ", ".join(sorted(label.value for label in opt.labels))
        lines.append(f"\n* {opt.summary}" + (f"  [{labels}]" if labels else ""))
        for leg in opt.route.legs:
            lines.append(
                f"    {leg.depart:%H:%M} {name(leg.origin):<9} -> {leg.arrive:%H:%M} {name(leg.destination):<9} "
                f"{leg.mode.value:<15} {leg.carrier:<16} {'~' if leg.fare_is_estimate else ''}{leg.price} {leg.currency}"
            )
        for warning in opt.warnings:
            lines.append(f"    ! {warning}")
    for warning in result.warnings:
        lines.append(f"\n! {warning}")
    s = result.stats
    lines.append(
        f"\n{s.routes_considered} routes considered, {s.connections_rejected} connections rejected by "
        f"buffers, {s.routes_on_front} on the Pareto front. Candidates: {', '.join(map(name, s.candidate_nodes))}"
    )
    for p in result.providers:
        lines.append(f"provider {p.provider}: {p.queries} queries, {p.cache_hits} cache hits, {p.legs} legs")
    return "\n".join(lines)


async def _run(request: SearchRequest, providers: list[Provider | ProviderGateway]) -> SearchResult:
    try:
        return await SearchEngine(providers).search(request)
    finally:
        for p in providers:
            inner = p.provider if isinstance(p, ProviderGateway) else p
            close = getattr(inner, "aclose", None)
            if close is not None:
                await close()


def parse_modes(text: str) -> frozenset[Mode]:
    names = {m.strip().lower() for m in text.split(",") if m.strip()}
    valid = {m.value for m in RIDE_MODES}
    unknown = names - valid
    if unknown or not names:
        raise ValueError(f"--modes takes some of {', '.join(sorted(valid))} (got {text!r})")
    return frozenset(Mode(n) for n in names)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="every-travel", description=__doc__)
    parser.add_argument("origin", help="origin city group, e.g. PAR")
    parser.add_argument("destination", help="destination city group, e.g. CAS")
    parser.add_argument("date", type=dt.date.fromisoformat, help="YYYY-MM-DD")
    parser.add_argument("--max-positioning-minutes", type=int, default=180)
    parser.add_argument("--max-legs", type=int, default=6, help="most rides per trip; 1 = direct (default 6)")
    parser.add_argument("--modes", default="train,bus,flight,ferry",
                        help="allowed kinds of transport, comma-separated (default: train,bus,flight,ferry)")
    parser.add_argument("--duffel", action="store_true", help=f"use Duffel for flights ({TOKEN_ENV})")
    parser.add_argument("--allow-live", action="store_true", help="allow a live (billable) Duffel token")
    parser.add_argument("--real", action="store_true", help="real places and timetables (every-travel-data)")
    args = parser.parse_args(argv)
    load_dotenv()  # .env in the working directory; never overrides variables already set
    for stream in (sys.stdout, sys.stderr):  # station names must not crash a cp1252 console
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    real = None
    try:
        if args.real:
            real = open_real_data()
            origin, destination = real.resolve_group(args.origin), real.resolve_group(args.destination)
        else:
            origin, destination = args.origin.upper(), args.destination.upper()
        request = SearchRequest(
            origin=origin, destination=destination, date=args.date,
            max_positioning_minutes=args.max_positioning_minutes,
            max_legs=args.max_legs,
            modes=parse_modes(args.modes),
        )
        providers, notes = build_providers(args.duffel, args.allow_live, real=real)
        result = asyncio.run(_run(request, providers))
        for note in notes:
            print(f"note: {note}")
        print(format_result(result, real.node_name if real else (lambda node_id: node_id)))
    except (ValueError, ConfigError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        if real is not None:
            real.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
