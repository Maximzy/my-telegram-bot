#!/usr/bin/env python3
"""Old Telegram gifts are discontinued, while Stars, Premium, and UC gifts stay."""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from auth_security import build_telegram_init_data  # noqa: E402

BOT_TOKEN = "123456:TESTTOKENFORSECURITYTESTS"
ADMIN_PASSWORD = "unit-test-admin-password"
BUYER = 885101
HIST_USER = 885102
UC_GIFT_USER = 885103
CART_USER = 885104
GIFT_ONLY_USER = 885105
CAP_USER = 885106
ADMIN_CART_USER = 885107
GIFT = "🐣 Пасхальний"
XMAS = "🎄 Ялинка Новорічна"
UC_PACK = "60 UC - 40 грн"


def _signed_init_data(user_id: int) -> str:
    user = json.dumps({"id": user_id, "first_name": "Test", "username": "giftsoff"}, separators=(",", ":"))
    fields = {
        "auth_date": str(int(__import__("time").time())),
        "query_id": "AAEgiftsoff",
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


class OldTelegramGiftsRemovedTests(unittest.TestCase):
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
        os.environ.setdefault("DATA_DIR", "/tmp/nezuko-old-tg-gifts-tests")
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

        growth_mod.configure(telegram_sender=fake_sender)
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
        self.main.db_exec("DELETE FROM orders WHERE id IN ('HISTGIFT1','HISTGIFT2')")
        for uid in (BUYER, HIST_USER, UC_GIFT_USER, CART_USER, GIFT_ONLY_USER, CAP_USER, ADMIN_CART_USER):
            self.main.db_exec("DELETE FROM cart WHERE user_id=?", (uid,))
            self.main.db_exec("DELETE FROM cart_reminders WHERE user_id=?", (uid,))
            self.main.db_exec("DELETE FROM orders WHERE chat_id=?", (uid,))
            self.main.db_exec("DELETE FROM user_profile WHERE user_id=?", (uid,))
        self.sent.clear()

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

    def test_catalog_and_bot_menus_no_longer_offer_old_gifts(self):
        self.assertNotIn(GIFT, self.main.ALL_PACKS)
        self.assertNotIn(XMAS, self.main.ALL_PACKS)
        self.assertIn(GIFT, self.main.GIFT_PACKS)
        source = Path(self.main.__file__).read_text(encoding="utf-8")
        self.assertNotIn('["🎁 Старі подарки Telegram"]', source)
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        self.assertNotIn("Старі подарки Telegram", html)
        self.assertNotIn("showGifts(", html)
        self.assertNotIn("shopGifts", html)
        self.assertNotIn("data-gift-pack", html)
        self.assertIn("Зірки Telegram", html)
        self.assertIn("Telegram Premium", html)
        self.assertIn("Це подарунок другу", html)
        status, prices = _http_json(f"{self.base}/api/prices")
        self.assertEqual(status, 200, prices)
        for name in self.main.GIFT_PACKS:
            self.assertNotIn(name, prices.get("prices") or {})
        status, admin_prices = self._admin("/api/admin/prices")
        self.assertEqual(status, 200, admin_prices)
        for name in self.main.GIFT_PACKS:
            self.assertNotIn(name, admin_prices.get("prices") or {})

    def test_stale_clients_cannot_order_or_price_old_gifts(self):
        status, tg_order = self._user(
            "/api/submit-tg-order",
            BUYER,
            method="POST",
            body={"user_id": BUYER, "username": "giftsoff", "pack": GIFT, "tg_tag": "@buyer", "amount": 50},
        )
        self.assertEqual(status, 400, tg_order)
        self.assertIn("більше не продаються", tg_order.get("error") or "")
        status, shop_order = self._user(
            "/api/submit-order",
            BUYER,
            method="POST",
            body={
                "user_id": BUYER,
                "username": "giftsoff",
                "pack": XMAS,
                "player_id": "51239901",
                "player_nick": "GiftOff",
                "amount": 50,
            },
        )
        self.assertEqual(status, 400, shop_order)
        self.assertFalse(shop_order.get("ok"), shop_order)
        status, cart = self._user(
            "/api/cart/add",
            BUYER,
            method="POST",
            body={"user_id": BUYER, "pack": GIFT},
        )
        self.assertFalse(cart.get("ok"), cart)
        status, price = self._admin(
            "/api/admin/update-price",
            method="POST",
            body={"pack_name": GIFT, "price": 77},
        )
        self.assertFalse(price.get("ok"), price)
        resolved = self.main.resolve_tg_order_price(GIFT)
        self.assertFalse(resolved.get("ok"), resolved)

    def test_stars_premium_and_uc_gift_to_friend_still_work(self):
        self.main.set_setting("stars_rate", "0.8")
        self.main.set_setting("tg_stars_min", "50")
        self.main.set_setting("tg_stars_max", "200")
        self.main.set_setting("prem_3m_price", "555")
        expected_stars = int(math.ceil(100 * 0.8))
        status, stars = self._user(
            "/api/submit-tg-order",
            BUYER,
            method="POST",
            body={
                "user_id": BUYER,
                "username": "giftsoff",
                "pack": "⭐ 100 Зірок Telegram",
                "tg_tag": "@buyer",
                "amount": 3,
            },
        )
        self.assertEqual(status, 200, stars)
        self.assertEqual(stars.get("amount"), expected_stars)
        status, premium = self._user(
            "/api/submit-tg-order",
            BUYER,
            method="POST",
            body={
                "user_id": BUYER,
                "username": "giftsoff",
                "pack": "Telegram Premium 3 міс",
                "tg_tag": "@buyer",
                "amount": 9,
            },
        )
        self.assertEqual(status, 200, premium)
        self.assertEqual(premium.get("amount"), 555)
        price = self.main.get_effective_price(UC_PACK)
        status, gifted = self._user(
            "/api/submit-order",
            UC_GIFT_USER,
            method="POST",
            body={
                "user_id": UC_GIFT_USER,
                "username": "giftsoff",
                "pack": UC_PACK,
                "player_id": "51239911",
                "recipient_player_id": "51239912",
                "buyer_player_id": "51239911",
                "is_gift": True,
                "gift_note": "Для тебе",
                "amount": price,
            },
        )
        self.assertEqual(status, 200, gifted)
        self.assertTrue(gifted.get("ok"), gifted)
        gift_row = self.growth.get_order_gift(gifted["order_id"])
        self.assertTrue(gift_row)
        self.assertEqual(gift_row["gift_note"], "Для тебе")
        order = self.main.db_query_one("SELECT player_id FROM orders WHERE id=?", (gifted["order_id"],))
        self.assertEqual(order[0], "51239912")

    def test_historical_old_gift_orders_remain_readable(self):
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("HISTGIFT1", "oldbuyer", GIFT, "done", HIST_USER, "@oldbuyer", "2026-01-02 12:00:00", "50"),
        )
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("HISTGIFT2", "oldbuyer", XMAS, "canceled", HIST_USER, "@oldbuyer", "2026-01-03 12:00:00", ""),
        )
        self.assertEqual(self.main.get_pack_category(GIFT), "gifts")
        self.assertEqual(self.main.get_pack_price(XMAS), 50)
        self.assertEqual(self.main.order_amount_or_current_price("50", GIFT), 50)
        self.assertEqual(self.main.order_amount_or_current_price("", XMAS), 50)
        status, payload = self._user(f"/api/all-orders?user_id={HIST_USER}", HIST_USER)
        self.assertEqual(status, 200, payload)
        by_id = {row["id"]: row for row in payload.get("orders") or []}
        self.assertEqual(by_id["HISTGIFT1"]["pack"], GIFT)
        self.assertEqual(by_id["HISTGIFT1"]["status"], "done")
        self.assertEqual(by_id["HISTGIFT2"]["pack"], XMAS)
        self.assertEqual(by_id["HISTGIFT2"]["status"], "canceled")
        status, found = self._admin("/api/admin/find?order_id=HISTGIFT1")
        self.assertEqual(status, 200, found)
        self.assertTrue(found.get("ok"), found)
        order = found.get("order") or {}
        if isinstance(order, list):
            order = order[0]
        self.assertEqual(order.get("pack"), GIFT)
        status, search = self._admin("/api/admin/search-orders?status=all&q=HISTGIFT2&limit=20")
        self.assertEqual(status, 200, search)
        packs = [row.get("pack") for row in (search.get("orders") or search.get("items") or [])]
        self.assertIn(XMAS, packs)

    def test_start_welcome_lists_premium_and_stars_without_old_gifts(self):
        source = Path(self.main.__file__).read_text(encoding="utf-8")
        start_fn = source.split("async def start(", 1)[1].split("async def achievements_command", 1)[0]
        self.assertNotIn("Старі подарунки Telegram", start_fn)
        self.assertNotIn("подарунки", start_fn)
        self.assertIn("Telegram Premium", start_fn)
        self.assertIn("Зірки (Stars)", start_fn)
        self.assertIn("Premium і зірки", start_fn)

    def test_legacy_gift_cart_rows_do_not_inflate_progress_or_clan_total(self):
        uc_price = int(self.main.get_effective_price(UC_PACK) or 0)
        gift_price = int(self.main.get_pack_price(GIFT) or 0)
        self.assertGreater(uc_price, 0)
        self.assertGreater(gift_price, 0)
        self.main.db_exec(
            "INSERT INTO cart (user_id, pack, added_at) VALUES (?,?,?)",
            (CART_USER, UC_PACK, "2026-12-24 12:00:00"),
        )
        self.main.db_exec(
            "INSERT INTO cart (user_id, pack, added_at) VALUES (?,?,?)",
            (CART_USER, GIFT, "2026-12-24 12:01:00"),
        )
        progress = self.growth.cart_progress_for_user(CART_USER)
        self.assertEqual(progress["cart_total"], uc_price)
        self.assertNotEqual(progress["cart_total"], uc_price + gift_price)
        status, cart = self._user(f"/api/cart?user_id={CART_USER}", CART_USER)
        self.assertEqual(status, 200, cart)
        packs = [item.get("pack") for item in (cart.get("items") or [])]
        self.assertEqual(packs, [UC_PACK])
        self.assertEqual((cart.get("progress") or {}).get("cart_total"), uc_price)
        clan = cart.get("clan") or {}
        self.assertEqual(clan.get("subtotal"), uc_price)
        leftover = self.main.db_query("SELECT pack FROM cart WHERE user_id=?", (CART_USER,))
        self.assertEqual([row[0] for row in leftover], [UC_PACK])

    def test_discontinued_gift_rows_are_ignored_for_cap_admin_and_reminders(self):
        sellable = list(self.main.ALL_PACKS.keys())[:20]
        self.assertEqual(len(sellable), 20)
        old = (datetime.now() - timedelta(minutes=50)).strftime("%Y-%m-%d %H:%M:%S")
        for _ in range(20):
            self.main.db_exec(
                "INSERT INTO cart (user_id, pack, added_at) VALUES (?,?,?)",
                (CAP_USER, GIFT, old),
            )
        status, added = self._user(
            "/api/cart/add",
            CAP_USER,
            method="POST",
            body={"user_id": CAP_USER, "pack": UC_PACK},
        )
        self.assertEqual(status, 200, added)
        self.assertTrue(added.get("ok"), added)
        self.main.db_exec("DELETE FROM cart WHERE user_id=?", (CAP_USER,))
        for pack in sellable:
            self.main.db_exec(
                "INSERT INTO cart (user_id, pack, added_at) VALUES (?,?,?)",
                (CAP_USER, pack, old),
            )
        extra = list(self.main.ALL_PACKS.keys())[20]
        status, full = self._user(
            "/api/cart/add",
            CAP_USER,
            method="POST",
            body={"user_id": CAP_USER, "pack": extra},
        )
        self.assertFalse(full.get("ok"), full)
        self.assertIn("переповнений", full.get("error") or "")
        status, many = self._user(
            "/api/cart/add-many",
            CAP_USER,
            method="POST",
            body={"user_id": CAP_USER, "packs": [extra, GIFT]},
        )
        self.assertEqual(status, 200, many)
        self.assertEqual(many.get("added"), 0)
        self.assertGreaterEqual(many.get("skipped"), 1)

        self.main.db_exec(
            "INSERT OR REPLACE INTO user_profile (user_id, first_seen, last_seen, consecutive_days, username) VALUES (?,?,?,?,?)",
            (ADMIN_CART_USER, old, old, 1, "giftcart"),
        )
        self.main.db_exec(
            "INSERT INTO cart (user_id, pack, added_at) VALUES (?,?,?)",
            (ADMIN_CART_USER, UC_PACK, old),
        )
        self.main.db_exec(
            "INSERT INTO cart (user_id, pack, added_at) VALUES (?,?,?)",
            (ADMIN_CART_USER, XMAS, old),
        )
        status, admin_carts = self._admin("/api/admin/carts")
        self.assertEqual(status, 200, admin_carts)
        admin_rows = [
            row for row in (admin_carts.get("items") or [])
            if int(row.get("user_id") or 0) == ADMIN_CART_USER
        ]
        self.assertEqual([row.get("pack") for row in admin_rows], [UC_PACK])
        self.assertNotIn(XMAS, [row.get("pack") for row in (admin_carts.get("items") or [])])
        status, profile = self._admin(f"/api/admin/user-full?query={ADMIN_CART_USER}")
        self.assertEqual(status, 200, profile)
        profile_packs = [row.get("pack") for row in (profile.get("cart") or [])]
        self.assertEqual(profile_packs, [UC_PACK])
        self.assertNotIn(XMAS, profile_packs)
        self.assertNotIn(GIFT, profile_packs)

        self.main.db_exec(
            "INSERT INTO cart (user_id, pack, added_at) VALUES (?,?,?)",
            (GIFT_ONLY_USER, GIFT, old),
        )
        self.main.db_exec(
            "INSERT INTO cart (user_id, pack, added_at) VALUES (?,?,?)",
            (GIFT_ONLY_USER, XMAS, old),
        )
        self.sent.clear()
        result = self.growth.remind_abandoned_carts()
        self.assertTrue(result.get("ok"), result)
        self.assertFalse(any(item["chat_id"] == GIFT_ONLY_USER for item in self.sent))
        reminder = self.main.db_query_one(
            "SELECT last_reminded_at FROM cart_reminders WHERE user_id=?",
            (GIFT_ONLY_USER,),
        )
        self.assertIsNone(reminder)
        leftover_gifts = self.main.db_query("SELECT pack FROM cart WHERE user_id=?", (GIFT_ONLY_USER,))
        self.assertEqual(leftover_gifts, [])

        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("HISTGIFT1", "oldbuyer", GIFT, "done", HIST_USER, "@oldbuyer", "2026-01-02 12:00:00", "50"),
        )
        self.main.db_exec(
            "INSERT INTO cart (user_id, pack, added_at) VALUES (?,?,?)",
            (HIST_USER, GIFT, old),
        )
        self.main.purge_discontinued_tg_gifts_from_cart()
        order = self.main.db_query_one("SELECT pack, status, amount FROM orders WHERE id=?", ("HISTGIFT1",))
        self.assertEqual(order[0], GIFT)
        self.assertEqual(order[1], "done")
        self.assertEqual(str(order[2]), "50")
        self.assertEqual(self.main.db_query("SELECT pack FROM cart WHERE user_id=?", (HIST_USER,)), [])

    def test_miniapp_dead_gift_js_is_removed_and_inline_script_parses(self):
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        self.assertNotIn("GIFT_PACK_NAMES", html)
        self.assertNotIn("isGiftPackName", html)
        self.assertNotIn("gift: null", html)
        self.assertIn("const _receiptPreviewUrls = { pay: null, tgPay: null, tgCrypto: null };", html)
        scripts = re.findall(r"<script>(.*?)</script>", html, flags=re.S)
        self.assertTrue(scripts, "miniapp.html is missing an inline <script> block")
        extracted = Path(tempfile.mkdtemp(prefix="nezuko-gift-js-")) / "miniapp-inline.js"
        extracted.write_text("\n".join(scripts), encoding="utf-8")
        result = subprocess.run(
            ["node", "--check", str(extracted)],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)


if __name__ == "__main__":
    unittest.main()
