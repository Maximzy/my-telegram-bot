#!/usr/bin/env python3
"""Production regressions: VIP checkout UI, 64-bit IDs, BIGINT upgrade, amount SQL."""
from __future__ import annotations

import os
import re
import sqlite3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from db_compat import (  # noqa: E402
    PgConnectionWrapper,
    _adapt_sql,
    sql_amount_int,
    upgrade_telegram_id_columns_to_bigint,
)

MODERN_TG_ID = 8744758676
ID_COL_RE = re.compile(
    r"\b(user_id|referrer_id|referred_id|admin_id|chat_id|from_user_id|resolved_by)\s+INTEGER\b",
    re.IGNORECASE,
)


class FakePgCursor:
    def __init__(self, conn):
        self._conn = conn
        self._rows = []

    def execute(self, sql, params=()):
        self._conn.statements.append(sql)
        upper = sql.strip().upper()
        if "INFORMATION_SCHEMA.COLUMNS" in upper and "DATA_TYPE" in upper:
            self._rows = list(self._conn.integer_id_columns)
            return self
        if "ALTER TABLE" in upper and "TYPE BIGINT" in upper:
            match = re.search(
                r'ALTER TABLE\s+"?(\w+)"?\s+ALTER COLUMN\s+"?(\w+)"?\s+TYPE BIGINT',
                sql,
                re.IGNORECASE,
            )
            if match:
                pair = (match.group(1), match.group(2))
                self._conn.altered.append(pair)
                self._conn.integer_id_columns = [
                    item for item in self._conn.integer_id_columns if item != pair
                ]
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
    def __init__(self, integer_id_columns):
        self.integer_id_columns = list(integer_id_columns)
        self.altered = []
        self.statements = []
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return FakePgCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        return None


def _slice_between(source, start_marker, end_marker):
    start = source.index(start_marker)
    end = source.index(end_marker, start)
    return source[start:end]


class ProdRegressionTests(unittest.TestCase):
    def test_vip_checkout_opens_shop_pay_instead_of_blind_submit(self):
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        body = _slice_between(html, "async function buyVipPack(pack)", "let _channelGateUrl")
        self.assertNotIn("/api/submit-order", body)
        self.assertNotIn("VIP замовлення #", body)
        self.assertIn("shopPay", body)
        self.assertIn("loadPayCards", body)
        self.assertIn("player_nick", html)
        self.assertIn("String(uid)", body)
        self.assertIn("'VIP'", body)
        self.assertNotIn("gameId.value", body)
        self.assertNotIn("gameNick.value", body)
        self.assertIn("activateMiniTab('shop')", body)
        self.assertIn("showWithAnim(document.getElementById('shopPay'))", body)
        self.assertIn('onclick="backFromPay()"', html)
        self.assertIn("activateMiniTab('profile')", html)
        self.assertIn("vipCheckoutActive", html)
        submit = _slice_between(html, "async function submitOrder()", "async function verifyPaymentFromMiniApp()")
        self.assertIn("/api/submit-order", submit)
        self.assertIn("vipPay ? String(uid)", submit)
        self.assertIn("vipPay ? 'VIP'", submit)
        self.assertIn("id=\"payCardDisplay\"", html)
        self.assertIn("✅ Я оплатив", html)
        pay = (ROOT / "payment_service.py").read_text(encoding="utf-8")
        self.assertNotIn("buyVipPack", pay)
        self.assertNotIn("upgrade_telegram_id_columns_to_bigint", pay)

    def test_create_table_telegram_ids_are_not_bare_integer(self):
        for name in ("main.py", "growth_features.py", "shop_plus.py"):
            source = (ROOT / name).read_text(encoding="utf-8")
            self.assertIsNone(
                ID_COL_RE.search(source),
                f"{name} still declares a Telegram ID column as INTEGER",
            )
            self.assertIn("BIGINT", source)

    def test_sqlite_amount_aggregation_tolerates_empty_and_null(self):
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE orders (chat_id INTEGER, amount TEXT, status TEXT)")
            conn.executemany(
                "INSERT INTO orders (chat_id, amount, status) VALUES (?,?,?)",
                [
                    (MODERN_TG_ID, "40", "done"),
                    (MODERN_TG_ID, "", "done"),
                    (MODERN_TG_ID, None, "done"),
                    (MODERN_TG_ID, " 15 ", "done"),
                    (MODERN_TG_ID, "99", "pending"),
                ],
            )
            expr = sql_amount_int("amount")
            total = conn.execute(
                f"SELECT COALESCE(SUM({expr}), 0) FROM orders WHERE status='done'"
            ).fetchone()[0]
            self.assertEqual(int(total), 55)
            aliased = sql_amount_int("o.amount")
            total_alias = conn.execute(
                f"SELECT COALESCE(SUM({aliased}), 0) FROM orders o WHERE o.status='done'"
            ).fetchone()[0]
            self.assertEqual(int(total_alias), 55)
        finally:
            conn.close()

        for path in ("main.py", "shop_plus.py", "growth_features.py"):
            source = (ROOT / path).read_text(encoding="utf-8")
            self.assertNotIn("COALESCE(o.amount, 0)", source)
            self.assertNotIn("CAST(COALESCE(o.amount", source)
            self.assertNotIn("CAST(COALESCE(amount, 0)", source)
            self.assertNotIn("CAST(COALESCE(amount,0)", source)

    def test_postgres_adapter_rewrites_aliased_amount_coalesce(self):
        samples = [
            "SELECT COALESCE(SUM(CAST(COALESCE(o.amount, 0) AS INTEGER)), 0) FROM orders o",
            "SELECT CAST(COALESCE(amount, 0) AS INTEGER) FROM orders",
            "SELECT SUM(COALESCE(CAST(amount AS INTEGER),0)) FROM orders",
            "SELECT COALESCE(o.amount, 0) FROM orders o",
        ]
        for sql in samples:
            adapted = _adapt_sql(sql)
            self.assertIsNotNone(adapted, sql)
            self.assertNotRegex(adapted, r"COALESCE\(\s*(?:o\.)?amount\s*,\s*0\s*\)")
            self.assertIn("NULLIF", adapted.upper())
            self.assertIn("BIGINT", adapted.upper())

        portable = f"SELECT SUM({sql_amount_int('o.amount')}) FROM orders o"
        adapted_portable = _adapt_sql(portable)
        self.assertIn("NULLIF", adapted_portable.upper())
        self.assertNotIn("COALESCE(o.amount, 0)", adapted_portable)

    def test_bigint_upgrade_helper_converts_integer_telegram_columns(self):
        fake = FakePgConnection(
            [
                ("checkin_streaks", "user_id"),
                ("orders", "chat_id"),
                ("admins", "id"),
                ("referral_rewards", "referrer_id"),
            ]
        )
        wrapper = PgConnectionWrapper(fake)
        import db_compat

        original = db_compat.USE_POSTGRES
        try:
            db_compat.USE_POSTGRES = True
            first = upgrade_telegram_id_columns_to_bigint(wrapper)
            second = upgrade_telegram_id_columns_to_bigint(wrapper)
        finally:
            db_compat.USE_POSTGRES = original

        self.assertEqual(
            first,
            [
                ("checkin_streaks", "user_id"),
                ("orders", "chat_id"),
                ("admins", "id"),
                ("referral_rewards", "referrer_id"),
            ],
        )
        self.assertEqual(second, [])
        joined = "\n".join(fake.statements)
        self.assertIn('ALTER TABLE "checkin_streaks" ALTER COLUMN "user_id" TYPE BIGINT', joined)
        self.assertIn('ALTER TABLE "orders" ALTER COLUMN "chat_id" TYPE BIGINT', joined)
        self.assertIn('ALTER TABLE "admins" ALTER COLUMN "id" TYPE BIGINT', joined)
        self.assertGreaterEqual(fake.commits, 1)

        sqlite_conn = sqlite3.connect(":memory:")
        try:
            self.assertEqual(upgrade_telegram_id_columns_to_bigint(sqlite_conn), [])
        finally:
            sqlite_conn.close()

        helper_src = (ROOT / "db_compat.py").read_text(encoding="utf-8")
        self.assertIn("information_schema.columns", helper_src)
        self.assertIn("data_type = 'integer'", helper_src)
        main_src = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("upgrade_telegram_id_columns_to_bigint", main_src)


if __name__ == "__main__":
    unittest.main()
