#!/usr/bin/env python3
"""Latency caches, bulk queries, and free-wheel notification timing."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from auth_security import build_telegram_init_data  # noqa: E402

BOT_TOKEN = "123456:TESTTOKENFORSECURITYTESTS"
ADMIN_PASSWORD = "unit-test-admin-password"
ACH_USER = 880201
WHEEL_USER = 880202
PRICE_USER = 880203
OWNER_ID = 1440236609


def _signed_init_data(user_id: int) -> str:
    user = json.dumps({"id": user_id, "first_name": "Test", "username": "latency"}, separators=(",", ":"))
    fields = {
        "auth_date": str(int(time.time())),
        "query_id": "AAElatency",
        "user": user,
    }
    return build_telegram_init_data(fields, BOT_TOKEN)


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

    def matching(self, needle):
        needle = needle.lower()
        return [sql for sql in self.sql if needle in sql.lower()]


class ApiLatencyTests(unittest.TestCase):
    server = None
    thread = None
    base = None
    main = None
    growth = None
    sent = None

    @classmethod
    def setUpClass(cls):
        os.environ["TELEGRAM_BOT_TOKEN"] = BOT_TOKEN
        os.environ["ADMIN_PASSWORD"] = ADMIN_PASSWORD
        os.environ["DISABLE_BOT"] = "1"
        os.environ.setdefault("DATA_DIR", "/tmp/nezuko-api-latency-tests")
        os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
        os.chdir(ROOT)
        import main as main_mod
        import growth_features as growth_mod

        cls.main = main_mod
        cls.growth = growth_mod
        cls.sent = []

        def fake_send(chat_id, text, parse_mode=None):
            cls.sent.append({"chat_id": chat_id, "text": text})

        main_mod._send_tg_message = fake_send
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), main_mod.PolicyHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        host, port = cls.server.server_address
        cls.base = f"http://{host}:{port}"

    @classmethod
    def tearDownClass(cls):
        if cls.server:
            cls.server.shutdown()
            cls.server.server_close()

    def setUp(self):
        self.sent.clear()
        self.main.invalidate_settings_cache()
        self.main.invalidate_prices_cache()
        self.main.invalidate_all_read_caches()
        self.main._sse_snapshot["mood"] = None
        self.main._sse_snapshot["at"] = 0.0
        self.main._reviews_id_col_cache = None

    def _user(self, path, user_id, method="GET", body=None):
        return _http_json(
            f"{self.base}{path}",
            method=method,
            body=body,
            headers={"X-Telegram-Init-Data": _signed_init_data(user_id)},
        )

    def test_settings_cache_hit_and_set_setting_invalidation(self):
        self.main.set_setting("latency_cache_probe", "one")
        self.main.invalidate_settings_cache()
        with _QueryCounter(self.main, self.growth) as counter:
            self.assertEqual(self.main.get_setting("latency_cache_probe"), "one")
            first = len(counter.matching("from settings"))
            self.assertEqual(self.main.get_setting("latency_cache_probe"), "one")
            self.assertEqual(self.main.get_setting("points_per_uah", "10"), self.main.get_setting("points_per_uah", "10"))
            second = len(counter.matching("from settings"))
        self.assertGreaterEqual(first, 1)
        self.assertEqual(second, first)

        self.main.set_setting("latency_cache_probe", "two")
        self.assertEqual(self.main.get_setting("latency_cache_probe"), "two")

        with _QueryCounter(self.main, self.growth) as counter:
            settings = self.growth.growth_public_settings()
            settings_queries = counter.matching("from settings")
        self.assertIn("cart_upsell_threshold", settings)
        self.assertLessEqual(len(settings_queries), 1)

    def test_prices_bulk_queries_and_cache_invalidation(self):
        pack = "60 UC - 40 грн"
        self.main.db_exec("DELETE FROM price_overrides WHERE pack_name=?", (pack,))
        self.main.invalidate_prices_cache()
        self.growth.save_auto_pricing_config({"enabled": False})
        self.main.invalidate_prices_cache()

        with _QueryCounter(self.main, self.growth) as counter:
            status, payload = _http_json(f"{self.base}/api/prices")
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"))
        self.assertIn(pack, payload.get("prices") or {})
        per_pack = [
            sql for sql in counter.sql
            if "price_overrides" in sql.lower() and "pack_name=?" in sql.lower().replace(" ", "")
        ]
        self.assertEqual(per_pack, [])
        self.assertLess(len(counter.sql), 12, counter.sql)
        self.assertTrue(any("from price_overrides" in sql.lower() and "where" not in sql.lower() for sql in counter.sql) or
                        any("select pack_name, price from price_overrides" in sql.lower() for sql in counter.sql))

        with _QueryCounter(self.main, self.growth) as cached_counter:
            status, cached = _http_json(f"{self.base}/api/prices")
        self.assertEqual(status, 200, cached)
        self.assertEqual(cached["prices"][pack], payload["prices"][pack])
        self.assertEqual(cached_counter.sql, [])

        self.main.db_exec(
            "INSERT OR REPLACE INTO price_overrides (pack_name, price, updated_at) VALUES (?,?,?)",
            (pack, 77, "2026-12-24 12:00:00"),
        )
        self.main.invalidate_prices_cache()
        status, updated = _http_json(f"{self.base}/api/prices")
        self.assertEqual(status, 200, updated)
        self.assertEqual(updated["prices"][pack], 77)

        self.main.set_setting("active_sale", json.dumps({
            "name": "Latency sale",
            "pct": 10,
            "categories": ["all"],
        }))
        status, sale_payload = _http_json(f"{self.base}/api/prices")
        self.assertEqual(status, 200, sale_payload)
        self.assertEqual(sale_payload["prices"][pack], 69)
        self.assertEqual((sale_payload.get("sale") or {}).get("pct"), 10)

        self.main.db_exec("DELETE FROM settings WHERE key='active_sale'")
        self.main.invalidate_settings_cache("active_sale")
        self.main.invalidate_prices_cache()
        self.main.db_exec("DELETE FROM price_overrides WHERE pack_name=?", (pack,))
        self.main.invalidate_prices_cache()

    def test_achievements_uses_group_by_instead_of_n_plus_one(self):
        self.main.db_exec(
            "INSERT OR IGNORE INTO user_profile (user_id, first_seen, last_seen, consecutive_days, last_login_date) VALUES (?,?,?,?,?)",
            (ACH_USER, "2026-01-01", "2026-12-24", 1, "2026-12-24"),
        )
        self.main.db_exec(
            "INSERT OR IGNORE INTO user_achievements (user_id, achievement_id, granted_at) VALUES (?,?,?)",
            (ACH_USER, "novice", "2026-12-24 12:00:00"),
        )
        with _QueryCounter(self.main, self.growth) as counter:
            status, payload = self._user(f"/api/achievements?user_id={ACH_USER}", ACH_USER)
        self.assertEqual(status, 200, payload)
        achievements = payload.get("achievements") or []
        self.assertGreater(len(achievements), 10)
        novice = next(a for a in achievements if a["id"] == "novice")
        self.assertTrue(novice["earned"])
        grouped = [sql for sql in counter.sql if "group by achievement_id" in sql.lower()]
        per_ach = [
            sql for sql in counter.sql
            if "from user_achievements" in sql.lower()
            and "achievement_id=?" in sql.lower().replace(" ", "")
            and "count(*)" in sql.lower()
        ]
        self.assertEqual(len(grouped), 1, counter.sql)
        self.assertEqual(per_ach, [])
        self.assertLess(len(counter.sql), 12, counter.sql)

    def test_sse_shared_snapshot_reuses_ttl(self):
        self.main._sse_snapshot["mood"] = None
        self.main._sse_snapshot["at"] = 0.0
        with _QueryCounter(self.main, self.growth) as counter:
            first = self.main.get_sse_shared_snapshot()
            first_count = len(counter.sql)
            second = self.main.get_sse_shared_snapshot()
            second_count = len(counter.sql)
        self.assertIn("online", first)
        self.assertIn("mood", first)
        self.assertEqual(first["online"], second["online"])
        self.assertEqual(first["mood"], second["mood"])
        self.assertGreater(first_count, 0)
        self.assertEqual(second_count, first_count)

    def test_reviews_id_column_is_cached(self):
        self.main._reviews_id_col_cache = None
        with _QueryCounter(self.main, self.growth) as counter:
            first = self.main._reviews_id_column()
            status, payload = _http_json(f"{self.base}/api/reviews")
            second = self.main._reviews_id_column()
        self.assertEqual(status, 200, payload)
        self.assertEqual(first, second)
        self.assertIn(first, ("id", "rowid"))
        schema_queries = [
            sql for sql in counter.sql
            if "information_schema" in sql.lower() or "pragma table_info" in sql.lower()
        ]
        self.assertLessEqual(len(schema_queries), 1, counter.sql)

    def test_free_wheel_spin_credits_immediately_and_delays_telegram(self):
        prize = {"id": "pts50", "name": "50 балів", "weight": 5, "type": "points", "value": 50, "rarity": "rare"}
        orig_spin = self.main.spin_wheel_random
        orig_delay = self.main.WHEEL_NOTIFY_DELAY_SEC
        self.main.spin_wheel_random = lambda prizes: dict(prize)
        self.main.WHEEL_NOTIFY_DELAY_SEC = 0.5
        try:
            self.main.db_exec("DELETE FROM wheel_data WHERE user_id=?", (WHEEL_USER,))
            self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (WHEEL_USER,))
            self.main.db_exec("DELETE FROM user_achievements WHERE user_id=?", (WHEEL_USER,))
            self.main.db_exec("INSERT OR IGNORE INTO user_points (user_id, points) VALUES (?,?)", (WHEEL_USER, 60))
            self.main.db_exec("UPDATE user_points SET points=? WHERE user_id=?", (60, WHEEL_USER))
            self.sent.clear()

            started = time.time()
            status, payload = self._user(
                "/api/wheel/spin-free",
                WHEEL_USER,
                method="POST",
                body={"user_id": WHEEL_USER, "username": "latency"},
            )
            elapsed = time.time() - started
            self.assertEqual(status, 200, payload)
            self.assertTrue(payload.get("ok"), payload)
            self.assertEqual((payload.get("prize") or {}).get("id"), "pts50")
            self.assertLess(elapsed, 0.4)

            points = self.main.get_points(WHEEL_USER)
            self.assertEqual(points, 110)
            wheel_msgs = [m["text"] for m in self.sent if m["text"].startswith("🎰 Колесо фортуни")]
            points_msgs = [m["text"] for m in self.sent if "вистачає балів" in m["text"]]
            self.assertEqual(wheel_msgs, [])
            self.assertEqual(points_msgs, [])
            self.assertEqual(self.main._last_wheel_notify.get("delay"), 0.5)
            scheduled = self.main._last_wheel_notify.get("messages") or []
            self.assertTrue(any(text.startswith("🎰 Колесо фортуни") for text in scheduled))
            self.assertTrue(any("вистачає балів" in text for text in scheduled))

            deadline = time.time() + 1.5
            while time.time() < deadline:
                wheel_msgs = [m["text"] for m in self.sent if m["text"].startswith("🎰 Колесо фортуни")]
                points_msgs = [m["text"] for m in self.sent if "вистачає балів" in m["text"]]
                if wheel_msgs and points_msgs:
                    break
                time.sleep(0.05)
            self.assertTrue(wheel_msgs, self.sent)
            self.assertTrue(points_msgs, self.sent)
            self.assertEqual(len(wheel_msgs), 1)
            self.assertEqual(len(points_msgs), 1)
        finally:
            self.main.spin_wheel_random = orig_spin
            self.main.WHEEL_NOTIFY_DELAY_SEC = orig_delay

    def test_growth_settings_and_profile_http_caches_invalidate_on_write(self):
        cache_user = 880301
        self.main.invalidate_all_read_caches()
        status, first = _http_json(f"{self.base}/api/growth-settings")
        self.assertEqual(status, 200, first)
        with _QueryCounter(self.main, self.growth) as counter:
            status, cached = _http_json(f"{self.base}/api/growth-settings")
        self.assertEqual(status, 200, cached)
        self.assertEqual(cached["settings"]["points_per_uah"], first["settings"]["points_per_uah"])
        self.assertEqual(counter.sql, [])

        original_rate = int(first["settings"]["points_per_uah"])
        new_rate = 11 if original_rate != 11 else 12
        saved = self.growth.save_growth_settings({"points_per_uah": new_rate})
        self.assertTrue(saved.get("ok"), saved)
        status, updated = _http_json(f"{self.base}/api/growth-settings")
        self.assertEqual(status, 200, updated)
        self.assertEqual(updated["settings"]["points_per_uah"], new_rate)
        self.growth.save_growth_settings({"points_per_uah": original_rate})

        status, profile = self._user(f"/api/profile?user_id={cache_user}", cache_user)
        self.assertEqual(status, 200, profile)
        self.assertIsNotNone(self.main.get_user_read_cache(cache_user, "profile"))
        status, cached_profile = self._user(f"/api/profile?user_id={cache_user}", cache_user)
        self.assertEqual(status, 200, cached_profile)
        self.assertEqual(cached_profile["user_id"], cache_user)
        self.assertEqual(cached_profile["points"], profile["points"])

        self.main.db_exec("INSERT OR IGNORE INTO user_points (user_id, points) VALUES (?,?)", (cache_user, 0))
        self.main.db_exec("UPDATE user_points SET points=? WHERE user_id=?", (77, cache_user))
        self.main.invalidate_user_read_cache(cache_user, "profile")
        status, fresh_profile = self._user(f"/api/profile?user_id={cache_user}", cache_user)
        self.assertEqual(status, 200, fresh_profile)
        self.assertEqual(fresh_profile["points"], 77)

        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        self.assertIn("PRICE_ALERTS_FRESH_MS", html)
        self.assertIn("loadPriceAlerts(force=false)", html)
        self.assertIn("loadPriceAlerts(true)", html)

    def test_user_read_caches_invalidate_after_cart_alerts_and_saved_players(self):
        cache_user = 880302
        pack = "60 UC - 40 грн"
        self.main.db_exec("DELETE FROM cart WHERE user_id=?", (cache_user,))
        self.main.db_exec("DELETE FROM price_alerts WHERE user_id=?", (cache_user,))
        self.main.db_exec("DELETE FROM saved_player_ids WHERE user_id=?", (cache_user,))
        self.main.invalidate_user_read_cache(cache_user)

        status, cart = self._user(f"/api/cart?user_id={cache_user}", cache_user)
        self.assertEqual(status, 200, cart)
        self.assertIsNotNone(self.main.get_user_read_cache(cache_user, "cart"))
        status, cached_cart = self._user(f"/api/cart?user_id={cache_user}", cache_user)
        self.assertEqual(status, 200, cached_cart)
        self.assertEqual(cached_cart.get("items"), cart.get("items"))

        status, added = self._user(
            "/api/cart/add",
            cache_user,
            method="POST",
            body={"user_id": cache_user, "pack": pack},
        )
        self.assertEqual(status, 200, added)
        self.assertTrue(added.get("ok"), added)
        status, cart_after = self._user(f"/api/cart?user_id={cache_user}", cache_user)
        self.assertEqual(status, 200, cart_after)
        self.assertTrue(any(item.get("pack") == pack for item in cart_after.get("items") or []))

        status, alerts = self._user(f"/api/price-alerts?user_id={cache_user}", cache_user)
        self.assertEqual(status, 200, alerts)
        self.assertIsNotNone(self.main.get_user_read_cache(cache_user, "price-alerts"))
        status, cached_alerts = self._user(f"/api/price-alerts?user_id={cache_user}", cache_user)
        self.assertEqual(status, 200, cached_alerts)
        self.assertEqual(cached_alerts.get("alerts"), alerts.get("alerts"))
        status, toggled = self._user(
            "/api/price-alerts/toggle",
            cache_user,
            method="POST",
            body={"user_id": cache_user, "alert_type": "price_drop", "pack_key": pack},
        )
        self.assertEqual(status, 200, toggled)
        self.assertTrue(toggled.get("ok"), toggled)
        status, alerts_after = self._user(f"/api/price-alerts?user_id={cache_user}", cache_user)
        self.assertEqual(status, 200, alerts_after)
        keys = {row.get("pack_key") for row in alerts_after.get("alerts") or []}
        self.assertIn(pack, keys)

        status, saved = self._user(
            "/api/saved-players",
            cache_user,
            method="POST",
            body={"user_id": cache_user, "player_id": "51238801", "label": "Cache"},
        )
        self.assertEqual(status, 200, saved)
        status, players = self._user(f"/api/saved-players?user_id={cache_user}", cache_user)
        self.assertEqual(status, 200, players)
        ids = {row.get("player_id") for row in players.get("players") or []}
        self.assertIn("51238801", ids)
        self.assertIsNotNone(self.main.get_user_read_cache(cache_user, "saved-players"))
        status, cached_players = self._user(f"/api/saved-players?user_id={cache_user}", cache_user)
        self.assertEqual(status, 200, cached_players)
        self.assertEqual(cached_players.get("players"), players.get("players"))
        status, deleted = self._user(
            "/api/saved-players/delete",
            cache_user,
            method="POST",
            body={"user_id": cache_user, "player_id": "51238801"},
        )
        self.assertEqual(status, 200, deleted)
        status, players_after = self._user(f"/api/saved-players?user_id={cache_user}", cache_user)
        ids_after = {row.get("player_id") for row in players_after.get("players") or []}
        self.assertNotIn("51238801", ids_after)

        self.main.db_exec("DELETE FROM cart WHERE user_id=?", (cache_user,))
        self.main.db_exec("DELETE FROM price_alerts WHERE user_id=?", (cache_user,))
        self.main.invalidate_user_read_cache(cache_user)

    def test_leaderboard_viewer_reuses_cached_rows(self):
        board_user = 880303
        self.main.invalidate_all_read_caches()
        status, first = self._user(f"/api/leaderboard?user_id={board_user}", board_user)
        self.assertEqual(status, 200, first)
        self.assertIsNotNone(self.main.get_global_read_cache(f"leaderboard:{board_user}"))
        status, second = self._user(f"/api/leaderboard?user_id={board_user}", board_user)
        self.assertEqual(status, 200, second)
        self.assertEqual(second.get("month"), first.get("month"))
        self.assertEqual(second.get("top"), first.get("top"))
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, completed_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("CACHELB1", "cachelb", "60 UC - 40 грн", "done", board_user, "51238803", "2026-12-24 12:00:00", "40", "2026-12-24 12:03:00"),
        )
        self.main.invalidate_all_read_caches(board_user)
        status, fresh = self._user(f"/api/leaderboard?user_id={board_user}", board_user)
        self.assertEqual(status, 200, fresh)
        self.assertGreaterEqual((fresh.get("viewer") or {}).get("spent") or 0, 40)

    def test_cart_progress_uses_bulk_prices(self):
        pack = "60 UC - 40 грн"
        self.main.db_exec("DELETE FROM cart WHERE user_id=?", (PRICE_USER,))
        self.main.db_exec(
            "INSERT INTO cart (user_id, pack, added_at) VALUES (?,?,?)",
            (PRICE_USER, pack, "2026-12-24 12:00:00"),
        )
        self.main.db_exec(
            "INSERT INTO cart (user_id, pack, added_at) VALUES (?,?,?)",
            (PRICE_USER, pack, "2026-12-24 12:01:00"),
        )
        self.main.invalidate_prices_cache()
        with _QueryCounter(self.main, self.growth) as counter:
            progress = self.growth.cart_progress_for_user(PRICE_USER)
        self.assertGreaterEqual(progress["cart_total"], 1)
        per_pack = [
            sql for sql in counter.sql
            if "price_overrides" in sql.lower() and "pack_name=?" in sql.lower().replace(" ", "")
        ]
        self.assertEqual(per_pack, [])
        self.main.db_exec("DELETE FROM cart WHERE user_id=?", (PRICE_USER,))


if __name__ == "__main__":
    unittest.main()
