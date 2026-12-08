"""Split-shipment rate: exact allocator vs the greedy baseline on random orders.
Usage: python -m harness.alloc_bench [--orders 2000]"""
import argparse
import random
import time

from app.allocator import allocate, greedy_nearest


def scenario(rnd):
    nodes = ["W%d" % i for i in range(1, 6)] + ["S%d" % i for i in range(1, 41)]
    dist = {n: rnd.randint(1_000, 90_000) for n in nodes}
    skus = ["A", "B", "C", "D", "E"]
    demand = {s: rnd.randint(1, 2) for s in rnd.sample(skus, rnd.randint(2, 4))}
    supply = {}
    for n in nodes:
        caps = {s: rnd.randint(1, 3) for s in skus if rnd.random() < (0.55 if n.startswith("W") else 0.18)}
        if caps:
            supply[n] = caps
    return demand, supply, dist


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--orders", type=int, default=2000)
    a = ap.parse_args()
    rnd = random.Random(42)
    n = g_split = e_split = worse = timeouts = 0
    g_ship = e_ship = 0
    worst_ms = 0.0
    for _ in range(a.orders):
        d, s, dist = scenario(rnd)
        g = greedy_nearest(d, s, dist)
        t = time.perf_counter()
        e = allocate(d, s, dist, time_limit_ms=150)
        worst_ms = max(worst_ms, (time.perf_counter() - t) * 1000)
        if g is None or e is None:
            continue
        n += 1
        g_ship += g.shipments
        e_ship += e.shipments
        g_split += g.shipments > 1
        e_split += e.shipments > 1
        worse += e.shipments > g.shipments
        timeouts += not e.optimal
    print("orders compared:      %d" % n)
    print("greedy  split rate:   %.1f%%  (avg %.2f shipments)" % (100 * g_split / n, g_ship / n))
    print("exact   split rate:   %.1f%%  (avg %.2f shipments)" % (100 * e_split / n, e_ship / n))
    print("exact worse than greedy: %d   non-optimal (time limit): %d   slowest: %.1f ms" % (worse, timeouts, worst_ms))
