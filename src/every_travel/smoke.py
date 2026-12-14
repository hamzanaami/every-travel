"""Opt-in live smoke test for the Duffel provider: ``uv run every-travel-duffel-smoke``.

Makes ONE offer request (ORY -> CMN, 30 days ahead) and prints what was mapped. Skips cleanly
(exit 0) when DUFFEL_ACCESS_TOKEN is not set, and refuses live tokens unless --allow-live.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import sys

from dotenv import load_dotenv

from every_travel.providers.duffel import TOKEN_ENV, DuffelProvider, is_test_token, token_from_env
from every_travel.providers.mock import NODES

NODE = {n.id: n for n in NODES}


async def _smoke(token: str, origin: str, destination: str, date: dt.date) -> int:
    provider = DuffelProvider(token)
    try:
        legs = await provider.search_legs(NODE[origin], NODE[destination], date)
    finally:
        await provider.aclose()
    tickets = {leg.ticket_id for leg in legs}
    print(f"{origin} -> {destination} on {date}: {len(tickets)} offers, {len(legs)} segments mapped")
    for leg in legs[:6]:
        print(
            f"  {leg.ticket_id} #{leg.ticket_seq + 1}/{leg.ticket_legs} {leg.origin}->{leg.destination} "
            f"{leg.depart.isoformat()} -> {leg.arrive.isoformat()} {leg.carrier} {leg.price} {leg.currency}"
        )
    return 0 if legs else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="every-travel-duffel-smoke", description=__doc__)
    parser.add_argument("--origin", default="ORY")
    parser.add_argument("--destination", default="CMN")
    parser.add_argument("--days-ahead", type=int, default=30)
    parser.add_argument("--allow-live", action="store_true")
    args = parser.parse_args(argv)
    load_dotenv()

    token = token_from_env()
    if token is None:
        print(f"SKIPPED: {TOKEN_ENV} is not set (add a duffel_test_ token to .env).")
        return 0
    if not is_test_token(token) and not args.allow_live:
        print(f"REFUSED: {TOKEN_ENV} is a live token; pass --allow-live to use it.", file=sys.stderr)
        return 2
    date = dt.date.today() + dt.timedelta(days=args.days_ahead)
    try:
        return asyncio.run(_smoke(token, args.origin, args.destination, date))
    except Exception as exc:  # report, don't dump a traceback with headers in it
        print(f"FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
