"""Search: expand candidates, query legs per pair, stitch routes, Pareto-filter, label.

Instead of loading a global graph, each search builds a small one:

1. Origin side = nodes of the origin city group + up to N nodes reachable from it within
   ``max_positioning_minutes`` (ranked by reach time). Same for the destination side.
2. Only useful pairs are queried: origin group -> origin-side hub (positioning), hub <-> hub in the
   same city group (e.g. station -> airport shuttle), origin side -> destination side (main legs),
   destination-side hub -> destination group (egress). Providers decline pairs they can't serve
   without spending quota (``Provider.supports``).
3. Legs are chained depth-first (bounded by ``max_legs``), enforcing connection rules: legs meet
   at the same node, and separate tickets need larger buffers than one ticket.
4. The Pareto front over (price, duration, self-transfers) is kept; it is then labelled
   cheapest / fastest / balanced for display.
5. If that front has no ground-only route and a provider offers a city graph, the corridor search
   (``corridors.py``) tries a few chains of cities over several days, stitches each chain on its
   own, and merges the results into the front (ARCHITECTURE.md, Gemini input #10).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import itertools
from collections import defaultdict
from collections.abc import Iterator, Sequence
from decimal import Decimal

from every_travel.corridors import find_corridors
from every_travel.models import (
    Connection,
    ConnectionKind,
    Label,
    Leg,
    Mode,
    Node,
    Route,
    RouteOption,
    SearchRequest,
    SearchResult,
    SearchStats,
    TransferBuffers,
    elapsed,
)
from every_travel.pareto import pareto_front
from every_travel.providers.base import Provider
from every_travel.providers.gateway import ProviderGateway

# Waits longer than this are flagged, not refused: a hard cap would break the DFS pruning, which
# assumes waiting is free (Gemini input #11). `max_days` bounds the search instead.
LONG_WAIT_MINUTES = 24 * 60
NEARBY_DAYS = 3  # with no route, try up to this many days before and after


def _today() -> dt.date:  # patched in tests
    return dt.date.today()


def required_buffer(a: Leg, b: Leg, buffers: TransferBuffers) -> tuple[ConnectionKind, int]:
    """Connection kind and minimum minutes between arriving on ``a`` and departing on ``b``."""
    if a.ticket_key == b.ticket_key:
        return ConnectionKind.PROTECTED, buffers.protected
    required = buffers.self_ground
    if a.mode is Mode.FLIGHT:
        required = max(required, buffers.self_from_flight)
    if b.mode is Mode.FLIGHT:
        required = max(required, buffers.self_to_flight)
    if b.mode is Mode.FERRY:
        required = max(required, buffers.self_to_ferry)
    return ConnectionKind.SELF_TRANSFER, required


def check_connection(a: Leg, b: Leg, buffers: TransferBuffers) -> Connection | None:
    """The connection from ``a`` to ``b``, or None if it is impossible or too short."""
    if a.destination != b.origin:
        return None
    gap_seconds = elapsed(a.arrive, b.depart).total_seconds()
    if gap_seconds < 0:
        return None
    gap = int(gap_seconds // 60)
    kind, required = required_buffer(a, b, buffers)
    if gap < required:
        return None
    tight = kind is ConnectionKind.SELF_TRANSFER and gap < required + buffers.tight_margin
    return Connection(at_node=a.destination, kind=kind, gap_minutes=gap, required_minutes=required, tight=tight)


def generalized_cost(route: Route, request: SearchRequest) -> Decimal:
    hours = Decimal(route.duration_minutes) / Decimal(60)
    return (
        route.total_price
        + request.value_of_time_per_hour * hours
        + request.self_transfer_penalty * route.self_transfers
    )


def label_options(routes: Sequence[Route], request: SearchRequest) -> dict[int, set[Label]]:
    """Map route index -> labels. Ties are broken deterministically by the other criteria."""
    if not routes:
        return {}
    idx = range(len(routes))
    cheapest = min(idx, key=lambda i: routes[i].criteria)
    fastest = min(idx, key=lambda i: (routes[i].duration_minutes, routes[i].total_price, routes[i].self_transfers))
    balanced = min(idx, key=lambda i: (generalized_cost(routes[i], request), routes[i].self_transfers))
    labels: dict[int, set[Label]] = defaultdict(set)
    labels[cheapest].add(Label.CHEAPEST)
    labels[fastest].add(Label.FASTEST)
    labels[balanced].add(Label.BALANCED)
    return labels


class SearchEngine:
    def __init__(self, providers: Sequence[Provider | ProviderGateway]) -> None:
        if not providers:
            raise ValueError("at least one provider is required")
        self.gateways = [p if isinstance(p, ProviderGateway) else ProviderGateway(p) for p in providers]

    async def search(self, request: SearchRequest, *, suggest_dates: bool = True) -> SearchResult:
        origin_nodes = await self._group(request.origin)
        dest_nodes = await self._group(request.destination)
        if not origin_nodes:
            raise ValueError(f"unknown origin city group: {request.origin}")
        if not dest_nodes:
            raise ValueError(f"unknown destination city group: {request.destination}")
        excluded = {n.id for n in origin_nodes} | {n.id for n in dest_nodes}
        near_origin = await self._near(request.origin, request, excluded)
        near_dest = await self._near(request.destination, request, excluded | {n.id for n in near_origin})

        nodes = {n.id: n for n in (*origin_nodes, *dest_nodes, *near_origin, *near_dest)}
        positioning, main = self._plan_pairs(origin_nodes, near_origin, near_dest, dest_nodes)
        # Positioning hops (to a hub, inside a hub city, from a hub to the destination) are for
        # ground transport: flight-only providers are not asked, which keeps paid flight APIs to
        # the main hops (Duffel's own offers already include connecting flights).
        legs = await self._fetch(main, request)
        legs += await self._fetch(positioning, request, ground_only=True)
        legs = list({leg.id: leg for leg in legs}.values())

        origin_ids = {n.id for n in origin_nodes}
        dest_ids = {n.id for n in dest_nodes}
        routes, rejected, truncated = self._stitch(legs, origin_ids, dest_ids, request)
        front = self._front(routes)

        corridors: list[list[str]] = []
        if not any(all(leg.mode is not Mode.FLIGHT for leg in r.legs) for r in front):
            corridors, c_routes, c_rejected, c_nodes = await self._corridor_routes(
                request, origin_nodes, dest_nodes
            )
            nodes.update(c_nodes)
            routes += c_routes
            rejected += c_rejected
            front = self._front(routes)
        labels = label_options(front, request)

        options = tuple(
            RouteOption(
                route=r,
                labels=frozenset(labels.get(i, ())),
                warnings=self._route_warnings(r, nodes),
                summary=self._summary(r, nodes),
            )
            for i, r in enumerate(front)
        )
        provider_stats = tuple(g.stats() for g in self.gateways)
        warnings: list[str] = []
        if any(s.skipped_by_quota or s.errors for s in provider_stats):
            warnings.append("Some provider queries were skipped (quota) or failed; results may be incomplete.")
        for s in provider_stats:
            if s.last_error:
                warnings.append(f"Provider {s.provider}: {s.last_error}")
        if truncated:
            warnings.append(
                f"Route enumeration stopped at {request.max_routes} candidates; some options may be missing."
            )
        nearby: tuple[dt.date, ...] = ()
        if not options:
            warnings.append("No route found with the current limits and connection buffers.")
            if suggest_dates:
                nearby = await self._nearby_dates(request)
                if nearby:
                    days = " or ".join(f"{d:%a %d %b %Y}" for d in nearby)
                    warnings.append(f"Nearest days with a route: {days}.")
        return SearchResult(
            request=request,
            options=options,
            nearby_dates=nearby,
            warnings=tuple(warnings),
            providers=provider_stats,
            stats=SearchStats(
                candidate_nodes=tuple(n.id for n in (*near_origin, *near_dest)),
                routes_considered=len(routes),
                connections_rejected=rejected,
                routes_on_front=len(front),
                corridors=tuple(" > ".join(c) for c in corridors),
            ),
        )

    async def _nearby_dates(self, request: SearchRequest) -> tuple[dt.date, ...]:
        """The closest day before and after `request.date` that has a route (up to NEARBY_DAYS away).

        Only free, local providers are asked (no call cap, no shared budget): suggesting dates must
        never spend a paid API's quota. Past days are never suggested.
        """
        free = [g for g in self.gateways if g.max_calls is None and g.budget is None]
        if not free:
            return ()
        probe = SearchEngine(free)
        today = _today()

        async def first_working(step: int) -> dt.date | None:
            for k in range(1, NEARBY_DAYS + 1):
                day = request.date + dt.timedelta(days=step * k)
                if day < today:
                    return None
                result = await probe.search(request.model_copy(update={"date": day}), suggest_dates=False)
                if result.options:
                    return day
            return None

        found = await asyncio.gather(first_working(-1), first_working(1))
        return tuple(d for d in found if d is not None)

    @staticmethod
    def _front(routes: list[Route]) -> list[Route]:
        front = pareto_front(routes, key=lambda r: r.criteria)
        # Real timetables give many options with identical criteria (same estimated fare and
        # duration at different hours): keep the earliest departure of each.
        front.sort(key=lambda r: (r.total_price, r.duration_minutes, r.self_transfers, r.depart.astimezone(dt.UTC)))
        return [r for i, r in enumerate(front) if i == 0 or r.criteria != front[i - 1].criteria]

    # -- corridor search (multi-hub, multi-day ground trips) ------------------------------------

    async def _corridor_routes(
        self, request: SearchRequest, origin_nodes: list[Node], dest_nodes: list[Node]
    ) -> tuple[list[list[str]], list[Route], int, dict[str, Node]]:
        source = next((g for g in self._usable(request) if hasattr(g.provider, "ground_graph")), None)
        if source is None:
            return [], [], 0, {}
        graph, coords = await source.provider.ground_graph()
        corridors = find_corridors(graph, coords, request.origin, request.destination)
        # A chain of n cities needs at least n - 1 rides.
        corridors = [c for c in corridors if len(c) - 1 <= request.max_legs]
        last_day = request.date + dt.timedelta(days=request.max_days - 1)
        origin_ids = {n.id for n in origin_nodes}
        dest_ids = {n.id for n in dest_nodes}
        routes: list[Route] = []
        rejected = 0
        nodes: dict[str, Node] = {}
        for corridor in corridors:
            legs = await self._corridor_legs(source, corridor, request, last_day, nodes)
            found, r, _ = self._stitch(legs, origin_ids, dest_ids, request)
            routes += found
            rejected += r
        return corridors, routes, rejected, nodes

    async def _corridor_legs(
        self, source: ProviderGateway, corridor: list[str], request: SearchRequest, last_day: dt.date,
        nodes: dict[str, Node],
    ) -> list[Leg]:
        """Legs along one chain of cities, hop by hop, on the dates the previous hop arrives."""

        def local_dates(legs: list[Leg]) -> set[dt.date]:
            days = set()
            for leg in legs:
                d = leg.arrive.date()  # local date at the arrival node
                days |= {d, d + dt.timedelta(days=1)}  # missed the last one: tomorrow's
            return {d for d in days if first_day <= d <= last_day}

        first_day = request.date
        all_legs: list[Leg] = []
        dates = {first_day}
        for i, (ga, gb) in enumerate(itertools.pairwise(corridor)):
            pairs = await source.provider.linked_pairs(ga, gb)
            if not pairs:
                return []
            nodes.update({n.id: n for pair in pairs for n in pair})
            hop = await self._fetch_on(pairs, sorted(dates), request, gateways=[source])
            if not hop:
                return []
            all_legs += hop
            dates = local_dates(hop)
            if i + 2 < len(corridor):
                # Inside the next city: from where this hop arrives to where the next hop leaves.
                arrivals = {leg.destination for leg in hop}
                leaving = {a.id: a for a, _ in await source.provider.linked_pairs(gb, corridor[i + 2])}
                inside = [(nodes[a], b) for a in arrivals for b in leaving.values() if a != b.id]
                transfers = await self._fetch_on(inside, sorted(dates), request, gateways=self.gateways)
                all_legs += transfers
                dates |= local_dates(transfers)
        return list({leg.id: leg for leg in all_legs}.values())

    async def _fetch_on(
        self, pairs: list[tuple[Node, Node]], dates: list[dt.date], request: SearchRequest, *,
        gateways: Sequence[ProviderGateway],
    ) -> list[Leg]:
        results = await asyncio.gather(
            *(g.search_legs(a, b, d) for a, b in pairs for d in dates for g in self._usable(request, gateways))
        )
        return list({leg.id: leg for legs in results for leg in legs if request.allows(leg.mode)}.values())

    # -- candidate expansion -------------------------------------------------------------------

    async def _group(self, city_group: str) -> list[Node]:
        results = await asyncio.gather(*(g.provider.nodes_in_group(city_group) for g in self.gateways))
        return list({n.id: n for nodes in results for n in nodes}.values())

    async def _near(self, city_group: str, request: SearchRequest, excluded: set[str]) -> list[Node]:
        results = await asyncio.gather(
            *(g.provider.nodes_near(city_group, request.max_positioning_minutes) for g in self.gateways)
        )
        best: dict[str, tuple[int, Node]] = {}
        for node, minutes in itertools.chain.from_iterable(results):
            if node.id in excluded or minutes > request.max_positioning_minutes:
                continue
            if node.id not in best or minutes < best[node.id][0]:
                best[node.id] = (minutes, node)
        ranked = sorted(best.values(), key=lambda mn: (mn[0], mn[1].id))
        return [node for _, node in ranked[: request.max_candidates_per_side]]

    @staticmethod
    def _plan_pairs(
        origin_nodes: list[Node], near_origin: list[Node], near_dest: list[Node], dest_nodes: list[Node]
    ) -> tuple[list[tuple[Node, Node]], list[tuple[Node, Node]]]:
        """(positioning pairs, main pairs)."""
        positioning: list[tuple[Node, Node]] = []
        positioning += [(o, h) for o in origin_nodes for h in near_origin]  # to a hub
        for side in (near_origin, near_dest):  # station <-> airport inside a hub city
            positioning += [(a, b) for a in side for b in side if a.id != b.id and a.city_group == b.city_group]
        positioning += [(h, d) for h in near_dest for d in dest_nodes]  # egress
        main = [(a, b) for a in (*origin_nodes, *near_origin) for b in (*near_dest, *dest_nodes)]
        main_ids = {(a.id, b.id) for a, b in main}

        def unique(pairs: list[tuple[Node, Node]]) -> list[tuple[Node, Node]]:
            return list({(a.id, b.id): (a, b) for a, b in pairs}.values())

        return unique([pq for pq in positioning if (pq[0].id, pq[1].id) not in main_ids]), unique(main)

    def _usable(self, request: SearchRequest, gateways: Sequence[ProviderGateway] | None = None) -> list[ProviderGateway]:
        """Gateways whose provider serves at least one allowed mode: the others are never called,
        so excluding flights spends no flight-API quota."""
        return [g for g in (gateways or self.gateways) if any(request.allows(m) for m in g.provider.modes)]

    async def _fetch(
        self, pairs: list[tuple[Node, Node]], request: SearchRequest, *, ground_only: bool = False,
    ) -> list[Leg]:
        gateways = self._usable(request)
        if ground_only:
            gateways = [g for g in gateways if g.provider.modes - {Mode.FLIGHT}]
        results = await asyncio.gather(*(g.search_legs(a, b, request.date) for a, b in pairs for g in gateways))
        return list({leg.id: leg for legs in results for leg in legs if request.allows(leg.mode)}.values())

    # -- stitching -----------------------------------------------------------------------------

    @staticmethod
    def _stitch(
        legs: list[Leg], origin_ids: set[str], dest_ids: set[str], request: SearchRequest,
    ) -> tuple[list[Route], int, bool]:
        # `max_legs` counts rides: a transfer inside a city (shuttle, taxi) links two rides and is
        # not counted, but two transfers in a row are never useful and are refused.
        max_rides = request.max_legs
        by_origin: dict[str, list[Leg]] = defaultdict(list)
        for leg in legs:
            by_origin[leg.origin].append(leg)
        for out in by_origin.values():
            out.sort(key=lambda leg: leg.depart.astimezone(dt.UTC))

        routes: list[Route] = []
        rejected = 0

        def extend(path: list[Leg], conns: list[Connection], visited: set[str]) -> Iterator[Route]:
            nonlocal rejected
            last = path[-1]
            if last.destination in dest_ids:
                if last.ends_ticket:
                    yield Route(legs=tuple(path), connections=tuple(conns))
                return
            mid_ticket = not last.ends_ticket
            rides = sum(1 for leg in path if leg.mode is not Mode.GROUND_TRANSFER)
            if rides >= max_rides and not mid_ticket:
                return  # a transfer now could not reach the destination group either
            # Waiting is free, so among single-ticket legs of the same mode to the same node, one that
            # arrives no earlier and costs no less than an already-taken one can't improve any
            # criterion (price, duration, self-transfers): skip it. This stops the DFS from trying
            # every later shuttle or identical train. A tight earlier leg doesn't count as better.
            kept: dict[tuple[str, str, str], list[Leg]] = defaultdict(list)
            for nxt in by_origin.get(last.destination, ()):
                # A multi-leg ticket (e.g. one Duffel offer) is priced as a whole: ride it in full,
                # and never board it mid-way.
                allowed = nxt.continues_ticket(last) if mid_ticket else nxt.starts_ticket
                if not allowed:
                    continue
                if nxt.mode is Mode.GROUND_TRANSFER:
                    if last.mode is Mode.GROUND_TRANSFER:
                        continue
                elif rides >= max_rides:
                    continue  # e.g. the second flight of a connecting ticket when 1 = direct
                if nxt.destination in visited or nxt.destination in origin_ids:
                    continue
                if nxt.currency != last.currency:  # no FX conversion yet: never mix currencies
                    continue
                if elapsed(last.arrive, nxt.depart).total_seconds() < 0:
                    continue
                conn = check_connection(last, nxt, request.buffers)
                if conn is None:
                    rejected += 1  # feasible in time, but under the minimum buffer
                    continue
                if not mid_ticket and nxt.ticket_legs == 1:
                    key = (nxt.destination, nxt.mode.value, nxt.currency)
                    if any(
                        k.price <= nxt.price and elapsed(k.arrive, nxt.arrive).total_seconds() >= 0
                        for k in kept[key]
                    ):
                        continue
                    if not conn.tight:
                        kept[key].append(nxt)
                yield from extend([*path, nxt], [*conns, conn], visited | {nxt.destination})

        starts = (
            leg
            for leg in sorted(legs, key=lambda leg: leg.depart.astimezone(dt.UTC))
            if leg.starts_ticket and leg.origin in origin_ids and leg.destination not in origin_ids
        )
        candidates = itertools.chain.from_iterable(
            extend([s], [], {s.origin, s.destination}) for s in starts
        )
        # Exhaustive DFS can explode on real timetables: cap it and say so (see ARCHITECTURE.md).
        routes = list(itertools.islice(candidates, request.max_routes + 1))
        truncated = len(routes) > request.max_routes
        return routes[: request.max_routes], rejected, truncated

    # -- presentation --------------------------------------------------------------------------

    @staticmethod
    def _route_warnings(route: Route, nodes: dict[str, Node]) -> tuple[str, ...]:
        warnings = []
        if route.self_transfers:
            warnings.append(
                f"{route.self_transfers} self-transfer(s) on separate tickets: if a leg is late, "
                "the next ticket is not protected and may be lost."
            )
        for c in route.connections:
            if c.gap_minutes >= LONG_WAIT_MINUTES:
                name = nodes[c.at_node].name if c.at_node in nodes else c.at_node
                h, m = divmod(c.gap_minutes, 60)
                warnings.append(f"Long wait at {name}: {h}h{m:02d}.")
            if c.tight:
                name = nodes[c.at_node].name if c.at_node in nodes else c.at_node
                warnings.append(f"Tight self-transfer at {name}: {c.gap_minutes} min (minimum {c.required_minutes}).")
        if route.has_estimated_fares:
            warnings.append("Includes estimated ground fares; check the real price before booking.")
        return tuple(warnings)

    @staticmethod
    def _summary(route: Route, nodes: dict[str, Node]) -> str:
        groups = [nodes[n].city_group if n in nodes else n for n in route.node_path]
        hops = [g for i, g in enumerate(groups) if i == 0 or g != groups[i - 1]]
        modes = " + ".join(leg.mode.value for leg in route.legs)
        h, m = divmod(route.duration_minutes, 60)
        return f"{' -> '.join(hops)} by {modes}: {route.total_price} {route.currency}, {h}h{m:02d}"
