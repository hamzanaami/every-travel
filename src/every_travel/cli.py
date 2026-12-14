"""Command line: ``every-travel PAR CAS 2027-01-15 [--duffel]``.

Without ``--duffel`` (or without DUFFEL_ACCESS_TOKEN) everything comes from the mock provider.
With it, the mock supplies nodes and ground legs and Duffel supplies the flights.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import sys

from dotenv import load_dotenv

from every_travel.models import SearchRequest, SearchResult
from every_travel.providers.base import Provider
from every_travel.providers.duffel import TOKEN_ENV, DuffelProvider, is_test_token, token_from_env
from every_travel.providers.gateway import ProviderGateway
from every_travel.providers.mock import MockProvider
from every_travel.search import SearchEngine

# Duffel offers expire after 15-30 minutes; keep cached searches well inside that window.
DUFFEL_CACHE_TTL_SECONDS = 600
# Every Duffel search counts toward the look-to-book ratio; cap calls per CLI run.
DUFFEL_MAX_CALLS = 30


class ConfigError(Exception):
    pass


def build_providers(use_duffel: bool, allow_live: bool) -> tuple[list[Provider | ProviderGateway], list[str]]:
    """Providers for a run, plus notes for the user. Falls back to mock-only without a token."""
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


def format_result(result: SearchResult) -> str:
    lines = [f"{result.request.origin} -> {result.request.destination} on {result.request.date}"]
    for opt in result.options:
        labels = ", ".join(sorted(label.value for label in opt.labels))
        lines.append(f"\n* {opt.summary}" + (f"  [{labels}]" if labels else ""))
        for leg in opt.route.legs:
            lines.append(
                f"    {leg.depart:%H:%M} {leg.origin:<9} -> {leg.arrive:%H:%M} {leg.destination:<9} "
                f"{leg.mode.value:<15} {leg.carrier:<16} {leg.price} {leg.currency}"
                + (" (estimate)" if leg.fare_is_estimate else "")
            )
        for warning in opt.warnings:
            lines.append(f"    ! {warning}")
    for warning in result.warnings:
        lines.append(f"\n! {warning}")
    s = result.stats
    lines.append(
        f"\n{s.routes_considered} routes considered, {s.connections_rejected} connections rejected by "
        f"buffers, {s.routes_on_front} on the Pareto front. Candidates: {', '.join(s.candidate_nodes)}"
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="every-travel", description=__doc__)
    parser.add_argument("origin", help="origin city group, e.g. PAR")
    parser.add_argument("destination", help="destination city group, e.g. CAS")
    parser.add_argument("date", type=dt.date.fromisoformat, help="YYYY-MM-DD")
    parser.add_argument("--max-positioning-minutes", type=int, default=180)
    parser.add_argument("--duffel", action="store_true", help=f"use Duffel for flights ({TOKEN_ENV})")
    parser.add_argument("--allow-live", action="store_true", help="allow a live (billable) Duffel token")
    args = parser.parse_args(argv)
    load_dotenv()  # .env in the working directory; never overrides variables already set

    request = SearchRequest(
        origin=args.origin.upper(),
        destination=args.destination.upper(),
        date=args.date,
        max_positioning_minutes=args.max_positioning_minutes,
    )
    try:
        providers, notes = build_providers(args.duffel, args.allow_live)
        result = asyncio.run(_run(request, providers))
    except (ValueError, ConfigError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for note in notes:
        print(f"note: {note}")
    print(format_result(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
