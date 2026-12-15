"""Open data sources: where each one comes from, its licence and the attribution it needs.

Checked December 2026 (see ARCHITECTURE.md, "Data sources"). Raw downloads go under
`<data dir>/raw/<source name>/` and are never committed.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Source:
    name: str
    url: str
    filename: str
    licence: str
    attribution: str


SOURCES: dict[str, Source] = {
    s.name: s
    for s in (
        Source(
            name="trainline",
            url="https://raw.githubusercontent.com/trainline-eu/stations/master/stations.csv",
            filename="stations.csv",
            licence="ODbL 1.0",
            attribution="Station data © Trainline EU and contributors (github.com/trainline-eu/stations), ODbL.",
        ),
        Source(
            name="ourairports",
            url="https://davidmegginson.github.io/ourairports-data/airports.csv",
            filename="airports.csv",
            licence="Public domain",
            attribution="Airport data from OurAirports (ourairports.com), public domain.",
        ),
        Source(
            name="sncf",
            url="https://eu.ftp.opendatasoft.com/sncf/plandata/Export_OpenData_SNCF_GTFS_NewTripId.zip",
            filename="gtfs.zip",
            licence="ODbL 1.0",
            attribution="Timetables: SNCF Voyageurs, 'Horaires SNCF' (transport.data.gouv.fr), ODbL.",
        ),
        Source(
            name="flixbus",
            url="https://gtfs.gis.flix.tech/gtfs_generic_eu.zip",
            filename="gtfs.zip",
            licence="ODbL 1.0",
            attribution="Timetables: FlixMobility, 'Réseau européen FlixBus et FlixTrain' (transport.data.gouv.fr), ODbL.",
        ),
    )
}


def data_dir() -> Path:
    """Root of downloaded and built data: $EVERY_TRAVEL_DATA_DIR, else ./data."""
    return Path(os.environ.get("EVERY_TRAVEL_DATA_DIR") or "data").resolve()


def raw_path(source: Source, root: Path | None = None) -> Path:
    return (root or data_dir()) / "raw" / source.name / source.filename
