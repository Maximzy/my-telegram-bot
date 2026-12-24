#!/usr/bin/env python3
"""Admin API bulk queries, aggregated stats, and non-blocking price-drop dispatch."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

BOT_TOKEN = "123456:TESTTOKENFORSECURITYTESTS"
ADMIN_PASSWORD = "unit-test-admin-password"
PACK = "60 UC - 40 грн"
STATS_USER = 880401
TICKET_USER = 880402
REFERRER = 880403
REFERRED = 880404


def _http_json(url, method="GET", body=None, headers=None, timeout=8):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            payload = json.loads(raw) if raw else {}
            return resp.status, payload
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            payload = json.loads(raw) if raw else {}
        except Exception:
            payload = {"raw": raw}
        return exc.code, payload


class _QueryCounter:
    def __init__(self, main_mod, growth_mod):
        self.main = main_mod
        self.growth = growth_mod
        self.sql = []
        self._orig_query = main_mod.db_query
        self._orig_one = main_mod.db_query_one
        self._orig_exec = main_mod.db_exec

    def _wrap(self, orig):
        def inner(sql, params=()):
            self.sql.append(str(sql))
            return orig(sql, params)
        return inner

    def __enter__(self):
        self.main.db_query = self._wrap(self._orig_query)
        self.main.db_query_one = self._wrap(self._orig_one)
        self.main.db_exec = self._wrap(self._orig_exec)
        self.growth.configure(
            db_query=self.main.db_query,
            db_query_one=self.main.db_query_one,
            db_exec=self.main.db_exec,
        )
        return self

    def __exit__(self, exc_type, exc, tb):
        self.main.db_query = self._orig_query
        self.main.db_query_one = self._orig_one
        self.main.db_exec = self._orig_exec
        self.growth.configure(
            db_query=self._orig_query,
            db_query_one=self._orig_one,
            db_exec=self._orig_exec,
        )
        return False


class AdminApiPerfTests(unittest.TestCase):
    server = None
    thread = None
    base = None
    main = None
    growth = None
    token = None

    @classmethod
    def setUpClass(cls):
        os.environ["TELEGRAM_BOT_TOKEN"] = BOT_TOKEN
        os.environ["ADMIN_PASSWORD"] = ADMIN_PASSWORD
        os.environ["DISABLE_BOT"] = "1"
        os.environ.setdefault("DATA_DIR", "/tmp/nezuko-admin-api-perf-tests")
        os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
        os.chdir(ROOT)
        import main as main_mod
        import growth_features as growth_mod

        cls.main = main_mod
        cls.growth = growth_mod
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), main_mod.PolicyHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        host, port = cls.server.server_address
        cls.base = f"http://{host}:{port}"
        status, payload = _http_json(
            f"{cls.base}/api/admin/auth",
            method="POST",
            body={"password": ADMIN_PASSWORD},
        )
        if status != 200 or not payload.get("token"):
            raise RuntimeError(f"admin auth failed: {status} {payload}")
        cls.token = payload["token"]

    @classmethod
    def tearDownClass(cls):
        if cls.server:
            cls.server.shutdown()
            cls.server.server_close()

    def setUp(self):
        self.main.invalidate_settings_cache()
        self.main.invalidate_prices_cache()
        self.main.invalidate_all_read_caches()

    def _admin(self, path, method="GET", body=None):
        return _http_json(
            f"{self.base}{path}",
            method=method,
            body=body,
            headers={"X-Admin-Token": self.token},
        )

    def test_admin_prices_uses_bulk_queries_and_keeps_price_fields(self):
        self.growth.save_auto_pricing_config({
            "enabled": True,
            "use_manual_rate": True,
            "manual_rate": 42,
            "round_step": 5,
            "packs": [{"pack": PACK, "usd_cost": 1.0, "markup_pct": 20, "markup_uah": 0, "region": "UA"}],
        })
        self.main.db_exec("DELETE FROM price_overrides WHERE pack_name=?", (PACK,))
        self.main.invalidate_prices_cache()
        status, payload = self._admin(
            "/api/admin/update-price",
            method="POST",
            body={"pack_name": PACK, "price": 41},
        )
        self.assertEqual(status, 200, payload)

        with _QueryCounter(self.main, self.growth) as counter:
            status, payload = self._admin("/api/admin/prices")
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        self.assertTrue(payload.get("auto_pricing_enabled"))
        row = (payload.get("prices") or {}).get(PACK) or {}
        self.assertEqual(row.get("current"), 41)
        self.assertEqual(row.get("base"), self.main.ALL_PACKS[PACK])
        self.assertTrue(row.get("has_manual_override"))
        self.assertEqual(row.get("source"), "manual")
        self.assertEqual(row.get("auto_price"), 55)
        other = "120 UC - 78 грн"
        other_row = payload["prices"][other]
        self.assertIn(other_row.get("source"), ("auto", "base"))
        self.assertEqual(other_row.get("current"), self.main.get_pack_price(other))

        per_pack_overrides = [
            sql for sql in counter.sql
            if "price_overrides" in sql.lower() and "pack_name=?" in sql.lower().replace(" ", "")
        ]
        per_pack_costs = [
            sql for sql in counter.sql
            if "pack_usd_costs" in sql.lower() and "pack_name=?" in sql.lower().replace(" ", "")
        ]
        self.assertEqual(per_pack_overrides, [])
        self.assertEqual(per_pack_costs, [])
        self.assertEqual(len([sql for sql in counter.sql if "from price_overrides" in sql.lower()]), 1)
        self.assertLessEqual(len([sql for sql in counter.sql if "from pack_usd_costs" in sql.lower()]), 1)
        self.assertLess(len(counter.sql), 12, counter.sql)

        self._admin("/api/admin/reset-price", method="POST", body={"pack_name": PACK})
        self.growth.save_auto_pricing_config({"enabled": False})

    def test_admin_stats_aggregates_orders_in_one_query(self):
        today = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        for order_id in ("ADMSTAT1", "ADMSTAT2", "ADMSTAT3", "ADMSTAT4"):
            self.main.db_exec("DELETE FROM orders WHERE id=?", (order_id,))
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, completed_at, amount) VALUES (?,?,?,?,?,?,?,?,?)",
            ("ADMSTAT1", "buyer", PACK, "done", STATS_USER, "1", today, today, "40"),
        )
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, completed_at, amount) VALUES (?,?,?,?,?,?,?,?,?)",
            ("ADMSTAT2", "buyer", PACK, "done", STATS_USER, "1", yesterday, yesterday, "100"),
        )
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("ADMSTAT3", "buyer", PACK, "canceled", STATS_USER, "1", today, "40"),
        )
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("ADMSTAT4", "buyer", PACK, "pending", STATS_USER, "1", today, "40"),
        )
        self.main.db_exec(
            "INSERT OR IGNORE INTO user_profile (user_id, first_seen, last_seen, consecutive_days, last_login_date) VALUES (?,?,?,?,?)",
            (STATS_USER, "2026-01-01", "2026-12-24", 1, "2026-12-24"),
        )
        self.main.db_exec("DELETE FROM tickets WHERE user_id=?", (TICKET_USER,))
        self.main.db_exec(
            "INSERT INTO tickets (user_id, username, category, message, status, created_at) VALUES (?,?,?,?,?,?)",
            (TICKET_USER, "ticketuser", "other", "help", "open", today),
        )

        expected = self.main.get_admin_stats_payload()
        with _QueryCounter(self.main, self.growth) as counter:
            status, payload = self._admin("/api/admin/stats")
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        for key in ("done", "canceled", "pending", "total_sum", "today_sum", "users", "open_tickets"):
            self.assertEqual(payload.get(key), expected.get(key), key)
        self.assertGreaterEqual(payload["done"], 2)
        self.assertGreaterEqual(payload["canceled"], 1)
        self.assertGreaterEqual(payload["pending"], 1)
        self.assertGreaterEqual(payload["total_sum"], 140)
        self.assertGreaterEqual(payload["today_sum"], 40)
        self.assertGreaterEqual(payload["open_tickets"], 1)

        order_queries = [sql for sql in counter.sql if "from orders" in sql.lower()]
        self.assertEqual(len(order_queries), 1, counter.sql)
        self.assertIn("sum(case when", order_queries[0].lower())
        self.assertFalse(any("select count(*) from orders where status=" in sql.lower() for sql in counter.sql))
        self.assertLessEqual(len(counter.sql), 4, counter.sql)

        for order_id in ("ADMSTAT1", "ADMSTAT2", "ADMSTAT3", "ADMSTAT4"):
            self.main.db_exec("DELETE FROM orders WHERE id=?", (order_id,))
        self.main.db_exec("DELETE FROM tickets WHERE user_id=?", (TICKET_USER,))

    def test_auto_pricing_get_and_referral_summary_avoid_n_plus_one(self):
        with _QueryCounter(self.main, self.growth) as counter:
            status, payload = self._admin("/api/admin/auto-pricing")
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        per_pack_costs = [
            sql for sql in counter.sql
            if "pack_usd_costs" in sql.lower() and "pack_name=?" in sql.lower().replace(" ", "")
        ]
        self.assertEqual(per_pack_costs, [])

        self.main.db_exec(
            "INSERT OR IGNORE INTO referrals (referrer_id, referred_id, created_at) VALUES (?,?,?)",
            (REFERRER, REFERRED, "2026-12-24 10:00:00"),
        )
        self.main.db_exec(
            "INSERT OR REPLACE INTO referral_balances (user_id, balance_uah, total_earned_uah, total_withdrawn_uah, updated_at) VALUES (?,?,?,?,?)",
            (REFERRER, 80, 80, 0, "2026-12-24 12:00:00"),
        )
        with _QueryCounter(self.main, self.growth) as counter:
            status, summary = self._admin("/api/admin/referral-summary")
        self.assertEqual(status, 200, summary)
        self.assertTrue(summary.get("ok"), summary)
        per_user = [
            sql for sql in counter.sql
            if "user_id=?" in sql.lower().replace(" ", "")
            or "referrer_id=?" in sql.lower().replace(" ", "")
            or "chat_id=?" in sql.lower().replace(" ", "")
        ]
        self.assertEqual(per_user, [], counter.sql)
        self.assertLess(len(counter.sql), 16, counter.sql)

        self.main.db_exec("DELETE FROM referrals WHERE referrer_id=?", (REFERRER,))
        self.main.db_exec("DELETE FROM referral_balances WHERE user_id=?", (REFERRER,))

    def test_price_drop_helpers_stay_sync_for_direct_calls_and_can_dispatch_async(self):
        source = Path(self.main.__file__).read_text(encoding="utf-8")
        self.assertIn("def trigger_price_drop_check_async()", source)
        self.assertIn("def check_and_notify_price_drops(", Path(self.growth.__file__).read_text(encoding="utf-8"))
        self.assertGreaterEqual(source.count("notify_price_drops_now()"), 4)

        started = threading.Event()
        finished = threading.Event()
        orig_check = self.growth.check_and_notify_price_drops
        orig_block = self.main._price_drop_checks_block_http

        def slow_check(*args, **kwargs):
            started.set()
            time.sleep(0.35)
            finished.set()
            return {"ok": True, "notified": 0, "skipped": 0}

        self.growth.check_and_notify_price_drops = slow_check
        try:
            t0 = time.time()
            result = orig_check({PACK: 10})
            self.assertLess(time.time() - t0, 0.2)
            self.assertTrue(result.get("ok"), result)

            self.main._price_drop_checks_block_http = lambda: False
            started.clear()
            finished.clear()
            t1 = time.time()
            status, payload = self._admin(
                "/api/admin/update-price",
                method="POST",
                body={"pack_name": PACK, "price": 39},
            )
            elapsed = time.time() - t1
            self.assertEqual(status, 200, payload)
            self.assertLess(elapsed, 0.25, elapsed)
            self.assertTrue(started.wait(1.0))
            self.assertTrue(finished.wait(1.0))
        finally:
            self.growth.check_and_notify_price_drops = orig_check
            self.main._price_drop_checks_block_http = orig_block
            self._admin("/api/admin/reset-price", method="POST", body={"pack_name": PACK})

        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        self.assertIn("Promise.all([loadAPrices(), loadAutoPricing()])", html)
        self.assertIn("Promise.all([", html)
        self.assertIn("loadReferralAdminSummary()", html)
        self.assertIn("renderAutoPricing(r)", html)

    def test_calculate_all_pack_prices_matches_single_pack_helper(self):
        self.growth.save_auto_pricing_config({
            "enabled": True,
            "use_manual_rate": True,
            "manual_rate": 42,
            "round_step": 5,
            "packs": [{"pack": PACK, "usd_cost": 1.0, "markup_pct": 20, "markup_uah": 0, "region": "UA"}],
        })
        bulk = self.growth.calculate_all_pack_prices(rate=42)
        single = self.growth.calculate_pack_price(PACK, rate=42)
        self.assertIsNotNone(single)
        self.assertEqual(bulk[PACK]["price"], single["price"])
        self.growth.save_auto_pricing_config({"enabled": False})


if __name__ == "__main__":
    unittest.main()
