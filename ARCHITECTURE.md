# Architecture

every-travel finds multi-modal routes (train, bus, flight, ground transfer). It also tries
alternative departure hubs (e.g. Paris -> Casablanca by first taking a TGV to Lille) and returns a
small Pareto set of options instead of one winner. This document records what was decided and why.
Status: skeleton with a mock provider. No real API is called yet.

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
3. **Stitching.** A depth-first search chains legs up to `max_legs`. Consecutive legs must meet at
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
  - 429 waits until `ratelimit-reset` if that is at most 10 s away (up to 2 retries), otherwise
    raises `QuotaExceeded`.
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
| Navitia | Journey planning API over GTFS | ground legs / reach times |
| FlixBus | Affiliate-only | none for now; bus fares are estimates |

Kiwi.com already does "virtual interlining": it combines separate tickets across airlines and adds
its own guarantee. What this project adds is **multi-modal positioning**: train or bus to an
alternative airport, with the ground leg's cost and time counted. It also keeps self-transfer risk
as a criterion instead of hiding it.

## Known limits and next steps

- **Same-day only.** Legs are fetched for the request date, so an overnight bus the evening before
  is not found.
- **First and last mile inside a city group are not modelled.** Starting at CDG and starting at
  Gare du Nord are treated as equal.
- **Single currency per route.** Mixed-currency chains are skipped until FX conversion exists.
- **Exhaustive DFS.** This is fine for the mock's dozens of legs. With real timetables, switch to
  label-setting with dominance pruning per node (McRAPTOR-style), or call an engine (MOTIS,
  OpenTripPlanner 2) for ground legs. Pure-Python RAPTOR over national GTFS feeds would be too
  slow. Until then, `SearchRequest.max_routes` (default 5000) caps enumeration and the result says so
  when the cap is hit.
- **O(n^2) Pareto filter.** Replace it with a sort-based skyline if fronts grow to thousands.
- **Ties stay in the front.** Equal criteria vectors are all kept. Add de-duplication or
  secondary tie-breakers (departure time, carrier) once real data shows clusters.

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
