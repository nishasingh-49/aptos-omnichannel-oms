> **DRAFT NOTE (delete after rewriting):** the Aptos rules say the design doc must be your own reasoning. Read every
> section, check it against the code, and rewrite it in your own words before submitting.

# P1 Design: omnichannel inventory reservation and allocation

## 1. The hard core, named before the code

1. **Zero oversell on two replicas with no global lock.** 2. **A payment timeout is "unknown", not failure.**
3. **Allocation is set cover**; greedy splits shipments. 4. **A replica can die mid-saga** (kill -9): what is persisted, who resumes.

## 2. Assumptions

- Distances are one integer (metres) per node, measured from the customer; a shipment's cost is its node's distance.
- Prices are per SKU. The payment provider treats our `payment_id` as an idempotency key and its `lookup` answer
  (CHARGED / NOT_CHARGED) is final once it is not PENDING.
- Clocks of replicas are roughly in sync (leases are 15 s, holds 5 min, so seconds of skew are harmless).
- **Holds are node-level.** The "allocate" step is planned when stock is held, and committed (reserved to sold) after
  payment. That is the only way to keep the per-node invariant `sold + reserved + available = initial` true at every instant.
- `POST /checkout` accepts either `{reservation_id}` or inline `{lines}` (hold and checkout in one idempotent call).

## 3. Components

```
                       +-----------------------------------+
                       |      Clients / Load Harness       |
                       |   (HTTP + Idempotency-Key header) |
                       +-----------------+-----------------+
                                         |
                         +---------------+---------------+
                         |                               |
                         v                               v
         +-------------------------------+-------------------------------+
         |         API Replica 1         |         API Replica 2         |
         |   (Stateless Flask/Gunicorn)  |   (Stateless Flask/Gunicorn)  |
         +-------------------------------+-------------------------------+
         |  • api.py       (REST routes & Idempotency-Key enforcement)   |
         |  • allocator.py (Iterative-deepening B&B set-cover solver)    |
         |  • inventory.py (Per-row CAS UPDATEs & safety-stock checks)   |
         |  • checkout.py  (Durable saga engine & lease takeover)        |
         |  • workers.py   (Hold sweeper + PAYMENT_UNKNOWN reconciler)   |
         +---------------+-------------------------------+---------------+
                         |                               |
          (Row-Level CAS & Lease Claims)   (Idempotent Charge / Lookup)
                         |                               |
                         v                               v
         +-------------------------------+-------------------------------+
         |         PostgreSQL 16         |       Payment Provider        |
         |   (Single Source of Truth)    |     (External HTTP Mock)      |
         +-------------------------------+-------------------------------+
         | • stock (CHECK a+r+s=init)    | • Keyed by stable payment_id  |
         | • reservations (5-min TTL)    | • 15% decline (402)           |
         | • orders (saga state + lease) | • 5% timeout (PAYMENT_UNKNOWN)|
         | • idempotency (cached reply)  | • Final CHARGED / NOT_CHARGED |
         +-------------------------------+-------------------------------+
```

## 4. Data model

`stock(sku,node,initial_qty,available,reserved,sold,safety_qty)` with `CHECK(available+reserved+sold=initial_qty)`
and non-negativity. `reservations(id,status,expires_ms)` + `reservation_lines(res,sku,node,qty)`.
`orders` = the saga (`state, owner, lease_until_ms, next_attempt_ms, attempts, payment_id, idem_key UNIQUE`).
`idempotency(idem_key PK, endpoint, request_hash, status_code, response)`.
Reservation status: HELD → CONFIRMED → CONSUMED, or HELD → EXPIRED, or CONFIRMED → RELEASED.

## 5. Consistency model

- **Stock:** a hold is `UPDATE stock SET available=available-q, reserved=reserved+q WHERE sku=? AND node=? AND available-safety>=q`.
  PostgreSQL locks the row, re-evaluates the WHERE on the newest committed value, and returns the row count. 0 rows = lost the race
  → re-plan. Contention is per (sku,node) row, never table-wide. Rows are updated in sorted order (no deadlocks); the CHECK
  constraints make oversell impossible even if the code is wrong. Isolation: READ COMMITTED is enough because every write is a
  single-row compare-and-set.
- **Every state change is a CAS** (`WHERE status='HELD'`, `WHERE state=? AND owner=?`), so expiry, confirm, release and
  commit each happen exactly once even when two replicas race (e.g. sweeper vs. checkout on a 5-minute-old hold).
- **Idempotency:** `INSERT .. ON CONFLICT DO NOTHING` on the key. The loser blocks until the winner commits, then reads the
  stored result. Same key with a different body gets 422. A replay of a call still running waits for it (polling) and, if
  the owner died, takes the order over. The first stored result always wins.
- **Exactly-once effects** on stock: stock change and saga state commit in one transaction. On the provider: the charge
  carries a stable `payment_id`, so re-sending after a crash cannot double-charge (at-least-once call, exactly-once effect).

## 6. Payment "unknown"

Timeout → state `PAYMENT_UNKNOWN`; stock stays reserved, order not confirmed; caller gets `202`. A reconciler (backoff
0.5 s … 30 s) asks the provider: CHARGED → continue to commit; NOT_CHARGED → release and `PAYMENT_FAILED`; still PENDING →
ask again. After 40 attempts the order is flagged `needs_review` and keeps holding stock (a human decides). We never
release stock on a guess: releasing while the provider may still charge sells the same unit twice and charges for nothing.

```mermaid
stateDiagram-v2
    [*] --> HELD: POST /reservations (5m TTL)
    HELD --> EXPIRED: 5m elapsed (Sweeper CAS)
    HELD --> CONFIRMED: POST /checkout (Reserve + Lease)

    CONFIRMED --> PAID: Charge 200 OK
    CONFIRMED --> PAYMENT_DECLINED: Charge 402 (Release stock)
    CONFIRMED --> PAYMENT_UNKNOWN: Timeout -> HTTP 202

    PAYMENT_UNKNOWN --> PAID: Reconciler polls -> CHARGED
    PAYMENT_UNKNOWN --> PAYMENT_FAILED: Reconciler polls -> NOT_CHARGED (Release)
    PAYMENT_UNKNOWN --> needs_review: >40 attempts (Hold kept)

    PAID --> CONSUMED: Atomic commit (reserved -> sold)
    PAID --> COMPENSATING: Commit impossible (Idempotent refund)
```

## 7. Allocation (set cover)

Minimise shipments, then total distance. Iterative deepening on k (number of shipments) with branch-and-bound: branch on
the SKU with the fewest candidate nodes (every solution must contain one), ban already-tried siblings (each node set visited
once), prune when `chosen + ceil-capacity-bound > k` or distance already exceeds the best. Deterministic tie-break
(distance, then node ids). Cost: exponential worst case, so a 150 ms budget; on timeout return the best found, else greedy
cover, flagged `optimal=false` in the explanation. Verified against brute force on 400 random instances; on random orders
exact split rate is ~48% vs 93% for nearest-per-line (`python -m harness.alloc_bench`).

## 8. Failure modes

| Failure | Result |
|---|---|
| Replica dies after charge, before saving result | State is still PAYMENT_PENDING; recovery re-sends the same `payment_id`, provider returns the same answer |
| Dies between payment and commit | State PAID; any replica claims the expired lease and commits (one transaction) |
| Dies holding a hold that was never checked out | Sweeper on the other replica expires it after 5 min |
| Zombie owner wakes up after takeover | Its CASes on `(state, owner token)` match 0 rows → it stops |
| Charge succeeded but commit impossible | COMPENSATING: refund (idempotent), release hold, FAILED; refund outage → retried with backoff, stock stays held |
| Provider down / slow | UNKNOWN path above; nothing released on a guess |
| Two replicas, last unit | One UPDATE matches 1 row, the other 0 → 409 OUT_OF_STOCK |
| Duplicate / retried request | Same response from the idempotency row; one order, one charge |
| DB deadlock / serialization error | Converted to `Retry`, whole transaction re-run with jittered backoff |

## 9. Deliberately left out (and the risk)

- **Hot-SKU sharding** (Level 3): all online units of one (sku,node) share one row, so a single hot row serialises; fine at
  this scale, would split `available` into N sub-counters if one row became the bottleneck.
- **Replica clock skew:** timestamps come from app clocks; using DB time would remove the assumption.
- **Real distances / carrier cost, partial shipments policy, backorders:** not modelled.
- **Provider "NOT_FOUND" semantics** are simplified (treated as not charged only after a grace period).
- **No auth, rate limiting or pagination.** Metrics are a JSON endpoint, not Prometheus.