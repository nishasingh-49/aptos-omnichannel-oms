import os
import tempfile
import threading
import time

from app import payments as pay
from app.checkout import CheckoutService
from app.clock import Clock
from app.config import Config
from app.db import Database
from harness import invariants


class FakeClock(Clock):
    def __init__(self, start=1_000_000):
        self.t = start
        self._l = threading.Lock()

    def now_ms(self):
        return self.t

    def advance(self, ms):
        with self._l:
            self.t += ms


class FakePayments:
    """Scriptable provider. charge_result / lookup_result may be a value or fn(payment_id)."""

    def __init__(self, charge_result=pay.CHARGED, lookup_result=pay.CHARGED, delay=0.0):
        self.charge_result, self.lookup_result, self.delay = charge_result, lookup_result, delay
        self.charge_calls, self.refunds = [], []
        self.refund_ok = True

    @staticmethod
    def _val(v, pid):
        return v(pid) if callable(v) else v

    def charge(self, payment_id, amount_minor):
        self.charge_calls.append(payment_id)
        if self.delay:
            time.sleep(self.delay)
        return self._val(self.charge_result, payment_id)

    def lookup(self, payment_id):
        return self._val(self.lookup_result, payment_id)

    def refund(self, payment_id):
        if self.refund_ok:
            self.refunds.append(payment_id)
        return self.refund_ok


def new_db(path=None):
    path = path or os.path.join(tempfile.mkdtemp(), "t.db")
    db = Database("sqlite:///" + path)
    db.init_schema()
    return db, path


def seed(db, stock, dist=None, prices=None):
    """stock: {(sku, node): (qty, safety)}"""
    dist = dist or {}
    nodes = sorted({n for _, n in stock})
    skus = sorted({s for s, _ in stock})

    def fn(tx):
        for n in nodes:
            tx.exec("INSERT INTO nodes (node, kind, distance_m) VALUES (?,?,?)", (n, "warehouse", dist.get(n, 10_000)))
        for s in skus:
            tx.exec("INSERT INTO products (sku, price_minor) VALUES (?,?)", (s, (prices or {}).get(s, 1000)))
        for (s, n), (q, safety) in stock.items():
            tx.exec("INSERT INTO stock (sku, node, initial_qty, available, safety_qty) VALUES (?,?,?,?,?)",
                    (s, n, q, q, safety))
    db.run(fn)


def make_service(db, payments, clock=None, replica="R1", faults=(), **cfg_over):
    cfg = Config(db_url="x", replica_id=replica, **cfg_over)
    return CheckoutService(db, payments, cfg, clock or FakeClock(), replica, faults), cfg


def stock_row(db, sku, node):
    return db.run(lambda tx: tx.one("SELECT * FROM stock WHERE sku=? AND node=?", (sku, node)), write=False)


def assert_invariants(test, db, drained=False):
    bad = invariants.check(db, drained)
    test.assertEqual(bad, [], bad)
