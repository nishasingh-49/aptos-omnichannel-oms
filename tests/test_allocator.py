import itertools
import random
import unittest

from app.allocator import allocate, greedy_nearest


def brute_force(demand, supply, dist):
    """Smallest (shipments, distance, nodes) over ALL node subsets. Ground truth for small cases."""
    nodes = sorted(supply)
    best = None
    for k in range(1, len(nodes) + 1):
        for combo in itertools.combinations(nodes, k):
            if all(sum(supply[n].get(s, 0) for n in combo) >= q for s, q in demand.items()):
                cand = (k, sum(dist[n] for n in combo), combo)
                if best is None or cand < best:
                    best = cand
        if best:
            return best
    return None


class AllocatorTests(unittest.TestCase):
    def test_fewest_shipments_beats_nearest_per_line(self):
        supply = {"W1": {"A": 9, "B": 9}, "S7": {"C": 9}, "W2": {"A": 9, "B": 9, "C": 9}}
        dist = {"W1": 10_000, "S7": 5_000, "W2": 40_000}
        d = {"A": 1, "B": 1, "C": 1}
        a = allocate(d, supply, dist)
        self.assertEqual(a.nodes, ("W2",))
        self.assertEqual(greedy_nearest(d, supply, dist).nodes, ("S7", "W1"))
        self.assertTrue(a.optimal)

    def test_same_shipments_then_shortest_distance(self):
        supply = {"N1": {"A": 5}, "N2": {"A": 5}}
        a = allocate({"A": 1}, supply, {"N1": 9_000, "N2": 2_000})
        self.assertEqual(a.nodes, ("N2",))

    def test_split_a_single_line_across_nodes_when_needed(self):
        supply = {"N1": {"A": 2}, "N2": {"A": 2}}
        a = allocate({"A": 3}, supply, {"N1": 1, "N2": 2})
        self.assertEqual(a.shipments, 2)
        self.assertEqual(sum(q for _, _, q in a.picks), 3)

    def test_infeasible_returns_none(self):
        self.assertIsNone(allocate({"A": 5}, {"N1": {"A": 2}, "N2": {"A": 2}}, {"N1": 1, "N2": 1}))

    def test_deterministic_tie_break(self):
        supply = {"N2": {"A": 1}, "N1": {"A": 1}, "N3": {"A": 1}}
        dist = {"N1": 5, "N2": 5, "N3": 5}
        results = {allocate({"A": 1}, supply, dist).picks for _ in range(200)}
        self.assertEqual(results, {(("A", "N1", 1),)})

    def test_matches_brute_force_on_random_instances(self):
        rnd = random.Random(2024)
        for _ in range(400):
            nodes = ["N%d" % i for i in range(rnd.randint(2, 8))]
            skus = ["A", "B", "C"][:rnd.randint(1, 3)]
            supply = {n: {s: rnd.randint(1, 3) for s in skus if rnd.random() < 0.5} for n in nodes}
            supply = {n: c for n, c in supply.items() if c}
            dist = {n: rnd.randint(1, 20) for n in nodes}
            demand = {s: rnd.randint(1, 4) for s in skus}
            truth = brute_force(demand, supply, dist) if supply else None
            got = allocate(demand, supply, dist, time_limit_ms=5000)
            if truth is None:
                self.assertIsNone(got)
                continue
            self.assertIsNotNone(got)
            self.assertEqual((got.shipments, got.distance_m, got.nodes), truth, (demand, supply, dist))
            for s, q in demand.items():                       # picks really cover demand within capacity
                self.assertEqual(sum(x for sk, _, x in got.picks if sk == s), q)
            for sk, n, x in got.picks:
                self.assertLessEqual(x, supply[n][sk])

    def test_never_worse_than_greedy_on_shipments(self):
        rnd = random.Random(5)
        for _ in range(300):
            nodes = ["N%d" % i for i in range(rnd.randint(3, 30))]
            supply = {n: {s: rnd.randint(1, 3) for s in "ABCD" if rnd.random() < 0.3} for n in nodes}
            supply = {n: c for n, c in supply.items() if c}
            dist = {n: rnd.randint(1, 100) for n in nodes}
            demand = {s: rnd.randint(1, 2) for s in rnd.sample("ABCD", 3)}
            g = greedy_nearest(demand, supply, dist)
            e = allocate(demand, supply, dist)
            if g:
                self.assertLessEqual(e.shipments, g.shipments)

    def test_time_limit_falls_back_to_feasible_greedy(self):
        # many nodes, each covers one SKU only -> deep search; a zero budget must still return a valid answer
        supply = {"N%d" % i: {"S%d" % (i % 6): 1} for i in range(60)}
        dist = {n: 10 + i for i, n in enumerate(supply)}
        demand = {"S%d" % j: 1 for j in range(6)}
        a = allocate(demand, supply, dist, time_limit_ms=0)
        self.assertIsNotNone(a)
        self.assertEqual(sum(q for _, _, q in a.picks), 6)


if __name__ == "__main__":
    unittest.main()
