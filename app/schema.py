"""Portable DDL (runs on PostgreSQL and SQLite). Timestamps are epoch milliseconds.

The CHECK constraints are a backstop: even a bug in application code cannot make
available/reserved/sold negative or break  available + reserved + sold = initial_qty.
"""

STATEMENTS = [
    """CREATE TABLE IF NOT EXISTS products (
        sku TEXT PRIMARY KEY,
        price_minor BIGINT NOT NULL CHECK (price_minor >= 0))""",
    """CREATE TABLE IF NOT EXISTS nodes (
        node TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        distance_m BIGINT NOT NULL CHECK (distance_m >= 0))""",
    """CREATE TABLE IF NOT EXISTS stock (
        sku TEXT NOT NULL,
        node TEXT NOT NULL,
        initial_qty BIGINT NOT NULL,
        available BIGINT NOT NULL,
        reserved BIGINT NOT NULL DEFAULT 0,
        sold BIGINT NOT NULL DEFAULT 0,
        safety_qty BIGINT NOT NULL DEFAULT 0,
        PRIMARY KEY (sku, node),
        CHECK (available >= 0 AND reserved >= 0 AND sold >= 0),
        CHECK (available + reserved + sold = initial_qty))""",
    "CREATE INDEX IF NOT EXISTS stock_by_sku ON stock (sku)",
    """CREATE TABLE IF NOT EXISTS reservations (
        id TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        created_ms BIGINT NOT NULL,
        expires_ms BIGINT NOT NULL,
        explain TEXT NOT NULL DEFAULT '{}')""",
    "CREATE INDEX IF NOT EXISTS reservations_by_expiry ON reservations (status, expires_ms)",
    """CREATE TABLE IF NOT EXISTS reservation_lines (
        reservation_id TEXT NOT NULL,
        sku TEXT NOT NULL,
        node TEXT NOT NULL,
        qty BIGINT NOT NULL CHECK (qty > 0),
        PRIMARY KEY (reservation_id, sku, node))""",
    """CREATE TABLE IF NOT EXISTS orders (
        id TEXT PRIMARY KEY,
        idem_key TEXT NOT NULL UNIQUE,
        reservation_id TEXT NOT NULL,
        amount_minor BIGINT NOT NULL,
        state TEXT NOT NULL,
        payment_id TEXT NOT NULL,
        owner TEXT,
        lease_until_ms BIGINT NOT NULL DEFAULT 0,
        attempts BIGINT NOT NULL DEFAULT 0,
        next_attempt_ms BIGINT NOT NULL DEFAULT 0,
        charge_started_ms BIGINT,
        needs_review BIGINT NOT NULL DEFAULT 0,
        created_ms BIGINT NOT NULL,
        updated_ms BIGINT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS orders_by_state ON orders (state, lease_until_ms)",
    """CREATE TABLE IF NOT EXISTS idempotency (
        idem_key TEXT PRIMARY KEY,
        endpoint TEXT NOT NULL,
        request_hash TEXT NOT NULL,
        status_code BIGINT,
        response TEXT,
        created_ms BIGINT NOT NULL)""",
]
