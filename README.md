# every-travel

Multi-modal travel route optimizer: combines trains, buses, flights and ground transfers, explores
alternative origins and hubs (e.g. Paris → Casablanca via Lille), and returns a Pareto set of options
by cost, duration and transfer risk.

Status: skeleton. Search, Pareto filtering and self-transfer rules work end to end on a mock
provider. Flights can come from Duffel (test mode) instead; trains and buses are still mock data. See [ARCHITECTURE.md](ARCHITECTURE.md).

## Quick start (Python 3.12+, [uv](https://docs.astral.sh/uv/))

```powershell
uv sync
uv run every-travel PAR CAS 2027-01-15
uv run pytest -q
```

## Web app

```powershell
uv run every-travel-web            # http://127.0.0.1:8000
uv run every-travel-web --duffel   # flights from Duffel test mode
```

Pick a city pair and a date and you get the labelled options, each with a step-by-step itinerary
(local times, change times, separate-ticket warnings). A link like
`http://127.0.0.1:8000/?from=PAR&to=CAS&date=2027-01-15` opens straight on a search. The JSON API
behind it: `GET /api/places`, `POST /api/search`, `GET /api/health` (docs at `/docs`).

## Real open data (work in progress)

```bash
uv run every-travel-data fetch              # downloads Trainline, OurAirports, SNCF and FlixBus data (~70 MB) into data/raw/
uv run every-travel-data build-places       # builds data/places.sqlite (cities, stations, airports)
uv run every-travel-data places paris --nodes
uv run every-travel-data build-timetables   # builds data/timetables.sqlite from SNCF + FlixBus (~20 s)

uv run every-travel paris bordeaux 2027-01-15 --real          # real trains and buses
uv run every-travel paris casablanca 2027-01-15 --real        # multi-day ground route (estimated ferry + Morocco)
uv run every-travel paris bruxelles 2027-01-15 --real --modes train --max-legs 1   # only direct trains
uv run every-travel-web --real                                # web app on real data (type a city)
uv run every-travel-web --real --duffel                       # + flights from Duffel test mode
```

`data/` is git-ignored. Set `EVERY_TRAVEL_DATA_DIR` to keep it elsewhere. Sources, licences and
attribution are listed in `src/every_travel/data/sources.py`. Train and bus prices are
distance-based estimates (shown with ~ or ≈): GTFS feeds carry no fares. The Strait of Gibraltar
ferries and Moroccan trains use **estimated timetables** (`src/every_travel/data/curated/`), labelled
as such in every result, until real data is available.

## Real flights from Duffel (optional)

1. Create a **test** access token in the Duffel dashboard (it starts with `duffel_test_`; free, fake
   airline "Duffel Airways").
2. Put it in `.env` (copy `.env.example`; `.env` is git-ignored): `DUFFEL_ACCESS_TOKEN=duffel_test_...`
3. Check it, then search:

```powershell
uv run every-travel-duffel-smoke
uv run every-travel PAR CAS 2027-01-15 --duffel
```

Without the token, `--duffel` falls back to mock flights. Live tokens are refused unless you pass
`--allow-live`, because live searches can cost money.

## Layout

- `src/every_travel/`: domain models, provider interface, mock provider, search engine, CLI.
- `src/every_travel/web/`: FastAPI app and the static single-page UI (no build step).
- `src/every_travel/data/`: open-data download (`every-travel-data`), places database builder and catalog; curated airport-to-city links.
  GTFS importer (`gtfs.py`); providers `providers/gtfs.py` (timetables) and `providers/transfer.py` (estimated city transfers); `realdata.py` opens them.
- `tests/`: unit tests (no network).
- `tools/gemini-mcp/`: local MCP server that gives Claude Code a Gemini second opinion. See its README.
- `ARCHITECTURE.md`: decisions, data-source reality, Gemini's input.
- `suivi.md`: status logbook (what's done, open items, what's next).
- `CLAUDE.md`: working rules for Claude Code in this repo.
