# Architecture

every-travel finds multi-modal routes (train, bus, flight, ground transfer). It also tries
alternative departure hubs (e.g. Paris -> Casablanca by first taking a TGV to Lille) and returns a
small Pareto set of options instead of one winner. This document records what was decided and why.
Status: search engine with a mock provider and an optional Duffel test-mode flight provider, used
from a CLI and a local web app.

## Stack: Python 3.12, uv, pydantic v2, pytest

- The core problem is I/O fan-out (many provider calls per search) and modest in-process search
  over a small per-request graph. `asyncio` handles this well.
- `zoneinfo` and `decimal.Decimal` are in the standard library. Getting timezones and money right
  matters more here than raw speed.
- The repo already uses uv (for `tools/gemini-mcp`), and the developer works alone on Windows.
- Pydantic v2 gives validated, frozen domain models. They will serialize directly once a FastAPI
  layer exists.
- Rejected: TypeScript has no standard `Decimal`, and timezone support is fragmented until
  `Temporal` is everywhere. Go and Rust are faster, but the CPU-heavy part (timetable routing over
  national GTFS feeds) should not be hand-written anyway. See below.

## Layout

```
src/every_travel/
  models.py            Node, Leg, Route, Connection, SearchRequest, SearchResult, TransferBuffers
  pareto.py            dominates(), pareto_front()
  search.py            SearchEngine: candidate expansion, query plan, stitching, labels
  providers/base.py    Provider protocol, ProviderError, QuotaExceeded
  providers/gateway.py ProviderGateway: cache, in-flight dedupe, call budget, concurrency, stats
  providers/mock.py    deterministic fake data for PAR -> CAS via LIL/BRU
  providers/duffel.py  Duffel flight provider (httpx): offer requests -> Legs, 429/503 handling
  cli.py               `every-travel PAR CAS 2027-01-15 [--duffel]`
  web/app.py           FastAPI app: /api/places, /api/search, /api/health, static UI; `every-travel-web`
  web/static/          index.html, app.css, app.js (vanilla, no build step)
  smoke.py             `every-travel-duffel-smoke`: opt-in live Duffel check
tests/                 pytest, no network (Duffel HTTP via httpx.MockTransport + fixtures/)
tools/gemini-mcp/      separate uv project: the Gemini advisor MCP server
```

## Domain model

- **Node**: a station, bus station or airport. `city_group` ties together the nodes of one metro
  area (PAR = Gare du Nord, Bercy, CDG, ORY). Requests are made between city groups.
- **Leg**: one timetabled, priced movement from one provider. Times are timezone-aware.
  `price` is a `Decimal` with a currency. `ticket_id` groups legs sold as one booking;
  `ticket_seq` / `ticket_legs` give each leg's position in it. A multi-leg ticket (e.g. a Duffel
  offer with a connection) carries its whole price on its first leg and 0 on the others.
  `fare_is_estimate` marks prices that are not real quotes.
- **Route**: legs plus the `Connection` between each consecutive pair. A connection has a kind
  (protected or self-transfer), a gap, the minimum required and a tight flag. The Pareto criteria
  are `(total price, duration minutes, self-transfers)`.
- **SearchRequest / SearchResult**: the result holds labelled options with warnings, result-level
  warnings, per-provider stats (queries, cache hits, quota skips, errors) and search stats.

### Time handling

Python subtracts two datetimes that share a `tzinfo` object by wall clock. That ignores DST
changes: 01:30 -> 03:30 on the spring-forward night counts as 2h when only 1h passes. Every
elapsed-time computation therefore goes through `models.elapsed()`, which converts to UTC first.
Mock legs are defined by local departure plus duration, and the arrival is computed in the
destination's zone. This matters for real data too: the installed tzdata currently gives
`Africa/Casablanca` UTC+0, not Paris's UTC+1. Hand-written local arrival times would have produced
4-hour Paris-Casablanca flights.

## Search

1. **Candidate expansion by reach time, not radius.** `Provider.nodes_near(group, max_minutes)`
   returns nodes with a typical fastest reach time. Lille (62 min by TGV) is a better candidate
   than a closer town with no fast link. The engine keeps the `max_candidates_per_side` fastest
   nodes within `max_positioning_minutes` (default 180, so Amsterdam at 200 is never queried).
2. **Query plan, not a global graph.** The engine only queries these pairs:
   - origin group -> hub (positioning);
   - hub <-> hub in the same city group (e.g. Lille Europe -> Lille airport shuttle);
   - origin side -> destination side (main legs);
   - destination hub -> destination group (egress).

   `Provider.supports()` is a free local check, so a flight API is never charged for a
   station-to-station pair. Flights are queried per candidate pair, the way flight APIs work.
3. **Stitching.** A depth-first search chains legs up to `max_legs` **rides** (see below). Consecutive legs must meet at
   the same node, depart after the previous leg arrives, share a currency, and respect buffers.
   Revisiting a node or returning to the origin group is not allowed. **Ticket integrity:** a
   multi-leg ticket is ridden in full and in order, and no route boards one mid-way, because an
   offer is priced as a whole (its second segment alone is not for sale at that price). The
   `Route` validator enforces the same rule.
4. **Self-transfer buffers** (`TransferBuffers`, all configurable per request):
   - same ticket (protected): 0 min, since the carrier's own minimum connection time applies;
   - separate tickets: ground -> ground 20 min, any -> flight 120 min, flight -> any 90 min (the
     larger one applies);
   - connections that pass but fall within `tight_margin` (15 min) of the minimum are flagged.

   Connections under the minimum are rejected and counted in `stats.connections_rejected`.
5. **Pareto front** over (price, duration, self-transfers), then **labels**:
   - cheapest: lowest price;
   - fastest: shortest duration;
   - balanced: lowest generalized cost = price + value_of_time x hours + penalty x self-transfers.
     The defaults are EUR 15/h and 0, and both are request parameters.

   Pareto is the filtering layer. The labelled list is the presentation.
6. **Warnings** on each option: number of self-transfers (unprotected tickets), each tight
   connection, and estimated fares. Result-level warnings cover quota skips or provider errors
   (results may be incomplete) and empty results.

### Mock scenario (Paris -> Casablanca, 2027-01-15)

| Option | Price | Time | Self-transfers | Label |
|---|---|---|---|---|
| Bus Bercy -> Lille Europe, shuttle, flight LIL -> CMN | 79 | 8h35 | 2 (both tight) | cheapest |
| TGV Nord -> Lille Europe, shuttle, flight LIL -> CMN | 96 | 7h19 | 2 (one tight) | balanced |
| Flight ORY -> CMN 18:30 | 175 | 3h00 | 0 | fastest |

The search drops dominated options. CDG 13:00 (190) and ORY 07:00 (260) lose to ORY 18:30. The
Eurostar -> Brussels -> Charleroi route (111, 8h50) loses to the Lille bus. The search rejects
Eurostar -> Brussels-Midi -> BRU airport: it leaves only 60 min before a flight on a separate
ticket, below the 120 min minimum.

## Ways to travel and the ride limit

Requested by the developer (2026-12-15): the traveller can rule out kinds of transport, and the
leg limit must read "1 = direct".

- **`SearchRequest.modes`:** the allowed kinds of transport (train, bus, flight, ferry; all by
  default). Shuttles and taxis inside a city (`ground_transfer`) are always allowed: they only
  link two rides.
  - A provider whose modes are all excluded is never called, so excluding flights spends no
    Duffel quota.
  - Excluded legs are dropped before stitching.
  - The corridor search needs a provider that serves an allowed ground mode.
- **`max_legs` counts rides, not legs** (default 6, max 8; 1 = direct).
  - A transfer inside a city doesn't count. Train + shuttle + flight is 2 rides, where it used to
    count as 3 legs.
  - Two transfers in a row are refused, so a route has at most 2 x rides + 1 legs.
  - A connecting flight on one ticket is 2 rides, so "1" means non-stop.
  - Corridors obey the limit too: a chain of n cities needs n - 1 rides and is skipped otherwise.
    The ground route to Casablanca has 5 rides.
- **Interfaces:** web page ("Travel by" checkboxes, "Most rides per trip (1 = direct)"), API
  fields `modes` and `max_legs`, CLI `--modes train,bus` and `--max-legs 1`.
- **Known gap:** the corridor city graph ignores excluded modes. With ferries off, it may still
  pick chains through the Strait, which then find no legs: a correct but wasted search. Building
  the graph per mode set fixes it if it matters.

## City lookup and nearest working days

Found by the developer on 2026-12-15: "par cas" on 23/12/2026 gave nothing.

- **Lookup bug:** typed names resolved to the prefix match with the most stations, so "cas" became
  Castagnède-du-Salat, a village with 3 stations and no service.
  - `RealData.search_cities` now ranks: exact code, then exact name, then cities with an airport,
    then the most served stations. Cities without trains, buses or an airport are left out.
  - The CLI, the API and the page's suggestions all use it.
- **Real gap:** the only coach into Algeciras in the data runs 3 days a week, and not over
  Christmas, so a ground route leaving Paris on 23/12 doesn't exist.
- **Nearest working days:** when nothing is found, the engine re-runs the search for up to 3 days
  before and after, stopping at the first day with a route in each direction.
  - Never in the past.
  - Only free, local providers are asked (no call cap, no shared budget), so it never spends
    Duffel quota. The days found are for ground routes.
  - `SearchResult.nearby_dates`; the page shows them as buttons that run that day's search.
  - Cost: each probe is a full search (~2 s for Paris -> Casablanca). The two directions run
    concurrently; the 23/12 case takes ~9 s in total.

## Provider layer

- `Provider` is a `typing.Protocol` (async), so adapters need no base class:
  `supports`, `get_node`, `nodes_in_group`, `nodes_near`, `search_legs`, plus `name` and `modes`.
- Adapters raise `ProviderError` for recoverable failures and `QuotaExceeded` for 429 or exhausted
  budgets. Anything else is a bug and propagates.
- `ProviderGateway` wraps each provider with:
  - an in-process TTL cache keyed by (origin, destination, date);
  - de-duplication of identical in-flight calls;
  - a per-gateway call budget;
  - a concurrency semaphore;
  - stats.

  A shared cache (Redis) and a cross-process rate limiter come with multiple workers.
- The gateway records the last provider error, and the search result shows it as a warning, so a
  rejected token doesn't look like "no flights found".

## Web app

- **FastAPI + a static page, no JS build step.** The UI is one page (form, labelled options,
  itinerary timeline), so vanilla JS with a tiny `h()` element helper is enough. All text goes in
  through text nodes, never `innerHTML`, and the page is served with a strict CSP
  (`script-src 'self'`, hence separate `.js`/`.css` files). Move to a framework when there is
  real client state (accounts, saved trips, maps).
- **Per-request gateways over shared state.** Before this, a `ProviderGateway` held both the
  cache and the per-run stats and budget. Sharing one across HTTP requests would mix users' stats
  and turn the per-run cap into a lifetime cap. Now:
  - `LegCache` (TTL, in-flight de-duplication, bounded at 10,000 entries) and the per-provider
    concurrency semaphore live as long as the process, one per provider (`ProviderSlot`);
  - each search builds fresh gateways on top of them, so `queries` / `cache_hits` describe that
    search and `max_calls` caps that search;
  - `CallBudget` adds a sliding-window cap shared by all searches: Duffel gets 300 calls per hour
    on top of 30 per search. The per-search cap is checked first, so it never spends the shared budget.
    The shared budget is charged only once the provider's semaphore slot is held, so a search
    cancelled or timed out while queued spends nothing. If the budget refuses, the shared
    in-flight future is cancelled: searches waiting on it re-check the budget themselves and
    record their own skip, rather than receiving an empty answer counted as a cache hit.
- **Logging.** Provider errors, quota and budget refusals, unexpected exceptions and search
  timeouts are logged server-side (`every-travel-web` logs at INFO). The API still answers with
  the degraded result or a 504, but the server now records why.
- **Cancellation across searches.** When two searches wait on the same in-flight provider call
  and the one that started it is cancelled (its client went away), the other one re-fetches
  instead of failing.
- **What the client may set.** `SearchQuery` exposes date, cities, hub radius (up to 6h), max legs
  and the two "balanced" weights. `max_routes` and candidates per side stay server-side, because
  they bound CPU time. A search also has a 60 s timeout.
- **Times in the UI.** The API sends ISO datetimes with each place's own offset. The page shows
  the wall-clock part as is (local time at that station) and computes durations with
  `Date.parse`, which honours the offsets, so no browser time zone gets involved.
- **Local only by default.** `every-travel-web` binds to 127.0.0.1 and warns on any other host:
  there is no authentication or per-client rate limiting yet, and with `--duffel` every visitor
  spends the same Duffel budget.

## Duffel flight provider

Checked against Duffel's docs in December 2026: `POST /air/offer_requests?return_offers=true&supplier_timeout=20000`,
headers `Authorization: Bearer`, `Duffel-Version: v2`, `Accept`/`Content-Type: application/json`,
`Accept-Encoding: gzip`. Errors come as `errors[]` with `type`, `code`, `title`, `message`.
The rate limit is reported in `ratelimit-limit` / `ratelimit-remaining` / `ratelimit-reset` (an HTTP
date), with 429 `rate_limit_exceeded` when exceeded. Test tokens start with `duffel_test_` and return
the fake airline Duffel Airways (ZZ).

- **Scope:** flights only, airport to airport (`supports()` needs two airports with `iata` in
  different city groups), one-way, one adult, economy, `max_connections=1`. Nodes and ground legs
  still come from the mock catalog (`MockProvider(include_flights=False)`).
- **Mapping:** one offer = one ticket. Each segment becomes a `Leg` with `ticket_id` = offer id.
  Offers that start or end at a different airport from the one requested, or that fail to parse,
  are skipped. Only the 50 cheapest offers per pair are kept. I deliberately don't Pareto-prune per
  pair, because departure time decides which positioning legs connect.
- **Times:** the docs' samples show segment `departing_at` / `arriving_at` without an offset, next to
  each airport's `time_zone`. They are treated as local airport times. **This is an assumption the
  docs don't state; the first live test-mode call should confirm it.**
- **Errors:**
  - 401/403 raise `DuffelConfigError` (fix the token, don't retry).
  - 429 waits until `ratelimit-reset` if that is at most 20 s away (up to 3 retries), otherwise
    raises `QuotaExceeded`.
- **Pacing (2026-12-15, after a 429 on TNG -> CMN in test mode):** the rate limit is per token,
  so the provider itself paces requests for every search that shares it:
  - at most 2 offer requests in flight (the gateway allowed 8);
  - it remembers `ratelimit-remaining` / `ratelimit-reset` from every answer. When none are
    left, the next request waits for the reset (up to 20 s) instead of earning a 429; a later reset
    is reported as `QuotaExceeded` without sending anything.
  - The engine asks flight-only providers about main hops only (origin side -> destination side),
    never about positioning hops (Paris airports -> Lille, Rabat/Tanger -> Casablanca): ground
    transport covers those, and Duffel's own offers already include connections. Paris ->
    Casablanca on real data went from 17 to 12 Duffel requests per search.
  - 503/504 retry with backoff. Other statuses (including 502, which Duffel says not to retry)
    raise `ProviderError`. httpx timeouts are set above Duffel's own supplier timeout.
- **Cost control (look-to-book):** live Duffel charges for excess searches. So the CLI caps Duffel
  at 30 calls per run and caches for 10 min (offers expire in 15-30 min). `supports()` keeps station
  pairs off the API, and live tokens are refused unless `--allow-live` is passed.
- **Token:** `DUFFEL_ACCESS_TOKEN` from the environment only (the CLI loads `.env`). Without it,
  `--duffel` falls back to mock flights with a note. `every-travel-duffel-smoke` makes one real
  test-mode request and skips when the token is missing.

## Data sources (checked December 2026)

| Source | Status | Use |
|---|---|---|
| Amadeus Self-Service | Closed July 17, 2026 | none |
| Kiwi Tequila | Invite-only since May 2024 | none unless invited |
| Skyscanner | Partner-only | none |
| Duffel | Self-serve, free test mode. Live: $3 per order plus fees on excess searches | first flight adapter |
| GTFS feeds (SNCF, SNCB, ...) | Open schedules, **no fares** | ground timetables; fares stay labelled estimates |
| Navitia | Journey planning API over GTFS; free tier 5,000 requests/month | too small for our query fan-out |
| FlixBus API | Affiliate-only | none; its open GTFS timetable is used instead (below) |
| Travelpayouts / Aviasales Data API | Free with a partner account; cached cheapest prices (~48 h) | candidate flight-price estimate |

**Downloaded open data (checked 2026-12-15, see `src/every_travel/data/sources.py`):**

| Source | Content | Licence | Notes |
|---|---|---|---|
| Trainline `stations.csv` | 71,868 stations and cities, UIC codes, city parents | ODbL | city parents are incomplete (CDG not under Paris, Moroccan cities have no stations) |
| OurAirports `airports.csv` | 86,530 airports with IATA codes | public domain | no timezone column: derived from country, with region overrides (Canaries, Azores, Madeira) |
| SNCF "Horaires SNCF" GTFS | TGV, Intercités, TER; 8,388 stops; 2026-12-14 to 2027-05-31 | ODbL | **only `calendar_dates.txt`** (no `calendar.txt`), no `stop_timezone` (agency: Europe/Paris), no fares; StopArea ids carry the UIC8 code (`StopArea:OCE87686006`), which matches Trainline's `uic8_sncf` exactly |
| FlixBus/FlixTrain Europe GTFS | 2,161 stops; 2026-12-13 to 2027-06-13 | ODbL | both calendar files; `stop_timezone` on every stop (agency timezone is UTC); no fares; stop ids are UUIDs that Trainline's `flixbus_id` does not match, so stops are matched by location. Direct trips reach Algeciras from Bordeaux, Bayonne and Madrid |
| ONCF (Morocco) | only an unofficial third-party GTFS, expired end of 2025 | ODbL | not used: Moroccan trains and the Strait ferries will be a small curated timetable |

## Places database

`every-travel-data build-places` turns Trainline and OurAirports into `data/places.sqlite`
(git-ignored, ~3 s) with `groups` (cities) and `nodes` (stations, airports). Each node belongs to
exactly one group, by deterministic rules (never fuzzy name matching):

1. A station walks its `parent_station_id` chain up to an `is_city` row.
2. An airport uses the curated `src/every_travel/data/curated/airport_groups.csv` (IATA -> city slug) when listed;
   otherwise the city with the most stations within 30 km (ties: nearest), so CDG joins Paris
   rather than Roissy-en-France; otherwise it is its own group (`airport-xyz`).
3. A station without a city: an airport station joins its airport's group within 3 km; any other
   station joins the nearest city or station group within 3 km, else starts its own group. Only
   airport stations use the airport rule, so Beauvais town stops don't end up in Paris via BVA.
4. A city with no station (Trainline's Moroccan cities) becomes a node itself (kind `city`), even
   when the city has an airport, so curated ground legs have somewhere to arrive.

Group ids are Trainline city slugs (`paris`, `bruxelles`, `casablanca`), disambiguated with the row
id on the few slug clashes. The default scope is FR, BE, ES, MA (`--countries` to change it).
The timetables database (below) and `--real` mode use it.

## Timetables database and real-data mode (M2)

`every-travel-data build-timetables` imports the SNCF and FlixBus GTFS feeds into
`data/timetables.sqlite` (~50 MB, ~20 s). It records the places database's `build_id` and refuses
to load against a different places build. Decisions with their evidence are in Gemini input #9.

- **Stop matching** (coordinates and codes, never names):
  - SNCF: StopArea UIC8 -> node, else nearest node within 0.5 km.
  - FlixBus: nearest node within 1 km; else a synthetic `flixbus:<stop_id>` coach-stop node in
    the nearest node's group (1-3 km) or in its own group (3-10 km); else dropped.
  - Real feeds: SNCF 4,327 stop points by UIC8, 177 by distance, 508 dropped (foreign stations);
    FlixBus 198 by distance, 101 synthetic, 1,862 dropped (outside FR/BE/ES/MA).
  - The full per-stop outcome is in the `match_report` table.
- **Times:** stored as GTFS writes them, in seconds from the service day's "noon minus 12 h" in
  the agency timezone (UTC for FlixBus, verified). A query for date D looks at service dates D-1
  and D and converts the local day at the departure stop into a `dep_s` range, so after-midnight
  trips and DST days come out right.
  - `pickup_type`/`drop_off_type` 1 store no departure/arrival, so a leg never boards or alights
    where the feed forbids it (FlixBus cabotage rules, SNCF set-down-only stops).
  - Coupled trains (same times and product, two numbers) are merged.
- **Calendars** are expanded into `active(service, date)` (1.06M rows).
- **Reach** = fastest direct trip between two nodes (59k pairs <= 6 h). `nodes_near` returns, per
  reachable city that **has an airport** and is >= 20 min away, its 2 fastest-reached stations
  plus its airports at +30 min.
  - In M2 hubs exist to reach a flight. Close suburbs (Pessac, Massy) used to fill every slot and
    crowd out Lille and Brussels.
  - Ground routes through intermediate cities need the multi-hub search (M3).
- **Prices** are estimates: straight-line km x 1.25 x a per-product rate (TGV INOUI 0.12 EUR/km,
  OUIGO 0.06, TER 0.11, FlixBus 0.05 + 3 EUR, ...), always `fare_is_estimate`.
- **Transfers.** `CityTransferProvider` adds estimated station <-> airport transfers inside a city
  (every 15 min 05:00-23:30, 20 min + km at 25 km/h, 3 EUR + 0.60 EUR/km).
- **Search pruning.** The DFS skips a next leg when an already-taken, non-tight single-ticket leg
  of the same mode to the same node costs no more and arrives no later. The front keeps one option
  per identical (price, duration, self-transfers), the earliest.
- **Modes:** `every-travel <from> <to> <date> --real` and `every-travel-web --real` (city search
  box, codes like `paris` or a name prefix). Demo mode stays the default and is what the tests use.

Measured on the real feeds for 2027-01-15, in-process; none of these searches hit `max_routes`:

| Search | Time | Provider queries | Routes stitched | Front |
|---|---|---|---|---|
| paris -> bordeaux | 1.9 s | 282 | 310 | OUIGO 2h07 ~37 EUR, FlixBus ~34 EUR |
| paris -> bruxelles | 2.0 s | 253 | 1,318 | TGV 1h37, FlixBus ~18 EUR, bus+TGV via Lille |
| paris -> lyon | 2.9 s | 439 | 2,122 | TGV 1h50 ~30 EUR, FlixBus ~28 EUR |
| paris -> marseille | 3.8 s | 421 | 2,419 | OUIGO 3h18 ~49 EUR, INOUI 3h04 ~99 EUR |
| lille -> nice | 1.9 s | 133 | 158 | train + bus via Marseille, 8h18 |
| bordeaux -> madrid | 0.3 s | 25 | 3 | FlixBus 8h15 |

## Corridor search and estimated timetables (M3)

Long ground trips need a chain of cities and several days: Paris -> Bordeaux -> Algeciras -> ferry
-> Tanger -> Casablanca takes ~2.5 days. Design review: Gemini input #10.

- **When it runs:** only if the one-hub front has **no ground-only route** (flights may exist).
  Short trips (Paris -> Bordeaux/Lyon/Brussels) never trigger it and give the same results as M2.
- **City graph:** vertex = city group, edge = fastest direct trip between any of their nodes, from
  the reach table. The table now keeps trips up to 24 h (62.7k pairs) so overnight coaches count;
  hub expansion still filters by `max_positioning_minutes`. Built once per process (0.6 s). Ground
  and ferry only: no flight edges.
- **Chains (`corridors.py`):** Yen's K-shortest simple paths (K = 5, at most 5 hops). The cost is
  minutes plus 60 min per city change. Pruning, all exact or bounded:
  - a geographic ellipse (1.5 x the straight-line distance + 150 km);
  - only cities whose best time from the origin + best time to the destination fits within
    1.75 x the best chain; that same time-to-destination is the A* bound;
  - at most 2 chains sharing their last three cities, and at most 25 Yen iterations.
  Paris -> Casablanca: 0.5 s; it was 5.3 s before the time-based pruning.
- **Legs per chain:** hop by hop. The first hop runs on the request date; each next hop runs on the
  local dates its predecessor arrives plus the next day, up to `max_days` (default 4). Inside each
  intermediate city, transfers link arrival nodes to the next hop's departure nodes.
- **Stitching per chain** (Gemini's concern: one shared DFS could spend `max_routes` on one chain).
  Up to 7 legs. The fronts are merged, then Pareto-filtered again.
- **Waits are bounded by dates, not by a cap.** A hop is fetched only on the previous hop's arrival
  day and the next day (and within `max_days`), so a wait never spans two nights. Waits of 24 h or
  more get a "Long wait" warning. A hard 30 h cap was tried and removed: it broke the DFS pruning
  (Gemini input #11).
- **Ferries:** new `Mode.FERRY` and `NodeKind.PORT`. Separate tickets need 60 min before boarding a
  ferry (check-in, passports).
- **Transfers:** 25 km/h for the first 10 km, 70 km/h beyond, so Tanger Med -> Tanger (~30 km)
  is ~1 h.
- **Estimated timetables** (`data/estimated.py`, `curated/estimated_*.csv`). The Strait ferries
  and Moroccan trains have no usable open data: Baleària's site refuses automated reads, ONCF's
  sites fail TLS, and the community ONCF GTFS expired at the end of 2025.
  - So a small table of daily patterns stands in: Al Boraq Tanger <-> Kenitra <-> Rabat <->
    Casablanca hourly 06:00-21:00 (2h10, seat61); Baleària Algeciras <-> Tanger Med every 3 h
    (1h30) and Tarifa <-> Tanger Ville every 2 h (1 h).
  - Imported as the `estimated` feed. Local times are converted per date through tzdata. Note:
    tzdata 2026.6 has Morocco on UTC+0 all year since 2026-09-20.
  - Every carrier says "(estimated timetable)" and the app shows a note. Rebuilt for today - 7 days
    to + 400 days.
  - Replace it with real data when available: the developer chose to defer Morocco (2026-12-15).
    FerryhAPI (Ferryhopper's B2B API) is the candidate for ferries.

Measured on 2027-01-15 (in-process, graph build included):

| Search | Time | Corridors | Best option |
|---|---|---|---|
| paris -> casablanca (ground) | 2.0 s | via Bayonne > El Pozo, via Bordeaux > Quintana del Puente, then Algeciras > Tanger | FlixBus x3, ferry, Al Boraq: ~189 EUR, 61h55 |
| paris -> bordeaux / lyon | 1.3 s / 2.4 s | not run | unchanged from M2 |

Kiwi.com already does "virtual interlining": it combines separate tickets across airlines and adds
its own guarantee. What this project adds is **multi-modal positioning**: train or bus to an
alternative airport, with the ground leg's cost and time counted. It also keeps self-transfer risk
as a criterion instead of hiding it.

## Known limits and next steps

- **The web app is single-process and unauthenticated.** Caches and budgets are in memory.
  Multiple workers need Redis for both, and a public deployment needs per-client rate limits.
- **Real mode gaps (M2/M3):**
  - **Missing operators:** Eurostar (Paris-Brussels/London) and Renfe aren't in the imported
    feeds; ONCF and the Strait ferries are estimated timetables (M3).
  - **Corridors are ground-only and start on the request date.** A train to Madrid followed by a
    flight is still only found if Madrid is a one-hub candidate.
  - **No real flights yet:** only Duffel test mode.
  - **Split cities:** Trainline lists some airport stations under their own town (the Orly
    station is in `orly`, not `paris`); a curated city-merge table would fix that.
  - **Tickets:** every GTFS leg is its own ticket.
  - **Speed:** Paris searches take 2-4 s, from one SQLite query per (pair, feed, service date).
    Batching per origin node is the obvious next optimisation.

- **Departures on the request date only.** Corridors continue over several days, but nothing
  departs the evening before.
- **First and last mile inside a city group are not modelled.** Starting at CDG and starting at
  Gare du Nord are treated as equal.
- **Single currency per route.** Mixed-currency chains are skipped until FX conversion exists.
- **Exhaustive DFS.** This is fine for the mock's dozens of legs. With real timetables, switch to
  label-setting with dominance pruning per node (McRAPTOR-style), or call an engine (MOTIS,
  OpenTripPlanner 2) for ground legs. Pure-Python RAPTOR over national GTFS feeds would be too
  slow. Until then, `SearchRequest.max_routes` (default 5000) caps enumeration and the result says so
  when the cap is hit.
- **O(n^2) Pareto filter.** Replace it with a sort-based skyline if fronts grow to thousands.
- **Ties keep only the earliest departure.** Real timetables showed clusters of options with equal
  price, duration and transfers; the front keeps the earliest of each. Later equivalent departures
  are not listed yet.

## Gemini's input

Gemini is advisory only (see `CLAUDE.md`). Claude made each decision below.

### 1. Pareto front vs. single answer (smoke test during Part A)

- **Gemini said:** use Pareto as the filtering algorithm, not as the UI, because users prefer a
  list with "Cheapest / Fastest / Best" callouts. It warned about the "hidden dimension" problem
  (two criteria can discard options with fewer changes or better times) and about sparse fronts.
- **Agreed. Changed the outcome:** the front is computed and then shown as a labelled list.
  Self-transfers became a third Pareto criterion instead of only a warning.
- **Not adopted yet:** departure-time preference and carrier preference as criteria. These would
  grow the front; they are better as filters or tie-breakers later.

### 2. Language and stack (Part B, first real consultation)

- **Gemini said:** Python 3.12 with uv, pydantic v2 and asyncio/httpx. It would switch to Go or
  Rust only for in-process McRAPTOR over raw multi-GB GTFS. Its points:
  - `zoneinfo` and `Decimal` are in the standard library;
  - delegate GTFS routing to MOTIS or OTP2, because pure-Python RAPTOR on national feeds "is
    essentially a non-starter";
  - in-process rate limits need Redis once there are multiple workers;
  - Windows Proactor event-loop quirks and PyO3-on-Windows friction are risks.
- **Agreed. Confirmed the lean, did not change it.** The routing-engine boundary and the Redis
  note are recorded in the limits above and in `gateway.py`.
- **Checked rather than taken on trust:** `zoneinfo`, `Decimal` and pydantic-core's Rust core are
  established facts. The Proactor note does not matter until subprocesses or custom DNS are used.

### 3. Code review of the diff (Part B)

- I sent the real `git diff` of the core search code to `review_code` three times. Every attempt
  failed on Google's side: HTTP 504 `DEADLINE_EXCEEDED` twice, then 503 "model is currently
  experiencing high demand". This is the same overload the Part A smoke test hit. **There was no
  Gemini input on the code, so it changed nothing.**
- Instead I reviewed the code myself and fixed these issues:
  - DST-unsafe datetime subtraction, now `elapsed()` via UTC;
  - hard-coded local arrival times that broke under Casablanca's tz rules;
  - a crash when a chain mixed currencies (the `Route` validator raised mid-search), now skipped
    and tested;
  - the gateway returned its cached list object, so a caller could change the cache. It now
    returns a copy.

  A fourth attempt (the real diff vs main of models, pareto, gateway and search) failed with HTTP 429:
  the API key is on Google's free tier, 20 requests per day for the configured model, and the day's
  quota was used up. In that same pass I added a cap on route enumeration (`max_routes`), since the
  exhaustive DFS would be the first thing to break on real Duffel data. **Still owed:** a Gemini
  review of this diff once the quota resets.

### 4. Duffel provider design (Milestone 2)

- Planned consultation: caching and look-to-book awareness, and how to map multi-segment offers to
  legs. **Not held.** The Gemini API key's free-tier daily quota (20 requests) was already used up,
  with about 17 hours until reset, so there was no input and it changed nothing.
- I decided alone, using Duffel's docs:
  - one offer = one ticket, with ticket-integrity rules in the stitcher;
  - offers cached 10 min, below their 15-30 min expiry;
  - a per-run call budget;
  - live tokens refused by default;
  - 429 handled from `ratelimit-reset`.
- **Still owed** once the quota resets: this design question and a `review_code` pass on the
  Milestone 2 diff.

### 5. Web app layer (FastAPI, per-request gateways)

- The configured model (`gemini-3.8-flash`) was out of free-tier quota. `gemini-3.7-flash` was
  billed to the same quota (it appears to be an alias), `gemini-3.5-flash` returned 503 overload
  after retries and `gemini-2.5-flash` is closed to new keys. **The consultation ran on
  `gemini-3.5-flash-lite`**, through the project's own advisor code, with the model overridden for
  that process only (`.env` unchanged). Two exchanges: the design question, then `review_code` on
  the real diff (gateway, web app, JS).
- **Design question.** Gemini said:
  - the cache/budget split and the CSP + text-node frontend are sound;
  - the shared-future cancellation logic "has a race";
  - a cancelled owner leaves its HTTP request running in the background;
  - `CallBudget` must be atomic (no `await` between check and update).

  Checked against the code: the owner awaits the provider directly (only waiters are shielded),
  so cancelling it cancels the request. `try_take()` and the in-flight check-and-set contain no
  `await`. **Agreed on the split, rejected the race claim; no code change.**
- **Diff review.** Gemini said:
  - **(high)** a cancelled waiter leaves a broken future in `inflight` and later requests hang.
    *Rejected:* `shield` exists so a waiter's cancellation does not touch the shared future, and
    the owner resolves and pops it on every path. A test now proves it
    (`test_cancelled_waiter_does_not_break_the_shared_call`).
  - **(high)** check-and-set race on `inflight`. *Rejected:* single-threaded asyncio with no
    `await` between the check and the set.
  - **(medium)** catch `asyncio.TimeoutError` rather than `TimeoutError`, and provider calls keep
    running after the search timeout. *Partly wrong:* since Python 3.11, `asyncio.TimeoutError`
    is the built-in `TimeoutError`. The second point was worth checking: `gather` cancels its
    children when cancelled. A test now proves the 504 response and that every provider call is
    cancelled (`test_search_timeout_returns_504_and_cancels_provider_calls`).
  - **(low)** XSS: Gemini itself found the `h()` text-node approach safe. No change.
- **Outcome:** no design change. Two regression tests were added for the failure modes Gemini
  raised. The older owed reviews (Part B search core, Milestone 2 Duffel) are still owed.

### 6. Verdict on the web-app layer (Gemini web conversation, relayed by the developer)

- The developer pasted a written brief (design, key code, tests, the earlier findings and their
  rejections) into a Gemini conversation and relayed the answer. **Verdict: ship with changes** for
  local and solo use. The next step is real data and route-search stress tests, not multi-user
  hardening.
- **Adopted:**
  - **Charge the shared budget inside the semaphore.** Before, a search that timed out while
    queued had already spent Duffel budget. Fixed, with two tests: a queued call cancelled before
    its slot spends nothing, and a waiter re-checks the budget when the owner is refused.
  - **Log degraded searches server-side.** Done; see "Web app".
  - **Priority: real data before hardening.** Agreed. It matches "Known limits".
- **Rejected after checking:**
  - **"A cache hit returns the cached list itself, so callers can corrupt it" (Gemini said it
    was sure).** `LegCache.get()` already returns a copy, and `Leg` is frozen. The brief didn't
    show `LegCache.get`, so this was a guess.
  - **"One unexpected exception fails every search waiting on that call."** This is deliberate.
    Recoverable provider failures go through `ProviderError` and become `[]`. Anything else is a
    bug and should be loud. It is now also logged with its traceback.
  - **Rename `stats.legs` to make clear it counts fetched legs.** Not worth an API field rename
    now; noted.
- **Earlier rejections confirmed:** Gemini agreed that all three rejections in section 5 were
  correct. Its one nuance was that a provider swallowing `CancelledError` would leak the call.
  Checked: `DuffelProvider` only catches `httpx` exceptions and `ValueError`.

### 7. Real-data strategy (Gemini web conversation, relayed by the developer, 2026-12-15)

The MCP call hit the daily quota, so the developer pasted the brief into Gemini's web app.
- **Ground engine:** local GTFS + SQLite first, MOTIS later. Agreed, and the developer chose the
  same order. Caveat kept: MOTIS does its own multi-modal routing, so adopting it means replacing
  our DFS stitching for ground legs, not just adding a provider. Keep the `Provider` interface so
  the GTFS provider can be swapped out.
- **DFS on dense real graphs** may hit `max_routes` and miss Pareto routes. Plausible, not shown
  yet: measure on real data before changing the search (per-pair dominance filter first).
- **Flights:** Travelpayouts cached prices for estimates, Duffel live only to verify a shortlist.
  Agreed. Adopted the caveats: cached fares can be stale, exclude bags or miss routes, and the
  partner terms must be checked before any automated polling.
- **Data traps adopted as requirements for the importer:** read both `calendar.txt` and
  `calendar_dates.txt`; resolve times with `stop_timezone`, falling back to `agency_timezone`;
  keep explicit node IDs with a curated crosswalk, never fuzzy name matching; `frequencies.txt`
  can be ignored for long-distance feeds (verify per feed).
- **Scope of the first slice:** one corridor with SNCF + FlixBus + places, curated Morocco and
  ferries, flights via Duffel test mode and estimated fares; SNCB/Renfe and Travelpayouts later.
  Note: a ground-only Paris -> Casablanca route needs Spain (Renfe or FlixBus), so check FlixBus
  coverage to Algeciras before deferring Renfe.

### 8. Review of the places database, M1 (Gemini web conversation, relayed by the developer, 2026-12-15)

Verdict: **merge with changes**. Each finding was checked against the code and the real data:
- **Adopted:**
  - **Rebuild while the app holds the file:** confirmed on Windows, where `Path.replace` raises
    `PermissionError`. The build now removes its temp file and says to stop the web app.
  - **One SQLite connection shared across threads:** `PlacesCatalog` now serialises every query
    behind a lock (cheap: index lookups).
  - **Failed download left a `.part` file:** now deleted on any error.
  - **Prefix-search upper bound:** changed `\uffff` to `\U0010ffff`, so names continuing with any
    character still match.
  - **Grid longitude span near the poles:** cosine clamp lowered to 0.01 (irrelevant in scope;
    free to fix).
- **Rejected:**
  - **"[High] a station under an out-of-scope city becomes an orphan":** true in the code, but
    checked on the real file: 0 stations in FR/BE/ES/MA have a city in another country (3 in the
    whole dataset: DE->IT, NL->DE, PL->FR).
  - **"[High] grid key differs from group key on slug clashes":** not a bug. `group_grid.add` uses
    the same disambiguated id as `groups`. Group ids are opaque, as documented.
  - **"Add tzdata":** already a dependency.
- **Gemini's own correction:** orphan grouping does not chain. Each group keeps its first point as
  anchor, so a stop 5 km from the anchor starts its own group.
- **For M2:**
  - match GTFS stops exactly by UIC8 first, then by distance with a cap, and log stops that
    match nothing instead of snapping across town;
  - keep the search's candidate nodes to those with service in the loaded feeds, because Paris
    has 19 nodes and the pair count grows with their square;
  - show the ODbL attribution in the UI before serving place data publicly.

### 9. M2 design review, before implementation (Gemini web conversation, relayed by the developer, 2026-12-15)

Verdict: **go with changes**. Checked and decided:
- **Rejected, after checking the data: "[High] FlixBus times are probably local despite
  `agency_timezone=UTC`."** Grouping all 302k FlixBus departures by their stop's UTC offset shows:
  - read as written, the quietest hours move with the offset (UTC+0: 1-3 h, UTC+1: 0-2 h,
    UTC+2: 22-0 h);
  - read as UTC and converted, they line up at 1-3 h local everywhere.

  So the times are UTC, as the GTFS spec says (stop_times are in `agency_timezone`;
  `stop_timezone` doesn't change that).
  A Lisbon -> Madrid trip reads 20:50 -> 29:10, i.e. 8 h 20 when taken as UTC.
- **Adopted: pair fan-out.**
  - `GtfsProvider.supports()` is true only for nodes it actually serves (an in-memory set), so
    airports never reach SQLite.
  - `nodes_near` uses node-level reach: the fastest direct trip from any node of the origin group.
  - At most 2 ground nodes per reachable group, plus that group's airports at the group's best
    reach + 30 min.
- **Adopted: materialised `active_services(feed, service_id, date)`** at build time instead of
  evaluating calendars in SQL (~1.1M rows: SNCF 394k from `calendar_dates`, FlixBus ~690k from
  `calendar` minus removals).
- **Adopted: covering index** `stop_times(node_id, feed, trip_id, seq, dep_s, arr_s)`.
- **Adapted: the "D-1 / D" filter.** Gemini's rule (`dep_s < 86400` for D, `>= 86400` for D-1)
  only holds when the agency timezone is the stop's timezone. It is wrong for FlixBus, whose
  times are UTC. Instead, the local day [D 00:00, D+1 00:00) at the departure stop is converted
  into a `dep_s` range for each of the service dates D-1 and D. That is exact for any agency
  timezone and still uses the index.
- **Adopted, with limits: FlixBus stops.**
  - Within 1 km of a node: that node.
  - 1-3 km: a synthetic `fb:<stop_id>` bus-station node in the nearest node's group.
  - 3-10 km: a synthetic node in its own group.
  - Beyond 10 km of every in-scope node: dropped (outside FR/BE/ES/MA).
  - Coordinates only, never names.
- **Adapted: transfer bloat.** Gemini proposed hourly shuttles. The root cause is the DFS trying
  every identical later departure. So the engine skips a next leg when an earlier feasible
  single-ticket leg to the same node costs no more and arrives no later (a later identical
  shuttle can never be better on price, duration or transfers), unless that earlier leg is
  tight. Shuttles run every 15 min, 05:00-23:30.
  Constants per Gemini: 20 min + distance at 25 km/h, 3 EUR + 0.60 EUR/km, all estimates.
- **Adopted: tickets stay conservative.** Every GTFS leg is its own ticket (OUIGO/INOUI and
  SNCF/FlixBus connections really are unprotected). The 20 min ground buffer stays; a shorter
  same-station buffer is deferred until there is evidence.
- **Adopted: fares.** The per-km placeholders are in range (Gemini guessing). Always
  `fare_is_estimate`, shown with "≈".
- **Scope:** the multi-hub engine stays in M3. M2 targets real trains to a hub plus a flight.

### 10. M3 design review, before implementation (Gemini web conversation, relayed by the developer, 2026-12-15)

Verdict: **go with changes**. Decisions:
- **Adopted: stitch per corridor.** One DFS over the union of all corridors' legs could spend the
  5,000-route cap on departure-time variants of the first corridor. Each corridor is stitched on
  its own (same DFS, same pruning), and the fronts are merged and Pareto-filtered again.
  `max_legs` for corridors: 7 (later replaced by the user's ride limit, see "Ways to travel").
- **Adopted: dates per hop from the actual arrivals.** Hop i is queried on the local dates of the
  arrivals of hop i-1's legs, plus the following day (a missed evening ferry means tomorrow's).
  Capped by `max_days` (default 4) and a 30 h maximum wait at any connection.
- **Adopted: corridor diversity.** Yen's K-shortest paths on the group graph, keeping at most 2
  corridors that share the same last two groups (Bordeaux and Bayonne both feeding
  Algeciras > Tanger). K = 5, detour bound 1.75x the best static time.
- **Changed: no flight edges in the corridor graph.** Gemini warned static flight estimates mislead
  corridor choice. Flights already come from the one-hub planner (hub airports), so corridors are
  ground and ferry only. That removes the problem rather than tuning it.
- **Adopted, with a sharper trigger: which planner runs when.**
  - The one-hub planner always runs.
  - Corridors run when its front has **no route made only of ground legs** (train, bus, ferry,
    transfer).
  - "Front not empty" would be the wrong trigger: with Duffel on, Paris -> Casablanca has flights,
    so corridors would never run and the ground route would stay hidden.
  - Paris -> Bordeaux and Paris -> Lyon keep their current behaviour and speed.
- **Adopted: curated timetables.**
  - CSV with `valid_from`, `valid_to`, `days`, `source_url`, `checked_on`, `notes`.
  - Local times are converted per row with zoneinfo (Morocco's Ramadan change comes from tzdata).
  - Duplicate rows are merged by the existing (depart, arrive, product) leg dedupe.
  - Rows that can't be verified from the operator's site are left out.
- **Adopted: 60 min separate-ticket buffer before a ferry.**
- **Tanger Med port <-> Tanger city:** a curated leg if a published shuttle/bus timetable can be
  sourced; otherwise the city transfer estimate (now 25 km/h for the first 10 km, 70 km/h beyond).
- **Scope:**
  - In: curated ports + Strait ferries + ONCF Tanger-Casablanca, multi-day ground corridors,
    Paris -> Casablanca end to end, no regression on short trips.
  - Out: fancy corridor ranking, flight edges in corridors.

### 11. Review of the M3 implementation (Gemini web conversation, relayed by the developer, 2026-12-15)

Verdict: **merge with changes**. Each finding was checked against the code:
- **Rejected, "[High] Yen bans edges of diversity-rejected paths; use only the chosen ones".** In
  Yen's algorithm the A set is every path found, accepted or not. Banning only the chosen paths'
  edges would make each spur search return the rejected path again (dropped as already seen) and
  miss the next-best alternative from that root. Gemini itself confirmed that the
  `from_origin + to_dest <= detour x best` pruning is valid.
- **Rejected, "[High] transfers only between arrival and departure nodes can miss a two-step move
  inside a city".** The departure set is every node with a direct trip to the next city. The
  transfer provider links any two nodes of a city (<= 100 km) in one leg, so no two-step move is
  needed.
- **Rejected as stated, but a real bug found while checking it, "[Medium] dominance pruning is
  global, and a past leg prunes the only valid later one".**
  - As stated it's wrong: `kept` is local to each DFS extension, and past legs are discarded before
    it runs.
  - The real problem: the pruning assumes waiting is free, and the new 30 h cap broke that. A later
    bus with the same price, the only one that makes the next connection within 30 h, was pruned
    behind an earlier one.
  - Reproduced by a failing test, then fixed by removing the cap from the DFS (now a warning; the
    date rule bounds waits).
- **Adopted as a guard, "[Medium] UTC offset taken at local noon".** It's correct for 06:00-22:00
  departures, as Gemini agreed. Negative `dep_s` is already handled by the `LEGS_SQL` range query.
  Patterns departing before 04:00 are now refused, so the assumption can't be broken silently.
- **Kept as is, "[Low] a corridor with an empty hop returns no legs".** Correct: only complete
  origin -> destination routes count.

