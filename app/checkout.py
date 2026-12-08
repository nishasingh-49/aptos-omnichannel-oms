"""Checkout saga: confirm hold -> charge -> commit allocation -> confirm order, with undo.

Persistence and recovery
------------------------
The `orders` row IS the saga. Its `state` is written (in the same transaction as the
stock change it describes) BEFORE the next side effect, so after a crash the row says
exactly how far we got:

  CREATED -> PAYMENT_PENDING -> PAID -> CONFIRMED                   (happy path)
                 |  \\-> PAYMENT_DECLINED                            (undo: release hold)
                 |   \\-> PAYMENT_UNKNOWN -> PAID | PAYMENT_FAILED   (reconcile, then continue or undo)
  PAID --(commit impossible)--> COMPENSATING -> FAILED              (refund + release hold)

Who resumes it: every replica runs a recovery loop that claims any non-terminal order
whose lease has expired (compare-and-set on owner + lease_until_ms). The owner token is
unique per claim, and every transition is a CAS on (state, owner), so a slow "zombie"
owner can never overwrite the replica that took over. Each step is idempotent: the charge
is re-sent with the same payment_id (the provider deduplicates), and commit is one
transaction guarded by a status CAS.
"""
import json
import time
import uuid

from . import idempotency as idem, inventory, payments as pay
from .inventory import OutOfStock

TERMINAL = ("CONFIRMED", "PAYMENT_DECLINED", "PAYMENT_FAILED", "FAILED")
TERMINAL_SQL = "('CONFIRMED','PAYMENT_DECLINED','PAYMENT_FAILED','FAILED')"
HTTP_FOR = {"CONFIRMED": 201, "PAYMENT_DECLINED": 402, "PAYMENT_FAILED": 402,
            "PAYMENT_UNKNOWN": 202, "COMPENSATING": 202, "FAILED": 500}


class LostLease(Exception):
    """Another replica took this order over; stop touching it."""


class SimulatedCrash(Exception):
    """Test hook: stands in for kill -9 at a named point."""


class CheckoutService:
    def __init__(self, db, payments, cfg, clock, replica_id=None, faults=()):
        self.db, self.payments, self.cfg, self.clock = db, payments, cfg, clock
        self.replica_id = replica_id or cfg.replica_id
        self.faults = set(faults)

    # ---- public entry points --------------------------------------------------
    def checkout(self, key, body):
        """POST /checkout -> (http_status, body). Accepts {"reservation_id"} or {"lines": [...]}."""
        rid_in = body.get("reservation_id") if isinstance(body, dict) else None
        if rid_in is not None and not isinstance(rid_in, str):
            raise inventory.BadRequest("INVALID_RESERVATION_ID")
        demand = inventory.parse_lines(body) if rid_in is None else None
        endpoint, h = "POST /checkout", idem.request_hash("POST /checkout", body)
        token = "%s:%s" % (self.replica_id, uuid.uuid4().hex[:8])

        def start(tx):
            now = self.clock.now_ms()
            prior = idem.claim(tx, key, endpoint, h, now)
            if prior:
                return ("prior", idem.replay(prior, endpoint, h))
            if rid_in is not None:
                if tx.one("SELECT id FROM reservations WHERE id=?", (rid_in,)) is None:
                    return self._reject(tx, key, 404, {"error": "RESERVATION_NOT_FOUND"})
                if not inventory.confirm(tx, rid_in, now):
                    st = tx.one("SELECT status FROM reservations WHERE id=?", (rid_in,))["status"]
                    code, err = (410, "RESERVATION_EXPIRED") if st in ("HELD", "EXPIRED", "RELEASED") \
                        else (409, "RESERVATION_ALREADY_USED")
                    return self._reject(tx, key, code, {"error": err})
                rid = rid_in
            else:
                try:
                    rid, _ = inventory.reserve(tx, demand, now, self.cfg.hold_ttl_ms,
                                               self.cfg.alloc_time_limit_ms, status="CONFIRMED")
                except OutOfStock:
                    return self._reject(tx, key, 409, {"error": "OUT_OF_STOCK"})
            order_id = uuid.uuid4().hex
            tx.exec("INSERT INTO orders (id, idem_key, reservation_id, amount_minor, state, payment_id, owner, "
                    "lease_until_ms, created_ms, updated_ms) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (order_id, key, rid, inventory.amount_minor(tx, rid), "CREATED", "pay_" + order_id,
                     token, now + self.cfg.saga_lease_ms, now, now))
            return ("owned", order_id)

        kind, val = self.db.run(start)
        if kind == "owned":
            self.advance(val, token)
        elif kind == "prior" and val is not None:
            return val
        elif kind == "done":
            return val
        return self._await_result(key)

    def recover_once(self, limit=50):
        """Background loop body: finish orders whose owner died. Returns how many were advanced."""
        now = self.clock.now_ms()
        ids = self.db.run(lambda tx: [r["id"] for r in tx.all(
            "SELECT id FROM orders WHERE state NOT IN %s AND lease_until_ms <= ? AND next_attempt_ms <= ? "
            "ORDER BY next_attempt_ms LIMIT ?" % TERMINAL_SQL, (now, now, limit))], write=False)
        n = 0
        for oid in ids:
            tok = self._claim(oid)
            if tok:
                self.advance(oid, tok)
                n += 1
        return n

    def get_order(self, order_id):
        o = self.db.run(lambda tx: tx.one("SELECT * FROM orders WHERE id=?", (order_id,)), write=False)
        if not o:
            return None
        body = {"order_id": o["id"], "status": o["state"], "amount_minor": o["amount_minor"],
                "reservation_id": o["reservation_id"], "payment_attempts": o["attempts"],
                "needs_review": bool(o["needs_review"])}
        if o["state"] == "CONFIRMED":
            body["shipments"] = self.db.run(lambda tx: self._shipments(tx, o["reservation_id"]), write=False)
        return body

    # ---- saga driver ----------------------------------------------------------
    def advance(self, order_id, token):
        """Drive one order as far as it can go right now. Caller holds the lease (token)."""
        try:
            while True:
                o = self._load(order_id)
                if o is None or o["state"] in TERMINAL or o["owner"] != token:
                    return
                if not self._renew(order_id, token):
                    return
                step = {"CREATED": self._start_payment, "PAYMENT_PENDING": self._charge,
                        "PAYMENT_UNKNOWN": self._reconcile, "PAID": self._commit,
                        "COMPENSATING": self._compensate}[o["state"]]
                if not step(o, token):
                    return
        except LostLease:
            return

    def _start_payment(self, o, tk):
        self.db.run(lambda tx: self._cas(tx, o, tk, "PAYMENT_PENDING", charge_started_ms=self.clock.now_ms()))
        return True

    def _charge(self, o, tk):
        result = self.payments.charge(o["payment_id"], o["amount_minor"])
        self._crash("after_charge")
        if result == pay.CHARGED:
            self.db.run(lambda tx: self._cas(tx, o, tk, "PAID"))
            return True
        if result == pay.DECLINED:
            self._release_and_finish(o, tk, "PAYMENT_DECLINED")
            return False
        # Timeout / unreachable: the card may or may not have been charged. Hold everything.
        def to_unknown(tx):
            self._cas(tx, o, tk, "PAYMENT_UNKNOWN", owner=None, lease_until_ms=0,
                      next_attempt_ms=self.clock.now_ms() + 500, attempts=1)
            self._finalize(tx, o, "PAYMENT_UNKNOWN")
        self.db.run(to_unknown)
        return False

    def _reconcile(self, o, tk):
        r = self.payments.lookup(o["payment_id"])
        grace_over = self.clock.now_ms() - (o["charge_started_ms"] or 0) > 3000 * self.cfg.payment_timeout_s
        if r == pay.CHARGED:
            self.db.run(lambda tx: self._cas(tx, o, tk, "PAID"))
            return True
        if r == pay.NOT_CHARGED or (r == pay.NOT_FOUND and grace_over):
            self._release_and_finish(o, tk, "PAYMENT_FAILED")
            return False
        self._pause(o, tk)          # still unknown: back off and ask again later
        return False

    def _commit(self, o, tk):
        self._crash("before_commit")

        def fn(tx):
            if "commit_fails" in self.faults or not inventory.consume(tx, o["reservation_id"]):
                self._cas(tx, o, tk, "COMPENSATING")
                return False
            self._cas(tx, o, tk, "CONFIRMED", owner=None, lease_until_ms=0)
            self._finalize(tx, o, "CONFIRMED")
            return True
        return not self.db.run(fn)   # False -> loop continues into COMPENSATING

    def _compensate(self, o, tk):
        if not self.payments.refund(o["payment_id"]):
            self._pause(o, tk, finalize_state="COMPENSATING")   # tell the caller "accepted, still working"
            return False
        self._release_and_finish(o, tk, "FAILED")
        return False

    # ---- helpers ----------------------------------------------------------------
    def _release_and_finish(self, o, tk, final_state):
        def fn(tx):
            inventory.release(tx, o["reservation_id"], "CONFIRMED", "RELEASED")
            self._cas(tx, o, tk, final_state, owner=None, lease_until_ms=0)
            self._finalize(tx, o, final_state)
        self.db.run(fn)

    def _pause(self, o, tk, finalize_state=None):
        """Give up the lease and retry later with exponential backoff (capped at 30 s)."""
        attempts = o["attempts"] + 1
        delay = min(30_000, 500 * 2 ** min(attempts, 6))

        def fn(tx):
            n = tx.exec("UPDATE orders SET owner=NULL, lease_until_ms=0, next_attempt_ms=?, attempts=?, "
                        "needs_review=?, updated_ms=? WHERE id=? AND owner=?",
                        (self.clock.now_ms() + delay, attempts,
                         1 if attempts >= self.cfg.reconcile_max_attempts else 0,
                         self.clock.now_ms(), o["id"], tk))
            if n == 1 and finalize_state:
                self._finalize(tx, o, finalize_state)
        self.db.run(fn)

    def _cas(self, tx, o, tk, to, **cols):
        sets = ["state=?", "updated_ms=?"] + ["%s=?" % c for c in cols]
        n = tx.exec("UPDATE orders SET %s WHERE id=? AND state=? AND owner=?" % ", ".join(sets),
                    (to, self.clock.now_ms(), *cols.values(), o["id"], o["state"], tk))
        if n != 1:
            raise LostLease()

    def _finalize(self, tx, o, state):
        body = {"order_id": o["id"], "status": state}
        if state == "CONFIRMED":
            body["amount_minor"] = o["amount_minor"]
            body["shipments"] = self._shipments(tx, o["reservation_id"])
        idem.finalize(tx, o["idem_key"], HTTP_FOR[state], body)

    @staticmethod
    def _shipments(tx, rid):
        out = {}
        for ln in tx.all("SELECT sku, node, qty FROM reservation_lines WHERE reservation_id=? ORDER BY node, sku", (rid,)):
            out.setdefault(ln["node"], []).append({"sku": ln["sku"], "qty": ln["qty"]})
        return [{"node": n, "lines": v} for n, v in sorted(out.items())]

    @staticmethod
    def _reject(tx, key, status, body):
        idem.finalize(tx, key, status, body)
        return ("done", (status, body))

    def _load(self, order_id):
        return self.db.run(lambda tx: tx.one("SELECT * FROM orders WHERE id=?", (order_id,)), write=False)

    def _claim(self, order_id):
        now = self.clock.now_ms()
        tok = "%s:%s" % (self.replica_id, uuid.uuid4().hex[:8])
        n = self.db.run(lambda tx: tx.exec(
            "UPDATE orders SET owner=?, lease_until_ms=? WHERE id=? AND state NOT IN %s "
            "AND lease_until_ms <= ? AND next_attempt_ms <= ?" % TERMINAL_SQL,
            (tok, now + self.cfg.saga_lease_ms, order_id, now, now)))
        return tok if n == 1 else None

    def _renew(self, order_id, tk):
        return self.db.run(lambda tx: tx.exec(
            "UPDATE orders SET lease_until_ms=? WHERE id=? AND owner=?",
            (self.clock.now_ms() + self.cfg.saga_lease_ms, order_id, tk))) == 1

    def _crash(self, point):
        if point in self.faults:
            raise SimulatedCrash(point)

    def _await_result(self, key):
        """A replay of a call that is still running: wait for the first call's stored result.
        Every second, check whether its owner died and take the order over if so."""
        deadline = time.monotonic() + self.cfg.idempotency_wait_ms / 1000.0
        last_nudge = 0.0
        while True:
            row = self.db.run(lambda tx: tx.one(
                "SELECT i.status_code, i.response, o.id AS order_id FROM idempotency i "
                "LEFT JOIN orders o ON o.idem_key = i.idem_key WHERE i.idem_key=?", (key,)), write=False)
            if row and row["status_code"] is not None:
                return row["status_code"], json.loads(row["response"])
            if time.monotonic() > deadline:
                return 202, {"order_id": row["order_id"] if row else None, "status": "PROCESSING"}
            if row and row["order_id"] and time.monotonic() - last_nudge > 1.0:
                last_nudge = time.monotonic()
                tok = self._claim(row["order_id"])
                if tok:
                    self.advance(row["order_id"], tok)
            time.sleep(0.025)
