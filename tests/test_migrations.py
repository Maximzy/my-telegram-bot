#!/usr/bin/env python3
"""Fresh-database migrations must work on SQLite and PostgreSQL."""
from __future__ import annotations

import os
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from db_compat import PgConnectionWrapper, _adapt_sql  # noqa: E402

BOT_TOKEN = "123456:TESTTOKENFORSECURITYTESTS"
REQUIRED_TABLES = (
    "orders",
    "settings",
    "reviews",
    "admins",
    "cart",
    "tickets",
    "user_points",
    "user_bonuses",
    "promo_codes",
    "referral_balances",
    "referral_earnings",
    "referral_withdrawals",
    "referral_withdraw_awaiting",
    "saved_player_ids",
    "order_gifts",
    "price_alerts",
    "known_users",
    "user_languages",
    "gift_certificates",
    "gift_balances",
    "gift_order_holds",
    "gift_redeem_attempts",
)
UNQUOTED_USER_RE = re.compile(r'(?<!")\buser\b(?!")', re.IGNORECASE)
CREATE_TABLE_RE = re.compile(
    r"CREATE TABLE IF NOT EXISTS\s+\"?(\w+)\"?\s*\((.*)\)\s*$",
    re.IGNORECASE | re.DOTALL,
)
ALTER_ADD_RE = re.compile(
    r"ALTER TABLE\s+\"?(\w+)\"?\s+ADD COLUMN\s+\"?(\w+)\"?",
    re.IGNORECASE,
)


def _import_main():
    os.environ["TELEGRAM_BOT_TOKEN"] = BOT_TOKEN
    os.environ["ADMIN_PASSWORD"] = os.environ.get("ADMIN_PASSWORD") or "unit-test-admin-password"
    os.environ["DISABLE_BOT"] = "1"
    os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="nezuko-migration-tests-"))
    os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
    os.chdir(ROOT)
    import main as main_mod

    return main_mod


def _split_sql_list(body: str) -> list[str]:
    parts = []
    current = []
    depth = 0
    for ch in body:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
            continue
        current.append(ch)
    tail = "".join(current).strip()
    if tail:
        parts.append(tail)
    return parts


def _columns_from_create(sql: str) -> tuple[str | None, list[str]]:
    match = CREATE_TABLE_RE.search(sql.strip())
    if not match:
        return None, []
    table = match.group(1)
    columns = []
    for part in _split_sql_list(match.group(2)):
        token = part.strip().split()[0].strip('"') if part.strip() else ""
        if token and token.upper() not in {"PRIMARY", "UNIQUE", "CONSTRAINT", "FOREIGN", "CHECK"}:
            columns.append(token)
    return table, columns


class RecordingSqlite:
    def __init__(self, path):
        self._conn = sqlite3.connect(path)
        self.statements = []

    def cursor(self):
        return RecordingSqliteCursor(self._conn.cursor(), self.statements)

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        return self._conn.rollback()

    def close(self):
        return self._conn.close()

    def execute(self, sql, params=()):
        self.statements.append(sql)
        return self._conn.execute(sql, params)


class RecordingSqliteCursor:
    def __init__(self, cursor, statements):
        self._cur = cursor
        self._statements = statements

    def execute(self, sql, params=()):
        self._statements.append(sql)
        return self._cur.execute(sql, params)

    def fetchall(self):
        return self._cur.fetchall()

    def fetchone(self):
        return self._cur.fetchone()


class FakePgCursor:
    def __init__(self, conn):
        self._conn = conn
        self._rows = []
        self.lastrowid = None

    def execute(self, sql, params=()):
        self._conn.raw_statements.append(sql)
        if self._conn.aborted:
            raise RuntimeError("InFailedSqlTransaction: current transaction is aborted")
        if self._conn.fail_substring and self._conn.fail_substring in sql:
            self._conn.aborted = True
            raise RuntimeError("simulated postgres DDL failure")

        upper = sql.strip().upper()
        if "INFORMATION_SCHEMA.COLUMNS" in upper and "COLUMN_NAME" in upper:
            table = params[0] if params else ""
            self._rows = [(col,) for col in self._conn.tables.get(table, [])]
            return self
        if "INFORMATION_SCHEMA.COLUMNS" in upper:
            table = params[0] if params else ""
            has_id = "id" in [c.lower() for c in self._conn.tables.get(table, [])]
            self._rows = [(1,)] if has_id else []
            return self
        if "INFORMATION_SCHEMA.TABLES" in upper:
            table = params[0] if params else ""
            self._rows = [(table in self._conn.tables,)]
            return self

        table, columns = _columns_from_create(sql)
        if table:
            self._conn.tables.setdefault(table, [])
            for col in columns:
                if col not in self._conn.tables[table]:
                    self._conn.tables[table].append(col)
            self._rows = []
            return self

        alter = ALTER_ADD_RE.search(sql)
        if alter:
            table, column = alter.group(1), alter.group(2)
            self._conn.tables.setdefault(table, [])
            if column not in self._conn.tables[table]:
                self._conn.tables[table].append(column)
            self._rows = []
            return self

        self._rows = []
        return self

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self):
        return None


class FakePgConnection:
    def __init__(self, fail_substring=None):
        self.tables = {}
        self.raw_statements = []
        self.commits = 0
        self.rollbacks = 0
        self.aborted = False
        self.fail_substring = fail_substring
        self.autocommit = False

    def cursor(self):
        return FakePgCursor(self)

    def commit(self):
        if self.aborted:
            raise RuntimeError("InFailedSqlTransaction: current transaction is aborted")
        self.commits += 1

    def rollback(self):
        self.aborted = False
        self.rollbacks += 1

    def close(self):
        return None


class MigrationTests(unittest.TestCase):
    main = None

    @classmethod
    def setUpClass(cls):
        cls.main = _import_main()

    def test_run_migrations_creates_core_tables_on_sqlite(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        conn = sqlite3.connect(path)
        try:
            self.main.run_migrations(conn)
            self.main.run_migrations(conn)
            cur = conn.cursor()
            cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = {row[0] for row in cur.fetchall()}
            for name in REQUIRED_TABLES:
                self.assertIn(name, tables)
            cur.execute("PRAGMA table_info(orders)")
            order_cols = {row[1] for row in cur.fetchall()}
            for col in (
                "created_at",
                "amount",
                "notified_admin",
                "payment_bank",
                "monobank_tx_id",
                "fazercards_order_id",
                "fazercards_status",
                "payment_verified",
                "auto_delivered",
            ):
                self.assertIn(col, order_cols)
        finally:
            conn.close()
            os.remove(path)

    def test_run_migrations_sql_adapts_cleanly_for_postgres(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        recorder = RecordingSqlite(path)
        original = self.main.USE_POSTGRES
        try:
            self.main.USE_POSTGRES = True
            self.main.run_migrations(recorder)
        finally:
            self.main.USE_POSTGRES = original
            recorder.close()
            os.remove(path)

        ddl = [
            sql
            for sql in recorder.statements
            if sql.strip().upper().startswith(("CREATE ", "ALTER ", "DROP "))
        ]
        self.assertTrue(ddl, "run_migrations() emitted no DDL")
        source = Path(self.main.__file__).read_text(encoding="utf-8")
        start = source.index("def run_migrations(")
        end = source.index("\nrun_migrations(conn)", start)
        self.assertNotIn("PRAGMA", source[start:end])
        for sql in ddl:
            self.assertFalse(sql.strip().upper().startswith("PRAGMA"), sql)
            adapted = _adapt_sql(sql)
            self.assertIsNotNone(adapted, sql)
            self.assertNotIn("PRAGMA", adapted.upper())
            self.assertNotIn("AUTOINCREMENT", adapted.upper())
            self.assertIsNone(
                UNQUOTED_USER_RE.search(adapted),
                f"unquoted user column in adapted SQL: {adapted}",
            )
            self.assertNotRegex(adapted, r"\bINTEGER PRIMARY KEY AUTOINCREMENT\b")

        adapted_blob = "\n".join(_adapt_sql(sql) for sql in ddl)
        self.assertIn("SERIAL PRIMARY KEY", adapted_blob)
        self.assertIn("chat_id BIGINT", adapted_blob)
        self.assertIn("admins (id BIGINT PRIMARY KEY)", adapted_blob)
        self.assertIn("referral_balances (user_id BIGINT PRIMARY KEY,", adapted_blob)
        self.assertIn("referred_id BIGINT", adapted_blob)
        self.assertIn("referrer_id BIGINT", adapted_blob)
        self.assertIn("saved_player_ids", adapted_blob)
        self.assertIn("price_alerts", adapted_blob)
        self.assertRegex(adapted_blob, r"saved_player_ids \(id SERIAL PRIMARY KEY, user_id BIGINT")
        self.assertRegex(adapted_blob, r"price_alerts \(id SERIAL PRIMARY KEY, user_id BIGINT")
        self.assertIn('"user"', adapted_blob)

    def test_run_migrations_on_mock_postgres_creates_core_tables(self):
        fake = FakePgConnection()
        wrapper = PgConnectionWrapper(fake)
        original_main = self.main.USE_POSTGRES
        import db_compat

        original_compat = db_compat.USE_POSTGRES
        try:
            self.main.USE_POSTGRES = True
            db_compat.USE_POSTGRES = True
            self.main.run_migrations(wrapper)
            self.main.run_migrations(wrapper)
        finally:
            self.main.USE_POSTGRES = original_main
            db_compat.USE_POSTGRES = original_compat

        for name in REQUIRED_TABLES:
            self.assertIn(name, fake.tables, f"missing table {name}")
        self.assertGreater(fake.commits, 0)
        self.assertFalse(fake.aborted)
        for sql in fake.raw_statements:
            self.assertFalse(sql.strip().upper().startswith("PRAGMA"), sql)
            self.assertNotIn("AUTOINCREMENT", sql.upper())
            if "CREATE TABLE" in sql.upper() and re.search(r"\borders\b", sql, re.I):
                self.assertIn('"user"', sql)

    def test_optional_migration_failure_rolls_back_and_continues(self):
        fake = FakePgConnection(fail_substring="idx_orders_id")
        wrapper = PgConnectionWrapper(fake)
        original_main = self.main.USE_POSTGRES
        import db_compat

        original_compat = db_compat.USE_POSTGRES
        try:
            self.main.USE_POSTGRES = True
            db_compat.USE_POSTGRES = True
            self.main.run_migrations(wrapper)
        finally:
            self.main.USE_POSTGRES = original_main
            db_compat.USE_POSTGRES = original_compat

        self.assertGreater(fake.rollbacks, 0)
        self.assertFalse(fake.aborted)
        self.assertIn("settings", fake.tables)
        self.assertIn("orders", fake.tables)
        self.assertIn("referral_balances", fake.tables)
        wrapper.commit()

    def test_growth_schema_sql_adapts_cleanly_for_postgres(self):
        source = Path(self.growth_source()).read_text(encoding="utf-8")
        self.assertIn("def init_growth_tables(", source)
        self.assertIn("referral_balances", source)
        self.assertIn("BIGINT", source)
        statements = [
            "CREATE TABLE IF NOT EXISTS referral_balances (user_id BIGINT PRIMARY KEY, balance_uah REAL DEFAULT 0, total_earned_uah REAL DEFAULT 0, total_withdrawn_uah REAL DEFAULT 0, updated_at TEXT)",
            "CREATE TABLE IF NOT EXISTS referral_earnings (order_id TEXT PRIMARY KEY, referred_id BIGINT, referrer_id BIGINT, order_amount REAL DEFAULT 0, margin_uah REAL DEFAULT 0, reward_uah REAL DEFAULT 0, owner_net_uah REAL DEFAULT 0, created_at TEXT)",
            "CREATE TABLE IF NOT EXISTS referral_withdrawals (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id BIGINT, amount_uah REAL, card_number TEXT, status TEXT DEFAULT 'pending', created_at TEXT, processed_at TEXT, admin_id BIGINT)",
        ]
        for sql in statements:
            adapted = _adapt_sql(sql)
            self.assertIsNotNone(adapted, sql)
            self.assertNotIn("AUTOINCREMENT", adapted.upper())
            self.assertIn("BIGINT", adapted)

    def growth_source(self):
        return ROOT / "growth_features.py"


if __name__ == "__main__":
    unittest.main()
