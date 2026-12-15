# Suivi: project status

Where every-travel stands, what has been done, and what comes next. Keep this file current at the
end of each work session. Design rationale lives in [ARCHITECTURE.md](ARCHITECTURE.md); this file
is the logbook.

_Last updated: 2026-12-14_

## Where we are

- **Works end to end on demo data.** Paris -> Casablanca with Lille and Brussels as alternative
  hubs. Everything else (other cities, real trains and buses) still needs real data.
- **Two ways to use it:** CLI (`every-travel PAR CAS 2027-01-15`) and a local web app
  (`every-travel-web`, http://127.0.0.1:8000).
- **Flights:** mock by default. Duffel works in test mode, which returns the fake airline
  "Duffel Airways", not real flights.
- **Tests:** 91 on `main`, 92 once PR #2 is merged. None of them use the network.

### See it yourself

| What | How |
|---|---|
| Web app | `uv run every-travel-web`, then open http://127.0.0.1:8000/?from=PAR&to=CAS&date=2027-01-15 |
| API docs | http://127.0.0.1:8000/docs (blank until PR #2 is merged) |
| CLI | `uv run every-travel PAR CAS 2027-01-15` (add `--duffel` with a `duffel_test_` token in `.env`) |
| Tests | `uv run pytest -q` and `uv run --directory tools/gemini-mcp pytest -q` |

On the page:
- **The three labelled results.** The bus via Lille (EUR 79) is cheapest, the TGV via Lille
  (EUR 96) is balanced and the Orly flight (EUR 175) is fastest.
- **Options -> "My time is worth" set to 100.** The balanced label moves to the flight.
- **Options -> hub radius set to "none".** Only direct flights are left.

## What has been done

| # | Step | Commit / PR | Summary |
|---|---|---|---|
| 1 | Gemini advisor + project rules | `c12b44b` | Local MCP server (`ask_gemini`, `review_code`) and the `CLAUDE.md` working rules |
| 2 | Search core (Part B) | `2267393` | Timezone-aware models, `Decimal` money, provider protocol, mock provider, candidate hubs by reach time, stitching with self-transfer buffers, Pareto front over (price, duration, self-transfers), cheapest / fastest / balanced labels |
| 3 | Enumeration cap | `1d31639` | `max_routes` bounds the exhaustive search and warns when it is hit |
| 4 | Duffel flights (test mode) | `452fb5e` | Offers become legs, multi-leg tickets are ridden whole, 429/503 handling, look-to-book cost control, live tokens refused by default |
| 5 | Web app | `c14d60a`, PR #1 (merged) | FastAPI API + single page (labelled cards, itinerary timeline, shareable links). Caches and budgets are shared between searches, but stats and the call cap belong to each search. Shared Duffel budget of 300 calls/h. Logging |
| 6 | Fix blank `/docs` | `8c5bb9e`, PR #2 (**open**) | The strict CSP blocked Swagger UI's CDN script; the docs pages are now exempt |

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

## Open items

- [ ] **Merge PR #2** (the `/docs` fix).
- [ ] **Owed Gemini reviews:** the search core (#3) and the Duffel design (#4) were never reviewed.
  The configured model (`gemini-3.8-flash`) has a free tier of 20 requests/day.
  `gemini-3.5-flash-lite` works as a fallback; `.env` is deliberately left unchanged.
- [ ] **Test warning:** Starlette says `httpx` with its TestClient is deprecated in favour of
  `httpx2`. It is harmless today. Check Starlette's docs before switching.
- [ ] **Duffel offset assumption:** Duffel returns segment times without an offset; we treat them
  as local airport times. Confirm on the first live test-mode call.
- [ ] **Rename `stats.legs`?** It counts fetched legs only. Deferred; it would change an API field.

## Known limits

- All ground data and prices are invented. The page says so in a banner.
- The search only looks at the requested day, so an overnight bus from the evening before is
  never found.
- No currency conversion: a route must use one currency.
- Exhaustive DFS capped by `max_routes`. Real timetables will need a per-pair filter or a smarter
  search.
- The web app runs as one process with no auth, so it is local only. More workers would need
  Redis for caches and budgets.

## What we might try next

### Main track: real data (proposal, not started)

The engine only ever asks a provider for the legs from A to B on a date, so real data can come in
one part at a time:

| Part | Today | Proposed source | Effort |
|---|---|---|---|
| Places (stations, airports, city groups) | 11 hand-written nodes | OurAirports + the open Trainline stations dataset | Easy |
| Reach times ("Lille is 62 min away") | hand-written table | Computed offline from timetables | Medium |
| Ground legs (trains, buses) | mock timetable | GTFS feeds (SNCF via transport.data.gouv.fr, SNCB) in a local SQLite "direct trips A -> B" index | Medium-hard |
| Prices | invented | Flights: Duffel. Trains and buses: per-km estimates (no open fare data exists) | Easy |

Proposed milestones for a France + Belgium slice:

1. **M0:** verify the sources: licences (ODbL attribution), download URLs, feed availability.
2. **M1:** real places. Import into `places.sqlite`, then turn `/api/places` into a search box.
3. **M2:** `GtfsProvider`. Direct trips per pair, stop -> node matching, fare estimates.
4. **M3:** computed reach times. Stress-test the search on real data and add the per-pair leg
   filter (drop a leg that leaves earlier, arrives later and costs more than another).
5. **Later:** live Duffel for real flights. This costs money, so it is a deliberate decision.

Alternatives considered for ground legs:
- **A journey-planner API per pair** (SNCF / Navitia): less code, but daily quotas and
  single-operator coverage.
- **Self-hosted MOTIS / OTP2:** powerful but heavy, and it duplicates our own stitching.

### Decisions pending (yours)

- **Scope:** France + Belgium first (recommended), or wider?
- **Ground data:** local GTFS index (recommended), or an API?
- **Gemini consultation** on this plan before starting, as `CLAUDE.md` requires. Either wait for
  the quota reset, or paste a brief into a Gemini conversation.

### Smaller ideas

- Departure-time window and "arrive by" in the search form.
- Search the evening before, to find overnight buses and trains.
- A map of the route on the result card.
- FX conversion so routes can mix currencies.
- Bigger fronts: a sort-based skyline instead of the O(n^2) Pareto filter, and de-duplicating
  routes that are effectively the same.
