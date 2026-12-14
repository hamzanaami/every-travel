"""Command line: ``every-travel PAR CAS 2027-01-15`` (mock data only for now)."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import sys

from every_travel.models import SearchRequest, SearchResult
from every_travel.providers.mock import MockProvider
from every_travel.search import SearchEngine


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="every-travel", description=__doc__)
    parser.add_argument("origin", help="origin city group, e.g. PAR")
    parser.add_argument("destination", help="destination city group, e.g. CAS")
    parser.add_argument("date", type=dt.date.fromisoformat, help="YYYY-MM-DD")
    parser.add_argument("--max-positioning-minutes", type=int, default=180)
    args = parser.parse_args(argv)

    request = SearchRequest(
        origin=args.origin.upper(),
        destination=args.destination.upper(),
        date=args.date,
        max_positioning_minutes=args.max_positioning_minutes,
    )
    try:
        result = asyncio.run(SearchEngine([MockProvider()]).search(request))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(format_result(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
