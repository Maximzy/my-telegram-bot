#!/usr/bin/env python3
"""Manual price overrides must win and propagate across bot, Mini App, and checkout."""
from __future__ import annotations

import json
import math
import os
import sys
import threading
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
BUYER = 880301
ALERT_USER = 880302
PROFILE_USER = 880303
TG_USER_A = 880304
TG_USER_B = 880305
TG_USER_C = 880306
TG_USER_D = 880307
TG_USER_E = 880308
PACK = "60 UC - 40 грн"
PRIME = "👑 Prime 1 Місяць - 45 грн"
GIFT = "🐣 Пасхальний"


def _signed_init_data(user_id: int) -> str:
    user = json.dumps({"id": user_id, "first_name": "Test", "username": "priceuser"}, separators=(",", ":"))
    fields = {
        "auth_date": str(int(__import__("time").time())),
        "query_id": "AAEprices",
        "user": user,
    }
    return build_telegram_init_data(fields, BOT_TOKEN)


def _http_json(url, method="GET", body=None, headers=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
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


class PricePropagationTests(unittest.TestCase):
    server = None
    thread = None
    base = None
    main = None
    growth = None
    token = None
    sent = None

    @classmethod
    def setUpClass(cls):
        os.environ["TELEGRAM_BOT_TOKEN"] = BOT_TOKEN
        os.environ["ADMIN_PASSWORD"] = ADMIN_PASSWORD
        os.environ["DISABLE_BOT"] = "1"
        os.environ.setdefault("DATA_DIR", "/tmp/nezuko-price-tests")
        os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
        os.chdir(ROOT)
        import main as main_mod
        import growth_features as growth_mod

        cls.main = main_mod
        cls.growth = growth_mod
        cls.sent = []

        def fake_sender(chat_id, text, markup):
            cls.sent.append({"chat_id": chat_id, "text": text, "markup": markup})
            return True, "sent", ""

        def fake_currency():
            return [{"currencyCodeA": 840, "currencyCodeB": 980, "rateSell": 42.0, "rateBuy": 41.5}]

        growth_mod.configure(telegram_sender=fake_sender, currency_fetcher=fake_currency)
        growth_mod._rate_mem.update({"rate": None, "fetched_at": 0.0, "source": ""})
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
        self.sent.clear()
        self.growth.save_auto_pricing_config({"enabled": False})
        self.main.db_exec("DELETE FROM price_overrides")
        self.main.db_exec("DELETE FROM settings WHERE key='active_sale'")
        self.main.invalidate_settings_cache("active_sale")
        self.main.invalidate_prices_cache()

    def tearDown(self):
        self.growth.save_auto_pricing_config({"enabled": False})
        self.main.db_exec("DELETE FROM price_overrides")
        self.main.db_exec("DELETE FROM settings WHERE key IN ('active_sale','paid_wheel_price','stars_rate','tg_stars_min','tg_stars_max','prem_3m_price')")
        self.main.invalidate_settings_cache()
        self.main.invalidate_prices_cache()

    def _admin(self, path, method="GET", body=None):
        return _http_json(
            f"{self.base}{path}",
            method=method,
            body=body,
            headers={"X-Admin-Token": self.token},
        )

    def _user(self, path, user_id, method="GET", body=None):
        return _http_json(
            f"{self.base}{path}",
            method=method,
            body=body,
            headers={"X-Telegram-Init-Data": _signed_init_data(user_id)},
        )

    def _enable_auto_price(self, pack=PACK, usd=1.0):
        status, payload = self._admin(
            "/api/admin/auto-pricing",
            method="POST",
            body={
                "enabled": True,
                "use_manual_rate": True,
                "manual_rate": 42,
                "round_step": 5,
                "packs": [{"pack": pack, "usd_cost": usd, "markup_pct": 20, "markup_uah": 0, "region": "UA"}],
            },
        )
        self.assertEqual(status, 200, payload)
        self.main.invalidate_prices_cache()
        return payload

    def test_manual_override_beats_auto_pricing_until_reset(self):
        self._enable_auto_price()
        auto_price = self.main.get_pack_price(PACK)
        self.assertEqual(auto_price, 55)
        status, payload = self._admin(
            "/api/admin/update-price",
            method="POST",
            body={"pack_name": PACK, "price": 41},
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(self.main.get_pack_price(PACK), 41)
        self.assertEqual(self.main.compute_base_pack_prices()[PACK], 41)
        status, prices = _http_json(f"{self.base}/api/prices")
        self.assertEqual(prices["prices"][PACK], 41)
        status, admin_prices = self._admin("/api/admin/prices")
        self.assertEqual(status, 200, admin_prices)
        row = admin_prices["prices"][PACK]
        self.assertEqual(row["current"], 41)
        self.assertTrue(row["has_manual_override"])
        self.assertEqual(row["source"], "manual")
        status, auto_cfg = self._admin("/api/admin/auto-pricing")
        pack_row = next(item for item in auto_cfg["packs"] if item["pack"] == PACK)
        self.assertTrue(pack_row["has_manual_override"])
        self.assertEqual(pack_row["manual_price"], 41)
        other = "120 UC - 78 грн"
        other_auto = self.growth.auto_price_for_pack(other)
        expected_other = other_auto if other_auto else self.main.ALL_PACKS[other]
        self.assertEqual(self.main.get_pack_price(other), expected_other)
        self.assertNotEqual(self.main.get_pack_price(PACK), 55)
        status, payload = self._admin("/api/admin/reset-price", method="POST", body={"pack_name": PACK})
        self.assertEqual(status, 200, payload)
        self.assertEqual(self.main.get_pack_price(PACK), 55)
        status, prices = _http_json(f"{self.base}/api/prices")
        self.assertEqual(prices["prices"][PACK], 55)

    def test_manual_override_works_for_prime_rise_and_gifts(self):
        for pack, price in ((PRIME, 51), ("⭐️ Набір Підйом 1 (170 UC + 900 AG) - 39 грн", 44), (GIFT, 65)):
            status, payload = self._admin(
                "/api/admin/update-price",
                method="POST",
                body={"pack_name": pack, "price": price},
            )
            self.assertEqual(status, 200, payload)
            self.assertEqual(self.main.get_pack_price(pack), price)
            status, prices = _http_json(f"{self.base}/api/prices")
            self.assertEqual(prices["prices"][pack], price)
        status, admin_prices = self._admin("/api/admin/prices")
        self.assertIn(GIFT, admin_prices["prices"])
        self.assertEqual(admin_prices["prices"][GIFT]["current"], 65)

    def test_gift_prices_are_live_and_tg_order_ignores_client_amount(self):
        status, payload = self._admin(
            "/api/admin/update-price",
            method="POST",
            body={"pack_name": GIFT, "price": 72},
        )
        self.assertEqual(status, 200, payload)
        status, prices = _http_json(f"{self.base}/api/prices")
        self.assertEqual(prices["prices"][GIFT], 72)
        status, order = self._user(
            "/api/submit-tg-order",
            BUYER,
            method="POST",
            body={"user_id": BUYER, "username": "priceuser", "pack": GIFT, "tg_tag": "@buyer", "amount": 1},
        )
        self.assertEqual(status, 200, order)
        self.assertEqual(order.get("amount"), 72)
        row = self.main.db_query_one("SELECT amount FROM orders WHERE id=?", (order["order_id"],))
        self.assertEqual(str(row[0]), "72")

    def test_tg_order_recalculates_stars_and_premium_and_rejects_invalid(self):
        self.main.set_setting("stars_rate", "0.8")
        self.main.set_setting("tg_stars_min", "50")
        self.main.set_setting("tg_stars_max", "200")
        self.main.set_setting("prem_3m_price", "555")
        expected_stars = int(math.ceil(100 * 0.8))
        status, order = self._user(
            "/api/submit-tg-order",
            TG_USER_A,
            method="POST",
            body={
                "user_id": TG_USER_A,
                "username": "priceuser",
                "pack": "⭐ 100 Зірок Telegram",
                "tg_tag": "@buyer",
                "amount": 3,
            },
        )
        self.assertEqual(status, 200, order)
        self.assertEqual(order.get("amount"), expected_stars)
        status, prem = self._user(
            "/api/submit-tg-order",
            TG_USER_B,
            method="POST",
            body={
                "user_id": TG_USER_B,
                "username": "priceuser",
                "pack": "Telegram Premium 3 міс",
                "tg_tag": "@buyer",
                "amount": 9,
            },
        )
        self.assertEqual(status, 200, prem)
        self.assertEqual(prem.get("amount"), 555)
        status, bad_pack = self._user(
            "/api/submit-tg-order",
            TG_USER_C,
            method="POST",
            body={"user_id": TG_USER_C, "pack": "Unknown Pack", "tg_tag": "@buyer", "amount": 10},
        )
        self.assertEqual(status, 400, bad_pack)
        status, too_small = self._user(
            "/api/submit-tg-order",
            TG_USER_D,
            method="POST",
            body={"user_id": TG_USER_D, "pack": "⭐ 10 Зірок Telegram", "tg_tag": "@buyer", "amount": 10},
        )
        self.assertEqual(status, 400, too_small)
        status, too_big = self._user(
            "/api/submit-tg-order",
            TG_USER_E,
            method="POST",
            body={"user_id": TG_USER_E, "pack": "⭐ 500 Зірок Telegram", "tg_tag": "@buyer", "amount": 10},
        )
        self.assertEqual(status, 400, too_big)

    def test_bot_labels_sales_and_stale_keyboard_matching(self):
        self._admin("/api/admin/update-price", method="POST", body={"pack_name": PACK, "price": 48})
        self.assertEqual(self.main.dynamic_label(PACK), "60 UC - 48 грн")
        self.main.set_setting("active_sale", json.dumps({"name": "UC", "pct": 10, "categories": ["uc"]}))
        self.main.invalidate_prices_cache()
        sale_price = self.main.get_effective_price(PACK)
        self.assertEqual(sale_price, 43)
        self.assertEqual(self.main.dynamic_label(PACK), "60 UC - 43 грн")
        self.assertEqual(self.main.label_to_pack_key("60 UC - 40 грн"), PACK)
        self.assertEqual(self.main.label_to_pack_key("60 UC - 99 грн"), PACK)
        self.assertEqual(self.main.label_to_pack_key("60 UC - 48 грн"), PACK)
        self.assertEqual(self.main.label_to_pack_key("👑 Prime 1 Місяць - 12 грн"), PRIME)
        source = Path(self.main.__file__).read_text(encoding="utf-8")
        self.assertIn('[[dynamic_label(p)] for p in PACKS.keys()]', source)
        self.assertNotIn('[[p] for p in PACKS.keys()]', source)

    def test_profile_spent_uses_stored_order_amount(self):
        self.main.db_exec("DELETE FROM orders WHERE chat_id=?", (PROFILE_USER,))
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("SPENT1", "spent", PACK, "done", PROFILE_USER, "51239999", "2026-12-01 10:00:00", "33"),
        )
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("SPENT2", "spent", PACK, "done", PROFILE_USER, "51239999", "2026-12-02 10:00:00", "0"),
        )
        self._admin("/api/admin/update-price", method="POST", body={"pack_name": PACK, "price": 90})
        rows = self.main.db_query("SELECT pack, amount FROM orders WHERE chat_id=? AND status='done'", (PROFILE_USER,))
        total = sum(self.main.order_amount_or_current_price(amount, pack) for pack, amount in rows)
        self.assertEqual(total, 33 + 90)
        source = Path(self.main.__file__).read_text(encoding="utf-8")
        self.assertIn("SELECT pack, amount FROM orders WHERE chat_id=? AND status='done'", source)
        self.assertNotIn("total_spent = sum(get_pack_price(r[0]) for r in done_orders)", source)

    def test_repeat_last_order_includes_current_live_price(self):
        self.main.db_exec("DELETE FROM orders WHERE id=?", ("LASTPRICE1",))
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("LASTPRICE1", "saveduser", PACK, "done", BUYER, "51230001", "2026-12-24 13:00:00", "40"),
        )
        self._admin("/api/admin/update-price", method="POST", body={"pack_name": PACK, "price": 58})
        status, payload = self._user(f"/api/saved-players?user_id={BUYER}", BUYER)
        self.assertEqual(status, 200, payload)
        last = payload["last_order"]
        self.assertEqual(last["pack"], PACK)
        self.assertEqual(str(last["amount"]), "40")
        self.assertEqual(last["current_price"], 58)
        self.assertEqual(last["current_prices"][0]["price"], 58)

    def test_paid_wheel_price_is_configurable(self):
        status, payload = _http_json(f"{self.base}/api/prices")
        self.assertEqual(payload.get("paid_wheel_price"), 40)
        status, saved = self._admin(
            "/api/admin/growth-settings",
            method="POST",
            body={"paid_wheel_price": 55},
        )
        self.assertEqual(status, 200, saved)
        self.assertEqual(saved["settings"]["paid_wheel_price"], 55)
        self.assertEqual(self.main.get_paid_wheel_price(), 55)
        status, prices = _http_json(f"{self.base}/api/prices")
        self.assertEqual(prices.get("paid_wheel_price"), 55)
        status, growth = _http_json(f"{self.base}/api/growth-settings")
        self.assertEqual(growth["settings"]["paid_wheel_price"], 55)
        status, wheel = self._user(f"/api/wheel/status?user_id={BUYER}", BUYER)
        self.assertEqual(status, 200, wheel)
        self.assertEqual(wheel.get("paid_wheel_price"), 55)

    def test_price_drop_checks_run_on_reset_sale_and_setprice_paths(self):
        source = Path(self.main.__file__).read_text(encoding="utf-8")
        self.assertGreaterEqual(source.count("notify_price_drops_now()"), 4)
        self.assertIn("invalidate_prices_cache()", source)
        pack = PACK
        self.main.db_exec("DELETE FROM price_alerts WHERE user_id=?", (ALERT_USER,))
        self._admin("/api/admin/update-price", method="POST", body={"pack_name": pack, "price": 80})
        status, payload = self._user(
            "/api/price-alerts/toggle",
            ALERT_USER,
            method="POST",
            body={"user_id": ALERT_USER, "alert_type": "price_drop", "pack_key": pack},
        )
        self.assertEqual(status, 200, payload)
        self.sent.clear()
        status, payload = self._admin("/api/admin/reset-price", method="POST", body={"pack_name": pack})
        self.assertEqual(status, 200, payload)
        reset_msgs = [item for item in self.sent if item["chat_id"] == ALERT_USER]
        self.assertTrue(reset_msgs, self.sent)
        self.main.db_exec("UPDATE price_alerts SET last_notified_at=NULL, baseline_price=? WHERE user_id=?", (80, ALERT_USER))
        self._admin("/api/admin/update-price", method="POST", body={"pack_name": pack, "price": 80})
        self.sent.clear()
        status, payload = self._admin(
            "/api/admin/create-sale",
            method="POST",
            body={"name": "Drop sale", "pct": 30, "categories": ["uc"]},
        )
        self.assertEqual(status, 200, payload)
        msgs = [item for item in self.sent if item["chat_id"] == ALERT_USER]
        self.assertTrue(msgs, self.sent)
        self.assertIn("знизилась", msgs[0]["text"])

    def test_mix_notify_uses_sale_price_and_clean_names(self):
        self._admin("/api/admin/update-price", method="POST", body={"pack_name": PACK, "price": 50})
        self.main.set_setting("active_sale", json.dumps({"name": "UC", "pct": 10, "categories": ["all"]}))
        self.main.invalidate_prices_cache()
        self.assertEqual(self.main.get_effective_price(PACK), 45)
        self.assertEqual(self.main.strip_pack_display_name(PACK), "60 UC")
        source = Path(self.main.__file__).read_text(encoding="utf-8")
        self.assertIn("strip_pack_display_name(p)", source)
        self.assertIn("get_effective_price(p)", source)

    def test_auto_pricing_applies_to_pubg_packs_but_not_telegram_gifts(self):
        prime_plus = "👑 Prime Plus 1 Місяць - 410 грн"
        rise = "⭐️ Набір Підйом 1 (170 UC + 900 AG) - 39 грн"
        gift_base = self.main.GIFT_PACKS[GIFT]
        self.main.db_exec("DELETE FROM price_overrides")
        self.main.db_exec(
            "INSERT OR REPLACE INTO pack_usd_costs (pack_name, usd_cost, markup_pct, markup_uah, region) VALUES (?,?,?,?,?)",
            (GIFT, 9.99, 50, 0, "UA"),
        )
        status, payload = self._admin(
            "/api/admin/auto-pricing",
            method="POST",
            body={
                "enabled": True,
                "use_manual_rate": True,
                "manual_rate": 42,
                "round_step": 5,
                "packs": [
                    {"pack": PACK, "usd_cost": 1.0, "markup_pct": 20, "markup_uah": 0, "region": "UA"},
                    {"pack": PRIME, "usd_cost": 1.2, "markup_pct": 20, "markup_uah": 0, "region": "UA"},
                    {"pack": prime_plus, "usd_cost": 8.0, "markup_pct": 20, "markup_uah": 0, "region": "UA"},
                    {"pack": rise, "usd_cost": 0.9, "markup_pct": 20, "markup_uah": 0, "region": "UA"},
                    {"pack": GIFT, "usd_cost": 9.99, "markup_pct": 50, "markup_uah": 0, "region": "UA"},
                ],
            },
        )
        self.assertEqual(status, 200, payload)
        self.main.invalidate_prices_cache()
        expected = {
            PACK: self.growth.calculate_pack_price(PACK, rate=42)["price"],
            PRIME: self.growth.calculate_pack_price(PRIME, rate=42)["price"],
            prime_plus: self.growth.calculate_pack_price(prime_plus, rate=42)["price"],
            rise: self.growth.calculate_pack_price(rise, rate=42)["price"],
        }
        for pack, price in expected.items():
            self.assertIsNotNone(price)
            self.assertEqual(self.main.get_pack_price(pack), price)
            self.assertEqual(self.main.compute_base_pack_prices()[pack], price)
        self.assertIsNone(self.growth.calculate_pack_price(GIFT, rate=42))
        self.assertIsNone(self.growth.auto_price_for_pack(GIFT))
        self.assertNotIn(GIFT, self.growth.auto_prices_map())
        self.assertEqual(self.main.get_pack_price(GIFT), gift_base)
        self.assertEqual(self.main.compute_base_pack_prices()[GIFT], gift_base)
        status, prices = _http_json(f"{self.base}/api/prices")
        self.assertEqual(prices["prices"][GIFT], gift_base)
        for pack, price in expected.items():
            self.assertEqual(prices["prices"][pack], price)
        status, auto_cfg = self._admin("/api/admin/auto-pricing")
        auto_packs = {item["pack"] for item in auto_cfg.get("packs") or []}
        self.assertIn(PACK, auto_packs)
        self.assertIn(PRIME, auto_packs)
        self.assertIn(prime_plus, auto_packs)
        self.assertIn(rise, auto_packs)
        self.assertNotIn(GIFT, auto_packs)
        status, payload = self._admin(
            "/api/admin/update-price",
            method="POST",
            body={"pack_name": GIFT, "price": 77},
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(self.main.get_pack_price(GIFT), 77)
        self.growth.seed_default_usd_costs()
        gift_cost = self.main.db_query_one("SELECT usd_cost FROM pack_usd_costs WHERE pack_name=?", (GIFT,))
        self.assertIsNone(gift_cost)

    def test_miniapp_reads_live_gift_and_wheel_prices(self):
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        self.assertIn("Автоціни PUBG (UC, Prime, Підйом) за курсом USD/UAH", html)
        self.assertNotIn("₴50", html)
        self.assertNotIn("amount: 50", html)
        self.assertNotIn("50 грн / шт", html)
        self.assertIn("data-gift-pack", html)
        self.assertIn("giftLivePrice", html)
        self.assertIn("paid_wheel_price", html)
        self.assertIn("refreshShopPrices(true)", html)
        self.assertIn("Ручна ціна", html)
        self.assertIn("Автоціна", html)
        self.assertIn("current_price", html)
        self.assertIn("stripPackPrice(item.pack)", html)
        self.assertIn("PRICES_FRESH_MS", html)
        self.assertIn("gPaidWheelPrice", html)
        self.assertIn("Telegram Gifts", html)
        self.assertIn("Застосувати % до всіх паків", html)
        self.assertIn("applyDefaultMarkupToAllPacks", html)
        self.assertIn("renderAutoPricing(r)", html)
        self.assertNotIn("toast('Автоціни збережено', 'success'); loadAutoPricing();", html)

    def test_auto_pricing_config_uses_bulk_queries_and_batch_upsert(self):
        packs = [
            {"pack": PACK, "usd_cost": 1.0, "markup_pct": 18, "markup_uah": 0, "region": "UA"},
            {"pack": PRIME, "usd_cost": 1.1, "markup_pct": 18, "markup_uah": 0, "region": "UA"},
            {"pack": "👑 Prime Plus 1 Місяць - 410 грн", "usd_cost": 8.0, "markup_pct": 18, "markup_uah": 0, "region": "UA"},
        ]
        orig_query = self.main.db_query
        orig_one = self.main.db_query_one
        orig_exec = self.main.db_exec
        sql = []

        def wrap(orig):
            def inner(statement, params=()):
                sql.append(str(statement))
                return orig(statement, params)
            return inner

        self.main.db_query = wrap(orig_query)
        self.main.db_query_one = wrap(orig_one)
        self.main.db_exec = wrap(orig_exec)
        self.growth.configure(db_query=self.main.db_query, db_query_one=self.main.db_query_one, db_exec=self.main.db_exec)
        try:
            saved = self.growth.save_auto_pricing_config({
                "enabled": True,
                "use_manual_rate": True,
                "manual_rate": 42,
                "round_step": 5,
                "packs": packs,
            })
            self.assertTrue(saved.get("ok"), saved)
            upserts = [stmt for stmt in sql if "insert or replace into pack_usd_costs" in stmt.lower()]
            self.assertEqual(len(upserts), 1, upserts)
            self.assertGreaterEqual(upserts[0].count("(?,?,?,?,?)"), 3)
            sql.clear()
            cfg = self.growth.get_auto_pricing_config()
            self.assertTrue(cfg.get("ok"), cfg)
            per_pack_costs = [
                stmt for stmt in sql
                if "pack_usd_costs" in stmt.lower() and "pack_name=?" in stmt.lower().replace(" ", "")
            ]
            per_pack_overrides = [
                stmt for stmt in sql
                if "price_overrides" in stmt.lower() and "pack_name=?" in stmt.lower().replace(" ", "")
            ]
            self.assertEqual(per_pack_costs, [])
            self.assertEqual(per_pack_overrides, [])
            self.assertEqual(len([stmt for stmt in sql if "from pack_usd_costs" in stmt.lower()]), 1)
            self.assertEqual(len([stmt for stmt in sql if "from price_overrides" in stmt.lower()]), 1)
        finally:
            self.main.db_query = orig_query
            self.main.db_query_one = orig_one
            self.main.db_exec = orig_exec
            self.growth.configure(db_query=orig_query, db_query_one=orig_one, db_exec=orig_exec)
            self.growth.save_auto_pricing_config({"enabled": False})


if __name__ == "__main__":
    unittest.main()
