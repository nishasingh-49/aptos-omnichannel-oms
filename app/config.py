"""Runtime configuration, read from environment variables."""
import os
import socket
from dataclasses import dataclass, field


def _int(name, default):
    return int(os.environ.get(name, default))


@dataclass(frozen=True)
class Config:
    db_url: str = "sqlite:///inventory.db"
    replica_id: str = field(default_factory=socket.gethostname)
    hold_ttl_ms: int = 300_000          # a cart hold lasts 5 minutes
    saga_lease_ms: int = 15_000         # how long a replica "owns" an order it is driving
    sweep_interval_ms: int = 1_000      # how often expired holds are returned to stock
    recover_interval_ms: int = 1_000    # how often stuck orders are picked up
    payment_url: str = "http://localhost:9000"
    payment_timeout_s: float = 2.0
    alloc_time_limit_ms: int = 150      # exact search budget before greedy fallback
    idempotency_wait_ms: int = 30_000   # how long a replay waits for the first call
    reconcile_max_attempts: int = 40    # after this an unknown payment is flagged for a human
    db_pool_size: int = 40

    @staticmethod
    def from_env():
        d = Config()
        return Config(
            db_url=os.environ.get("DB_URL", d.db_url),
            replica_id=os.environ.get("REPLICA_ID", d.replica_id),
            hold_ttl_ms=_int("HOLD_TTL_MS", d.hold_ttl_ms),
            saga_lease_ms=_int("SAGA_LEASE_MS", d.saga_lease_ms),
            sweep_interval_ms=_int("SWEEP_INTERVAL_MS", d.sweep_interval_ms),
            recover_interval_ms=_int("RECOVER_INTERVAL_MS", d.recover_interval_ms),
            payment_url=os.environ.get("PAYMENT_URL", d.payment_url),
            payment_timeout_s=float(os.environ.get("PAYMENT_TIMEOUT_S", d.payment_timeout_s)),
            alloc_time_limit_ms=_int("ALLOC_TIME_LIMIT_MS", d.alloc_time_limit_ms),
            idempotency_wait_ms=_int("IDEMPOTENCY_WAIT_MS", d.idempotency_wait_ms),
            reconcile_max_attempts=_int("RECONCILE_MAX_ATTEMPTS", d.reconcile_max_attempts),
            db_pool_size=_int("DB_POOL_SIZE", d.db_pool_size),
        )
