#!/usr/bin/env python3
"""Regression tests for the second Mini App / shop audit (6 confirmed bugs)."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from auth_security import build_telegram_init_data  # noqa: E402

BOT_TOKEN = "123456:TESTTOKENFORSECURITYTESTS"
ADMIN_PASSWORD = "unit-test-admin-password"
OWNER_ID = 1440236609

UC_PACK = "60 UC - 40 грн"
UC_PACK_B = "325 UC - 195 грн"
RP_PACK = "👑 Royal Pass (RP) - 220 грн"
VIP1 = "VIP Сквад (30 днів) - 99 грн"

DONE_USER = 883001
CANCEL_USER = 883002
MIX_USER = 883003
BONUS_USER = 883004
REF_USER = 883005
POINTS_USER = 883006
PROMO_CHAT_USER = 883007
PROMO_CHAT_USER_B = 883008
WHEEL_USER = 883009
NOTIFY_USER = 883010
CHECKIN_USER = 883011
CHECKIN_RACE_USER = 883012
CACHE_USER = 883013
OK_CB_USER = 883014
NO_CB_USER = 883015
WDENY_USER = 883016
WDENY_DONE_USER = 883017
POINTS_ZERO_USER = 883018


def _signed_init_data(user_id: int) -> str:
    user = json.dumps({"id": user_id, "first_name": "Audit2", "username": "audit2"}, separators=(",", ":"))
    fields = {
        "auth_date": str(int(__import__("time").time())),
        "query_id": "AAEaudit2",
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


class _Msg:
    def __init__(self, text):
        self.text = text
        self.replies = []

    async def reply_text(self, text, **kwargs):
        self.replies.append(text)
        return None


class _User:
    def __init__(self, uid, username="tester"):
        self.id = uid
        self.username = username


class _ChatUpdate:
    def __init__(self, uid, text):
        self.effective_user = _User(uid)
        self.message = _Msg(text)


class _Query:
    def __init__(self, data, uid):
        self.data = data
        self.from_user = _User(uid, "admin")
        self.edits = []
        self.answers = []

    async def answer(self, *args, **kwargs):
        self.answers.append((args, kwargs))
        return None

    async def edit_message_text(self, text, **kwargs):
        self.edits.append(text)
        return None


class _CallbackUpdate:
    def __init__(self, query):
        self.callback_query = query


class _Bot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append({"chat_id": chat_id, "text": text})
        return None


class _Ctx:
    def __init__(self):
        self.bot = _Bot()


class AuditBugfixRound2Tests(unittest.TestCase):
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
        os.environ["DATA_DIR"] = "/tmp/nezuko-audit-bugfix-round2-tests"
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

    def _submit_uc(self, user_id, player_id="51231001", extra=None):
        body = {
            "user_id": user_id,
            "username": "audit2",
            "pack": UC_PACK,
            "player_id": player_id,
            "player_nick": "Audit2",
            "amount": self.main.get_effective_price(UC_PACK),
        }
        if extra:
            body.update(extra)
        return self._user("/api/submit-order", user_id, method="POST", body=body)

    def _insert_bonus(self, user_id, bonus_type="discount_small_5", pct=5):
        self.main.db_exec(
            "INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, min_uc, max_uc, min_amount, used, created_at) VALUES (?,?,?,?,?,?,0,?)",
            (user_id, bonus_type, pct, 0, 0, 0, self.main.created_at_now()),
        )
        row = self.main.db_query_one(
            "SELECT id FROM user_bonuses WHERE user_id=? AND used=0 ORDER BY id DESC LIMIT 1",
            (user_id,),
        )
        return int(row[0])

    def _advance_checkin(self, user_id, streak_before):
        yesterday = (datetime.now().date() - timedelta(days=1)).strftime("%Y-%m-%d")
        self.main.db_exec(
            "UPDATE checkin_streaks SET last_checkin_date=?, streak=? WHERE user_id=?",
            (yesterday, streak_before, user_id),
        )
        return self.growth.perform_checkin(user_id)

    def test_01_done_order_cannot_be_canceled_or_refunded(self):
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (DONE_USER,))
        self.main.db_exec("INSERT OR IGNORE INTO user_points (user_id, points) VALUES (?,?)", (DONE_USER, 0))
        self.main.db_exec("UPDATE user_points SET points=? WHERE user_id=?", (400, DONE_USER))
        bonus_id = self._insert_bonus(DONE_USER)
        price = self.plus.quote_pubg_order(DONE_USER, [UC_PACK], 5)["final_price"]
        status, order = self._submit_uc(DONE_USER, extra={"amount": price, "points_to_spend": 100})
        self.assertEqual(status, 200, order)
        order_id = order["order_id"]
        pts_after_order = self.main.get_points(DONE_USER)
        used = self.main.db_query_one("SELECT used FROM user_bonuses WHERE id=?", (bonus_id,))
        self.assertEqual(int(used[0] or 0), 1)

        ok_status, ok_payload = self._admin(
            "/api/admin/action",
            method="POST",
            body={"order_id": order_id, "action": "ok"},
        )
        self.assertEqual(ok_status, 200, ok_payload)
        row = self.main.db_query_one("SELECT status FROM orders WHERE id=?", (order_id,))
        self.assertEqual(row[0], "done")

        self.assertFalse(self.main.cancel_order_and_refund(order_id))
        no_status, no_payload = self._admin(
            "/api/admin/action",
            method="POST",
            body={"order_id": order_id, "action": "no"},
        )
        self.assertEqual(no_status, 200, no_payload)
        self.assertFalse(no_payload.get("ok"))
        self.assertIn("вже оброблено", no_payload.get("error", ""))
        row = self.main.db_query_one("SELECT status, refunded FROM orders WHERE id=?", (order_id,))
        self.assertEqual(row[0], "done")
        self.assertEqual(int(row[1] or 0), 0)
        restored = self.main.db_query_one("SELECT used FROM user_bonuses WHERE id=?", (bonus_id,))
        self.assertEqual(int(restored[0] or 0), 1)
        self.assertEqual(self.main.get_points(DONE_USER), pts_after_order)

        query = _Query(f"no_{order_id}", OWNER_ID)
        ctx = _Ctx()
        asyncio.run(self.main.callback(_CallbackUpdate(query), ctx))
        self.assertTrue(any("вже оброблено" in text for text in query.edits), query.edits)
        self.assertFalse(any(item["chat_id"] == DONE_USER for item in ctx.bot.sent))
        row = self.main.db_query_one("SELECT status FROM orders WHERE id=?", (order_id,))
        self.assertEqual(row[0], "done")

    def test_02_canceled_order_cannot_be_approved(self):
        status, order = self._submit_uc(CANCEL_USER, player_id="51231002")
        self.assertEqual(status, 200, order)
        order_id = order["order_id"]
        no_status, no_payload = self._admin(
            "/api/admin/action",
            method="POST",
            body={"order_id": order_id, "action": "no"},
        )
        self.assertEqual(no_status, 200, no_payload)
        self.assertTrue(no_payload.get("ok"), no_payload)
        row = self.main.db_query_one("SELECT status, refunded FROM orders WHERE id=?", (order_id,))
        self.assertEqual(row[0], "canceled")

        type(self).sent = []
        ok_status, ok_payload = self._admin(
            "/api/admin/action",
            method="POST",
            body={"order_id": order_id, "action": "ok"},
        )
        self.assertEqual(ok_status, 200, ok_payload)
        self.assertFalse(ok_payload.get("ok"))
        self.assertIn("вже оброблено", ok_payload.get("error", ""))
        row = self.main.db_query_one("SELECT status FROM orders WHERE id=?", (order_id,))
        self.assertEqual(row[0], "canceled")
        self.assertFalse([item for item in self.sent if item["chat_id"] == CANCEL_USER and "нараховано" in item["text"]])

        query = _Query(f"ok_{order_id}", OWNER_ID)
        ctx = _Ctx()
        asyncio.run(self.main.callback(_CallbackUpdate(query), ctx))
        self.assertTrue(any("вже оброблено" in text for text in query.edits), query.edits)
        row = self.main.db_query_one("SELECT status FROM orders WHERE id=?", (order_id,))
        self.assertEqual(row[0], "canceled")
        self.assertFalse(any(item["chat_id"] == CANCEL_USER for item in ctx.bot.sent))

        status, pending = self._submit_uc(OK_CB_USER, player_id="51231014")
        self.assertEqual(status, 200, pending)
        query_ok = _Query(f"ok_{pending['order_id']}", OWNER_ID)
        asyncio.run(self.main.callback(_CallbackUpdate(query_ok), _Ctx()))
        done = self.main.db_query_one("SELECT status FROM orders WHERE id=?", (pending["order_id"],))
        self.assertEqual(done[0], "done")
        query_ok_again = _Query(f"ok_{pending['order_id']}", OWNER_ID)
        asyncio.run(self.main.callback(_CallbackUpdate(query_ok_again), _Ctx()))
        self.assertTrue(any("вже виконано" in text or "вже оброблено" in text for text in query_ok_again.edits))

    def test_03_mix_packs_reject_vip_and_non_uc(self):
        vip_quote = self.plus.quote_pubg_order(MIX_USER, [UC_PACK, VIP1], 0)
        self.assertFalse(vip_quote.get("ok"), vip_quote)
        self.assertIn("UC-паки", vip_quote.get("error", ""))
        rp_quote = self.plus.quote_pubg_order(MIX_USER, [UC_PACK, RP_PACK], 0)
        self.assertFalse(rp_quote.get("ok"), rp_quote)

        status, vip_mix = self._user(
            "/api/submit-order",
            MIX_USER,
            method="POST",
            body={
                "user_id": MIX_USER,
                "username": "mix",
                "pack": "🎮 Мікс UC: 60 UC + VIP",
                "player_id": "51231003",
                "player_nick": "Mix",
                "amount": 1,
                "mix_packs": [UC_PACK, VIP1],
            },
        )
        self.assertEqual(status, 400, vip_mix)
        self.assertFalse(vip_mix.get("ok"))
        self.assertIn("UC-паки", vip_mix.get("error", ""))

        status, rp_mix = self._user(
            "/api/submit-order",
            MIX_USER,
            method="POST",
            body={
                "user_id": MIX_USER,
                "username": "mix",
                "pack": "🎮 Мікс UC: 60 UC + RP",
                "player_id": "51231003",
                "player_nick": "Mix",
                "amount": 1,
                "mix_packs": [UC_PACK, RP_PACK],
                "points_to_spend": 50,
            },
        )
        self.assertEqual(status, 400, rp_mix)
        self.assertIn("UC-паки", rp_mix.get("error", ""))
        orders = self.main.db_query("SELECT id FROM orders WHERE chat_id=?", (MIX_USER,))
        self.assertFalse(orders)

        expected = self.plus.quote_pubg_order(MIX_USER, [UC_PACK, UC_PACK_B], 0)["final_price"]
        status, ok_mix = self._user(
            "/api/submit-order",
            MIX_USER,
            method="POST",
            body={
                "user_id": MIX_USER,
                "username": "mix",
                "pack": "🎮 Мікс UC: 60 UC + 325 UC (385 UC)",
                "player_id": "51231003",
                "player_nick": "Mix",
                "amount": expected,
                "mix_packs": [UC_PACK, UC_PACK_B],
            },
        )
        self.assertEqual(status, 200, ok_mix)
        self.assertTrue(ok_mix.get("ok"), ok_mix)

    def test_04_atomic_bonus_ref_and_points_consumption(self):
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (BONUS_USER,))
        bonus_id = self._insert_bonus(BONUS_USER)
        first_consume = self.main._consume_checkout_discount(5, "promo", bonus_id)
        second_consume = self.main._consume_checkout_discount(5, "promo", bonus_id)
        self.assertEqual(first_consume, (True, bonus_id, 0))
        self.assertEqual(second_consume[0], False)
        self.main.db_exec("UPDATE user_bonuses SET used=0 WHERE id=?", (bonus_id,))
        price = self.plus.quote_pubg_order(BONUS_USER, [UC_PACK], 5)["final_price"]
        results = []
        barrier = threading.Barrier(2)

        def submit_bonus():
            barrier.wait()
            status, payload = self._submit_uc(
                BONUS_USER,
                player_id="51231004",
                extra={"amount": price},
            )
            results.append((status, payload.get("ok"), payload.get("error"), payload.get("order_id")))

        threads = [threading.Thread(target=submit_bonus) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        used = self.main.db_query_one("SELECT used FROM user_bonuses WHERE id=?", (bonus_id,))
        self.assertEqual(int(used[0] or 0), 1)
        discounted_orders = self.main.db_query(
            "SELECT id FROM orders WHERE chat_id=? AND bonus_id=?",
            (BONUS_USER, bonus_id),
        )
        self.assertEqual(len(discounted_orders), 1, results)
        self.assertTrue(any(item[1] for item in results), results)

        self.main.db_exec("DELETE FROM ref_discounts WHERE user_id=?", (REF_USER,))
        self.main.db_exec(
            "INSERT INTO ref_discounts (user_id, created_at) VALUES (?,?)",
            (REF_USER, self.main.created_at_now()),
        )
        ref_row = self.main.db_query_one("SELECT id FROM ref_discounts WHERE user_id=?", (REF_USER,))
        first_ref = self.main._consume_checkout_discount(1, "ref", ref_row[0])
        second_ref = self.main._consume_checkout_discount(1, "ref", ref_row[0])
        self.assertEqual(first_ref, (True, None, 1))
        self.assertEqual(second_ref[0], False)
        self.main.db_exec(
            "INSERT INTO ref_discounts (user_id, created_at) VALUES (?,?)",
            (REF_USER, self.main.created_at_now()),
        )
        ref_price = self.plus.quote_pubg_order(REF_USER, [UC_PACK], 1)["final_price"]
        ref_results = []
        ref_barrier = threading.Barrier(2)

        def submit_ref():
            ref_barrier.wait()
            status, payload = self._submit_uc(
                REF_USER,
                player_id="51231005",
                extra={"amount": ref_price},
            )
            ref_results.append((status, payload.get("ok"), payload.get("order_id")))

        threads = [threading.Thread(target=submit_ref) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertFalse(self.main.db_query_one("SELECT id FROM ref_discounts WHERE user_id=?", (REF_USER,)))
        ref_discounted = self.main.db_query(
            "SELECT id FROM orders WHERE chat_id=? AND ref_discount_used=1",
            (REF_USER,),
        )
        self.assertEqual(len(ref_discounted), 1, ref_results)
        self.assertTrue(any(item[1] for item in ref_results), ref_results)

        self.growth.save_growth_settings({"points_discount_cap_pct": 15, "points_per_uah": 10})
        self.main.db_exec("INSERT OR IGNORE INTO user_points (user_id, points) VALUES (?,?)", (POINTS_USER, 0))
        self.main.db_exec("UPDATE user_points SET points=? WHERE user_id=?", (50, POINTS_USER))
        quote = self.growth.points_discount_quote(POINTS_USER, self.main.get_effective_price(UC_PACK), 50)
        self.assertGreater(quote["points_used"], 0)
        first = self.growth.apply_points_discount(POINTS_USER, self.main.get_effective_price(UC_PACK), 50)
        self.assertTrue(first.get("ok"), first)
        self.assertEqual(self.main.get_points(POINTS_USER), 50 - int(first["points_used"]))
        second = self.growth.apply_points_discount(POINTS_USER, self.main.get_effective_price(UC_PACK), 50)
        self.assertFalse(second.get("ok"), second)
        self.assertEqual(second.get("error"), "Недостатньо балів")
        self.assertEqual(int(second.get("points_used") or 0), 0)
        self.assertGreaterEqual(self.main.get_points(POINTS_USER), 0)

        self.main.db_exec("UPDATE user_points SET points=? WHERE user_id=?", (50, POINTS_USER))
        deduct_results = []
        deduct_barrier = threading.Barrier(2)

        def deduct():
            deduct_barrier.wait()
            deduct_results.append(
                self.growth.apply_points_discount(POINTS_USER, self.main.get_effective_price(UC_PACK), 50)
            )

        threads = [threading.Thread(target=deduct) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        spent = [item for item in deduct_results if int(item.get("points_used") or 0) > 0 and item.get("ok")]
        failed = [item for item in deduct_results if item.get("ok") is False]
        self.assertEqual(len(spent), 1, deduct_results)
        self.assertEqual(len(failed), 1, deduct_results)
        self.assertGreaterEqual(self.main.get_points(POINTS_USER), 0)
        self.assertEqual(self.main.get_points(POINTS_USER), 50 - int(spent[0]["points_used"]))

        self.main.db_exec("UPDATE user_points SET points=? WHERE user_id=?", (50, POINTS_USER))
        amount = self.main.get_effective_price(UC_PACK)
        point_results = []
        points_barrier = threading.Barrier(2)

        def submit_points():
            points_barrier.wait()
            status, payload = self._submit_uc(
                POINTS_USER,
                player_id="51231006",
                extra={"amount": amount, "points_to_spend": 50},
            )
            point_results.append((status, payload.get("ok"), payload.get("points_used")))

        threads = [threading.Thread(target=submit_points) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertGreaterEqual(self.main.get_points(POINTS_USER), 0)
        spent_orders = self.main.db_query(
            "SELECT points_used FROM orders WHERE chat_id=? AND COALESCE(points_used,0) > 0",
            (POINTS_USER,),
        )
        self.assertEqual(len(spent_orders), 1, point_results)
        ok_orders = [item for item in point_results if item[0] == 200 and item[1]]
        conflict = [item for item in point_results if item[0] == 409]
        self.assertEqual(len(ok_orders), 1, point_results)
        self.assertEqual(len(conflict), 1, point_results)
        all_orders = self.main.db_query("SELECT id FROM orders WHERE chat_id=?", (POINTS_USER,))
        self.assertEqual(len(all_orders), 1, point_results)

        self.main.db_exec("DELETE FROM orders WHERE chat_id=?", (POINTS_ZERO_USER,))
        self.main.db_exec("INSERT OR IGNORE INTO user_points (user_id, points) VALUES (?,?)", (POINTS_ZERO_USER, 0))
        self.main.db_exec("UPDATE user_points SET points=? WHERE user_id=?", (50, POINTS_ZERO_USER))
        first_status, first_order = self._submit_uc(
            POINTS_ZERO_USER,
            player_id="51231018",
            extra={"amount": amount, "points_to_spend": 50},
        )
        self.assertEqual(first_status, 200, first_order)
        self.assertGreater(int(first_order.get("points_used") or 0), 0)
        self.assertEqual(self.main.get_points(POINTS_ZERO_USER), 0)
        second_status, second_order = self._submit_uc(
            POINTS_ZERO_USER,
            player_id="51231019",
            extra={"amount": amount, "points_to_spend": 50},
        )
        self.assertEqual(second_status, 409, second_order)
        self.assertFalse(second_order.get("ok"), second_order)
        self.assertIn("балів", second_order.get("error", ""))
        zero_orders = self.main.db_query("SELECT id FROM orders WHERE chat_id=?", (POINTS_ZERO_USER,))
        self.assertEqual(len(zero_orders), 1, second_order)
        direct_zero = self.growth.apply_points_discount(POINTS_ZERO_USER, amount, 50)
        self.assertFalse(direct_zero.get("ok"), direct_zero)
        self.assertEqual(direct_zero.get("error"), "Недостатньо балів")

    def test_05_wait_promo_code_is_atomic_and_invalidates_cache(self):
        self.main.db_exec("DELETE FROM promo_codes WHERE code=?", ("CHATONCE",))
        self.main.db_exec("DELETE FROM used_promo_codes WHERE code=?", ("CHATONCE",))
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id IN (?,?)", (PROMO_CHAT_USER, PROMO_CHAT_USER_B))
        self.main.db_exec(
            "INSERT OR REPLACE INTO promo_codes (code, bonus_type, bonus_value, uses_left, total_uses, created_at) VALUES (?,?,?,?,?,?)",
            ("CHATONCE", "discount_small_1", 1, 1, 1, self.main.created_at_now()),
        )
        self._user(f"/api/profile?user_id={CACHE_USER}", CACHE_USER)
        self.main.db_exec("DELETE FROM used_promo_codes WHERE user_id=?", (CACHE_USER,))
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (CACHE_USER,))
        self._user(f"/api/profile?user_id={CACHE_USER}", CACHE_USER)
        self.assertIsNotNone(self.main.get_user_read_cache(CACHE_USER, "profile"))

        self.main.user_states[CACHE_USER] = "WAIT_PROMO_CODE"
        cache_upd = _ChatUpdate(CACHE_USER, "CHATONCE")
        asyncio.run(self.main.handle_message(cache_upd, MagicMock()))
        self.assertTrue(any("активовано" in text for text in cache_upd.message.replies), cache_upd.message.replies)
        self.assertIsNone(self.main.get_user_read_cache(CACHE_USER, "profile"))
        left = self.main.db_query_one("SELECT uses_left FROM promo_codes WHERE code=?", ("CHATONCE",))
        self.assertEqual(int(left[0]), 0)

        self.main.db_exec(
            "INSERT OR REPLACE INTO promo_codes (code, bonus_type, bonus_value, uses_left, total_uses, created_at) VALUES (?,?,?,?,?,?)",
            ("CHATRACE", "discount_small_1", 1, 1, 1, self.main.created_at_now()),
        )
        self.main.db_exec("DELETE FROM used_promo_codes WHERE code=?", ("CHATRACE",))
        replies = []

        def redeem(uid):
            self.main.user_states[uid] = "WAIT_PROMO_CODE"
            upd = _ChatUpdate(uid, "CHATRACE")
            asyncio.run(self.main.handle_message(upd, MagicMock()))
            replies.append((uid, list(upd.message.replies)))

        t1 = threading.Thread(target=redeem, args=(PROMO_CHAT_USER,))
        t2 = threading.Thread(target=redeem, args=(PROMO_CHAT_USER_B,))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        wins = [item for item in replies if any("активовано" in text for text in item[1])]
        self.assertEqual(len(wins), 1, replies)
        bonuses = self.main.db_query(
            "SELECT user_id FROM user_bonuses WHERE user_id IN (?,?) AND bonus_type=?",
            (PROMO_CHAT_USER, PROMO_CHAT_USER_B, "discount_small_1"),
        )
        self.assertEqual(len(bonuses), 1, bonuses)
        left = self.main.db_query_one("SELECT uses_left FROM promo_codes WHERE code=?", ("CHATRACE",))
        self.assertEqual(int(left[0]), 0)

        self.main.user_states[PROMO_CHAT_USER] = "WAIT_PROMO_CODE"
        again = _ChatUpdate(PROMO_CHAT_USER, "CHATRACE")
        asyncio.run(self.main.handle_message(again, MagicMock()))
        self.assertTrue(any("Вже використано" in text or "вичерпано" in text for text in again.message.replies), again.message.replies)

    def test_06_paid_wheel_double_approval_is_rejected(self):
        self.main.db_exec("DELETE FROM wheel_data WHERE user_id=?", (WHEEL_USER,))
        self.main.db_exec("DELETE FROM pending_wheel_spins WHERE user_id=?", (WHEEL_USER,))
        status, payload = self._user(
            "/api/wheel/spin-paid",
            WHEEL_USER,
            method="POST",
            body={"user_id": WHEEL_USER, "username": "paid2"},
        )
        self.assertEqual(status, 200, payload)
        spin = self.main.db_query_one(
            "SELECT id FROM pending_wheel_spins WHERE user_id=? AND status='pending' ORDER BY id DESC LIMIT 1",
            (WHEEL_USER,),
        )
        self.assertTrue(spin)
        spin_id = spin[0]
        first = self._admin("/api/admin/approve-wheel", method="POST", body={"spin_id": spin_id})
        self.assertEqual(first[0], 200, first[1])
        self.assertTrue(first[1].get("ok"), first[1])
        count = self.main.db_query_one("SELECT paid_spin_count FROM wheel_data WHERE user_id=?", (WHEEL_USER,))
        self.assertEqual(int(count[0] or 0), 1)

        second = self._admin("/api/admin/approve-wheel", method="POST", body={"spin_id": spin_id})
        self.assertEqual(second[0], 200, second[1])
        self.assertFalse(second[1].get("ok"), second[1])
        self.assertIn("оброблено", second[1].get("error", ""))
        count = self.main.db_query_one("SELECT paid_spin_count FROM wheel_data WHERE user_id=?", (WHEEL_USER,))
        self.assertEqual(int(count[0] or 0), 1)

        query = _Query(f"wspin_{spin_id}", OWNER_ID)
        asyncio.run(self.main.callback(_CallbackUpdate(query), _Ctx()))
        self.assertTrue(any("вже оброблено" in text for text in query.edits), query.edits)
        count = self.main.db_query_one("SELECT paid_spin_count FROM wheel_data WHERE user_id=?", (WHEEL_USER,))
        self.assertEqual(int(count[0] or 0), 1)

        self.main.db_exec("DELETE FROM pending_wheel_spins WHERE user_id=?", (WHEEL_USER + 1,))
        self.main.db_exec(
            "INSERT INTO pending_wheel_spins (user_id, username, created_at, status) VALUES (?,?,?,?)",
            (WHEEL_USER + 1, "race", self.main.created_at_now(), "pending"),
        )
        race_spin = self.main.db_query_one(
            "SELECT id FROM pending_wheel_spins WHERE user_id=? ORDER BY id DESC LIMIT 1",
            (WHEEL_USER + 1,),
        )
        race_results = []

        def approve():
            race_results.append(self._admin("/api/admin/approve-wheel", method="POST", body={"spin_id": race_spin[0]}))

        threads = [threading.Thread(target=approve) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        wins = [item for item in race_results if item[1].get("ok")]
        self.assertEqual(len(wins), 1, race_results)
        race_count = self.main.db_query_one("SELECT paid_spin_count FROM wheel_data WHERE user_id=?", (WHEEL_USER + 1,))
        self.assertEqual(int((race_count[0] if race_count else 0) or 0), 1)

        query_race = _Query(f"wspin_{race_spin[0]}", OWNER_ID)
        asyncio.run(self.main.callback(_CallbackUpdate(query_race), _Ctx()))
        self.assertTrue(any("вже оброблено" in text for text in query_race.edits), query_race.edits)

    def test_06b_wdeny_does_not_overwrite_processed_spin(self):
        self.main.db_exec("DELETE FROM pending_wheel_spins WHERE user_id IN (?,?)", (WDENY_USER, WDENY_DONE_USER))
        self.main.db_exec("DELETE FROM wheel_data WHERE user_id=?", (WDENY_DONE_USER,))
        self.main.db_exec(
            "INSERT INTO pending_wheel_spins (user_id, username, created_at, status) VALUES (?,?,?,?)",
            (WDENY_DONE_USER, "donewheel", self.main.created_at_now(), "pending"),
        )
        done_spin = self.main.db_query_one(
            "SELECT id FROM pending_wheel_spins WHERE user_id=? ORDER BY id DESC LIMIT 1",
            (WDENY_DONE_USER,),
        )
        approved = self._admin("/api/admin/approve-wheel", method="POST", body={"spin_id": done_spin[0]})
        self.assertEqual(approved[0], 200, approved[1])
        self.assertTrue(approved[1].get("ok"), approved[1])
        done_status = self.main.db_query_one("SELECT status FROM pending_wheel_spins WHERE id=?", (done_spin[0],))
        self.assertEqual(done_status[0], "done")

        deny_done_ctx = _Ctx()
        deny_done = _Query(f"wdeny_{done_spin[0]}", OWNER_ID)
        asyncio.run(self.main.callback(_CallbackUpdate(deny_done), deny_done_ctx))
        self.assertTrue(any("вже оброблено" in text for text in deny_done.edits), deny_done.edits)
        after_done = self.main.db_query_one("SELECT status FROM pending_wheel_spins WHERE id=?", (done_spin[0],))
        self.assertEqual(after_done[0], "done")
        self.assertFalse(deny_done_ctx.bot.sent, deny_done_ctx.bot.sent)

        self.main.db_exec(
            "INSERT INTO pending_wheel_spins (user_id, username, created_at, status) VALUES (?,?,?,?)",
            (WDENY_USER, "denywheel", self.main.created_at_now(), "pending"),
        )
        deny_spin = self.main.db_query_one(
            "SELECT id FROM pending_wheel_spins WHERE user_id=? ORDER BY id DESC LIMIT 1",
            (WDENY_USER,),
        )
        first_ctx = _Ctx()
        first_deny = _Query(f"wdeny_{deny_spin[0]}", OWNER_ID)
        asyncio.run(self.main.callback(_CallbackUpdate(first_deny), first_ctx))
        self.assertTrue(any("відхилено" in text for text in first_deny.edits), first_deny.edits)
        denied_status = self.main.db_query_one("SELECT status FROM pending_wheel_spins WHERE id=?", (deny_spin[0],))
        self.assertEqual(denied_status[0], "denied")
        self.assertEqual(len(first_ctx.bot.sent), 1, first_ctx.bot.sent)

        second_ctx = _Ctx()
        second_deny = _Query(f"wdeny_{deny_spin[0]}", OWNER_ID)
        asyncio.run(self.main.callback(_CallbackUpdate(second_deny), second_ctx))
        self.assertTrue(any("вже оброблено" in text for text in second_deny.edits), second_deny.edits)
        still_denied = self.main.db_query_one("SELECT status FROM pending_wheel_spins WHERE id=?", (deny_spin[0],))
        self.assertEqual(still_denied[0], "denied")
        self.assertFalse(second_ctx.bot.sent, second_ctx.bot.sent)

    def test_07_duplicate_cancel_does_not_renotify(self):
        status, order = self._submit_uc(NOTIFY_USER, player_id="51231010")
        self.assertEqual(status, 200, order)
        order_id = order["order_id"]
        type(self).sent = []
        first = self._admin("/api/admin/action", method="POST", body={"order_id": order_id, "action": "no"})
        self.assertEqual(first[0], 200, first[1])
        self.assertTrue(first[1].get("ok"), first[1])
        first_notes = [item for item in self.sent if item["chat_id"] == NOTIFY_USER]
        self.assertTrue(first_notes)
        type(self).sent = []
        second = self._admin("/api/admin/action", method="POST", body={"order_id": order_id, "action": "no"})
        self.assertEqual(second[0], 200, second[1])
        self.assertFalse(second[1].get("ok"), second[1])
        self.assertIn("вже оброблено", second[1].get("error", ""))
        second_notes = [item for item in self.sent if item["chat_id"] == NOTIFY_USER]
        self.assertFalse(second_notes)

        status, pending = self._submit_uc(NO_CB_USER, player_id="51231015")
        self.assertEqual(status, 200, pending)
        query = _Query(f"no_{pending['order_id']}", OWNER_ID)
        ctx = _Ctx()
        asyncio.run(self.main.callback(_CallbackUpdate(query), ctx))
        self.assertEqual(len([item for item in ctx.bot.sent if item["chat_id"] == NO_CB_USER]), 1)
        query_again = _Query(f"no_{pending['order_id']}", OWNER_ID)
        ctx_again = _Ctx()
        asyncio.run(self.main.callback(_CallbackUpdate(query_again), ctx_again))
        self.assertTrue(any("вже оброблено" in text for text in query_again.edits), query_again.edits)
        self.assertFalse(ctx_again.bot.sent)

    def test_08_checkin_awards_every_goal_days_and_is_atomic(self):
        self.growth.save_growth_settings({"checkin_goal_days": 7, "checkin_bonus_pct": 3, "checkin_min_order": 100})
        self.main.db_exec("DELETE FROM checkin_streaks WHERE user_id=?", (CHECKIN_USER,))
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (CHECKIN_USER,))
        first = self.growth.perform_checkin(CHECKIN_USER)
        self.assertEqual(first.get("streak"), 1)
        awarded_days = []
        for day_n in range(2, 15):
            result = self._advance_checkin(CHECKIN_USER, day_n - 1)
            self.assertEqual(result.get("streak"), day_n, result)
            if result.get("awarded"):
                awarded_days.append(day_n)
        self.assertEqual(awarded_days, [7, 14])
        bonuses = self.main.db_query(
            "SELECT id FROM user_bonuses WHERE user_id=? AND bonus_type=?",
            (CHECKIN_USER, "discount_custom_3"),
        )
        self.assertEqual(len(bonuses), 2)
        row = self.main.db_query_one(
            "SELECT last_reward_streak FROM checkin_streaks WHERE user_id=?",
            (CHECKIN_USER,),
        )
        self.assertEqual(int(row[0] or 0), 14)

        self.main.db_exec("DELETE FROM checkin_streaks WHERE user_id=?", (CHECKIN_RACE_USER,))
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (CHECKIN_RACE_USER,))
        yesterday = (datetime.now().date() - timedelta(days=1)).strftime("%Y-%m-%d")
        self.main.db_exec(
            "INSERT INTO checkin_streaks (user_id, streak, last_checkin_date, last_reward_at, last_reward_streak) VALUES (?,?,?,?,?)",
            (CHECKIN_RACE_USER, 6, yesterday, "", 0),
        )
        race_results = []

        def checkin():
            race_results.append(self.growth.perform_checkin(CHECKIN_RACE_USER))

        threads = [threading.Thread(target=checkin) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        awarded = [item for item in race_results if item.get("awarded")]
        already = [item for item in race_results if item.get("already")]
        self.assertEqual(len(awarded), 1, race_results)
        self.assertEqual(len(already), 1, race_results)
        bonuses = self.main.db_query(
            "SELECT id FROM user_bonuses WHERE user_id=? AND bonus_type=?",
            (CHECKIN_RACE_USER, "discount_custom_3"),
        )
        self.assertEqual(len(bonuses), 1)
        streak_row = self.main.db_query_one(
            "SELECT streak, last_reward_streak FROM checkin_streaks WHERE user_id=?",
            (CHECKIN_RACE_USER,),
        )
        self.assertEqual(int(streak_row[0] or 0), 7)
        self.assertEqual(int(streak_row[1] or 0), 7)

        first_race_user = CHECKIN_RACE_USER + 7
        self.main.db_exec("DELETE FROM checkin_streaks WHERE user_id=?", (first_race_user,))
        insert_results = []

        def first_checkin():
            insert_results.append(self.growth.perform_checkin(first_race_user))

        threads = [threading.Thread(target=first_checkin) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        fresh = [item for item in insert_results if not item.get("already")]
        self.assertEqual(len(fresh), 1, insert_results)
        rows = self.main.db_query("SELECT streak FROM checkin_streaks WHERE user_id=?", (first_race_user,))
        self.assertEqual(len(rows), 1)
        self.assertEqual(int(rows[0][0] or 0), 1)


if __name__ == "__main__":
    unittest.main()
