"""Fulfilment-node selection: fewest shipments first, then shortest total distance.

Inputs are plain dicts so the module has no database dependency and can be tested
against brute force:
    demand: {sku: qty}
    supply: {node: {sku: online_sellable_qty}}     (safety stock already removed)
    dist:   {node: distance_m}                     (integer metres, so sums are exact)

Why not greedy: "nearest node per line" ignores that one farther node may cover
several lines at once. This is a set-cover variant (NP-hard in general), but orders
are small (a handful of SKUs) and few nodes can matter, so we do an exact
iterative-deepening branch-and-bound over the *number of shipments* k:

  for k = 1, 2, 3 ...:  is there a set of k nodes that jointly covers the demand?
                        if yes, return the one with the smallest total distance.

Pruning inside one k: (1) we always branch on the SKU with the fewest candidate
nodes, so every feasible set contains one of them; siblings already tried are banned
so each node set is visited once; (2) a capacity bound: for each unmet SKU, even the
largest-capacity remaining nodes need m nodes to cover it, and if chosen + m > k we
stop; (3) distance bound against the best set found so far.

Cost control: a wall-clock budget (default 150 ms). If it runs out we return the best
set found so far or a greedy fallback, flagged optimal=False.
"""
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class Allocation:
    picks: tuple          # ((sku, node, qty), ...) sorted
    distance_m: int
    optimal: bool
    strategy: str         # "exact" | "exact-timeout" | "greedy-fallback"
    expanded: int = 0

    @property
    def nodes(self):
        return tuple(sorted({n for _, n, _ in self.picks}))

    @property
    def shipments(self):
        return len(self.nodes)


def _assign(demand, supply, dist, nodes):
    """Deterministically split each SKU over the chosen nodes, nearest node first."""
    order = sorted(nodes, key=lambda n: (dist[n], n))
    picks = []
    for sku in sorted(demand):
        need = demand[sku]
        for n in order:
            take = min(need, supply[n].get(sku, 0))
            if take > 0:
                picks.append((sku, n, take))
                need -= take
            if need == 0:
                break
        if need:
            return None
    return tuple(sorted(picks))


def _wrap(picks, dist, optimal, strategy, expanded=0):
    if picks is None:
        return None
    nodes = {n for _, n, _ in picks}
    return Allocation(picks, sum(dist[n] for n in nodes), optimal, strategy, expanded)


def greedy_nearest(demand, supply, dist):
    """The baseline the harness compares against: each line independently takes the nearest stock."""
    picks = []
    for sku in sorted(demand):
        need = demand[sku]
        for n in sorted((n for n in supply if supply[n].get(sku, 0) > 0), key=lambda n: (dist[n], n)):
            take = min(need, supply[n][sku])
            picks.append((sku, n, take))
            need -= take
            if need == 0:
                break
        if need:
            return None
    return _wrap(tuple(sorted(picks)), dist, False, "greedy-nearest")


def greedy_cover(demand, supply, dist):
    """Classic set-cover greedy: repeatedly take the node covering the most remaining units."""
    remaining = dict(demand)
    chosen = []
    while any(v > 0 for v in remaining.values()):
        best = None
        for n in sorted(supply):
            if n in chosen:
                continue
            cov = sum(min(r, supply[n].get(s, 0)) for s, r in remaining.items())
            if cov > 0 and (best is None or (-cov, dist[n], n) < best[0]):
                best = ((-cov, dist[n], n), n)
        if best is None:
            return None
        n = best[1]
        chosen.append(n)
        for s in remaining:
            remaining[s] = max(0, remaining[s] - supply[n].get(s, 0))
    return _wrap(_assign(demand, supply, dist, chosen), dist, False, "greedy-cover")


def _fallback(demand, supply, dist):
    options = [a for a in (greedy_cover(demand, supply, dist), greedy_nearest(demand, supply, dist)) if a]
    if not options:
        return None
    best = min(options, key=lambda a: (a.shipments, a.distance_m, a.nodes))
    return Allocation(best.picks, best.distance_m, False, "greedy-fallback", 0)


def allocate(demand, supply, dist, time_limit_ms=150):
    """Return the best Allocation, or None if the demand cannot be met."""
    demand = {s: q for s, q in demand.items() if q > 0}
    if not demand:
        return Allocation((), 0, True, "exact")
    nodes = sorted(n for n, caps in supply.items() if any(caps.get(s, 0) > 0 for s in demand))
    for s, q in demand.items():
        if sum(supply[n].get(s, 0) for n in nodes) < q:
            return None

    deadline = time.monotonic() + time_limit_ms / 1000.0
    st = {"expanded": 0, "timed_out": False}
    caps_desc = {s: sorted(((supply[n].get(s, 0), n) for n in nodes if supply[n].get(s, 0) > 0),
                           reverse=True) for s in demand}

    def search(k):
        best = [None]   # (distance, sorted node tuple); tuple comparison gives a stable tie-break

        def dfs(chosen, dsum, remaining, banned):
            if st["timed_out"]:
                return
            st["expanded"] += 1
            if st["expanded"] % 128 == 0 and time.monotonic() > deadline:
                st["timed_out"] = True
                return
            if not remaining:
                cand = (dsum, tuple(sorted(chosen)))
                if best[0] is None or cand < best[0]:
                    best[0] = cand
                return
            if len(chosen) == k:
                return
            if best[0] is not None and dsum > best[0][0]:
                return
            need, branch = 0, None
            for s, r in remaining.items():
                cands, got, m = [], 0, 0
                for cap, n in caps_desc[s]:
                    if n in banned or n in chosen:
                        continue
                    cands.append(n)
                    if got < r:
                        got += cap
                        m += 1
                if got < r:
                    return
                need = max(need, m)
                key = (len(cands), -r, s)
                if branch is None or key < branch[0]:
                    branch = (key, s, cands)
            if len(chosen) + need > k:
                return
            _, _, cands = branch

            def coverage(n):
                return sum(min(r, supply[n].get(s, 0)) for s, r in remaining.items())

            ordered = sorted(cands, key=lambda n: (-coverage(n), dist[n], n))
            tried = []
            for n in ordered:
                new_rem = {s: r - supply[n].get(s, 0) for s, r in remaining.items()
                           if r - supply[n].get(s, 0) > 0}
                dfs(chosen + (n,), dsum + dist[n], new_rem, banned.union(tried))
                tried.append(n)

        dfs((), 0, dict(demand), frozenset())
        return best[0]

    found = None
    for k in range(1, len(nodes) + 1):
        found = search(k)
        if found is not None or st["timed_out"]:
            break
    if found is None:
        return _fallback(demand, supply, dist)
    picks = _assign(demand, supply, dist, found[1])
    return _wrap(picks, dist, not st["timed_out"], "exact" if not st["timed_out"] else "exact-timeout",
                 st["expanded"])
