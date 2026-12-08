"""Stock reservation. All mutations are conditional single-row UPDATEs, never a table lock.

Zero oversell without a global lock
-----------------------------------
Stock lives in one row per (sku, node). A hold does

    UPDATE stock SET available = available - q, reserved = reserved + q
    WHERE sku=? AND node=? AND available - safety_qty >= q

The database takes a row lock, re-checks the WHERE against the latest committed value,
and reports how many rows changed. 0 rows means someone else took the units first, so
we re-plan on fresh data. Two replicas can only conflict on the same (sku,node) row, and
rows are always updated in sorted order so concurrent transactions cannot deadlock.
The CHECK constraints in the schema make oversell impossible even if this code had a bug.

Holds are made at node granularity, at hold time, because the per-node invariant
(sold + reserved + available = initial) is only enforceable that way. The "allocate"
step of checkout therefore commits the held units (reserved -> sold).
"""
import json
import uuid

from . import allocator, idempotency as idem
from .db import Retry, marks


class OutOfStock(Exception):
    pass


class BadRequest(Exception):
    def __init__(self, code, message=""):
        super().__init__(code)
        self.code = code
        self.message = message


MAX_SKUS, MAX_QTY = 20, 100


def parse_lines(body):
    lines = body.get("lines") if isinstance(body, dict) else None
    if not isinstance(lines, list) or not lines or len(lines) > MAX_SKUS:
        raise BadRequest("INVALID_LINES", "lines must be a non-empty list")
    demand = {}
    for ln in lines:
        sku, qty = (ln.get("sku"), ln.get("qty")) if isinstance(ln, dict) else (None, None)
        if not isinstance(sku, str) or not sku or not isinstance(qty, int) or isinstance(qty, bool) \
                or not 0 < qty <= MAX_QTY:
            raise BadRequest("INVALID_LINES", "each line needs a sku and 1 <= qty <= %d" % MAX_QTY)
        demand[sku] = demand.get(sku, 0) + qty
    return demand


def _supply(tx, demand):
    skus = sorted(demand)
    known = tx.all("SELECT sku FROM products WHERE sku IN (%s)" % marks(len(skus)), skus)
    if len(known) != len(skus):
        raise BadRequest("UNKNOWN_SKU")
    rows = tx.all("SELECT s.sku, s.node, s.available, s.safety_qty, n.distance_m "
                  "FROM stock s JOIN nodes n ON n.node = s.node "
                  "WHERE s.sku IN (%s) AND s.available > s.safety_qty" % marks(len(skus)), skus)
    supply, dist = {}, {}
    for r in rows:
        supply.setdefault(r["node"], {})[r["sku"]] = r["available"] - r["safety_qty"]
        dist[r["node"]] = r["distance_m"]
    return supply, dist


def reserve(tx, demand, now_ms, ttl_ms, time_limit_ms, status="HELD"):
    """Plan the best nodes, then take the units atomically. Returns (reservation_id, Allocation)."""
    supply, dist = _supply(tx, demand)
    alloc = allocator.allocate(demand, supply, dist, time_limit_ms)
    if alloc is None:
        raise OutOfStock()
    for sku, node, qty in alloc.picks:                       # sorted -> consistent lock order
        n = tx.exec("UPDATE stock SET available = available - ?, reserved = reserved + ? "
                    "WHERE sku=? AND node=? AND available - safety_qty >= ?", (qty, qty, sku, node, qty))
        if n != 1:
            raise Retry()                                    # snapshot was stale: re-plan
    baseline = allocator.greedy_nearest(demand, supply, dist)
    units = {}
    for sku, node, qty in alloc.picks:
        units.setdefault(node, []).append({"sku": sku, "qty": qty})
    explain = {
        "strategy": alloc.strategy, "optimal": alloc.optimal,
        "shipments": alloc.shipments, "total_distance_m": alloc.distance_m,
        "candidate_nodes": len(supply),
        "nodes": [{"node": n, "distance_m": dist[n], "lines": units[n]} for n in sorted(units)],
        "greedy_baseline": ({"shipments": baseline.shipments, "total_distance_m": baseline.distance_m}
                            if baseline else None),
        "reason": "fewest shipments first, then shortest total distance; safety stock excluded",
    }
    rid = uuid.uuid4().hex
    tx.exec("INSERT INTO reservations (id, status, created_ms, expires_ms, explain) VALUES (?,?,?,?,?)",
            (rid, status, now_ms, now_ms + ttl_ms, json.dumps(explain)))
    for sku, node, qty in alloc.picks:
        tx.exec("INSERT INTO reservation_lines (reservation_id, sku, node, qty) VALUES (?,?,?,?)",
                (rid, sku, node, qty))
    return rid, alloc


def _lines(tx, rid):
    return tx.all("SELECT sku, node, qty FROM reservation_lines WHERE reservation_id=? ORDER BY sku, node", (rid,))


def release(tx, rid, frm, to):
    """Return held units to stock. The status CAS makes this happen exactly once."""
    if tx.exec("UPDATE reservations SET status=? WHERE id=? AND status=?", (to, rid, frm)) != 1:
        return False
    for ln in _lines(tx, rid):
        tx.exec("UPDATE stock SET available = available + ?, reserved = reserved - ? WHERE sku=? AND node=?",
                (ln["qty"], ln["qty"], ln["sku"], ln["node"]))
    return True


def consume(tx, rid):
    """Commit held units as sold (reserved -> sold)."""
    if tx.exec("UPDATE reservations SET status='CONSUMED' WHERE id=? AND status='CONFIRMED'", (rid,)) != 1:
        return False
    for ln in _lines(tx, rid):
        tx.exec("UPDATE stock SET reserved = reserved - ?, sold = sold + ? WHERE sku=? AND node=?",
                (ln["qty"], ln["qty"], ln["sku"], ln["node"]))
    return True


def confirm(tx, rid, now_ms):
    """HELD -> CONFIRMED, only if not expired. Races with the sweeper; exactly one wins."""
    return tx.exec("UPDATE reservations SET status='CONFIRMED' WHERE id=? AND status='HELD' AND expires_ms > ?",
                   (rid, now_ms)) == 1


def amount_minor(tx, rid):
    row = tx.one("SELECT SUM(l.qty * p.price_minor) AS total FROM reservation_lines l "
                 "JOIN products p ON p.sku = l.sku WHERE l.reservation_id=?", (rid,))
    return int(row["total"] or 0)


def expire_due(db, clock, limit=200):
    """Background sweep: return expired holds to stock. No API call needed, safe on every replica."""
    now = clock.now_ms()
    ids = db.run(lambda tx: [r["id"] for r in tx.all(
        "SELECT id FROM reservations WHERE status='HELD' AND expires_ms <= ? LIMIT ?", (now, limit))], write=False)
    done = 0
    for rid in ids:
        done += db.run(lambda tx: 1 if _expire_one(tx, rid, now) else 0)
    return done


def _expire_one(tx, rid, now):
    if tx.exec("UPDATE reservations SET status='EXPIRED' WHERE id=? AND status='HELD' AND expires_ms <= ?",
               (rid, now)) != 1:
        return False
    for ln in _lines(tx, rid):
        tx.exec("UPDATE stock SET available = available + ?, reserved = reserved - ? WHERE sku=? AND node=?",
                (ln["qty"], ln["qty"], ln["sku"], ln["node"]))
    return True


def create_reservation(db, cfg, clock, key, body):
    """POST /reservations. One transaction: idempotency row + stock + reservation commit together."""
    demand = parse_lines(body)
    endpoint, h = "POST /reservations", idem.request_hash("POST /reservations", body)

    def fn(tx):
        now = clock.now_ms()
        prior = idem.claim(tx, key, endpoint, h, now)
        if prior:
            return idem.replay(prior, endpoint, h)
        try:
            rid, alloc = reserve(tx, demand, now, cfg.hold_ttl_ms, cfg.alloc_time_limit_ms)
        except OutOfStock:
            resp = (409, {"error": "OUT_OF_STOCK"})
        else:
            resp = (201, {"reservation_id": rid, "status": "HELD", "expires_at_ms": now + cfg.hold_ttl_ms,
                          "lines": [{"sku": s, "node": n, "qty": q} for s, n, q in alloc.picks]})
        idem.finalize(tx, key, resp[0], resp[1])
        return resp

    res = db.run(fn)
    if res is not None:
        return res

    deadline = time.monotonic() + cfg.idempotency_wait_ms / 1000.0
    while time.monotonic() < deadline:
        prior = db.run(lambda tx: tx.one("SELECT * FROM idempotency WHERE idem_key=?", (key,)), write=False)
        if prior:
            replayed = idem.replay(prior, endpoint, h)
            if replayed is not None:
                return replayed
        time.sleep(0.025)
    return 409, {"error": "IN_PROGRESS"}