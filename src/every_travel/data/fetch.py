"""Download open data sources into the data directory."""

from __future__ import annotations

from pathlib import Path

import httpx

from .sources import Source, raw_path

USER_AGENT = "every-travel/0.1 (open-data importer)"


def fetch(source: Source, *, root: Path | None = None, refresh: bool = False, timeout: float = 300.0) -> Path:
    """Download `source` unless it is already present (or `refresh`). Returns the local path.

    Writes to a temporary file first, so an interrupted download never leaves a truncated file
    that a later build would read as complete.
    """
    target = raw_path(source, root)
    if target.exists() and not refresh:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    try:
        with httpx.stream(
            "GET", source.url, follow_redirects=True, timeout=timeout, headers={"User-Agent": USER_AGENT}
        ) as response:
            response.raise_for_status()
            with partial.open("wb") as out:
                for chunk in response.iter_bytes(1 << 16):
                    out.write(chunk)
        partial.replace(target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return target
