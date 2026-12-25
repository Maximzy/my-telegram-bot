#!/usr/bin/env python3
"""Regression tests for the 23 confirmed Mini App / shop audit bugs."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from auth_security import build_telegram_init_data  # noqa: E402
from db_compat import _adapt_sql  # noqa: E402

BOT_TOKEN = "123456:TESTTOKENFORSECURITYTESTS"
ADMIN_PASSWORD = "unit-test-admin-password"
OWNER_ID = 1440236609

UC_PACK = "60 UC - 40 грн"
UC_PACK_B = "325 UC - 195 грн"
UC_PACK_BIG = "3800 UC - 1909 грн"
RP_PACK = "👑 Royal Pass (RP) - 220 грн"
PRIME_PACK = "👑 Prime 1 Місяць - 45 грн"
BONUS_PASS = "🎁 Бонус Пасс (Bonus Pass) - 99 грн"
VIP1 = "VIP Сквад (30 днів) - 99 грн"
GIFT_XMAS = "🎄 Ялинка Новорічна"
GIFT_APRIL = "🎉 1 Квітня"

CLAIM_USER = 882001
CLAN_USER = 882002
DISC_USER = 882003
UC_PROMO_USER = 882004
BAN_USER = 882005
REFUND_USER = 882006
PROMO_USER = 882007
POINTS_USER = 882008
WHEEL_USER = 882009
CHECKIN_USER = 882010
VIP_POINTS_USER = 882011
MIX_UC_USER = 882012
PAID_WHEEL_USER = 882013
CACHE_USER = 882014
REF_NEW_USER = 882015
REF_OLD_USER = 882016
REFERRER = 882017
OK_USER = 882018
MIN_AMOUNT_USER = 882019
ADMIN_BAN_TARGET = 882020


def _signed_init_data(user_id: int) -> str:
    user = json.dumps({"id": user_id, "first_name": "Audit", "username": "audituser"}, separators=(",", ":"))
    fields = {
        "auth_date": str(int(__import__("time").time())),
        "query_id": "AAEaudit",
        "user": user,
    }
    return build_telegram_init_data(fields, BOT_TOKEN)


def _extract_js_function(src: str, name: str) -> str:
    marker = f"function {name}("
    start = src.find(marker)
    if start < 0:
        raise AssertionError(f"missing JS function: {name}")
    i = src.find("{", start)
    depth = 0
    for idx in range(i, len(src)):
        if src[idx] == "{":
            depth += 1
        elif src[idx] == "}":
            depth -= 1
            if depth == 0:
                return src[start : idx + 1]
    raise AssertionError(f"unclosed JS function: {name}")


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


class AuditBugfixTests(unittest.TestCase):
    server = None
    thread = None
    base = None
    main = None
    plus = None
    growth = None
    token = None
    sent = None

    @classmethod
    def setUpClass(cls):
        os.environ["TELEGRAM_BOT_TOKEN"] = BOT_TOKEN
        os.environ["ADMIN_PASSWORD"] = ADMIN_PASSWORD
        os.environ["DISABLE_BOT"] = "1"
        os.environ["OWNER_ID"] = str(OWNER_ID)
        os.environ["DATA_DIR"] = "/tmp/nezuko-audit-bugfix-tests"
        os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
        db_path = os.path.join(os.environ["DATA_DIR"], "bot.db")
        if os.path.exists(db_path):
            os.remove(db_path)
        os.chdir(ROOT)
        import main as main_mod
        import shop_plus as plus_mod
        import growth_features as growth_mod

        cls.main = main_mod
        cls.plus = plus_mod
        cls.growth = growth_mod
        cls.sent = []

        def fake_send(chat_id, text, reply_markup=None):
            cls.sent.append({"chat_id": chat_id, "text": text, "markup": reply_markup})
            return True

        main_mod._send_tg_message = fake_send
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
        cls.main.reset_rate_limits()

    @classmethod
    def tearDownClass(cls):
        if cls.server:
            cls.server.shutdown()
            cls.server.server_close()
        if cls.main:
            cls.main.reset_rate_limits()

    def setUp(self):
        type(self).sent = []
        self.main.reset_rate_limits()
        self.main.invalidate_all_read_caches()
        self.plus.stop_happy_hour()
        self.plus.save_settings({"clan_discount_enabled": True, "channel_gate_enabled": False})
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

    def _insert_bonus(self, user_id, bonus_type, pct=1, min_uc=0, max_uc=0, min_amount=0):
        self.main.db_exec(
            "INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, min_uc, max_uc, min_amount, used, created_at) VALUES (?,?,?,?,?,?,0,?)",
            (user_id, bonus_type, pct, min_uc, max_uc, min_amount, self.main.created_at_now()),
        )

    def test_01_claim_free_uc_rejects_non_allowlisted_bonus_type(self):
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (CLAIM_USER,))
        self._insert_bonus(CLAIM_USER, "discount_small_1", 1)
        status, payload = self._user(
            "/api/claim-free-uc",
            CLAIM_USER,
            method="POST",
            body={
                "user_id": CLAIM_USER,
                "username": "audit",
                "player_id": "51230001",
                "player_nick": "Claim",
                "bonus_type": "discount_small_1",
            },
        )
        self.assertEqual(status, 400, payload)
        self.assertFalse(payload.get("ok"))
        self.assertIn("тип бонусу", payload.get("error", "").lower())
        leftover = self.main.db_query_one(
            "SELECT used FROM user_bonuses WHERE user_id=? AND bonus_type=?",
            (CLAIM_USER, "discount_small_1"),
        )
        self.assertEqual(int(leftover[0] or 0), 0)
        orders = self.main.db_query(
            "SELECT id FROM orders WHERE chat_id=? AND pack LIKE ?",
            (CLAIM_USER, "%UC Free%"),
        )
        self.assertFalse(orders)

        self._insert_bonus(CLAIM_USER, "free_uc_30", 30)
        status, ok_payload = self._user(
            "/api/claim-free-uc",
            CLAIM_USER,
            method="POST",
            body={
                "user_id": CLAIM_USER,
                "username": "audit",
                "player_id": "51230001",
                "player_nick": "Claim",
                "bonus_type": "free_uc_30",
            },
        )
        self.assertEqual(status, 200, ok_payload)
        self.assertTrue(ok_payload.get("ok"), ok_payload)
        self.assertIn("30 UC", ok_payload.get("message", ""))

    def test_02_clan_discount_rounding_matches_frontend_and_mix_submit(self):
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        js = "\n".join(
            [
                "let _growthSettings = {clan_discount_enabled: 1, clan_discount_pct: 3, clan_min_items: 3, clan_min_uah: 1500};",
                _extract_js_function(html, "clanAdjustedTotal"),
                r"""
const samples = [200, 999, 1200, 1500, 1909, 2345, 3840];
for (const total of samples) {
  const q = clanAdjustedTotal(3, total);
  const py = Math.max(1, Math.floor(total * 97 / 100));
  if (q.total !== py) throw new Error('js clan ' + total + ' -> ' + q.total + ' want ' + py);
}
const single = clanAdjustedTotal(1, 1909);
if (single.pct !== 0 || single.total !== 1909) throw new Error('single pack clan leaked');
process.stdout.write('ok');
""",
            ]
        )
        result = subprocess.run(["node", "-e", js], check=False, capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

        quote = self.plus.clan_discount_quote(3, 1909)
        self.assertTrue(quote["reached"])
        self.assertEqual(quote["final_price"], max(1, int(1909 * 97 / 100)))
        self.assertEqual(quote["discount_uah"], 1909 - quote["final_price"])
        self.assertNotEqual(quote["final_price"], 1909 - int(1909 * 3 / 100))

        first = self.main.get_effective_price(UC_PACK)
        second = self.main.get_effective_price(UC_PACK_B)
        mix = self.plus.quote_pubg_order(CLAN_USER, [UC_PACK, UC_PACK_B, UC_PACK], 0)
        subtotal = first + second + first
        expected = self.plus.clan_discount_quote(3, subtotal)["final_price"]
        self.assertEqual(mix["final_price"], expected)
        status, order = self._user(
            "/api/submit-order",
            CLAN_USER,
            method="POST",
            body={
                "user_id": CLAN_USER,
                "username": "clan",
                "pack": "🎮 Мікс UC: 60 UC + 325 UC + 60 UC (445 UC)",
                "player_id": "51230002",
                "player_nick": "Clan",
                "amount": expected,
                "mix_packs": [UC_PACK, UC_PACK_B, UC_PACK],
            },
        )
        self.assertEqual(status, 200, order)
        self.assertEqual(int(order.get("final_price") or 0), expected)

    def test_03_clan_discount_does_not_apply_to_single_packs(self):
        packs = list(self.main.ALL_PACKS.items())
        self.assertEqual(len(packs), 31)
        for gift_name in self.main.GIFT_PACKS:
            self.assertNotIn(gift_name, self.main.ALL_PACKS)
        for pack, price in packs:
            quote = self.plus.clan_discount_quote(1, int(price))
            self.assertFalse(quote["reached"], pack)
            self.assertEqual(quote["final_price"], int(price), pack)
            if int(price) >= 1500:
                single = self.plus.quote_pubg_order(CLAN_USER, [pack], 0)
                self.assertEqual(single["final_price"], int(self.main.get_effective_price(pack)), pack)
        mix = self.plus.clan_discount_quote(2, 1500)
        self.assertTrue(mix["reached"])

        status, order = self._user(
            "/api/submit-order",
            CLAN_USER,
            method="POST",
            body={
                "user_id": CLAN_USER,
                "username": "clan",
                "pack": UC_PACK_BIG,
                "player_id": "51230002",
                "player_nick": "Clan",
                "amount": self.main.get_effective_price(UC_PACK_BIG),
            },
        )
        self.assertEqual(status, 200, order)
        self.assertEqual(int(order.get("final_price") or 0), self.main.get_effective_price(UC_PACK_BIG))

    def test_04_highest_bonus_percentage_wins(self):
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (DISC_USER,))
        self._insert_bonus(DISC_USER, "discount_small_1", 1)
        self._insert_bonus(DISC_USER, "discount_custom_10", 10)
        pct, src, _bid = self.main.get_user_discount(DISC_USER, UC_PACK)
        self.assertEqual((pct, src), (10, "promo"))
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        js = "\n".join(
            [
                "let prices = {'60 UC - 40 грн': 40};",
                _extract_js_function(html, "isVipPackName"),
                _extract_js_function(html, "getPackDiscount"),
                r"""
const bonuses = [{type:'discount_small_1'}, {type:'discount_custom_10', min_uc:0, max_uc:0}];
if (getPackDiscount('60 UC - 40 грн', bonuses) !== 10) throw new Error('js priority');
process.stdout.write('ok');
""",
            ]
        )
        result = subprocess.run(["node", "-e", js], check=False, capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_05_uc_restricted_custom_promo_does_not_leak_to_non_uc(self):
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (UC_PROMO_USER,))
        self._insert_bonus(UC_PROMO_USER, "discount_custom_10", 10, min_uc=1800, max_uc=8100)
        pct, src, _bid = self.main.get_user_discount(UC_PROMO_USER, PRIME_PACK)
        self.assertEqual(pct, 0)
        pct, src, _bid = self.main.get_user_discount(UC_PROMO_USER, RP_PACK)
        self.assertEqual(pct, 0)
        pct, src, _bid = self.main.get_user_discount(UC_PROMO_USER, BONUS_PASS)
        self.assertEqual(pct, 0)
        pct, src, _bid = self.main.get_user_discount(UC_PROMO_USER, "1800 UC - 960 грн")
        self.assertEqual((pct, src), (10, "promo"))

    def test_06_one_sided_uc_custom_promo_applies_on_frontend(self):
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        js = "\n".join(
            [
                "let prices = {'660 UC - 389 грн': 389, '60 UC - 40 грн': 40, '👑 Prime 1 Місяць - 45 грн': 45};",
                _extract_js_function(html, "isVipPackName"),
                _extract_js_function(html, "getPackDiscount"),
                r"""
const minOnly = [{type:'discount_custom_7', min_uc:660, max_uc:0}];
if (getPackDiscount('660 UC - 389 грн', minOnly) !== 7) throw new Error('min only 660');
if (getPackDiscount('60 UC - 40 грн', minOnly) !== 0) throw new Error('min only 60');
if (getPackDiscount('👑 Prime 1 Місяць - 45 грн', minOnly) !== 0) throw new Error('min only prime');
const maxOnly = [{type:'discount_custom_4', min_uc:0, max_uc:660}];
if (getPackDiscount('60 UC - 40 грн', maxOnly) !== 4) throw new Error('max only 60');
if (getPackDiscount('👑 Prime 1 Місяць - 45 грн', maxOnly) !== 0) throw new Error('max only prime');
process.stdout.write('ok');
""",
            ]
        )
        result = subprocess.run(["node", "-e", js], check=False, capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (UC_PROMO_USER,))
        self._insert_bonus(UC_PROMO_USER, "discount_custom_7", 7, min_uc=660, max_uc=0)
        pct, src, _bid = self.main.get_user_discount(UC_PROMO_USER, "660 UC - 389 грн")
        self.assertEqual((pct, src), (7, "promo"))
        pct, src, _bid = self.main.get_user_discount(UC_PROMO_USER, UC_PACK)
        self.assertEqual(pct, 0)

    def test_07_banned_users_are_blocked_on_miniapp_apis(self):
        self.main.db_exec(
            "INSERT OR REPLACE INTO banned_users (user_id, reason, banned_at) VALUES (?,?,?)",
            (BAN_USER, "audit", self.main.created_at_now()),
        )
        status, payload = self._user(
            "/api/submit-order",
            BAN_USER,
            method="POST",
            body={
                "user_id": BAN_USER,
                "username": "banned",
                "pack": UC_PACK,
                "player_id": "51230007",
                "player_nick": "Ban",
                "amount": 40,
            },
        )
        self.assertEqual(status, 403, payload)
        self.assertIn("заблоковано", payload.get("error", "").lower())
        status, promo = self._user(
            "/api/promo",
            BAN_USER,
            method="POST",
            body={"user_id": BAN_USER, "code": "NOPE"},
        )
        self.assertEqual(status, 403, promo)
        self.main.db_exec("DELETE FROM banned_users WHERE user_id=?", (BAN_USER,))

    def test_08_cancel_refunds_bonus_referral_and_points_once(self):
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (REFUND_USER,))
        self.main.db_exec("DELETE FROM ref_discounts WHERE user_id=?", (REFUND_USER,))
        self.main.db_exec("INSERT OR IGNORE INTO user_points (user_id, points) VALUES (?,?)", (REFUND_USER, 500))
        self.main.db_exec("UPDATE user_points SET points=? WHERE user_id=?", (500, REFUND_USER))
        self._insert_bonus(REFUND_USER, "discount_small_5", 5)
        bonus_id = self.main.db_query_one(
            "SELECT id FROM user_bonuses WHERE user_id=? AND used=0",
            (REFUND_USER,),
        )[0]
        price = self.plus.quote_pubg_order(REFUND_USER, [UC_PACK], 5)["final_price"]
        status, order = self._user(
            "/api/submit-order",
            REFUND_USER,
            method="POST",
            body={
                "user_id": REFUND_USER,
                "username": "refund",
                "pack": UC_PACK,
                "player_id": "51230008",
                "player_nick": "Refund",
                "amount": price,
                "points_to_spend": 100,
            },
        )
        self.assertEqual(status, 200, order)
        used = self.main.db_query_one("SELECT used FROM user_bonuses WHERE id=?", (bonus_id,))
        self.assertEqual(int(used[0] or 0), 1)
        row = self.main.db_query_one(
            "SELECT bonus_id, points_used FROM orders WHERE id=?",
            (order["order_id"],),
        )
        self.assertEqual(int(row[0] or 0), int(bonus_id))
        self.assertGreater(int(row[1] or 0), 0)
        pts_after_order = self.main.get_points(REFUND_USER)
        status, canceled = self._admin(
            "/api/admin/action",
            method="POST",
            body={"order_id": order["order_id"], "action": "no"},
        )
        self.assertEqual(status, 200, canceled)
        restored = self.main.db_query_one("SELECT used FROM user_bonuses WHERE id=?", (bonus_id,))
        self.assertEqual(int(restored[0] or 0), 0)
        self.assertEqual(self.main.get_points(REFUND_USER), pts_after_order + int(row[1] or 0))
        self.main.cancel_order_and_refund(order["order_id"])
        self.assertEqual(self.main.get_points(REFUND_USER), pts_after_order + int(row[1] or 0))

        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (REFUND_USER,))
        self.main.db_exec("INSERT INTO ref_discounts (user_id, created_at) VALUES (?,?)", (REFUND_USER, self.main.created_at_now()))
        ref_price = self.plus.quote_pubg_order(REFUND_USER, [UC_PACK], 1)["final_price"]
        status, ref_order = self._user(
            "/api/submit-order",
            REFUND_USER,
            method="POST",
            body={
                "user_id": REFUND_USER,
                "username": "refund",
                "pack": UC_PACK,
                "player_id": "51230008",
                "player_nick": "Refund",
                "amount": ref_price,
            },
        )
        self.assertEqual(status, 200, ref_order)
        self.assertFalse(self.main.db_query_one("SELECT id FROM ref_discounts WHERE user_id=?", (REFUND_USER,)))
        self.main.cancel_order_and_refund(ref_order["order_id"])
        self.assertTrue(self.main.db_query_one("SELECT id FROM ref_discounts WHERE user_id=?", (REFUND_USER,)))

    def test_09_atomic_promo_points_and_wheel_updates(self):
        self.main.db_exec(
            "INSERT OR REPLACE INTO promo_codes (code, bonus_type, bonus_value, uses_left, total_uses, created_at) VALUES (?,?,?,?,?,?)",
            ("ONCEONLY", "discount_small_1", 1, 1, 1, self.main.created_at_now()),
        )
        results = []

        def redeem(uid):
            status, payload = self._user(
                "/api/promo",
                uid,
                method="POST",
                body={"user_id": uid, "code": "ONCEONLY"},
            )
            results.append((status, payload.get("ok"), payload.get("error")))

        t1 = threading.Thread(target=redeem, args=(PROMO_USER,))
        t2 = threading.Thread(target=redeem, args=(PROMO_USER + 50,))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        wins = [item for item in results if item[1]]
        self.assertEqual(len(wins), 1, results)
        left = self.main.db_query_one("SELECT uses_left FROM promo_codes WHERE code=?", ("ONCEONLY",))
        self.assertGreaterEqual(int(left[0]), 0)
        self.assertEqual(int(left[0]), 0)

        self.main.db_exec("INSERT OR IGNORE INTO user_points (user_id, points) VALUES (?,?)", (POINTS_USER, 0))
        item = self.main.get_all_points_shop_items()[0]
        cost = int(item["cost"])
        self.main.db_exec("UPDATE user_points SET points=? WHERE user_id=?", (cost, POINTS_USER))
        spend_results = []

        def spend():
            status, payload = self._user(
                "/api/points/spend",
                POINTS_USER,
                method="POST",
                body={"user_id": POINTS_USER, "item_id": item["id"]},
            )
            spend_results.append(bool(payload.get("ok")))

        threads = [threading.Thread(target=spend) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sum(1 for ok in spend_results if ok), 1, spend_results)
        self.assertGreaterEqual(self.main.get_points(POINTS_USER), 0)

        self.main.db_exec("DELETE FROM wheel_data WHERE user_id=?", (WHEEL_USER,))
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (WHEEL_USER,))
        status, first = self._user(
            "/api/wheel/spin-free",
            WHEEL_USER,
            method="POST",
            body={"user_id": WHEEL_USER, "username": "wheel"},
        )
        self.assertEqual(status, 200, first)
        self._insert_bonus(WHEEL_USER, "extra_spin", 1)
        status, second = self._user(
            "/api/wheel/spin-free",
            WHEEL_USER,
            method="POST",
            body={"user_id": WHEEL_USER, "username": "wheel"},
        )
        self.assertEqual(status, 200, second)
        extra_left = self.main.db_query_one(
            "SELECT used FROM user_bonuses WHERE user_id=? AND bonus_type='extra_spin'",
            (WHEEL_USER,),
        )
        self.assertEqual(int(extra_left[0] or 0), 1)

    def test_10_checkin_streak_reward_recovers_after_missed_day(self):
        self.growth.save_growth_settings({"checkin_goal_days": 7, "checkin_bonus_pct": 3, "checkin_min_order": 100})
        self.main.db_exec("DELETE FROM checkin_streaks WHERE user_id=?", (CHECKIN_USER,))
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (CHECKIN_USER,))
        missed = (datetime.now().date() - timedelta(days=2)).strftime("%Y-%m-%d")
        self.main.db_exec(
            "INSERT OR REPLACE INTO checkin_streaks (user_id, streak, last_checkin_date, last_reward_at, last_reward_streak) VALUES (?,?,?,?,?)",
            (CHECKIN_USER, 7, missed, self.main.created_at_now(), 7),
        )
        reset = self.growth.perform_checkin(CHECKIN_USER)
        self.assertEqual(reset.get("streak"), 1)
        row = self.main.db_query_one(
            "SELECT last_reward_streak FROM checkin_streaks WHERE user_id=?",
            (CHECKIN_USER,),
        )
        self.assertEqual(int(row[0] or 0), 0)
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (CHECKIN_USER,))
        stepped = reset
        for day_n in range(2, 8):
            prev = (datetime.now().date() - timedelta(days=1)).strftime("%Y-%m-%d")
            self.main.db_exec(
                "UPDATE checkin_streaks SET last_checkin_date=?, streak=? WHERE user_id=?",
                (prev, day_n - 1, CHECKIN_USER),
            )
            stepped = self.growth.perform_checkin(CHECKIN_USER)
            self.assertEqual(stepped.get("streak"), day_n, stepped)
        self.assertTrue(stepped.get("awarded"), stepped)

    def test_11_frontend_vip_discount_excludes_all_gift_packs(self):
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        js = "\n".join(
            [
                "let _userVip = {active: true, discount_pct: 3};",
                _extract_js_function(html, "isVipPackName"),
                _extract_js_function(html, "vipDiscountForPack"),
                rf"""
const gifts = {json.dumps(list(self.main.GIFT_PACKS), ensure_ascii=False)};
for (const gift of gifts) {{
  if (vipDiscountForPack(gift) !== 0) throw new Error('gift vip leak ' + gift);
}}
if (vipDiscountForPack('60 UC - 40 грн') !== 3) throw new Error('uc vip');
process.stdout.write('ok');
""",
            ]
        )
        result = subprocess.run(["node", "-e", js], check=False, capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        after, pct = self.plus.apply_vip_discount(VIP_POINTS_USER, GIFT_XMAS, 50)
        self.assertEqual(pct, 0)
        self.assertEqual(after, 50)
        after, pct = self.plus.apply_vip_discount(VIP_POINTS_USER, GIFT_APRIL, 50)
        self.assertEqual(pct, 0)

    def test_12_vip_packs_reject_points_discount(self):
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        buy_fn = html.split("async function buyVipPack(pack)", 1)[1].split("let _channelGateUrl", 1)[0]
        self.assertNotIn("preparePayPoints", buy_fn)
        submit = html.split("async function submitOrder()", 1)[1].split("async function verifyPaymentFromMiniApp()", 1)[0]
        self.assertIn("!vipPay", submit)
        self.main.db_exec("INSERT OR IGNORE INTO user_points (user_id, points) VALUES (?,?)", (VIP_POINTS_USER, 1000))
        self.main.db_exec("UPDATE user_points SET points=? WHERE user_id=?", (1000, VIP_POINTS_USER))
        status, order = self._user(
            "/api/submit-order",
            VIP_POINTS_USER,
            method="POST",
            body={
                "user_id": VIP_POINTS_USER,
                "username": "vippts",
                "pack": VIP1,
                "amount": self.main.get_effective_price(VIP1),
                "points_to_spend": 500,
            },
        )
        self.assertEqual(status, 200, order)
        self.assertEqual(int(order.get("final_price") or 0), self.main.get_effective_price(VIP1))
        self.assertEqual(int(order.get("points_used") or 0), 0)
        self.assertEqual(self.main.get_points(VIP_POINTS_USER), 1000)

    def test_13_min_amount_is_returned_and_enforced_for_small_bonuses(self):
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (MIN_AMOUNT_USER,))
        self._insert_bonus(MIN_AMOUNT_USER, "discount_small_5", 5, min_amount=100)
        status, payload = self._user(f"/api/bonuses?user_id={MIN_AMOUNT_USER}", MIN_AMOUNT_USER)
        self.assertEqual(status, 200, payload)
        small = [b for b in payload.get("bonuses") or [] if b.get("type") == "discount_small_5"]
        self.assertTrue(small)
        self.assertEqual(int(small[0].get("min_amount") or 0), 100)
        pct, src, _bid = self.main.get_user_discount(MIN_AMOUNT_USER, UC_PACK)
        self.assertEqual(pct, 0)
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        js = "\n".join(
            [
                "let prices = {'60 UC - 40 грн': 40, '1800 UC - 960 грн': 960};",
                _extract_js_function(html, "isVipPackName"),
                _extract_js_function(html, "getPackDiscount"),
                r"""
const small = [{type:'discount_small_5', min_amount:100}];
if (getPackDiscount('60 UC - 40 грн', small) !== 0) throw new Error('min_amount small');
const medium = [{type:'discount_medium_2', min_amount:100}];
if (getPackDiscount('1800 UC - 960 грн', medium) !== 2) throw new Error('min_amount medium ok');
process.stdout.write('ok');
""",
            ]
        )
        result = subprocess.run(["node", "-e", js], check=False, capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_14_profile_counts_mix_uc_total(self):
        self.assertEqual(self.growth.uc_amount_from_pack("🎮 Мікс UC: 60 UC + 325 UC (385 UC)"), 385)
        self.main.db_exec("DELETE FROM orders WHERE chat_id=?", (MIX_UC_USER,))
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("MIXUC385", "mix", "🎮 Мікс UC: 60 UC + 325 UC (385 UC)", "done", MIX_UC_USER, "51230014", self.main.created_at_now(), "200"),
        )
        status, profile = self._user(f"/api/profile?user_id={MIX_UC_USER}", MIX_UC_USER)
        self.assertEqual(status, 200, profile)
        self.assertEqual(int(profile.get("total_uc") or 0), 385)

        captured = {}

        class Msg:
            async def reply_text(self, text, **kwargs):
                captured["text"] = text

        class User:
            id = MIX_UC_USER
            username = "mix"

        class Upd:
            effective_user = User()
            message = Msg()

        asyncio.run(self.main.profile_command(Upd(), MagicMock()))
        self.assertIn("385 UC", captured.get("text", ""))

    def test_15_paid_spin_count_increments_only_after_approval(self):
        self.main.db_exec("DELETE FROM wheel_data WHERE user_id=?", (PAID_WHEEL_USER,))
        self.main.db_exec("DELETE FROM pending_wheel_spins WHERE user_id=?", (PAID_WHEEL_USER,))
        status, payload = self._user(
            "/api/wheel/spin-paid",
            PAID_WHEEL_USER,
            method="POST",
            body={"user_id": PAID_WHEEL_USER, "username": "paid"},
        )
        self.assertEqual(status, 200, payload)
        row = self.main.db_query_one("SELECT paid_spin_count FROM wheel_data WHERE user_id=?", (PAID_WHEEL_USER,))
        self.assertEqual(int((row[0] if row else 0) or 0), 0)
        spin = self.main.db_query_one(
            "SELECT id FROM pending_wheel_spins WHERE user_id=? AND status='pending' ORDER BY id DESC LIMIT 1",
            (PAID_WHEEL_USER,),
        )
        self.assertTrue(spin)
        status, approved = self._admin("/api/admin/approve-wheel", method="POST", body={"spin_id": spin[0]})
        self.assertEqual(status, 200, approved)
        row = self.main.db_query_one("SELECT paid_spin_count FROM wheel_data WHERE user_id=?", (PAID_WHEEL_USER,))
        self.assertEqual(int(row[0] or 0), 1)

    def test_16_create_promo_allows_single_pack_and_unrestricted_ranges(self):
        for code in ("ANYUC0", "ONLY60", "BADRANGE", "NEGUC"):
            self.main.db_exec("DELETE FROM promo_codes WHERE code=?", (code,))
        status, unrestricted = self._admin(
            "/api/admin/create-promo",
            method="POST",
            body={
                "code": "ANYUC0",
                "bonus_type": "discount_custom",
                "discount_pct": 3,
                "min_uc": 0,
                "max_uc": 0,
                "uses": 1,
            },
        )
        self.assertEqual(status, 200, unrestricted)
        self.assertTrue(unrestricted.get("ok"), unrestricted)
        status, single = self._admin(
            "/api/admin/create-promo",
            method="POST",
            body={
                "code": "ONLY60",
                "bonus_type": "discount_custom",
                "discount_pct": 4,
                "min_uc": 60,
                "max_uc": 60,
                "uses": 1,
            },
        )
        self.assertEqual(status, 200, single)
        status, bad = self._admin(
            "/api/admin/create-promo",
            method="POST",
            body={
                "code": "BADRANGE",
                "bonus_type": "discount_custom",
                "discount_pct": 4,
                "min_uc": 120,
                "max_uc": 60,
                "uses": 1,
            },
        )
        self.assertFalse(bad.get("ok"))
        status, negative = self._admin(
            "/api/admin/create-promo",
            method="POST",
            body={
                "code": "NEGUC",
                "bonus_type": "discount_custom",
                "discount_pct": 4,
                "min_uc": -1,
                "max_uc": 60,
                "uses": 1,
            },
        )
        self.assertFalse(negative.get("ok"))

    def test_17_admin_mutations_invalidate_profile_cache(self):
        self.main.update_user_profile(CACHE_USER, username="cache")
        self.main.db_exec("INSERT OR IGNORE INTO user_points (user_id, points) VALUES (?,0)", (CACHE_USER,))
        self.main.db_exec("UPDATE user_points SET points=0 WHERE user_id=?", (CACHE_USER,))
        self.main.invalidate_user_read_cache(CACHE_USER)
        status, profile = self._user(f"/api/profile?user_id={CACHE_USER}", CACHE_USER)
        self.assertEqual(status, 200, profile)
        cached = self.main.get_user_read_cache(CACHE_USER, "profile")
        self.assertIsNotNone(cached)
        status, adjusted = self._admin(
            "/api/admin/adjust-points",
            method="POST",
            body={"user_id": CACHE_USER, "delta": 25},
        )
        self.assertEqual(status, 200, adjusted)
        self.assertIsNone(self.main.get_user_read_cache(CACHE_USER, "profile"))
        status, profile2 = self._user(f"/api/profile?user_id={CACHE_USER}", CACHE_USER)
        self.assertEqual(int(profile2.get("points") or 0), 25)

        status, order = self._user(
            "/api/submit-order",
            CACHE_USER,
            method="POST",
            body={
                "user_id": CACHE_USER,
                "username": "cache",
                "pack": UC_PACK,
                "player_id": "51230017",
                "player_nick": "Cache",
                "amount": self.main.get_effective_price(UC_PACK),
            },
        )
        self.assertEqual(status, 200, order)
        self._user(f"/api/profile?user_id={CACHE_USER}", CACHE_USER)
        self.assertIsNotNone(self.main.get_user_read_cache(CACHE_USER, "profile"))
        self._admin("/api/admin/action", method="POST", body={"order_id": order["order_id"], "action": "ok"})
        self.assertIsNone(self.main.get_user_read_cache(CACHE_USER, "profile"))

        self._user(f"/api/profile?user_id={CACHE_USER}", CACHE_USER)
        self._admin("/api/admin/vip", method="POST", body={"user_id": CACHE_USER, "tier": 2, "action": "grant"})
        self.assertIsNone(self.main.get_user_read_cache(CACHE_USER, "profile"))

    def test_18_insert_or_replace_composite_pk_updates_on_postgres(self):
        sql = "INSERT OR REPLACE INTO monthly_leaderboard_rewards (month_key, user_id, rank, coupon_code, issued_at) VALUES (?,?,?,?,?)"
        adapted = _adapt_sql(sql)
        self.assertIn("ON CONFLICT (month_key, user_id) DO UPDATE SET", adapted)
        self.assertNotIn("ON CONFLICT DO NOTHING", adapted)
        sql2 = "INSERT OR REPLACE INTO channel_posts (kind, ref_id, posted_at) VALUES (?,?,?)"
        adapted2 = _adapt_sql(sql2)
        self.assertIn("ON CONFLICT (kind, ref_id) DO UPDATE SET", adapted2)
        sql3 = "INSERT OR REPLACE INTO vip_emperor_gifts (user_id, month_key, coupon_code, issued_at) VALUES (?,?,?,?)"
        adapted3 = _adapt_sql(sql3)
        self.assertIn("ON CONFLICT (user_id, month_key) DO UPDATE SET", adapted3)

    def test_19_checkout_ui_updates_pay_amount_and_cart_category(self):
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        refresh = _extract_js_function(html, "refreshPayPoints")
        self.assertIn("payAmt", refresh)
        self.assertIn("final_price", refresh)
        buy = _extract_js_function(html, "buyFromCart")
        self.assertNotIn("curCat = 'uc'", buy)
        self.assertIn("catalogCatForPack", html)
        js = "\n".join(
            [
                r"""
const CAT_FILTER = {
  uc: k => k.includes('UC') && !k.includes('Набір Підйом'),
  uc_small:  k => { const m = k.match(/^(\d+)\s*UC/); return m && parseInt(m[1]) <= 660; },
  uc_medium: k => { const m = k.match(/^(\d+)\s*UC/); return m && parseInt(m[1]) >= 1800 && parseInt(m[1]) <= 8100; },
  uc_large:  k => { const m = k.match(/^(\d+)\s*UC/); return m && parseInt(m[1]) >= 16200; },
  prime: k => k.includes('👑 Prime') && !k.includes('Plus'),
  primeplus: k => k.includes('Prime Plus'),
  rise: k => k.includes('⭐️ Набір Підйом'),
  rp: k => k.includes('Royal Pass (RP)') && !k.includes('Plus'),
  rpplus: k => k.includes('Royal Pass Plus') || k.includes('RP+'),
  bonuspass: k => k.includes('Бонус Пасс'),
};
""",
                _extract_js_function(html, "catalogCatForPack"),
                r"""
if (catalogCatForPack('👑 Royal Pass (RP) - 220 грн') !== 'rp') throw new Error('rp cat');
if (catalogCatForPack('👑 Prime 1 Місяць - 45 грн') !== 'prime') throw new Error('prime cat');
if (catalogCatForPack('60 UC - 40 грн') !== 'uc_small') throw new Error('uc cat');
process.stdout.write('ok');
""",
            ]
        )
        result = subprocess.run(["node", "-e", js], check=False, capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_20_duplicate_ok_does_not_resend_notifications(self):
        status, order = self._user(
            "/api/submit-order",
            OK_USER,
            method="POST",
            body={
                "user_id": OK_USER,
                "username": "okuser",
                "pack": UC_PACK,
                "player_id": "51230020",
                "player_nick": "Ok",
                "amount": self.main.get_effective_price(UC_PACK),
            },
        )
        self.assertEqual(status, 200, order)
        type(self).sent = []
        first = self._admin("/api/admin/action", method="POST", body={"order_id": order["order_id"], "action": "ok"})
        self.assertEqual(first[0], 200, first[1])
        first_notes = [item for item in self.sent if item["chat_id"] == OK_USER]
        self.assertTrue(first_notes)
        type(self).sent = []
        second = self._admin("/api/admin/action", method="POST", body={"order_id": order["order_id"], "action": "ok"})
        self.assertEqual(second[0], 200, second[1])
        self.assertIn("вже виконано", second[1].get("message", ""))
        second_notes = [item for item in self.sent if item["chat_id"] == OK_USER]
        self.assertFalse(second_notes)

    def test_21_wheel_prefers_daily_free_spin_before_extra_spin(self):
        uid = WHEEL_USER + 21
        self.main.db_exec("DELETE FROM wheel_data WHERE user_id=?", (uid,))
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (uid,))
        self._insert_bonus(uid, "extra_spin", 1)
        status, payload = self._user(
            "/api/wheel/spin-free",
            uid,
            method="POST",
            body={"user_id": uid, "username": "wheel2"},
        )
        self.assertEqual(status, 200, payload)
        extra = self.main.db_query_one(
            "SELECT used FROM user_bonuses WHERE user_id=? AND bonus_type='extra_spin'",
            (uid,),
        )
        self.assertEqual(int(extra[0] or 0), 0)
        wheel = self.main.db_query_one("SELECT last_free_spin FROM wheel_data WHERE user_id=?", (uid,))
        self.assertTrue(wheel and wheel[0])
        status, second = self._user(
            "/api/wheel/spin-free",
            uid,
            method="POST",
            body={"user_id": uid, "username": "wheel2"},
        )
        self.assertEqual(status, 200, second)
        extra = self.main.db_query_one(
            "SELECT used FROM user_bonuses WHERE user_id=? AND bonus_type='extra_spin'",
            (uid,),
        )
        self.assertEqual(int(extra[0] or 0), 1)

    def test_22_referral_attribution_only_for_new_users(self):
        self.main.update_user_profile(REF_OLD_USER, username="old")
        self.main.db_exec("DELETE FROM referrals WHERE referred_id=?", (REF_OLD_USER,))
        self.main.db_exec("DELETE FROM user_profile WHERE user_id=?", (REF_NEW_USER,))
        self.main.db_exec("DELETE FROM referrals WHERE referred_id=?", (REF_NEW_USER,))

        class Msg:
            async def reply_text(self, *args, **kwargs):
                return None

        class User:
            def __init__(self, uid):
                self.id = uid
                self.username = "ref"

        class Upd:
            def __init__(self, uid):
                self.effective_user = User(uid)
                self.message = Msg()

        class Ctx:
            def __init__(self, arg):
                self.args = [arg]

        asyncio.run(self.main.start(Upd(REF_OLD_USER), Ctx(f"ref_{REFERRER}")))
        self.assertFalse(self.main.db_query_one("SELECT referred_id FROM referrals WHERE referred_id=?", (REF_OLD_USER,)))
        asyncio.run(self.main.start(Upd(REF_NEW_USER), Ctx(f"ref_{REFERRER}")))
        row = self.main.db_query_one("SELECT referrer_id FROM referrals WHERE referred_id=?", (REF_NEW_USER,))
        self.assertTrue(row)
        self.assertEqual(int(row[0]), REFERRER)
        asyncio.run(self.main.start(Upd(REF_NEW_USER + 1), Ctx("ref_0")))
        self.assertFalse(self.main.db_query_one("SELECT referred_id FROM referrals WHERE referred_id=?", (REF_NEW_USER + 1,)))
        asyncio.run(self.main.start(Upd(REFERRER), Ctx(f"ref_{REFERRER}")))
        self.assertFalse(self.main.db_query_one("SELECT referred_id FROM referrals WHERE referred_id=?", (REFERRER,)))

    def test_23_order_lists_are_sorted_by_created_at_not_rowid(self):
        src = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertNotIn("ORDER BY rowid DESC", src)
        self.assertIn("ORDER BY created_at DESC, id DESC", src)
        older = "2026-01-01 10:00:00"
        newer = "2026-12-01 10:00:00"
        self.main.db_exec("DELETE FROM orders WHERE id IN (?,?)", ("OLDORDER1", "NEWORDER1"))
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("OLDORDER1", "ord", UC_PACK, "pending", OK_USER + 23, "51230023", older, "40"),
        )
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount) VALUES (?,?,?,?,?,?,?,?)",
            ("NEWORDER1", "ord", UC_PACK, "pending", OK_USER + 23, "51230023", newer, "40"),
        )
        self.main.db_exec("UPDATE orders SET player_nick=? WHERE id=?", ("moved", "OLDORDER1"))
        status, payload = self._user(f"/api/all-orders?user_id={OK_USER + 23}", OK_USER + 23)
        self.assertEqual(status, 200, payload)
        ids = [row["id"] for row in payload.get("orders") or []]
        self.assertEqual(ids[0], "NEWORDER1")
        self.assertIn("OLDORDER1", ids)


if __name__ == "__main__":
    unittest.main()
