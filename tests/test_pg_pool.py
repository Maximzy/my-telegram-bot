#!/usr/bin/env python3
"""PostgreSQL pool exhaustion, closed-connection recovery, and concurrency."""
from __future__ import annotations

import os
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import db_compat  # noqa: E402


class FakeCursor:
    def __init__(self, conn):
        self._conn = conn
        self._rows = []

    def execute(self, sql, params=()):
        if self._conn.closed:
            raise db_compat_interface_error("connection already closed")
        self._conn.statements.append(str(sql))
        if self._conn.fail_ping and "SELECT 1" in str(sql).upper():
            raise db_compat_interface_error("connection already closed")
        self._rows = [(1,)]
        return self

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def close(self):
        return None


def db_compat_interface_error(message):
    try:
        import psycopg2
        return psycopg2.InterfaceError(message)
    except Exception:
        return RuntimeError(message)


class FakeRaw:
    def __init__(self, closed=0, fail_ping=False):
        self.closed = closed
        self.fail_ping = fail_ping
        self.autocommit = False
        self.statements = []
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        if self.closed:
            raise db_compat_interface_error("connection already closed")
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = 1


class FakePool:
    def __init__(self, connections, maxconn=None):
        self._lock = threading.Lock()
        self._idle = list(connections)
        self._out = []
        self.maxconn = maxconn if maxconn is not None else len(connections)
        self.created = list(connections)
        self.closed = []

    def getconn(self):
        with self._lock:
            if self._idle:
                raw = self._idle.pop(0)
                self._out.append(raw)
                return raw
            if len(self.created) < self.maxconn:
                raw = FakeRaw()
                self.created.append(raw)
                self._out.append(raw)
                return raw
            raise Exception("connection pool exhausted")

    def putconn(self, conn, close=False):
        with self._lock:
            if conn in self._out:
                self._out.remove(conn)
            if close:
                try:
                    conn.close()
                except Exception:
                    pass
                self.closed.append(conn)
                if conn in self.created:
                    self.created.remove(conn)
                return
            self._idle.append(conn)

    @property
    def checked_out(self):
        with self._lock:
            return len(self._out)


class PgPoolTests(unittest.TestCase):
    def setUp(self):
        self._orig = {
            "USE_POSTGRES": db_compat.USE_POSTGRES,
            "_PG_POOL": db_compat._PG_POOL,
            "_PG_POOL_FAILED": db_compat._PG_POOL_FAILED,
            "PG_POOL_MAXCONN": db_compat.PG_POOL_MAXCONN,
            "PG_POOL_BORROW_TIMEOUT_SEC": db_compat.PG_POOL_BORROW_TIMEOUT_SEC,
            "PG_POOL_PING_IDLE_SEC": db_compat.PG_POOL_PING_IDLE_SEC,
        }
        db_compat.USE_POSTGRES = True
        db_compat._PG_POOL_FAILED = False
        db_compat._PG_CONN_LAST_USED.clear()
        db_compat.PG_POOL_MAXCONN = 4
        db_compat.PG_POOL_BORROW_TIMEOUT_SEC = 1.0
        db_compat.PG_POOL_PING_IDLE_SEC = 20.0

    def tearDown(self):
        db_compat.USE_POSTGRES = self._orig["USE_POSTGRES"]
        db_compat._PG_POOL = self._orig["_PG_POOL"]
        db_compat._PG_POOL_FAILED = self._orig["_PG_POOL_FAILED"]
        db_compat.PG_POOL_MAXCONN = self._orig["PG_POOL_MAXCONN"]
        db_compat.PG_POOL_BORROW_TIMEOUT_SEC = self._orig["PG_POOL_BORROW_TIMEOUT_SEC"]
        db_compat.PG_POOL_PING_IDLE_SEC = self._orig["PG_POOL_PING_IDLE_SEC"]
        db_compat._PG_CONN_LAST_USED.clear()

    def _install_pool(self, pool):
        db_compat._PG_POOL = pool
        for raw in list(pool.created):
            db_compat._mark_pg_conn_used(raw)
        return pool

    def test_borrow_waits_for_returned_connection_instead_of_failing_immediately(self):
        raw = FakeRaw()
        pool = self._install_pool(FakePool([raw], maxconn=1))
        first, borrowed = db_compat.borrow_pg_connection(timeout=0.5)
        self.assertTrue(borrowed)
        self.assertIsNotNone(first)

        result = {}

        def waiter():
            wrapper, ok = db_compat.borrow_pg_connection(timeout=1.0)
            result["wrapper"] = wrapper
            result["ok"] = ok
            if ok:
                db_compat.return_pg_connection(wrapper)

        thread = threading.Thread(target=waiter)
        thread.start()
        time.sleep(0.15)
        self.assertTrue(thread.is_alive())
        db_compat.return_pg_connection(first)
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertTrue(result.get("ok"))
        self.assertIsNotNone(result.get("wrapper"))
        self.assertEqual(pool.checked_out, 0)

    def test_borrow_timeout_returns_none_when_pool_stays_exhausted(self):
        raw = FakeRaw()
        self._install_pool(FakePool([raw], maxconn=1))
        held, borrowed = db_compat.borrow_pg_connection(timeout=0.2)
        self.assertTrue(borrowed)
        started = time.monotonic()
        wrapper, ok = db_compat.borrow_pg_connection(timeout=0.25)
        elapsed = time.monotonic() - started
        self.assertIsNone(wrapper)
        self.assertFalse(ok)
        self.assertGreaterEqual(elapsed, 0.2)
        db_compat.return_pg_connection(held)

    def test_closed_connection_is_discarded_and_replaced(self):
        closed = FakeRaw(closed=1)
        healthy = FakeRaw()
        pool = self._install_pool(FakePool([closed, healthy], maxconn=2))
        wrapper, borrowed = db_compat.borrow_pg_connection(timeout=0.5)
        self.assertTrue(borrowed)
        self.assertIs(wrapper._conn, healthy)
        self.assertIn(closed, pool.closed)
        db_compat.return_pg_connection(wrapper)
        self.assertEqual(pool.checked_out, 0)

    def test_stale_idle_connection_fails_ping_and_is_replaced(self):
        stale = FakeRaw(fail_ping=True)
        healthy = FakeRaw()
        pool = FakePool([stale, healthy], maxconn=2)
        db_compat._PG_POOL = pool
        wrapper, borrowed = db_compat.borrow_pg_connection(timeout=0.5)
        self.assertTrue(borrowed)
        self.assertIs(wrapper._conn, healthy)
        self.assertTrue(stale.closed)
        db_compat.return_pg_connection(wrapper)

    def test_concurrent_borrows_wait_and_do_not_leak(self):
        pool = self._install_pool(FakePool([FakeRaw(), FakeRaw()], maxconn=2))
        errors = []
        successes = []

        def worker():
            try:
                wrapper, borrowed = db_compat.borrow_pg_connection(timeout=2.0)
                if not borrowed or wrapper is None:
                    errors.append("borrow failed")
                    return
                time.sleep(0.05)
                db_compat.return_pg_connection(wrapper)
                successes.append(1)
            except Exception as exc:
                errors.append(str(exc))

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=3.0)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(successes), 8)
        self.assertEqual(pool.checked_out, 0)
        self.assertEqual(len(pool._idle), 2)

    def test_revive_pg_wrapper_reconnects_closed_handle_in_place(self):
        closed = FakeRaw(closed=1)
        wrapper = db_compat.PgConnectionWrapper(closed)
        replacement = FakeRaw()
        orig_connect = db_compat.connect_postgres
        db_compat.connect_postgres = lambda: replacement
        try:
            revived = db_compat.revive_pg_wrapper(wrapper, ping=True)
        finally:
            db_compat.connect_postgres = orig_connect
        self.assertIs(revived, wrapper)
        self.assertIs(wrapper._conn, replacement)
        self.assertFalse(replacement.closed)


class PgRunRecoveryTests(unittest.TestCase):
    main = None

    @classmethod
    def setUpClass(cls):
        os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TESTTOKENFORSECURITYTESTS"
        os.environ["ADMIN_PASSWORD"] = "unit-test-admin-password"
        os.environ["DISABLE_BOT"] = "1"
        os.environ.setdefault("DATA_DIR", "/tmp/nezuko-pg-pool-tests")
        os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
        os.chdir(ROOT)
        import main as main_mod

        cls.main = main_mod

    def test_pg_run_retries_after_pooled_disconnect(self):
        live = FakeRaw()
        dead = FakeRaw()
        wrappers = [
            db_compat.PgConnectionWrapper(dead),
            db_compat.PgConnectionWrapper(live),
        ]
        returned = []

        def fake_borrow():
            wrapper = wrappers.pop(0)
            wrapper._conn.autocommit = False
            return wrapper, True

        def fake_return(conn, close=False):
            returned.append((conn._conn, close))

        orig_borrow = self.main.borrow_pg_connection
        orig_return = self.main.return_pg_connection
        self.main.borrow_pg_connection = fake_borrow
        self.main.return_pg_connection = fake_return

        orig_execute = FakeCursor.execute

        def flaky_execute(self, sql, params=()):
            if self._conn is dead and "SELECT 1" not in str(sql).upper():
                raise db_compat_interface_error("connection already closed")
            return orig_execute(self, sql, params)

        FakeCursor.execute = flaky_execute
        try:
            rows = self.main._pg_run("query", "SELECT bonus_type FROM user_bonuses", ())
        finally:
            FakeCursor.execute = orig_execute
            self.main.borrow_pg_connection = orig_borrow
            self.main.return_pg_connection = orig_return

        self.assertEqual(rows, [(1,)])
        self.assertTrue(any(close for _raw, close in returned))
        self.assertTrue(any(raw is live and not close for raw, close in returned))

    def test_pg_run_fallback_revives_closed_shared_connection(self):
        closed = FakeRaw(closed=1)
        live = FakeRaw()
        wrapper = db_compat.PgConnectionWrapper(closed)

        orig_conn = self.main.conn
        orig_db_type = self.main.DB_TYPE
        orig_borrow = self.main.borrow_pg_connection
        orig_revive = self.main.revive_pg_wrapper

        def fake_borrow():
            return None, False

        def fake_revive(target, ping=True):
            target._conn = live
            live.closed = 0
            return target

        self.main.conn = wrapper
        self.main.DB_TYPE = "postgres"
        self.main.borrow_pg_connection = fake_borrow
        self.main.revive_pg_wrapper = fake_revive
        try:
            rows = self.main._pg_run("query", "SELECT bonus_type FROM user_bonuses", ())
            self.assertEqual(rows, [(1,)])
            row = self.main._pg_run("one", "SELECT 1", ())
            self.assertEqual(row, (1,))
        finally:
            self.main.conn = orig_conn
            self.main.DB_TYPE = orig_db_type
            self.main.borrow_pg_connection = orig_borrow
            self.main.revive_pg_wrapper = orig_revive

    def test_shared_fallback_without_revive_would_see_closed_connection(self):
        closed = FakeRaw(closed=1)
        wrapper = db_compat.PgConnectionWrapper(closed)
        orig_conn = self.main.conn
        orig_db_type = self.main.DB_TYPE
        orig_revive = self.main.revive_pg_wrapper
        self.main.conn = wrapper
        self.main.DB_TYPE = "postgres"
        self.main.revive_pg_wrapper = lambda target, ping=True: target
        try:
            with self.assertRaises(Exception) as ctx:
                self.main._sqlite_db_query("SELECT 1", ())
            self.assertIn("connection already closed", str(ctx.exception).lower())
        finally:
            self.main.conn = orig_conn
            self.main.DB_TYPE = orig_db_type
            self.main.revive_pg_wrapper = orig_revive


if __name__ == "__main__":
    unittest.main()
