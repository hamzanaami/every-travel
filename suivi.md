# Suivi: project status

Where every-travel stands, what has been done, and what comes next. Keep this file current at the
end of each work session. Design rationale lives in [ARCHITECTURE.md](ARCHITECTURE.md); this file
is the logbook.

_Last updated: 2026-12-15_

## Where we are

- **Real data in France, Belgium, Spain and Morocco** (places), with real SNCF and FlixBus
  timetables. Prices of trains and buses are estimates.
- **Long ground trips work:** Paris -> Casablanca finds Paris -> Bordeaux -> Algeciras -> ferry ->
  Tanger -> Casablanca over 3 days (~189 EUR, 61h55) in about 2 s. The ferries and Moroccan trains
  are **estimated timetables** for now (Morocco deferred, 2026-12-15).
- **Two ways to use it:** CLI and a local web app, each in demo mode (default) or `--real`.
- **Flights:** Duffel test mode only (fake "Duffel Airways"); no `DUFFEL_ACCESS_TOKEN` yet.
- **Tests:** 159 core + 16 Gemini server, none using the network.

### See it yourself

| What | How |
|---|---|
| Build the data (once) | `uv run every-travel-data fetch`, `build-places`, `build-timetables` (~25 s) |
| Web app, real data | `uv run every-travel-web --real`, then http://127.0.0.1:8000/?from=paris&to=casablanca&date=2027-01-15 |
| CLI | `uv run every-travel paris casablanca 2027-01-15 --real` |
| Demo mode | `uv run every-travel-web` / `uv run every-travel PAR CAS 2027-01-15` |
| API docs | http://127.0.0.1:8000/docs |
| Tests | `uv run pytest -q` and `uv run --directory tools/gemini-mcp pytest -q` |

## What has been done

| # | Step | Commit / PR | Summary |
|---|---|---|---|
| 1 | Gemini advisor + project rules | `c12b44b` | Local MCP server (`ask_gemini`, `review_code`) and the `CLAUDE.md` working rules |
| 2 | Search core (Part B) | `2267393` | Timezone-aware models, `Decimal` money, provider protocol, mock provider, candidate hubs by reach time, stitching with self-transfer buffers, Pareto front over (price, duration, self-transfers), cheapest / fastest / balanced labels |
| 3 | Enumeration cap | `1d31639` | `max_routes` bounds the exhaustive search and warns when it is hit |
| 4 | Duffel flights (test mode) | `452fb5e` | Offers become legs, multi-leg tickets are ridden whole, 429/503 handling, look-to-book cost control, live tokens refused by default |
| 5 | Web app | `c14d60a`, PR #1 (merged) | FastAPI API + single page (labelled cards, itinerary timeline, shareable links). Caches and budgets are shared between searches, but stats and the call cap belong to each search. Shared Duffel budget of 300 calls/h. Logging |
| 6 | Fix blank `/docs` | PR #2 (merged) | The strict CSP blocked Swagger UI's CDN script; the docs pages are now exempt |
| 7 | This logbook + Gemini quota rules | PR #3, PR #4 (merged) | `suivi.md`; `CLAUDE.md` rules for the free tier (5/min, 20/day per model) |
| 8 | M0 + M1: sources and places | PR #5 (merged) | Downloads (Trainline, OurAirports, SNCF, FlixBus); `places.sqlite` with 8,210 cities and 10,023 nodes |
| 9 | M2: real timetables | PR #6 (merged) | SNCF + FlixBus GTFS in `timetables.sqlite`, `--real` mode, city search box, estimated fares and transfers |
| 10 | M3: corridors + estimated Morocco | PR #7 (merged) | Multi-city, multi-day ground search; ferry mode; estimated Strait ferries and ONCF trains |
| 11 | Options re-run the search | PR #8 (merged) | Changing an option re-runs the search (it used to need a new Search click) |
| 12 | Ways to travel + ride limit | PR #9 (merged) | Rule out train, bus, flight or ferry; "Most rides per trip" counts rides only, 1 = direct (web, API, CLI) |
| 13 | City lookup + nearest working days | this branch (`claude/lookup-and-dates`) | "cas" now means Casablanca (served cities first); when nothing is found, the closest days before/after with a route are suggested |

### Gemini consultations

Full detail is in ARCHITECTURE.md, "Gemini's input".

| # | Topic | Outcome |
|---|---|---|
| 1 | Pareto front vs single answer | Adopted: Pareto filters, labels present the result; self-transfers became a criterion |
| 2 | Language and stack | Confirmed Python 3.12 / uv / pydantic / asyncio |
| 3 | Review of the search core | **Not held**: Gemini errors (504, 503, then 429 quota) |
| 4 | Duffel design | **Not held**: quota used up |
| 5 | Web app design + diff review (gemini-3.5-flash-lite) | No real bug found; 2 regression tests added for the concerns it raised |
| 6 | Verdict on the web app (Gemini conversation) | "Ship with changes". Adopted: charge the budget inside the semaphore, server-side logging. Rejected after checking: cache aliasing (the cache already returns copies) |
| 7 | Real-data strategy | Local GTFS + SQLite first, MOTIS later; Travelpayouts estimates + Duffel verification for flights |
| 8 | Review of M1 (places) | "Merge with changes": Windows file lock, thread lock, `.part` cleanup adopted; 3 findings rejected with evidence |
| 9 | M2 design | "Go with changes": FlixBus "local times" claim rejected (times are UTC, verified); airport filter, covering index, materialised calendars adopted |
| 10 | M3 design | "Go with changes": per-corridor stitching, dates from actual arrivals, tail diversity adopted; corridors trigger on "no ground-only route" instead of "no route" |
| 11 | M3 code review | "Merge with changes": 2 "High" findings rejected with evidence; checking a third found a real bug (wait cap vs pruning), fixed with a test; night-departure guard added |

## Open items

- [ ] **Owed Gemini reviews:** the search core (#3) and the Duffel design (#4) were never reviewed.
- [ ] **Real Morocco and ferry data** (deferred): ONCF publishes no open data; FerryhAPI
  (Ferryhopper's B2B API) is the candidate for Baleària ferries. Until then, estimates.
- [ ] **Duffel test token** in `.env` to try train -> flight routes.
- [ ] **Test warning:** Starlette recommends `httpx2` for its TestClient. Harmless today.
- [ ] **Duffel offset assumption:** confirm on the first test-mode call that segment times are
  local airport times.
- [ ] **Rename `stats.legs`?** It counts fetched legs only. Deferred; it would change an API field.

## Known limits

- Train, bus, transfer and ferry prices are estimates; Moroccan trains and ferries are estimated
  timetables.
- Missing operators: Eurostar, Renfe (FlixBus covers Spain for now).
- Searches depart on the requested day only (corridors may continue for up to 4 days).
- No currency conversion: a route must use one currency.
- The web app runs as one process with no auth, so it is local only.

## What we might try next

- **Real flights in corridors' place:** a Duffel test token first; Travelpayouts cached prices for
  estimates, Duffel live to confirm a shortlist (a cost decision).
- **More operators:** Eurostar and Renfe GTFS (Madrid -> Algeciras by train).
- **Speed:** Paris searches take 1-3 s; batch the SQLite queries per origin node.
- **Departure window and "arrive by"** in the search form; searching from the evening before.
- **Real Morocco data** when a source exists (see open items).
- **Later:** MOTIS for ground routing once the corridor approach shows its limits.
