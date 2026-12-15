"""`every-travel-data`: download open data and build the local places database.

    uv run every-travel-data fetch                 # download every source (skips ones present)
    uv run every-travel-data fetch trainline --refresh
    uv run every-travel-data build-places          # data/places.sqlite from Trainline + OurAirports
    uv run every-travel-data places "bruxel"       # search cities in the built database
    uv run every-travel-data build-timetables      # data/timetables.sqlite from SNCF + FlixBus GTFS
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

from .fetch import fetch
from .gtfs import build_timetables
from .places import DEFAULT_COUNTRIES, PlacesCatalog, build_places, read_ourairports, read_trainline
from .sources import SOURCES, data_dir, raw_path


def places_path() -> Path:
    return data_dir() / "places.sqlite"


def timetables_path() -> Path:
    return data_dir() / "timetables.sqlite"


# GTFS feeds imported by build-timetables: (source name, stop-mapping kind).
GTFS_FEEDS = (("sncf", "sncf"), ("flixbus", "generic"))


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


def cmd_build_timetables(args: argparse.Namespace) -> int:
    feeds = [(name, kind, raw_path(SOURCES[name])) for name, kind in GTFS_FEEDS]
    missing = [name for name, _, path in feeds if not path.exists()]
    if missing:
        print(f"missing sources: {', '.join(missing)} (run `every-travel-data fetch {' '.join(missing)}`)",
              file=sys.stderr)
        return 1
    catalog = PlacesCatalog(places_path())
    try:
        today = dt.date.today()
        reports = build_timetables(catalog, feeds, timetables_path(),
                                   estimated_window=(today - dt.timedelta(days=7), today + dt.timedelta(days=400)))
    finally:
        catalog.close()
    for r in reports:
        if r.feed == "estimated":
            print(f"estimated: {r.trips} trips (Strait ferries and Moroccan trains: estimated timetables)")
            if r.dropped_examples:
                print(f"  skipped (places not in the database): {', '.join(r.dropped_examples)}")
            continue
        print(f"{r.feed}: {r.trips} trips, {r.stop_times} stop times; stops: {r.stops_matched} by code, "
              f"{r.stops_by_distance} by distance, {r.stops_synthetic} synthetic, {r.stops_dropped} dropped")
        if r.dropped_examples:
            print(f"  dropped e.g.: {', '.join(r.dropped_examples[:6])}")
    print(f"built {timetables_path()} (full stop matching report in its match_report table)")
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

    p = sub.add_parser("build-timetables", help="build the timetables database (needs build-places)")
    p.set_defaults(func=cmd_build_timetables)

    p = sub.add_parser("places", help="search cities in the places database")
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--nodes", action="store_true", help="also list each city's stations and airports")
    p.set_defaults(func=cmd_places)

    args = parser.parse_args(argv)
    # Windows consoles default to cp1252; station names like 'Bucureşti' must not crash the output.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    for name in getattr(args, "sources", None) or []:
        if name not in SOURCES:
            parser.error(f"unknown source {name!r} (choose from {', '.join(SOURCES)})")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
