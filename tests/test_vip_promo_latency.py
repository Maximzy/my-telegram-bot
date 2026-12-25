#!/usr/bin/env python3
"""VIP Emperor gift, unrestricted promos, VIP checkout, and query-latency fixes."""
from __future__ import annotations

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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from auth_security import build_telegram_init_data  # noqa: E402

BOT_TOKEN = "123456:TESTTOKENFORSECURITYTESTS"
ADMIN_PASSWORD = "unit-test-admin-password"
OWNER_ID = 1440236609
EMP_USER = 882001
SPIN_USER = 882002
WHEEL_VIP = 882003
CASH_USER = 882004
DOWN_USER = 882005
PROMO_USER = 882006
RP_USER = 882007
VIP_BUYER = 882008
MIX_USER = 882009
DISC_USER = 882010
UC_PACK = "60 UC - 40 грн"
UC_PACK_B = "325 UC - 200 грн"
RP_PACK = "👑 Royal Pass (RP) - 220 грн"
PRIME_PACK = "👑 Prime 1 Місяць - 45 грн"
VIP1 = "VIP Сквад (30 днів) - 99 грн"
VIP3 = "VIP Імператор (30 днів) - 349 грн"


def _signed_init_data(user_id: int) -> str:
    user = json.dumps({"id": user_id, "first_name": "Vip", "username": "vippromo"}, separators=(",", ":"))
    fields = {
        "auth_date": str(int(__import__("time").time())),
        "query_id": "AAEvippromo",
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


class _QueryCounter:
    def __init__(self, main_mod):
        self.main = main_mod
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
        return self

    def __exit__(self, exc_type, exc, tb):
        self.main.db_query = self._orig_query
        self.main.db_query_one = self._orig_one
        self.main.db_exec = self._orig_exec
        return False


class FakePgRaw:
    def __init__(self):
        self.autocommit = False
        self.rollbacks = 0
        self.commits = 0
        self.closed = 0
        self.statements = []

    def cursor(self):
        return FakePgCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = 1


class FakePgCursor:
    def __init__(self, conn):
        self._conn = conn
        self.lastrowid = 1
        self.rowcount = 1
        self._rows = [(1,)]

    def execute(self, sql, params=()):
        self._conn.statements.append((sql, bool(self._conn.autocommit)))
        return self

    def fetchone(self):
        return self._rows[0]

    def fetchall(self):
        return list(self._rows)

    def close(self):
        return None


class FakePgWrapper:
    def __init__(self, raw):
        self._conn = raw

    def cursor(self):
        return FakePgCursor(self._conn)

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        return self._conn.rollback()


class VipPromoLatencyTests(unittest.TestCase):
    server = None
    thread = None
    base = None
    main = None
    plus = None
    token = None

    @classmethod
    def setUpClass(cls):
        os.environ["TELEGRAM_BOT_TOKEN"] = BOT_TOKEN
        os.environ["ADMIN_PASSWORD"] = ADMIN_PASSWORD
        os.environ["DISABLE_BOT"] = "1"
        os.environ["OWNER_ID"] = str(OWNER_ID)
        os.environ.setdefault("DATA_DIR", "/tmp/nezuko-vip-promo-latency-tests")
        os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
        os.chdir(ROOT)
        import main as main_mod
        import shop_plus as plus_mod

        cls.main = main_mod
        cls.plus = plus_mod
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
        self.main.invalidate_prices_cache()
        self.main.invalidate_all_read_caches()
        self.plus.invalidate_settings_derived_caches()
        self.plus.stop_happy_hour()

    def _user(self, path, user_id, method="GET", body=None):
        return _http_json(
            f"{self.base}{path}",
            method=method,
            body=body,
            headers={"X-Telegram-Init-Data": _signed_init_data(user_id)},
        )

    def _insert_bonus(self, user_id, bonus_type, pct, min_uc=0, max_uc=0, min_amount=0):
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (user_id,))
        try:
            self.main.db_exec(
                "INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, min_uc, max_uc, min_amount, used, created_at) VALUES (?,?,?,?,?,?,0,?)",
                (user_id, bonus_type, pct, min_uc, max_uc, min_amount, self.main.created_at_now()),
            )
        except Exception:
            self.main.db_exec(
                "INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, min_uc, max_uc, used, created_at) VALUES (?,?,?,?,?,0,?)",
                (user_id, bonus_type, pct, min_uc, max_uc, self.main.created_at_now()),
            )

    def test_emperor_gift_promo_is_three_percent(self):
        self.plus.revoke_vip(EMP_USER)
        self.main.db_exec("DELETE FROM vip_emperor_gifts WHERE user_id=?", (EMP_USER,))
        self.main.db_exec("DELETE FROM used_promo_codes WHERE user_id=?", (EMP_USER,))
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (EMP_USER,))
        granted = self.plus.grant_vip(EMP_USER, 3, days=30, source="admin")
        self.assertTrue(granted.get("ok"), granted)
        code = self.plus.maybe_issue_emperor_gift(EMP_USER)
        self.assertTrue(code)
        row = self.main.db_query_one(
            "SELECT bonus_type, bonus_value FROM promo_codes WHERE code=?",
            (code,),
        )
        self.assertEqual(row[0], "discount_custom_3")
        self.assertEqual(int(row[1]), 3)
        catalog = self.plus.vip_public_catalog()
        emperor = next(item for item in catalog if item["tier"] == 3)
        blob = " ".join([emperor.get("presentation") or "", " ".join(emperor.get("perks") or [])])
        self.assertIn("−3%", blob)
        self.assertNotIn("−5%", blob)
        src = Path(self.plus.__file__).read_text(encoding="utf-8")
        self.assertIn('discount_custom_3', src)
        self.assertIn("подарунковий промокод −3%", src)

        status, activated = self._user(
            "/api/promo",
            EMP_USER,
            method="POST",
            body={"user_id": EMP_USER, "code": code},
        )
        self.assertEqual(status, 200, activated)
        self.assertTrue(activated.get("ok"), activated)
        self.assertIn("на будь-який пак", activated.get("message", ""))
        self.assertNotIn("0–0 UC", activated.get("message", ""))

        status, bonuses = self._user(f"/api/bonuses?user_id={EMP_USER}", EMP_USER)
        self.assertEqual(status, 200, bonuses)
        custom = [b for b in bonuses.get("bonuses") or [] if str(b.get("type", "")).startswith("discount_custom_")]
        self.assertTrue(custom)
        self.assertEqual(custom[0]["type"], "discount_custom_3")
        self.assertIn("на будь-який пак", custom[0]["name"])
        self.assertNotIn("0–0 UC", custom[0]["name"])
        self.assertIn("min_amount", custom[0])

    def test_unrestricted_custom_discount_applies_to_uc_rp_prime_and_mix(self):
        self._insert_bonus(PROMO_USER, "discount_custom_3", 3, 0, 0, 0)
        pct, src, _bid = self.main.get_user_discount(PROMO_USER, UC_PACK)
        self.assertEqual((pct, src), (3, "promo"))
        pct, src, _bid = self.main.get_user_discount(PROMO_USER, RP_PACK)
        self.assertEqual((pct, src), (3, "promo"))
        pct, src, _bid = self.main.get_user_discount(PROMO_USER, PRIME_PACK)
        self.assertEqual((pct, src), (3, "promo"))
        pct, src, _bid = self.main.get_user_discount(PROMO_USER, VIP1)
        self.assertEqual(pct, 0)

        uc_price = self.main.get_effective_price(UC_PACK)
        rp_price = self.main.get_effective_price(RP_PACK)
        uc_quote = self.plus.quote_pubg_order(PROMO_USER, [UC_PACK], 3)
        rp_quote = self.plus.quote_pubg_order(PROMO_USER, [RP_PACK], 3)
        self.assertEqual(uc_quote["final_price"], max(1, int(uc_price * 97 / 100)))
        self.assertEqual(rp_quote["final_price"], max(1, int(rp_price * 97 / 100)))

        mix_quote = self.plus.quote_pubg_order(MIX_USER, [UC_PACK, UC_PACK_B], 3)
        first = max(1, int(self.main.get_effective_price(UC_PACK) * 97 / 100))
        second = self.main.get_effective_price(UC_PACK_B)
        self.assertEqual(mix_quote["final_price"], first + second)

        self._insert_bonus(RP_USER, "discount_custom_3", 3, 0, 0, 0)
        expected = self.plus.quote_pubg_order(RP_USER, [RP_PACK], 3)["final_price"]
        status, order = self._user(
            "/api/submit-order",
            RP_USER,
            method="POST",
            body={
                "user_id": RP_USER,
                "username": "rp",
                "pack": RP_PACK,
                "player_id": "51239991",
                "player_nick": "RpPromo",
                "amount": expected,
            },
        )
        self.assertEqual(status, 200, order)
        self.assertEqual(order.get("final_price"), expected)
        self.assertGreaterEqual(int(order.get("discount") or 0), 3)

        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        js = "\n".join(
            [
                "let prices = {'60 UC - 40 грн': 40, '👑 Royal Pass (RP) - 220 грн': 220, '👑 Prime 1 Місяць - 45 грн': 45, 'VIP Сквад (30 днів) - 99 грн': 99};",
                "let _userVip = {active: true, discount_pct: 3};",
                _extract_js_function(html, "isVipPackName"),
                _extract_js_function(html, "vipDiscountForPack"),
                _extract_js_function(html, "discountedPrice"),
                _extract_js_function(html, "getPackDiscount"),
                _extract_js_function(html, "stackedPackDiscountPct"),
                _extract_js_function(html, "pricedPack"),
                _extract_js_function(html, "effectivePackDiscountPct"),
                r"""
const unrestricted = [{type:'discount_custom_3', min_uc:0, max_uc:0, min_amount:0}];
const restricted = [{type:'discount_custom_5', min_uc:30, max_uc:660, min_amount:0}];
const minAmount = [{type:'discount_custom_3', min_uc:0, max_uc:0, min_amount:100}];
const vipBonus = [{type:'discount_custom_3', min_uc:0, max_uc:0}, {type:'ref_discount'}];
if (getPackDiscount('60 UC - 40 грн', unrestricted) !== 3) throw new Error('UC unrestricted');
if (getPackDiscount('👑 Royal Pass (RP) - 220 грн', unrestricted) !== 3) throw new Error('RP unrestricted');
if (getPackDiscount('👑 Prime 1 Місяць - 45 грн', unrestricted) !== 3) throw new Error('Prime unrestricted');
if (getPackDiscount('VIP Сквад (30 днів) - 99 грн', vipBonus) !== 0) throw new Error('VIP pack promo');
if (getPackDiscount('60 UC - 40 грн', restricted) !== 5) throw new Error('restricted UC');
if (getPackDiscount('👑 Royal Pass (RP) - 220 грн', restricted) !== 0) throw new Error('restricted RP');
if (getPackDiscount('60 UC - 40 грн', minAmount) !== 0) throw new Error('min_amount UC');
if (getPackDiscount('👑 Royal Pass (RP) - 220 грн', minAmount) !== 3) throw new Error('min_amount RP');
if (pricedPack('60 UC - 40 грн', unrestricted) !== 37) throw new Error('stacked UC price ' + pricedPack('60 UC - 40 грн', unrestricted));
if (pricedPack('VIP Сквад (30 днів) - 99 грн', unrestricted) !== 99) throw new Error('VIP priced');
if (effectivePackDiscountPct('60 UC - 40 грн', unrestricted) !== 6) throw new Error('stacked pct ' + effectivePackDiscountPct('60 UC - 40 грн', unrestricted));
process.stdout.write('ok');
""",
            ]
        )
        result = subprocess.run(["node", "-e", js], check=False, capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(result.stdout.strip(), "ok")
        self.assertNotIn("0–0 UC", html)
        self.assertIn("minUc === 0 && maxUc === 0", html)

    def test_vip_weekly_spin_grants_on_profile_and_wheel_status(self):
        expires = (datetime.now() + timedelta(days=20)).strftime("%Y-%m-%d %H:%M:%S")
        self.main.db_exec("DELETE FROM user_vip WHERE user_id=?", (SPIN_USER,))
        self.main.db_exec("DELETE FROM vip_weekly_spins WHERE user_id=?", (SPIN_USER,))
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=? AND bonus_type='extra_spin'", (SPIN_USER,))
        self.main.db_exec(
            "INSERT OR REPLACE INTO user_vip (user_id, tier, expires_at, granted_at, source, order_id) VALUES (?,?,?,?,?,?)",
            (SPIN_USER, 2, expires, self.main.created_at_now(), "admin", ""),
        )
        status, profile = self._user(f"/api/profile?user_id={SPIN_USER}", SPIN_USER)
        self.assertEqual(status, 200, profile)
        spins = self.main.db_query(
            "SELECT id FROM user_bonuses WHERE user_id=? AND bonus_type='extra_spin' AND used=0",
            (SPIN_USER,),
        )
        self.assertEqual(len(spins), 2)
        status, profile2 = self._user(f"/api/profile?user_id={SPIN_USER}", SPIN_USER)
        self.assertEqual(status, 200, profile2)
        spins2 = self.main.db_query(
            "SELECT id FROM user_bonuses WHERE user_id=? AND bonus_type='extra_spin' AND used=0",
            (SPIN_USER,),
        )
        self.assertEqual(len(spins2), 2)

        self.main.db_exec("DELETE FROM user_vip WHERE user_id=?", (WHEEL_VIP,))
        self.main.db_exec("DELETE FROM vip_weekly_spins WHERE user_id=?", (WHEEL_VIP,))
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=? AND bonus_type='extra_spin'", (WHEEL_VIP,))
        self.main.db_exec(
            "INSERT OR REPLACE INTO user_vip (user_id, tier, expires_at, granted_at, source, order_id) VALUES (?,?,?,?,?,?)",
            (WHEEL_VIP, 1, expires, self.main.created_at_now(), "admin", ""),
        )
        status, wheel = self._user(f"/api/wheel/status?user_id={WHEEL_VIP}", WHEEL_VIP)
        self.assertEqual(status, 200, wheel)
        self.assertTrue(wheel.get("has_extra_spin"))
        granted = self.plus.scan_vip_weekly_spins()
        self.assertGreaterEqual(granted, 0)
        src = Path(self.plus.__file__).read_text(encoding="utf-8")
        self.assertIn("scan_vip_weekly_spins()", src)

    def test_vip_cashback_points_on_small_order(self):
        self.plus.grant_vip(CASH_USER, 1, days=30, source="admin")
        self.main.db_exec("DELETE FROM user_points_tx WHERE user_id=?", (CASH_USER,))
        awarded = self.plus.award_vip_bonus_points("CASH49", CASH_USER, 49, UC_PACK)
        self.assertEqual(awarded, 4)
        awarded99 = self.plus.award_vip_bonus_points("CASH99", CASH_USER, 99, UC_PACK)
        self.assertEqual(awarded99, 9)

    def test_admin_can_downgrade_vip_but_order_keeps_higher(self):
        self.plus.grant_vip(DOWN_USER, 3, days=30, source="admin")
        kept = self.plus.grant_vip(DOWN_USER, 1, days=30, source="order")
        self.assertTrue(kept.get("kept_higher"))
        self.assertEqual(self.plus.get_user_vip(DOWN_USER)["tier"], 3)
        down = self.plus.grant_vip(DOWN_USER, 1, days=30, source="admin")
        self.assertTrue(down.get("ok"), down)
        self.assertFalse(down.get("kept_higher"))
        self.assertEqual(self.plus.get_user_vip(DOWN_USER)["tier"], 1)

    def test_vip_checkout_does_not_clobber_pubg_id_or_autosave(self):
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        buy_fn = html.split("async function buyVipPack(pack)", 1)[1].split("let _channelGateUrl", 1)[0]
        submit = html.split("async function submitOrder()", 1)[1].split("async function verifyPaymentFromMiniApp()", 1)[0]
        self.assertNotIn("gameId.value", buy_fn)
        self.assertNotIn("gameNick.value", buy_fn)
        self.assertIn("prices[curPack]", submit)
        self.assertIn("vipPay", submit)
        self.main.db_exec("DELETE FROM saved_player_ids WHERE user_id=?", (VIP_BUYER,))
        status, payload = self._user(
            "/api/submit-order",
            VIP_BUYER,
            method="POST",
            body={
                "user_id": VIP_BUYER,
                "username": "vipbuyer",
                "pack": VIP1,
                "player_id": str(VIP_BUYER),
                "player_nick": "VIP",
                "amount": 99,
            },
        )
        self.assertEqual(status, 200, payload)
        saved = self.main.db_query("SELECT player_id FROM saved_player_ids WHERE user_id=?", (VIP_BUYER,))
        self.assertEqual(saved, [])
        self.assertEqual(int(payload.get("final_price") or 0), self.main.get_effective_price(VIP1))

        self.plus.grant_vip(VIP_BUYER, 2, days=30, source="admin")
        self.main.invalidate_all_read_caches()
        uc_price = self.main.get_effective_price(UC_PACK)
        quote = self.plus.quote_pubg_order(VIP_BUYER, [UC_PACK], 0)
        status, vip_order = self._user(
            "/api/submit-order",
            VIP_BUYER,
            method="POST",
            body={
                "user_id": VIP_BUYER,
                "username": "vipbuyer",
                "pack": UC_PACK,
                "player_id": "51238881",
                "player_nick": "VipUc",
                "amount": quote["final_price"],
            },
        )
        self.assertEqual(status, 200, vip_order)
        self.assertEqual(vip_order.get("vip_pct"), 2)
        self.assertGreater(int(vip_order.get("discount") or 0), 0)
        self.assertLess(int(vip_order.get("final_price") or 0), uc_price)

    def test_get_user_discount_uses_one_bonus_query(self):
        self._insert_bonus(DISC_USER, "discount_custom_3", 3, 0, 0, 0)
        self.main.db_exec(
            "INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, used, created_at) VALUES (?,?,?,0,?)",
            (DISC_USER, "discount_small_5", 5, self.main.created_at_now()),
        )
        with _QueryCounter(self.main) as counter:
            pct, src, _bid = self.main.get_user_discount(DISC_USER, UC_PACK)
        self.assertEqual((pct, src), (5, "promo"))
        bonus_queries = [sql for sql in counter.sql if "user_bonuses" in sql.lower()]
        min_amount_queries = [
            sql for sql in counter.sql
            if "select min_amount from user_bonuses" in sql.lower()
        ]
        self.assertEqual(len(bonus_queries), 1, counter.sql)
        self.assertEqual(min_amount_queries, [])
        per_pct = [sql for sql in bonus_queries if "bonus_type=?" in sql.lower().replace(" ", "")]
        self.assertEqual(per_pct, [])

    def test_table_column_names_are_cached(self):
        self.main._TABLE_COLUMN_NAMES_CACHE.clear()
        calls = {"n": 0}
        orig = self.main.get_table_columns

        def wrapped(connection, table):
            calls["n"] += 1
            return orig(connection, table)

        self.main.get_table_columns = wrapped
        try:
            first = self.main._table_column_names("known_users")
            second = self.main._table_column_names("known_users")
            self.main._admin_username_for_user(OWNER_ID)
            self.main._admin_username_for_user(OWNER_ID)
        finally:
            self.main.get_table_columns = orig
        self.assertEqual(first, second)
        self.assertIn("username", first)
        self.assertLessEqual(calls["n"], 2)
        self.assertGreaterEqual(calls["n"], 1)

    def test_pg_reads_use_autocommit_without_rollback(self):
        raw = FakePgRaw()
        wrapper = FakePgWrapper(raw)
        returned = []

        def fake_borrow():
            raw.autocommit = False
            return wrapper, True

        def fake_return(conn, close=False):
            returned.append(close)

        orig_borrow = self.main.borrow_pg_connection
        orig_return = self.main.return_pg_connection
        self.main.borrow_pg_connection = fake_borrow
        self.main.return_pg_connection = fake_return
        try:
            row = self.main._pg_run("one", "SELECT 1", ())
            self.assertEqual(row, (1,))
            self.assertEqual(raw.rollbacks, 0)
            self.assertTrue(raw.statements)
            self.assertTrue(raw.statements[0][1])
            raw.statements.clear()
            rows = self.main._pg_run("query", "SELECT 1", ())
            self.assertEqual(rows, [(1,)])
            self.assertEqual(raw.rollbacks, 0)
            raw.statements.clear()
            self.main._pg_run("exec", "UPDATE settings SET value=value", ())
            self.assertGreaterEqual(raw.commits, 1)
            self.assertFalse(raw.statements[0][1])
        finally:
            self.main.borrow_pg_connection = orig_borrow
            self.main.return_pg_connection = orig_return
        self.assertTrue(returned)


if __name__ == "__main__":
    unittest.main()
