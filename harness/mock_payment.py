"""Mock payment provider. Deterministic per payment_id (seeded), idempotent on payment_id.

  DECLINE_RATE  (0.15) -> status DECLINED
  TIMEOUT_RATE  (0.05) -> the reply is delayed past the client timeout; the provider has
                          decided in secret whether it charged (CHARGE_ON_TIMEOUT, 0.5)
Lookups return PENDING while a slow charge is still "processing", then the final answer.
"""
import os
import random
import threading
import time

from flask import Flask, jsonify, request

DECLINE_RATE = float(os.environ.get("DECLINE_RATE", "0.15"))
TIMEOUT_RATE = float(os.environ.get("TIMEOUT_RATE", "0.05"))
CHARGE_ON_TIMEOUT = float(os.environ.get("CHARGE_ON_TIMEOUT", "0.5"))
TIMEOUT_SLEEP_S = float(os.environ.get("TIMEOUT_SLEEP_S", "3.0"))
SEED = os.environ.get("SEED", "1")

app = Flask(__name__)
_lock = threading.Lock()
_payments = {}     # payment_id -> {"status": PENDING|CHARGED|DECLINED|NOT_CHARGED, "refunded": bool}


def _decide(payment_id):
    rnd = random.Random("%s:%s" % (SEED, payment_id)).random()
    if rnd < DECLINE_RATE:
        return "DECLINED", False
    if rnd < DECLINE_RATE + TIMEOUT_RATE:
        charged = random.Random("%s:t:%s" % (SEED, payment_id)).random() < CHARGE_ON_TIMEOUT
        return ("CHARGED" if charged else "NOT_CHARGED"), True
    return "CHARGED", False


@app.post("/charges")
def charge():
    pid = request.get_json(force=True)["payment_id"]
    final, slow = _decide(pid)
    with _lock:
        existing = _payments.get(pid)
        if existing is None:
            _payments[pid] = {"status": "PENDING" if slow else final, "refunded": False}
    if existing is not None:                       # idempotent replay of the same payment_id
        if existing["status"] == "PENDING":
            time.sleep(TIMEOUT_SLEEP_S)
        return jsonify({"status": _payments[pid]["status"]})
    if slow:
        time.sleep(TIMEOUT_SLEEP_S)                # client gives up before this returns
        with _lock:
            _payments[pid]["status"] = final
        return jsonify({"status": final})
    return jsonify({"status": final})


@app.get("/charges/<pid>")
def lookup(pid):
    with _lock:
        p = _payments.get(pid)
    if p is None:
        return jsonify({"error": "NOT_FOUND"}), 404
    return jsonify({"status": p["status"]})


@app.post("/refunds")
def refund():
    pid = request.get_json(force=True)["payment_id"]
    with _lock:
        if pid in _payments:
            _payments[pid]["refunded"] = True
    return jsonify({"status": "REFUNDED"})


@app.get("/debug/charges")
def debug():
    """For the harness: how many payments ended up charged and not refunded."""
    with _lock:
        charged = sum(1 for p in _payments.values() if p["status"] == "CHARGED" and not p["refunded"])
        return jsonify({"total": len(_payments), "charged_net": charged})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "9000")), threaded=True)
