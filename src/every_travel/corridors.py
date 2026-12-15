"""Corridors: chains of city groups for long ground trips (M3, ARCHITECTURE.md, Gemini input #10).

The one-hub search can only try hubs near the origin or the destination. A ground trip like
Paris -> Bordeaux -> Algeciras -> Tanger -> Casablanca needs a chain of cities, so the engine first
finds a few promising chains on a small graph (vertex = city group, edge = fastest direct trip
between them, in minutes), then queries real legs hop by hop along each chain.

Chains come from Yen's K-shortest simple paths, with:
- a per-hop penalty, so hopping through suburbs (Paris -> Massy -> Bordeaux) costs more than a
  direct train;
- a geographic ellipse, so only cities roughly between origin and destination are explored;
- a detour bound relative to the best chain;
- a diversity rule: at most `per_tail` chains may share their last two cities (Bordeaux and
  Bayonne both feeding Algeciras > Tanger > Casablanca).
"""

from __future__ import annotations

import heapq
import itertools
from collections.abc import Mapping

from .data.places import haversine_km

Graph = Mapping[str, Mapping[str, int]]  # group -> neighbour group -> minutes
Coords = Mapping[str, tuple[float, float]]

K = 5
MAX_HOPS = 5  # at most 4 intermediate cities
DETOUR = 1.75  # chain cost <= DETOUR x the best chain's
HOP_PENALTY = 60  # minutes per change of city in the chain cost
PER_TAIL = 2
ELLIPSE = 1.5  # d(o, g) + d(g, d) <= ELLIPSE x d(o, d) + ELLIPSE_SLACK_KM
ELLIPSE_SLACK_KM = 150.0
MAX_EXPLORED = 25  # Yen iterations cap: when every chain shares one crossing, diversity rejects
# most variants, and more iterations only cost time.


def _allowed(coords: Coords, origin: str, dest: str) -> set[str]:
    o, d = coords[origin], coords[dest]
    limit = ELLIPSE * haversine_km(*o, *d) + ELLIPSE_SLACK_KM
    return {g for g, c in coords.items() if haversine_km(*o, *c) + haversine_km(*c, *d) <= limit}


def _cost(graph: Graph, path: list[str]) -> int:
    return sum(graph[a][b] + HOP_PENALTY for a, b in itertools.pairwise(path))


def _subgraph(graph: Graph, allowed: set[str]) -> dict[str, dict[str, int]]:
    """Only allowed cities, with the hop penalty folded into each edge."""
    return {
        u: {v: m + HOP_PENALTY for v, m in graph.get(u, {}).items() if v in allowed}
        for u in allowed
    }


def _all_distances(graph: Mapping[str, Mapping[str, int]], src: str) -> dict[str, int]:
    dist = {src: 0}
    heap = [(0, src)]
    while heap:
        d, u = heapq.heappop(heap)
        if d > dist[u]:
            continue
        for v, w in graph.get(u, {}).items():
            if d + w < dist.get(v, d + w + 1):
                dist[v] = d + w
                heapq.heappush(heap, (d + w, v))
    return dist


def _shortest(
    graph: Graph, src: str, dst: str, banned_nodes: set[str], banned_edges: set[tuple[str, str]],
    bound: Mapping[str, float],
) -> list[str] | None:
    """A* with `bound[v]` = a lower bound on the minutes from v to dst."""
    dist = {src: 0}
    prev: dict[str, str] = {}
    heap = [(bound.get(src, 0.0), 0, src)]
    while heap:
        _, d, u = heapq.heappop(heap)
        if u == dst:
            path = [u]
            while path[-1] != src:
                path.append(prev[path[-1]])
            return path[::-1]
        if d > dist[u]:
            continue
        for v, weight in graph.get(u, {}).items():
            if v in banned_nodes or (u, v) in banned_edges:
                continue
            nd = d + weight
            if nd < dist.get(v, nd + 1):
                dist[v], prev[v] = nd, u
                heapq.heappush(heap, (nd + bound.get(v, 0.0), nd, v))
    return None


def find_corridors(
    graph: Graph, coords: Coords, origin: str, dest: str, *,
    k: int = K, max_hops: int = MAX_HOPS, detour: float = DETOUR, per_tail: int = PER_TAIL,
) -> list[list[str]]:
    """Up to `k` diverse group chains from `origin` to `dest`, best first (Yen's algorithm)."""
    if origin not in coords or dest not in coords or origin == dest:
        return []
    sub = _subgraph(graph, _allowed(coords, origin, dest) | {origin, dest})
    reverse: dict[str, dict[str, int]] = {}
    for u, out in sub.items():
        for v, w in out.items():
            reverse.setdefault(v, {})[u] = w
    from_origin = _all_distances(sub, origin)
    to_dest = _all_distances(reverse, dest)  # exact A* bound (bans only make paths longer)
    if dest not in from_origin:
        return []
    best = from_origin[dest]
    # A city can lie on a chain within the detour bound only if its best time from the origin plus
    # its best time to the destination fits: everything else is dropped before Yen's search.
    keep = {g for g, d in from_origin.items() if g in to_dest and d + to_dest[g] <= detour * best}
    sub = {u: {v: w for v, w in sub[u].items() if v in keep} for u in keep}
    first = _shortest(sub, origin, dest, set(), set(), to_dest)
    if first is None:
        return []
    explored: list[list[str]] = [first]  # Yen's A: every path taken, accepted or not
    candidates: list[tuple[int, list[str]]] = []
    seen = {tuple(first)}
    chosen: list[list[str]] = []
    tails: dict[tuple[str, ...], int] = {}

    def accept(path: list[str]) -> None:
        if len(path) - 1 > max_hops:
            return
        tail = tuple(path[-3:])
        if tails.get(tail, 0) >= per_tail:
            return
        tails[tail] = tails.get(tail, 0) + 1
        chosen.append(path)

    accept(first)
    while len(chosen) < k and len(explored) < MAX_EXPLORED:
        last = explored[-1]
        for i in range(len(last) - 1):
            root = last[: i + 1]
            banned_edges = {(p[i], p[i + 1]) for p in explored if len(p) > i + 1 and p[: i + 1] == root}
            spur = _shortest(sub, root[-1], dest, set(root[:-1]), banned_edges, to_dest)
            if spur is None:
                continue
            path = root[:-1] + spur
            if tuple(path) not in seen:
                seen.add(tuple(path))
                heapq.heappush(candidates, (_cost(graph, path), path))
        if not candidates:
            break
        cost, path = heapq.heappop(candidates)
        if cost > detour * best:
            break
        explored.append(path)
        accept(path)
    return chosen
