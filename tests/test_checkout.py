import json
import threading
import time
import unittest

from app import payments as pay
from app.checkout import CheckoutService, SimulatedCrash
from tests.helpers import (FakeClock, FakePayments, assert_invariants, make_service, new_db, seed, stock_row)

LINE = {"lines": [{"sku": "A", "qty": 2}]}


class CheckoutTests(unittest.TestCase):
    def setUp(self):
        self.db, self.path = new_db()
        seed(self.db, {("A", "W1"): (10, 0)})
        self.clock = FakeClock()

    def svc(self, payments, **kw):
        s, cfg = make_service(self.db, payments, self.clock, **kw)
        return s

    def order_state(self, order_id):
        return self.db.run(lambda tx: tx.one("SELECT state FROM orders WHERE id=?", (order_id,)), write=False)["state"]

    def test_happy_path_commits_stock_and_confirms(self):
        status, body = self.svc(FakePayments()).checkout("c1", LINE)
        self.assertEqual((status, body["status"]), (201, "CONFIRMED"))
        row = stock_row(self.db, "A", "W1")
        self.assertEqual((row["available"], row["reserved"], row["sold"]), (8, 0, 2))
        self.assertEqual(body["shipments"][0]["node"], "W1")
        assert_invariants(self, self.db, drained=True)

    def test_checkout_from_a_reservation(self):
        from app import inventory
        s, cfg = make_service(self.db, FakePayments(), self.clock)
        _, res = inventory.create_reservation(self.db, cfg, self.clock, "r1", LINE)
        status, body = s.checkout("c1", {"reservation_id": res["reservation_id"]})
        self.assertEqual((status, body["status"]), (201, "CONFIRMED"))
        # the same reservation cannot be checked out twice under another key
        status, body = s.checkout("c2", {"reservation_id": res["reservation_id"]})
        self.assertEqual((status, body["error"]), (409, "RESERVATION_ALREADY_USED"))
        assert_invariants(self, self.db, drained=True)

    def test_expired_reservation_cannot_be_checked_out(self):
        from app import inventory
        s, cfg = make_service(self.db, FakePayments(), self.clock)
        _, res = inventory.create_reservation(self.db, cfg, self.clock, "r1", LINE)
        self.clock.advance(cfg.hold_ttl_ms + 1)
        status, body = s.checkout("c1", {"reservation_id": res["reservation_id"]})
        self.assertEqual((status, body["error"]), (410, "RESERVATION_EXPIRED"))

    def test_decline_releases_stock_and_sets_payment_declined(self):
        status, body = self.svc(FakePayments(charge_result=pay.DECLINED)).checkout("c1", LINE)
        self.assertEqual((status, body["status"]), (402, "PAYMENT_DECLINED"))
        row = stock_row(self.db, "A", "W1")
        self.assertEqual((row["available"], row["reserved"], row["sold"]), (10, 0, 0))
        assert_invariants(self, self.db, drained=True)

    def test_out_of_stock_is_409_and_replayable(self):
        s = self.svc(FakePayments())
        first = s.checkout("c1", {"lines": [{"sku": "A", "qty": 11}]})
        self.assertEqual(first[0], 409)
        self.assertEqual(s.checkout("c1", {"lines": [{"sku": "A", "qty": 11}]}), first)

    # ---- payment "unknown" -----------------------------------------------------
    def test_unknown_holds_stock_then_charged_continues_to_confirmed(self):
        provider = FakePayments(charge_result=pay.TIMEOUT, lookup_result=pay.PENDING)
        s = self.svc(provider)
        status, body = s.checkout("c1", LINE)
        self.assertEqual((status, body["status"]), (202, "PAYMENT_UNKNOWN"))
        row = stock_row(self.db, "A", "W1")
        self.assertEqual((row["available"], row["reserved"]), (8, 2))          # held, not released, not sold
        self.clock.advance(1_000)
        s.recover_once()                                                       # provider still unsure
        self.assertEqual(self.order_state(body["order_id"]), "PAYMENT_UNKNOWN")
        self.assertEqual(stock_row(self.db, "A", "W1")["reserved"], 2)
        provider.lookup_result = pay.CHARGED
        self.clock.advance(60_000)
        s.recover_once()
        self.assertEqual(self.order_state(body["order_id"]), "CONFIRMED")
        row = stock_row(self.db, "A", "W1")
        self.assertEqual((row["available"], row["reserved"], row["sold"]), (8, 0, 2))
        self.assertEqual(s.checkout("c1", LINE)[1]["status"], "PAYMENT_UNKNOWN")  # replay = ORIGINAL result
        assert_invariants(self, self.db, drained=True)

    def test_unknown_resolved_not_charged_releases_and_fails(self):
        provider = FakePayments(charge_result=pay.TIMEOUT, lookup_result=pay.NOT_CHARGED)
        s = self.svc(provider)
        _, body = s.checkout("c1", LINE)
        self.clock.advance(1_000)
        s.recover_once()
        self.assertEqual(self.order_state(body["order_id"]), "PAYMENT_FAILED")
        self.assertEqual(stock_row(self.db, "A", "W1")["available"], 10)
        assert_invariants(self, self.db, drained=True)

    def test_unknown_never_resolves_stays_held_and_is_flagged_for_review(self):
        provider = FakePayments(charge_result=pay.TIMEOUT, lookup_result=pay.PENDING)
        s, _ = make_service(self.db, provider, self.clock, reconcile_max_attempts=3)
        _, body = s.checkout("c1", LINE)
        for _ in range(6):
            self.clock.advance(60_000)
            s.recover_once()
        self.assertEqual(self.order_state(body["order_id"]), "PAYMENT_UNKNOWN")
        self.assertEqual(stock_row(self.db, "A", "W1")["reserved"], 2)
        self.assertTrue(s.get_order(body["order_id"])["needs_review"])

    # ---- compensation after a successful charge ---------------------------------
    def test_commit_failure_after_charge_refunds_and_releases(self):
        provider = FakePayments()
        status, body = self.svc(provider, faults=("commit_fails",)).checkout("c1", LINE)
        self.assertEqual((status, body["status"]), (500, "FAILED"))
        self.assertEqual(len(provider.refunds), 1)
        row = stock_row(self.db, "A", "W1")
        self.assertEqual((row["available"], row["reserved"], row["sold"]), (10, 0, 0))
        assert_invariants(self, self.db, drained=True)

    def test_refund_outage_keeps_stock_held_until_refund_works(self):
        provider = FakePayments()
        provider.refund_ok = False
        s = self.svc(provider, faults=("commit_fails",))
        status, body = s.checkout("c1", LINE)
        self.assertEqual(self.order_state(self.db.run(lambda tx: tx.one("SELECT id FROM orders")["id"], write=False)),
                         "COMPENSATING")
        provider.refund_ok = True
        self.clock.advance(60_000)
        s.recover_once()
        order_id = self.db.run(lambda tx: tx.one("SELECT id FROM orders")["id"], write=False)
        self.assertEqual(self.order_state(order_id), "FAILED")
        assert_invariants(self, self.db, drained=True)

    # ---- idempotency while the first call is still running -------------------------
    def test_replay_during_inflight_call_waits_and_returns_same_order(self):
        provider = FakePayments(delay=0.4)
        s = self.svc(provider)
        results = []
        t1 = threading.Thread(target=lambda: results.append(s.checkout("k-77", LINE)))
        t1.start()
        time.sleep(0.1)                                   # first call is inside the payment call
        results.append(s.checkout("k-77", LINE))          # the retry
        t1.join()
        self.assertEqual(results[0][0], 201)
        self.assertEqual(json.dumps(results[0], sort_keys=True), json.dumps(results[1], sort_keys=True))
        self.assertEqual(self.db.run(lambda tx: tx.one("SELECT COUNT(*) AS n FROM orders")["n"], write=False), 1)
        self.assertEqual(len(provider.charge_calls), 1)   # charged once

    def test_many_concurrent_duplicates_create_one_order_and_one_charge(self):
        provider = FakePayments(delay=0.05)
        s = self.svc(provider)
        out, barrier = [], threading.Barrier(10)

        def go():
            barrier.wait()
            out.append(s.checkout("dup", LINE))
        ts = [threading.Thread(target=go) for _ in range(10)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual({json.dumps(o, sort_keys=True) for o in out}.__len__(), 1)
        self.assertEqual(self.db.run(lambda tx: tx.one("SELECT COUNT(*) AS n FROM orders")["n"], write=False), 1)
        self.assertEqual(len(provider.charge_calls), 1)
        self.assertEqual(stock_row(self.db, "A", "W1")["sold"], 2)

    # ---- crash recovery ---------------------------------------------------------
    def _crash_then_recover(self, point):
        provider = FakePayments()
        r1 = self.svc(provider, replica="R1", faults=(point,))
        with self.assertRaises(SimulatedCrash):
            r1.checkout("c1", LINE)                      # R1 "dies" at `point`, lease still held
        self.assertEqual(r1.recover_once(), 0)           # lease not expired: nobody may steal it yet
        self.clock.advance(20_000)
        r2 = self.svc(provider, replica="R2")
        self.assertEqual(r2.recover_once(), 1)           # R2 finds the persisted saga and finishes it
        order_id = self.db.run(lambda tx: tx.one("SELECT id FROM orders")["id"], write=False)
        self.assertEqual(self.order_state(order_id), "CONFIRMED")
        row = stock_row(self.db, "A", "W1")
        self.assertEqual((row["available"], row["reserved"], row["sold"]), (8, 0, 2))
        self.assertEqual(r2.checkout("c1", LINE)[0], 201)   # replay now returns the finished result
        assert_invariants(self, self.db, drained=True)
        return provider

    def test_crash_after_charge_before_result_saved(self):
        provider = self._crash_then_recover("after_charge")
        self.assertEqual(len(set(provider.charge_calls)), 1)             # same payment_id re-sent, never a new one

    def test_crash_after_payment_before_allocation(self):
        self._crash_then_recover("before_commit")

    def test_zombie_owner_cannot_overwrite_the_replica_that_took_over(self):
        provider = FakePayments()
        r1 = self.svc(provider, replica="R1", faults=("before_commit",))
        with self.assertRaises(SimulatedCrash):
            r1.checkout("c1", LINE)
        self.clock.advance(20_000)
        self.svc(provider, replica="R2").recover_once()
        order_id = self.db.run(lambda tx: tx.one("SELECT id FROM orders")["id"], write=False)
        zombie = CheckoutService(self.db, provider, r1.cfg, self.clock, "R1")
        zombie.advance(order_id, "R1:stale-token")        # a revived R1 with its old token does nothing
        self.assertEqual(self.order_state(order_id), "CONFIRMED")
        self.assertEqual(stock_row(self.db, "A", "W1")["sold"], 2)

    def test_replay_takes_over_orphaned_order_whose_owner_died(self):
        provider = FakePayments()
        r1 = self.svc(provider, replica="R1", faults=("before_commit",))
        with self.assertRaises(SimulatedCrash):
            r1.checkout("c1", LINE)
        self.clock.advance(20_000)                        # R1's lease is dead
        status, body = self.svc(provider, replica="R2").checkout("c1", LINE)   # client retries on R2
        self.assertEqual((status, body["status"]), (201, "CONFIRMED"))
        assert_invariants(self, self.db, drained=True)


if __name__ == "__main__":
    unittest.main()
