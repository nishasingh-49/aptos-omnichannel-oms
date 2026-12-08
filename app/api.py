"""HTTP layer: thin. Validation and error mapping only; logic lives in inventory/checkout."""
import json
import logging

from flask import Flask, jsonify, request

from . import inventory
from .checkout import CheckoutService
from .clock import Clock
from .config import Config
from .db import Database, Retry
from .inventory import BadRequest
from .payments import HttpPaymentClient
from .workers import Workers


def create_app(cfg=None, db=None, payments=None, clock=None, start_workers=True, faults=()):
    cfg = cfg or Config.from_env()
    clock = clock or Clock()
    db = db or Database(cfg.db_url, cfg.db_pool_size)
    db.init_schema()
    payments = payments or HttpPaymentClient(cfg.payment_url, cfg.payment_timeout_s)
    checkout = CheckoutService(db, payments, cfg, clock, cfg.replica_id, faults)
    app = Flask(__name__)
    app.extensions["checkout"] = checkout
    app.extensions["db"] = db

    def idem_key():
        key = request.headers.get("Idempotency-Key", "").strip()
        if not key or len(key) > 200:
            raise BadRequest("MISSING_IDEMPOTENCY_KEY", "send an Idempotency-Key header (max 200 chars)")
        return key

    def json_body():
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise BadRequest("INVALID_JSON")
        return body

    @app.errorhandler(BadRequest)
    def bad_request(e):
        return jsonify({"error": e.code, "message": e.message}), 400

    @app.errorhandler(Retry)
    def busy(e):
        return jsonify({"error": "RETRY_LATER"}), 503

    @app.post("/reservations")
    def post_reservation():
        status, body = inventory.create_reservation(db, cfg, clock, idem_key(), json_body())
        return jsonify(body), status

    @app.post("/checkout")
    def post_checkout():
        status, body = checkout.checkout(idem_key(), json_body())
        return jsonify(body), status

    @app.get("/orders/<order_id>")
    def get_order(order_id):
        o = checkout.get_order(order_id)
        return (jsonify(o), 200) if o else (jsonify({"error": "NOT_FOUND"}), 404)

    @app.get("/orders/<order_id>/allocation")
    def get_allocation(order_id):
        """Why these nodes: strategy, distance, and the greedy baseline it was compared with."""
        row = db.run(lambda tx: tx.one(
            "SELECT r.explain FROM orders o JOIN reservations r ON r.id = o.reservation_id WHERE o.id=?",
            (order_id,)), write=False)
        return (jsonify(json.loads(row["explain"])), 200) if row else (jsonify({"error": "NOT_FOUND"}), 404)

    @app.get("/reservations/<rid>")
    def get_reservation(rid):
        def fn(tx):
            r = tx.one("SELECT id, status, expires_ms FROM reservations WHERE id=?", (rid,))
            if r:
                r["lines"] = tx.all("SELECT sku, node, qty FROM reservation_lines WHERE reservation_id=? "
                                    "ORDER BY sku, node", (rid,))
            return r
        r = db.run(fn, write=False)
        return (jsonify(r), 200) if r else (jsonify({"error": "NOT_FOUND"}), 404)

    @app.get("/stock/<sku>")
    def get_stock(sku):
        rows = db.run(lambda tx: tx.all(
            "SELECT node, initial_qty, available, reserved, sold, safety_qty FROM stock WHERE sku=? ORDER BY node",
            (sku,)), write=False)
        return jsonify({"sku": sku, "nodes": rows})

    @app.get("/health")
    def health():
        db.run(lambda tx: tx.one("SELECT 1 AS ok"), write=False)
        return jsonify({"status": "ok", "replica": cfg.replica_id})

    @app.get("/metrics")
    def metrics():
        def fn(tx):
            return {
                "orders_by_state": {r["state"]: int(r["n"]) for r in tx.all(
                    "SELECT state, COUNT(*) AS n FROM orders GROUP BY state")},
                "reservations_by_status": {r["status"]: int(r["n"]) for r in tx.all(
                    "SELECT status, COUNT(*) AS n FROM reservations GROUP BY status")},
                "units_reserved": int(tx.one("SELECT COALESCE(SUM(reserved),0) AS n FROM stock")["n"]),
                "units_sold": int(tx.one("SELECT COALESCE(SUM(sold),0) AS n FROM stock")["n"]),
                "orders_needing_review": int(tx.one(
                    "SELECT COUNT(*) AS n FROM orders WHERE needs_review=1")["n"]),
            }
        return jsonify(db.run(fn, write=False))

    if start_workers:
        Workers(db, checkout, cfg, clock).start()
    return app
