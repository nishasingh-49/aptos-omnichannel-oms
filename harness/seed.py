"""Generate catalogue, nodes and stock. Usage: python -m harness.seed --db URL [--reset]

5 warehouses + 200 stores, 50 scarce SKUs, ~1,200 units in total. Distances are integer
metres from the customer (a simplification: one distance per node).
"""
import argparse
import random

from app.db import Database


def seed(db, skus=50, warehouses=5, stores=200, units=1200, seed_value=7, reset=False):
    rnd = random.Random(seed_value)
    nodes = [("W%d" % i, "warehouse", rnd.randint(10_000, 90_000)) for i in range(1, warehouses + 1)]
    nodes += [("S%d" % i, "store", rnd.randint(1_000, 30_000)) for i in range(1, stores + 1)]
    safety = {"warehouse": 2, "store": 1}
    kind = {n: k for n, k, _ in nodes}
    per_sku = units // skus

    def fn(tx):
        if reset:
            for t in ("idempotency", "orders", "reservation_lines", "reservations", "stock", "nodes", "products"):
                tx.exec("DELETE FROM " + t)
        for n, k, d in nodes:
            tx.exec("INSERT INTO nodes (node, kind, distance_m) VALUES (?,?,?) ON CONFLICT (node) DO NOTHING", (n, k, d))
        for i in range(1, skus + 1):
            sku = "SKU%03d" % i
            tx.exec("INSERT INTO products (sku, price_minor) VALUES (?,?) ON CONFLICT (sku) DO NOTHING",
                    (sku, rnd.randint(1_000, 20_000)))
            holders = rnd.sample([n for n, _, _ in nodes], rnd.randint(3, 8))
            left = per_sku
            for j, node in enumerate(holders):
                q = left if j == len(holders) - 1 else rnd.randint(1, max(1, left - (len(holders) - j - 1)))
                left -= q
                if q <= 0:
                    continue
                tx.exec("INSERT INTO stock (sku, node, initial_qty, available, safety_qty) VALUES (?,?,?,?,?) "
                        "ON CONFLICT (sku, node) DO NOTHING", (sku, node, q, q, safety[kind[node]]))
    db.run(fn)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--reset", action="store_true")
    ap.add_argument("--units", type=int, default=1200)
    a = ap.parse_args()
    d = Database(a.db)
    d.init_schema()
    seed(d, units=a.units, reset=a.reset)
    print("seeded", a.units, "units")
