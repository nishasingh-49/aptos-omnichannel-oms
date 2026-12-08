# P1: Omnichannel inventory reservation and allocation

Python 3.12, Flask, PostgreSQL. Two stateless API replicas, a mock payment provider, and a harness that proves the invariants.
Design and reasoning: [`docs/DESIGN.md`](docs/DESIGN.md).

## Run it

```bash
docker compose up --build                                 # db + payment + api1 (:8001) + api2 (:8002)
docker compose --profile harness run --rm harness         # seed, 5,000 concurrent checkouts, 500 replays, invariants
./harness/chaos.sh api2                                   # (2nd terminal, while the harness runs) kill -9 a replica
```

The harness exits 0 only if every invariant holds (`harness/invariants.py`):
`sold + reserved + available = initial` per SKU/node, no node below safety stock, reserved/sold equal the units in
reservation lines, every sale has a CONFIRMED order and vice versa, no leaked holds, nothing reserved after settling,
and **money check:** units the provider charged (net of refunds) equals CONFIRMED orders.

## Tests (no Docker needed; uses SQLite)

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -t . -v      # ~10 s, includes a two-process kill -9 run
python -m harness.alloc_bench                      # split-shipment rate vs the greedy baseline
```

| File | What it tries to break |
|---|---|
| `tests/test_allocator.py` | exact result vs brute force on 400 random instances; never worse than greedy; deterministic ties; time-limit fallback |
| `tests/test_inventory.py` | hold + expiry with no API call; safety stock; 16 threads on the last unit; 40-thread multi-SKU hammer; idempotent and concurrent duplicate keys |
| `tests/test_checkout.py` | decline undo; payment unknown (held, then charged / not charged / never resolves); refund outage; replay while first call runs; crash after charge and before commit; zombie owner; replay takes over a dead owner's order |
| `tests/test_e2e_processes.py` | real processes: payment mock + 2 replicas, SIGKILL one mid-run, then invariants + money check |

## API

All writes need `Idempotency-Key` (same key + different body = `422`).

| Call | Result |
|---|---|
| `POST /reservations` `{"lines":[{"sku","qty"}]}` | `201` hold (5 min) with node-level lines; `409 OUT_OF_STOCK` |
| `POST /checkout` `{"reservation_id"}` or `{"lines":[...]}` | `201 CONFIRMED` · `402 PAYMENT_DECLINED/FAILED` · `202 PAYMENT_UNKNOWN` (poll the order) · `409 OUT_OF_STOCK / RESERVATION_ALREADY_USED` · `410 RESERVATION_EXPIRED` |
| `GET /orders/{id}` · `GET /orders/{id}/allocation` | state and shipments · why these nodes (strategy, distance, greedy baseline) |
| `GET /reservations/{id}` · `GET /stock/{sku}` · `GET /health` · `GET /metrics` | inspection |

Config is via environment variables (`app/config.py`): `HOLD_TTL_MS`, `SAGA_LEASE_MS`, `ALLOC_TIME_LIMIT_MS`, `PAYMENT_TIMEOUT_S`, ...

## Results

SQLite, 2 real replica processes, `kill -9` of one mid-run (`tests/test_e2e_processes.py`, heavier variant 1,200 orders / 300 replays):
`INVARIANTS PASS`, 0 replay mismatches, provider net charges == CONFIRMED orders (181 == 181), reserved stock 0 after settling.
Allocation: split rate 48% exact vs 93% greedy-nearest on 1,500 random orders, slowest search 0.5 ms.

PostgreSQL / docker compose (5,000 checkouts): _paste the output of the harness run here before submitting._

## Known limits

- SQLite is the local/test backend only: it serialises writers, so it proves the logic, not the Postgres concurrency or throughput.
- One distance per node (not per order); holds are node-level at hold time (see design doc, section 2).
- A replay returns the *original* response; if that was `202 PAYMENT_UNKNOWN`, the client polls `GET /orders/{id}` for the outcome.
- An unknown payment that never resolves keeps its stock held and is flagged `needs_review` (a human decision).
- No Level 3 hot-SKU sharding; no authentication.

## With another week

Hot-SKU split counters with a measured throughput comparison; DB-time instead of app clocks; Prometheus metrics and a
dashboard; a provider webhook to resolve unknowns faster than polling; property-based tests for the saga state machine.
