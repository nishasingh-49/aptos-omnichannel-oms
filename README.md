# Omnichannel Inventory Reservation & Order Allocation Service

**Author:** Nisha Singh  
**GitHub Repository:** https://github.com/nishasingh-49/aptos-omnichannel-oms  
**Problem:** P1 - Omnichannel Inventory Reservation & Order Allocation

A multi-replica inventory reservation, multi-location order allocation, and crash-safe checkout service built with Python, Flask, and PostgreSQL (with SQLite support for fast local unit and process testing).

---

## Architecture Overview

- **Multi-Replica Concurrency Without Global Locks:** Inventory mutations execute atomically at the row level via conditional `UPDATE` statements with database-enforced `CHECK (available + reserved + sold = initial_qty)` constraints. Two replicas contend only when mutating the same `(sku, node)` row.
- **Safety Stock & Virtual Hold Expiry:** Available stock (`available - safety_qty`) respects node-level walk-in safety stock, and unconfirmed holds expire after 5 minutes without requiring an explicit release call.
- **Exact Multi-Item Order Allocation:** Uses an iterative-deepening branch-and-bound set-cover solver (with a 150 ms search budget) to minimize shipment count first and shipping distance second, strictly beating a nearest-per-line greedy baseline.
- **Saga Checkout & Crash Recovery:** Persists durable saga state in `orders` (`owner`, `lease_until_ms`, `payment_id`) and canonical responses in `idempotency` so retries and mid-flight replica kills (`SIGKILL`) converge deterministically without double-charging or leaking reserved units.
- **Level 3 Bonus - Allocation Explanation API:** `GET /orders/<order_id>/allocation` returns the chosen shipment plan, total distance, optimality flag, and a direct comparison against the nearest-per-line greedy baseline.

---

## Project Structure

```text
NishaSingh_P1/
├── app/
│   ├── __init__.py
│   ├── allocator.py       # Branch-and-bound set-cover solver + greedy baseline
│   ├── api.py             # REST endpoints (/reservations, /holds, /checkout, /orders)
│   ├── checkout.py        # Saga checkout state machine & lease-based recovery
│   ├── clock.py           # Injectable clock (supports X-Mock-Time in tests)
│   ├── config.py          # Environment-driven configuration
│   ├── db.py              # PostgreSQL & SQLite connection pooling and locking helpers
│   ├── idempotency.py     # Idempotency-Key persistence & payload conflict checks
│   ├── inventory.py       # Conditional stock updates, hold expiry, reservation lifecycle
│   ├── payments.py        # External payment gateway client with timeout handling
│   ├── schema.py          # DDL tables, indexes, and stock conservation CHECK constraints
│   ├── workers.py         # Background hold sweeper & PAYMENT_UNKNOWN reconciler
│   └── wsgi.py            # Gunicorn entrypoint
├── docs/
│   ├── DESIGN.md          # Detailed system design, consistency model, and trade-offs
│   └── images/            # Verified PostgreSQL harness & SIGKILL recovery screenshots
├── harness/
│   ├── alloc_bench.py     # Exact vs. greedy split-shipment benchmark
│   ├── chaos.sh           # Live SIGKILL replica chaos test script
│   ├── invariants.py      # Database & financial ledger invariant verifier
│   ├── load.py            # 5,000-checkout concurrent load & replay generator
│   ├── mock_payment.py    # Configurable latency/failure/timeout payment mock
│   └── seed.py            # Catalog, locations, and inventory seeder
├── tests/
│   ├── helpers.py
│   ├── test_allocator.py
│   ├── test_checkout.py
│   ├── test_e2e_processes.py
│   └── test_inventory.py
├── docker-compose.yml
├── Dockerfile
└── requirements.txt
```

---

## Quick Start

### 1. Run Unit, Concurrency, and Two-Process `kill -9` Tests (Local Python)

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -t . -v
```

### 2. Run the Allocator Split-Rate Benchmark

```bash
python -m harness.alloc_bench --orders 2000
```

### 3. Run the Full Multi-Replica PostgreSQL Stack & 5,000-Checkout Harness

```bash
docker compose up --build -d
docker compose --profile harness run --rm harness
```

To test live replica crash recovery during the load run:

```bash
./harness/chaos.sh
```

Tear down all containers and volumes when finished:

```bash
docker compose down -v
```

---

## API Endpoints & Example Walkthrough

| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/health` | Liveness and database connectivity check |
| `POST` | `/inventory/seed` | Upsert nodes and SKU stock (`initial_qty`, `safety_qty`) |
| `GET` | `/inventory/<sku>` | Query per-node `available`, `reserved`, `sold`, and `safety_qty` |
| `POST` | `/reservations` | Create time-bounded (5-min) inventory holds with `Idempotency-Key` |
| `DELETE` | `/reservations/<id>` | Explicitly release an active hold |
| `POST` | `/checkout` | Allocate, reserve, and charge an order via idempotent saga |
| `GET` | `/orders/<order_id>` | Fetch order state, line items, and shipment assignments |
| `GET` | `/orders/<order_id>/allocation` | Compare exact optimal allocation vs. greedy baseline (Level 3) |

### Smoke Test (`curl`)

```bash
# 1. Seed nodes with safety stock buffer (S7 keeps 2 units for walk-ins -> only 1 online)
curl -X POST http://localhost:8001/inventory/seed \
  -H "Content-Type: application/json" \
  -d '{"nodes":[{"node":"W1","distance":10},{"node":"S7","distance":5}],"stock":[{"sku":"SKU-A","node":"S7","initial_qty":3,"safety_qty":2},{"sku":"SKU-A","node":"W1","initial_qty":10,"safety_qty":0}]}'

# 2. Reserve 2 units (respects S7 safety stock -> allocates to W1)
curl -X POST http://localhost:8001/reservations \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: res-001" \
  -d '{"lines":[{"sku":"SKU-A","qty":2}]}'

# 3. Checkout & inspect Level 3 allocation explanation ("why this node")
curl -X POST http://localhost:8001/checkout \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: chk-001" \
  -d '{"lines":[{"sku":"SKU-A","qty":2}]}'

curl http://localhost:8001/orders/<ORDER_ID>/allocation
```

---

## Automated Test Suite Coverage (33 Tests)

- **`tests/test_inventory.py`:** Safety-stock enforcement, 5-minute hold auto-expiry without API calls, concurrent last-unit races, and stock conservation invariants.
- **`tests/test_allocator.py`:** Exhaustive equivalence verification against a brute-force solver across 400 randomized multi-SKU orders, split-shipment edge cases, and deterministic tie-breaking.
- **`tests/test_checkout.py`:** Saga compensation on payment decline (`402`), `PAYMENT_UNKNOWN` timeout reconciliation (`202` -> `CONFIRMED` / `PAYMENT_FAILED`), concurrent in-flight `Idempotency-Key` waits, and `422` payload mismatch rejection.
- **`tests/test_e2e_processes.py`:** Multi-process OS test spawning two live API replicas and firing `SIGKILL` (`kill -9`) mid-checkout to verify lease takeover and zero leaked reservations.

---

## Rubric & Definition of Done Verification

| Definition of Done Requirement | Target | Verified Result |
| :--- | :--- | :--- |
| **Stock Conservation (50 SKUs, ~1,200 units)** | `sold + reserved + available = initial` for every `(sku, node)` | `seeded 1200 units`, `units_sold=913`, `units_reserved=0` (`INVARIANTS PASS`) |
| **Safety Stock & Valid Allocation** | No node drops below `safety_qty`; zero allocation to empty nodes | Enforced via DB `CHECK` constraints & CAS `UPDATE` (`INVARIANTS PASS`) |
| **Idempotency Replay (500 keys)** | Identical status/body returned; zero duplicate orders | `replayed 500 keys: 0 mismatches; orders before=439 after=439` |
| **Mid-Run `SIGKILL` Replica Crash** | `reserved = 0` after 6 minutes; zero leaked stock or double-charges | Verified in `test_e2e_processes.py` & live `api2` `SIGKILL` run (`charged_net=365 == CONFIRMED=365`) |
| **Allocation Split-Shipment Rate (Level 2)** | Strictly below nearest-per-line greedy baseline | **49.7%** exact vs **55.1%** greedy (and **48.8% vs 94.2%** on 2,000-order `alloc_bench`) |

---

## Results

Verified PostgreSQL multi-replica (`api1` + `api2`) 5,000-checkout concurrent load, replay, invariant, and allocation benchmark output:

```text
seeded 1200 units
sent 5000 checkouts in 42.9s (116/s); status codes: {402: 66, 201: 353, 202: 20, 409: 4561}
replayed 500 keys: 0 mismatches; orders before=439 after=439
final: orders={'CONFIRMED': 365, 'PAYMENT_DECLINED': 66, 'PAYMENT_FAILED': 8} units_sold=913 units_reserved=0
INVARIANTS PASS
money check: provider charged_net=365, CONFIRMED orders=365
allocation (439 orders): exact split-rate=49.7% vs greedy baseline=55.1%
RESULT: PASS
```

### Verified Execution Screenshots

#### 1. Multi-Replica PostgreSQL 5,000-Checkout Load & Replay Harness (`RESULT: PASS`)
![PostgreSQL 5,000-Checkout Harness Result](docs/images/harness_pass.png)

#### 2. Live Replica `SIGKILL` Chaos Run & Recovery (`units_reserved=0`, `RESULT: PASS`)
![Live SIGKILL Chaos Harness Output](docs/images/chaos_harness_pass.png)
![Killing and Restarting Replica api2 During Load](docs/images/chaos_sigkill.png)

---

## Known Limits

- **Single-Row Hot-SKU Contention:** Concurrency is partitioned per `(sku, node)` row rather than globally, so 50–200 distinct SKUs scale linearly. However, if thousands of concurrent requests target one flash-sale SKU at a single node simultaneously, row-lock serialization on that single row caps throughput (~150–250 req/s on single-instance PostgreSQL).
- **Allocator Worst-Case Search Budget:** The iterative-deepening branch-and-bound solver caps search time at **150 ms** to protect tail latency; on pathological orders with many line items spread across hundreds of partially stocked nodes, it returns the best feasible incumbent (or greedy cover) with `optimal=false`.
- **Polling Reconciler Latency:** `PAYMENT_UNKNOWN` orders rely on a periodic background worker polling the payment provider with exponential backoff (`0.5 s` to `30 s`) rather than push webhooks, adding brief settlement latency during gateway timeouts.

---

## What I Would Do Next With Another Week

1. **Hot-SKU Striped Counters (Level 3 Throughput Optimization):** Shard `stock` rows for hot SKUs into `K` sub-buckets (`sku#0..K-1`, e.g., `K=8`) and route hold attempts randomly across buckets, eliminating single-row lock contention during flash sales.
2. **Payment Webhooks & Database Clocks:** Add an idempotent `/webhooks/payment` callback alongside the polling reconciler, and move lease/expiry checks from replica application clocks to PostgreSQL `CLOCK_TIMESTAMP()`.
3. **Carrier Rate & SLA Cost Modeling:** Extend the allocator cost function beyond `(shipments, distance)` to include carrier zone rates, store pick-capacity limits, and order cutoff windows.