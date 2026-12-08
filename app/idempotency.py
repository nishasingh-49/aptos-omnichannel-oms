"""Idempotency-Key bookkeeping. One row per key; the row is the lock AND the stored result."""
import hashlib
import json


def request_hash(endpoint, body):
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256((endpoint + canon).encode()).hexdigest()


def claim(tx, key, endpoint, req_hash, now_ms):
    """Try to become the owner of `key`. Returns None if we own it, else the existing row.

    INSERT .. ON CONFLICT DO NOTHING: on PostgreSQL a concurrent claimer blocks until the
    other transaction commits or rolls back, so two callers can never both own a key.
    """
    n = tx.exec("INSERT INTO idempotency (idem_key, endpoint, request_hash, created_ms) "
                "VALUES (?,?,?,?) ON CONFLICT (idem_key) DO NOTHING",
                (key, endpoint, req_hash, now_ms))
    if n == 1:
        return None
    return tx.one("SELECT * FROM idempotency WHERE idem_key=?", (key,))


def finalize(tx, key, status, body):
    """Store the result once. The first result wins, so a replay always sees the original."""
    tx.exec("UPDATE idempotency SET status_code=?, response=? WHERE idem_key=? AND status_code IS NULL",
            (status, json.dumps(body, sort_keys=True), key))


def replay(prior, endpoint, req_hash):
    """Turn an existing row into a (status, body) answer, or None if the call is still running."""
    if prior["endpoint"] != endpoint or prior["request_hash"] != req_hash:
        return 422, {"error": "IDEMPOTENCY_KEY_REUSED"}
    if prior["status_code"] is None:
        return None
    return prior["status_code"], json.loads(prior["response"])
