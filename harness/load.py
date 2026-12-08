"""Concurrent checkout load + idempotent-replay check + invariant check.

  python -m harness.load --urls http://localhost:8001,http://localhost:8002 \
      --db postgresql://inv:inv@localhost:5432/inv --payment-url http://localhost:9000 \
      --orders 5000 --concurrency 300 --replay 500

Each order is sent with its own Idempotency-Key. If a replica dies mid-request (connection
error) the client retries the SAME key on another replica, which is exactly what keys are for.
Exit code 0 only if every invariant holds.
"""
import argparse
import json
import random
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import requests
from requests.adapters import HTTPAdapter

from app.db import Database
from harness import invariants

_local = threading.local()


def _session():
    if not hasattr(_local, "s"):
        _local.s = requests.Session()
        _local.s.mount("http://", HTTPAdapter(pool_connections=4, pool_maxsize=8))
    return _local.s


def post_with_failover(urls, start, path, key, body, attempts=8, timeout=60):
    last = None
    for i in range(attempts):
        url = urls[(start + i) % len(urls)]
        try:
            r = _session().post(url + path, json=body, headers={"Idempotency-Key": key}, timeout=timeout)
            if r.status_code == 503:
                time.sleep(0.05)
                continue
            return r.status_code, r.json()
        except (requests.RequestException, ValueError) as exc:
            last = exc
            time.sleep(0.2)
    return 0, {"error": "CLIENT_GAVE_UP", "detail": str(last)}


def make_orders(n, skus, seed):
    rnd = random.Random(seed)
    orders = []
    for i in range(n):
        picked = rnd.sample(range(1, skus + 1), rnd.randint(1, 3))
        orders.append(("load-%d-%d" % (seed, i),
                       {"lines": [{"sku": "SKU%03d" % s, "qty": rnd.randint(1, 2)} for s in picked]}))
    return orders


def metrics(urls):
    for u in urls:
        try:
            return requests.get(u + "/metrics", timeout=5).json()
        except requests.RequestException:
            continue
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--urls", required=True)
    ap.add_argument("--db", required=True)
    ap.add_argument("--payment-url")
    ap.add_argument("--orders", type=int, default=5000)
    ap.add_argument("--concurrency", type=int, default=300)
    ap.add_argument("--skus", type=int, default=50)
    ap.add_argument("--replay", type=int, default=500)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--settle-timeout", type=int, default=420)
    a = ap.parse_args()
    urls = [u.rstrip("/") for u in a.urls.split(",")]
    orders = make_orders(a.orders, a.skus, a.seed)
    results = {}

    def one(i):
        key, body = orders[i]
        results[key] = post_with_failover(urls, i, "/checkout", key, body)

    t0 = time.time()
    with ThreadPoolExecutor(a.concurrency) as pool:
        list(pool.map(one, range(len(orders))))
    took = time.time() - t0
    codes = Counter(r[0] for r in results.values())
    print("sent %d checkouts in %.1fs (%.0f/s); status codes: %s" % (len(orders), took, len(orders) / took, dict(codes)))
    failures = []
    if codes.get(0) or codes.get(500) or codes.get(503):
        failures.append("unexpected statuses: %s" % {c: n for c, n in codes.items() if c in (0, 500, 503)})

    # ---- replay: same key + same body must give the identical answer and create nothing new
    before = metrics(urls)
    sample = random.Random(a.seed).sample(sorted(results), min(a.replay, len(results)))
    order_map = dict(orders)

    def replay_fast(k):
        st, js = post_with_failover(urls, hash(k) % 97 + 1, "/checkout", k, order_map[k])
        return (st, json.dumps(js, sort_keys=True)) != (results[k][0], json.dumps(results[k][1], sort_keys=True))
    with ThreadPoolExecutor(min(50, a.concurrency)) as pool:
        mismatches = sum(pool.map(replay_fast, sample))
    after = metrics(urls)
    total = lambda m: sum(m["orders_by_state"].values()) if m else -1
    print("replayed %d keys: %d mismatches; orders before=%s after=%s" % (len(sample), mismatches, total(before), total(after)))
    if mismatches or total(before) != total(after):
        failures.append("idempotent replay changed results or created orders")

    # ---- wait for sagas and holds to settle, then check the invariants
    deadline = time.time() + a.settle_timeout
    while time.time() < deadline:
        m = metrics(urls)
        open_states = {s: n for s, n in (m or {}).get("orders_by_state", {}).items()
                       if s not in ("CONFIRMED", "PAYMENT_DECLINED", "PAYMENT_FAILED", "FAILED")}
        if m and not open_states and m["units_reserved"] == 0:
            break
        time.sleep(2)
    m = metrics(urls)
    print("final: orders=%s units_sold=%s units_reserved=%s" % (m and m["orders_by_state"], m and m["units_sold"], m and m["units_reserved"]))
    problems = invariants.check(Database(a.db), drained=True)
    print("INVARIANTS", "FAIL" if problems else "PASS")
    failures += problems[:20]
    if a.payment_url and m:
        net = requests.get(a.payment_url + "/debug/charges", timeout=5).json()["charged_net"]
        confirmed = m["orders_by_state"].get("CONFIRMED", 0)
        print("money check: provider charged_net=%s, CONFIRMED orders=%s" % (net, confirmed))
        if net != confirmed:
            failures.append("charged_net %s != confirmed orders %s" % (net, confirmed))
    # ---- split-shipment rate vs greedy baseline on this run
    def alloc_stats(tx):
        rows = tx.all("SELECT explain FROM reservations")
        tot = e_split = g_split = 0
        for r in rows:
            ex = json.loads(r["explain"] or "{}")
            gb = ex.get("greedy_baseline")
            if gb and "shipments" in ex:
                tot += 1
                e_split += int(ex["shipments"] > 1)
                g_split += int(gb["shipments"] > 1)
        return tot, e_split, g_split

    tot_alloc, e_split, g_split = Database(a.db).run(alloc_stats, write=False)
    if tot_alloc > 0:
        e_rate, g_rate = 100.0 * e_split / tot_alloc, 100.0 * g_split / tot_alloc
        print("allocation (%d orders): exact split-rate=%.1f%% vs greedy baseline=%.1f%%" % (
            tot_alloc, e_rate, g_rate))
        if e_rate > g_rate:
            failures.append("exact split-rate %.1f%% worse than greedy %.1f%%" % (e_rate, g_rate))
    for f in failures:
        print(" FAIL:", f)
    print("RESULT:", "FAIL" if failures else "PASS")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()