"""`every-travel-data`: download open data and build the local places database.

    uv run every-travel-data fetch                 # download every source (skips ones present)
    uv run every-travel-data fetch trainline --refresh
    uv run every-travel-data build-places          # data/places.sqlite from Trainline + OurAirports
    uv run every-travel-data places "bruxel"       # search cities in the built database
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .fetch import fetch
from .places import DEFAULT_COUNTRIES, PlacesCatalog, build_places, read_ourairports, read_trainline
from .sources import SOURCES, data_dir, raw_path


def places_path() -> Path:
    return data_dir() / "places.sqlite"


def cmd_fetch(args: argparse.Namespace) -> int:
    names = args.sources or list(SOURCES)
    for name in names:
        source = SOURCES[name]
        print(f"{name}: {source.url}")
        path = fetch(source, refresh=args.refresh)
        print(f"  -> {path} ({path.stat().st_size / 1e6:.1f} MB)")
    return 0


def cmd_build_places(args: argparse.Namespace) -> int:
    paths = {n: raw_path(SOURCES[n]) for n in ("trainline", "ourairports")}
    missing = [n for n, p in paths.items() if not p.exists()]
    if missing:
        print(f"missing sources: {', '.join(missing)} (run `every-travel-data fetch {' '.join(missing)}`)",
              file=sys.stderr)
        return 1
    counts = build_places(
        read_trainline(paths["trainline"]),
        read_ourairports(paths["ourairports"]),
        places_path(),
        countries=args.countries.split(","),
        attributions=[SOURCES[n].attribution for n in paths],
    )
    print(f"built {places_path()}: {counts['groups']} cities, {counts['nodes']} nodes "
          f"({counts['airports']} airports)")
    return 0


def cmd_places(args: argparse.Namespace) -> int:
    catalog = PlacesCatalog(places_path())
    try:
        for g in catalog.search_groups(args.query, limit=args.limit):
            print(f"{g.id:<24} {g.name} ({g.country}), {g.node_count} node(s)")
            if args.nodes:
                for n in catalog.nodes_in_group(g.id):
                    print(f"    {n.id:<14} {n.kind.value:<8} {n.name}")
    finally:
        catalog.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="every-travel-data", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("fetch", help="download open data sources")
    p.add_argument("sources", nargs="*", metavar="SOURCE",
                   help=f"sources to download (default: all of {', '.join(SOURCES)})")
    p.add_argument("--refresh", action="store_true", help="download again even if present")
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser("build-places", help="build the places database")
    p.add_argument("--countries", default=",".join(DEFAULT_COUNTRIES), help="ISO codes, comma-separated")
    p.set_defaults(func=cmd_build_places)

    p = sub.add_parser("places", help="search cities in the places database")
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--nodes", action="store_true", help="also list each city's stations and airports")
    p.set_defaults(func=cmd_places)

    args = parser.parse_args(argv)
    for name in getattr(args, "sources", None) or []:
        if name not in SOURCES:
            parser.error(f"unknown source {name!r} (choose from {', '.join(SOURCES)})")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
