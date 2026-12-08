"""Invariant checker. Reads the database directly; returns a list of violations (empty = pass).

  I1  per (sku,node): available + reserved + sold == initial_qty, none negative
  I2  no node below safety stock (online orders never touched it)
  I3  reserved == units in HELD/CONFIRMED reservations; sold == units in CONSUMED reservations
  I4  CONSUMED reservations <-> CONFIRMED orders one-to-one (no sale without an order, no order without a sale)
  I5  every CONFIRMED reservation belongs to an order that is still in flight (no leaked hold)
  I6  (--drained) nothing reserved, no order in flight
"""
import argparse
import sys

from app.db import Database

TERMINAL = "('CONFIRMED','PAYMENT_DECLINED','PAYMENT_FAILED','FAILED')"


def check(db, drained=False):
    bad = []

    def fn(tx):
        for r in tx.all("SELECT * FROM stock"):
            if min(r["available"], r["reserved"], r["sold"]) < 0 or \
                    r["available"] + r["reserved"] + r["sold"] != r["initial_qty"]:
                bad.append("I1 %s@%s %s" % (r["sku"], r["node"], r))
            floor = min(r["safety_qty"], r["initial_qty"])
            if r["available"] + r["reserved"] + r["sold"] == r["initial_qty"] and r["available"] < floor:
                bad.append("I2 below safety %s@%s available=%s safety=%s" % (r["sku"], r["node"], r["available"], r["safety_qty"]))
        held = {(r["sku"], r["node"]): int(r["q"]) for r in tx.all(
            "SELECT l.sku, l.node, SUM(l.qty) AS q FROM reservation_lines l JOIN reservations x ON x.id=l.reservation_id "
            "WHERE x.status IN ('HELD','CONFIRMED') GROUP BY l.sku, l.node")}
        sold = {(r["sku"], r["node"]): int(r["q"]) for r in tx.all(
            "SELECT l.sku, l.node, SUM(l.qty) AS q FROM reservation_lines l JOIN reservations x ON x.id=l.reservation_id "
            "WHERE x.status='CONSUMED' GROUP BY l.sku, l.node")}
        for r in tx.all("SELECT sku, node, reserved, sold FROM stock"):
            k = (r["sku"], r["node"])
            if r["reserved"] != held.get(k, 0):
                bad.append("I3 reserved mismatch %s stock=%s lines=%s" % (k, r["reserved"], held.get(k, 0)))
            if r["sold"] != sold.get(k, 0):
                bad.append("I3 sold mismatch %s stock=%s lines=%s" % (k, r["sold"], sold.get(k, 0)))
        a = tx.one("SELECT COUNT(*) AS n FROM reservations r WHERE r.status='CONSUMED' AND NOT EXISTS "
                   "(SELECT 1 FROM orders o WHERE o.reservation_id=r.id AND o.state='CONFIRMED')")["n"]
        b = tx.one("SELECT COUNT(*) AS n FROM orders o WHERE o.state='CONFIRMED' AND NOT EXISTS "
                   "(SELECT 1 FROM reservations r WHERE r.id=o.reservation_id AND r.status='CONSUMED')")["n"]
        if a or b:
            bad.append("I4 sale without order=%s order without sale=%s" % (a, b))
        c = tx.one("SELECT COUNT(*) AS n FROM reservations r WHERE r.status='CONFIRMED' AND NOT EXISTS "
                   "(SELECT 1 FROM orders o WHERE o.reservation_id=r.id AND o.state NOT IN %s)" % TERMINAL)["n"]
        if c:
            bad.append("I5 leaked confirmed holds=%s" % c)
        if drained:
            res = tx.one("SELECT COALESCE(SUM(reserved),0) AS n FROM stock")["n"]
            opn = tx.one("SELECT COUNT(*) AS n FROM orders WHERE state NOT IN %s" % TERMINAL)["n"]
            if res or opn:
                bad.append("I6 not drained: reserved=%s open_orders=%s" % (res, opn))
    db.run(fn, write=False)
    return bad


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--drained", action="store_true")
    a = ap.parse_args()
    problems = check(Database(a.db), a.drained)
    print("INVARIANTS", "FAIL" if problems else "PASS")
    for p in problems[:20]:
        print(" -", p)
    sys.exit(1 if problems else 0)
