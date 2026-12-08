import json
import threading
import unittest

from app import inventory
from app.config import Config
from tests.helpers import FakeClock, assert_invariants, new_db, seed, stock_row


def reserve(db, cfg, clock, key, lines):
    return inventory.create_reservation(db, cfg, clock, key, {"lines": lines})


class ReservationTests(unittest.TestCase):
    def setUp(self):
        self.db, _ = new_db()
        self.clock = FakeClock()
        self.cfg = Config(db_url="x")

    def test_hold_then_expiry_without_any_api_call(self):
        seed(self.db, {("A", "W1"): (10, 0)})
        status, body = reserve(self.db, self.cfg, self.clock, "k1", [{"sku": "A", "qty": 3}])
        self.assertEqual(status, 201)
        row = stock_row(self.db, "A", "W1")
        self.assertEqual((row["available"], row["reserved"]), (7, 3))
        self.clock.advance(self.cfg.hold_ttl_ms - 1)
        self.assertEqual(inventory.expire_due(self.db, self.clock), 0)          # not yet
        self.clock.advance(2)
        self.assertEqual(inventory.expire_due(self.db, self.clock), 1)
        row = stock_row(self.db, "A", "W1")
        self.assertEqual((row["available"], row["reserved"]), (10, 0))
        self.assertEqual(inventory.expire_due(self.db, self.clock), 0)          # exactly once
        assert_invariants(self, self.db, drained=True)

    def test_safety_stock_is_never_sold_online(self):
        seed(self.db, {("A", "S7"): (3, 2), ("A", "W2"): (5, 0)}, dist={"S7": 1_000, "W2": 50_000})
        status, body = reserve(self.db, self.cfg, self.clock, "k1", [{"sku": "A", "qty": 2}])
        self.assertEqual(status, 201)
        self.assertEqual({ln["node"] for ln in body["lines"]}, {"W2"})           # S7 only has 1 sellable
        status, _ = reserve(self.db, self.cfg, self.clock, "k2", [{"sku": "A", "qty": 1}])
        self.assertEqual(status, 201)
        self.assertEqual(stock_row(self.db, "A", "S7")["available"], 2)          # 1 sold-online unit moved out of 3
        self.assertGreaterEqual(stock_row(self.db, "A", "S7")["available"], 2)
        assert_invariants(self, self.db)

    def test_last_unit_race_exactly_one_wins(self):
        seed(self.db, {("B", "W1"): (1, 0)})
        results, barrier = [], threading.Barrier(16)

        def shopper(i):
            barrier.wait()
            results.append(reserve(self.db, self.cfg, self.clock, "race-%d" % i, [{"sku": "B", "qty": 1}])[0])
        ts = [threading.Thread(target=shopper, args=(i,)) for i in range(16)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(sorted(results), [201] + [409] * 15)
        row = stock_row(self.db, "B", "W1")
        self.assertEqual((row["available"], row["reserved"]), (0, 1))
        assert_invariants(self, self.db)

    def test_idempotent_replay_returns_same_reservation_and_holds_once(self):
        seed(self.db, {("A", "W1"): (10, 0)})
        r1 = reserve(self.db, self.cfg, self.clock, "same", [{"sku": "A", "qty": 4}])
        r2 = reserve(self.db, self.cfg, self.clock, "same", [{"sku": "A", "qty": 4}])
        self.assertEqual(r1, r2)
        self.assertEqual(stock_row(self.db, "A", "W1")["reserved"], 4)

    def test_same_key_different_body_is_rejected(self):
        seed(self.db, {("A", "W1"): (10, 0)})
        reserve(self.db, self.cfg, self.clock, "same", [{"sku": "A", "qty": 4}])
        status, body = reserve(self.db, self.cfg, self.clock, "same", [{"sku": "A", "qty": 5}])
        self.assertEqual((status, body["error"]), (422, "IDEMPOTENCY_KEY_REUSED"))

    def test_concurrent_replays_of_one_key_hold_once(self):
        seed(self.db, {("A", "W1"): (10, 0)})
        out, barrier = [], threading.Barrier(12)

        def go():
            barrier.wait()
            out.append(reserve(self.db, self.cfg, self.clock, "dup", [{"sku": "A", "qty": 2}]))
        ts = [threading.Thread(target=go) for _ in range(12)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(len({json.dumps(o, sort_keys=True) for o in out}), 1)
        self.assertEqual(stock_row(self.db, "A", "W1")["reserved"], 2)

    def test_oversell_hammer_many_skus_nodes_threads(self):
        stock = {("A", "W1"): (7, 1), ("A", "S1"): (4, 1), ("B", "W1"): (5, 0), ("B", "S2"): (3, 1)}
        seed(self.db, stock, dist={"W1": 30_000, "S1": 3_000, "S2": 8_000})
        barrier = threading.Barrier(40)

        def go(i):
            barrier.wait()
            reserve(self.db, self.cfg, self.clock, "h%d" % i,
                    [{"sku": "A", "qty": 1 + i % 2}, {"sku": "B", "qty": 1}])
        ts = [threading.Thread(target=go, args=(i,)) for i in range(40)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        assert_invariants(self, self.db)
        for (sku, node), (q, safety) in stock.items():
            row = stock_row(self.db, sku, node)
            self.assertGreaterEqual(row["available"], min(safety, q))

    def test_unknown_sku_and_bad_input(self):
        seed(self.db, {("A", "W1"): (10, 0)})
        with self.assertRaises(inventory.BadRequest):
            reserve(self.db, self.cfg, self.clock, "k", [{"sku": "NOPE", "qty": 1}])
        with self.assertRaises(inventory.BadRequest):
            reserve(self.db, self.cfg, self.clock, "k", [{"sku": "A", "qty": 0}])


if __name__ == "__main__":
    unittest.main()
