"""Tiny database layer: one transaction API over PostgreSQL (production) and SQLite (local/tests).

SQL is written with `?` placeholders and only uses features both engines share
(`INSERT .. ON CONFLICT DO NOTHING`, conditional `UPDATE`, CHECK constraints).
"""
import contextlib
import random
import sqlite3
import threading
import time

from .schema import STATEMENTS


class Retry(Exception):
    """A transient conflict (stale snapshot, deadlock, lock timeout). Re-run the whole transaction."""


def marks(n):
    return ",".join("?" * n)


class Tx:
    def __init__(self, cur, postgres):
        self._cur = cur
        self._pg = postgres

    def _sql(self, sql):
        return sql.replace("?", "%s") if self._pg else sql

    def exec(self, sql, params=()):
        self._cur.execute(self._sql(sql), tuple(params))
        return self._cur.rowcount

    def one(self, sql, params=()):
        self._cur.execute(self._sql(sql), tuple(params))
        row = self._cur.fetchone()
        return dict(row) if row is not None else None

    def all(self, sql, params=()):
        self._cur.execute(self._sql(sql), tuple(params))
        return [dict(r) for r in self._cur.fetchall()]


class Database:
    def __init__(self, url, pool_size=40):
        self.url = url
        if url.startswith("sqlite:///"):
            self.kind = "sqlite"
            self.path = url[len("sqlite:///"):]
            self._write_lock = threading.Lock()   # serialise writers inside this process
        elif url.startswith(("postgres://", "postgresql://")):
            self.kind = "postgres"
            import psycopg2
            import psycopg2.extras
            import psycopg2.pool
            self._pg = psycopg2
            self._dict_cursor = psycopg2.extras.RealDictCursor
            self._pool = psycopg2.pool.ThreadedConnectionPool(1, pool_size, url)
        else:
            raise ValueError("unsupported DB url: " + url)

    # ---- transactions -------------------------------------------------------
    @contextlib.contextmanager
    def tx(self, write=True):
        if self.kind == "sqlite":
            with (self._write_lock if write else contextlib.nullcontext()):
                conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
                conn.row_factory = sqlite3.Row
                try:
                    conn.execute("PRAGMA busy_timeout=30000")
                    conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    yield Tx(conn.cursor(), False)
                    conn.execute("COMMIT")
                except sqlite3.OperationalError as exc:
                    self._rollback_sqlite(conn)
                    if "locked" in str(exc) or "busy" in str(exc):
                        raise Retry() from exc
                    raise
                except BaseException:
                    self._rollback_sqlite(conn)
                    raise
                finally:
                    conn.close()
        else:
            conn = self._pool.getconn()
            try:
                yield Tx(conn.cursor(cursor_factory=self._dict_cursor), True)
                conn.commit()
            except (self._pg.errors.SerializationFailure, self._pg.errors.DeadlockDetected) as exc:
                conn.rollback()
                raise Retry() from exc
            except BaseException:
                conn.rollback()
                raise
            finally:
                self._pool.putconn(conn)

    @staticmethod
    def _rollback_sqlite(conn):
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    def run(self, fn, write=True, attempts=25):
        """Run fn(tx) in a transaction; on Retry re-run it from scratch with jittered backoff."""
        for i in range(attempts):
            try:
                with self.tx(write) as t:
                    return fn(t)
            except Retry:
                time.sleep(random.uniform(0, 0.004 * (2 ** min(i, 6))))
        raise Retry("gave up after %d attempts" % attempts)

    # ---- schema -------------------------------------------------------------
    def init_schema(self):
        if self.kind == "sqlite":
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            finally:
                conn.close()

        def create(tx):
            if self.kind == "postgres":
                tx.exec("SELECT pg_advisory_xact_lock(727101)")   # replicas start together
            for stmt in STATEMENTS:
                tx.exec(stmt)
        self.run(create)
