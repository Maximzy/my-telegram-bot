#!/usr/bin/env python3
"""Buyer-controlled checkout discount selection."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import unittest
import urllib.error
import urllib.parse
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

NONE_USER = 883001
VIP_USER = 883002
PICK_USER = 883003
FOREIGN_OWNER = 883004
FOREIGN_BUYER = 883005
INELIGIBLE_USER = 883006
EXPIRED_USER = 883007
PRICE_USER = 883008
CANCEL_USER = 883009
LEGACY_USER = 883010
RACE_USER = 883011
MIX_USER = 883012
REF_USER = 883013

UC_PACK = "60 UC - 40 грн"
UC_PACK_B = "325 UC - 195 грн"
RP_PACK = "👑 Royal Pass (RP) - 220 грн"
PRIME_PACK = "👑 Prime 1 Місяць - 45 грн"
HTML_PATH = ROOT / "miniapp.html"


def _signed_init_data(user_id: int) -> str:
    user = json.dumps({"id": user_id, "first_name": "Disc", "username": "discuser"}, separators=(",", ":"))
    fields = {
        "auth_date": str(int(__import__("time").time())),
        "query_id": "AAEdisc",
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


def _inline_scripts(html: str) -> list[str]:
    return re.findall(r"<script(?![^>]*src=)[^>]*>(.*?)</script>", html, flags=re.S | re.I)


class CheckoutDiscountSelectorTests(unittest.TestCase):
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
        os.environ["DATA_DIR"] = "/tmp/nezuko-checkout-discount-selector-tests"
        os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
        db_path = os.path.join(os.environ["DATA_DIR"], "bot.db")
        if os.path.exists(db_path):
            os.remove(db_path)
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
        self.plus.stop_happy_hour()
        self.plus.save_settings({"channel_gate_enabled": False, "clan_discount_enabled": True})
        self.main.invalidate_prices_cache()
        self.main.invalidate_all_read_caches()

    def _user(self, path, user_id, method="GET", body=None):
        return _http_json(
            f"{self.base}{path}",
            method=method,
            body=body,
            headers={"X-Telegram-Init-Data": _signed_init_data(user_id)},
        )

    def _admin(self, path, method="GET", body=None):
        return _http_json(
            f"{self.base}{path}",
            method=method,
            body=body,
            headers={"X-Admin-Token": self.token},
        )

    def _insert_bonus(self, user_id, bonus_type, value, min_uc=0, max_uc=0, min_amount=0):
        self.main.db_exec(
            "INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, min_uc, max_uc, min_amount, used, created_at) VALUES (?,?,?,?,?,?,0,?)",
            (user_id, bonus_type, value, min_uc, max_uc, min_amount, self.main.created_at_now()),
        )
        return self.main.db_query_one(
            "SELECT id FROM user_bonuses WHERE user_id=? AND bonus_type=? AND used=0 ORDER BY id DESC LIMIT 1",
            (user_id, bonus_type),
        )[0]

    def _reset_user(self, user_id):
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (user_id,))
        self.main.db_exec("DELETE FROM ref_discounts WHERE user_id=?", (user_id,))
        self.plus.revoke_vip(user_id)
        self.main.invalidate_all_read_caches()

    def _order_body(self, user_id, pack, amount, **extra):
        body = {
            "user_id": user_id,
            "username": "discuser",
            "pack": pack,
            "player_id": "51238830",
            "player_nick": "DiscBuyer",
            "amount": amount,
        }
        body.update(extra)
        return body

    def _options(self, user_id, pack, mix_packs=None):
        path = f"/api/checkout-discounts?user_id={user_id}&pack={urllib.parse.quote(pack)}"
        if mix_packs:
            path += "&mix_packs=" + urllib.parse.quote(json.dumps(mix_packs, ensure_ascii=False))
        return self._user(path, user_id)

    def test_miniapp_selector_markup_i18n_and_js_parse(self):
        html = HTML_PATH.read_text(encoding="utf-8")
        self.assertIn('id="payDiscountBox"', html)
        self.assertIn('id="payDiscountOptions"', html)
        self.assertIn("function loadCheckoutDiscounts(", html)
        self.assertIn("function selectCheckoutDiscount(", html)
        self.assertIn("discount_choice", html)
        self.assertIn("/api/checkout-discounts", html)
        self.assertIn("checkout_discount_none", html)
        for lang_block in ("Без знижки", "Без скидки", "No discount"):
            self.assertIn(lang_block, html)
        scripts = _inline_scripts(html)
        extracted = ROOT / "tests" / "_miniapp_checkout_discount_extract.js"
        try:
            extracted.write_text("\n".join(scripts), encoding="utf-8")
            result = subprocess.run(
                ["node", "--check", str(extracted)],
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        finally:
            if extracted.exists():
                extracted.unlink()

        js = "\n".join(
            [
                "function t(key, vars){ return key; }",
                "function tx(msg){ return msg; }",
                "function money(n){ return String(n); }",
                "function esc(s){ return String(s); }",
                "let vipCheckoutActive = false;",
                "let curPack = '60 UC - 40 грн';",
                "let mixFinalPack = '';",
                "let mixFinalAmount = 0;",
                "let mixExtra = [];",
                "let prices = {'60 UC - 40 грн': 40};",
                "let userBonuses = [];",
                "let _userVip = null;",
                "let _payDiscountChoice = 'none';",
                "let _payDiscountDefaultId = 'vip';",
                "let _payDiscountReady = true;",
                "let _payDiscountQuotePrice = 0;",
                "let _payDiscountOptions = [",
                "  {id:'none', kind:'none', pct:0, discount_pct:0, price:40},",
                "  {id:'vip', kind:'vip', pct:3, vip_pct:3, discount_pct:3, price:38},",
                "  {id:'bonus:9', kind:'bonus', pct:5, vip_pct:3, discount_pct:8, price:36},",
                "];",
                _extract_js_function(html, "isVipPackName"),
                _extract_js_function(html, "pricedPack"),
                _extract_js_function(html, "stackedPackDiscountPct"),
                _extract_js_function(html, "vipDiscountForPack"),
                _extract_js_function(html, "getPackDiscount"),
                _extract_js_function(html, "discountedPrice"),
                _extract_js_function(html, "selectedCheckoutDiscountOption"),
                _extract_js_function(html, "checkoutSelectedAmount"),
                _extract_js_function(html, "checkoutDiscountChoicePayload"),
                r"""
if (checkoutSelectedAmount() !== 40) throw new Error('none price');
_payDiscountChoice = 'vip';
if (checkoutSelectedAmount() !== 38) throw new Error('vip price');
if (checkoutDiscountChoicePayload().discount_choice !== 'vip') throw new Error('vip payload');
_payDiscountChoice = 'bonus:9';
if (checkoutSelectedAmount() !== 36) throw new Error('bonus price');
_payDiscountReady = false;
_payDiscountChoice = 'auto';
if (checkoutDiscountChoicePayload().discount_choice) throw new Error('legacy omit');
process.stdout.write('ok');
""",
            ]
        )
        result = subprocess.run(["node", "-e", js], check=False, capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(result.stdout.strip(), "ok")

    def test_no_discount_preserves_coupons_and_skips_vip(self):
        self._reset_user(NONE_USER)
        self.plus.grant_vip(NONE_USER, 3, days=30, source="admin")
        bonus_id = self._insert_bonus(NONE_USER, "discount_small_5", 5)
        full_price = self.main.get_effective_price(UC_PACK)
        status, options = self._options(NONE_USER, UC_PACK)
        self.assertEqual(status, 200, options)
        none_opt = next(item for item in options["options"] if item["id"] == "none")
        self.assertEqual(int(none_opt["price"]), full_price)
        status, order = self._user(
            "/api/submit-order",
            NONE_USER,
            method="POST",
            body=self._order_body(NONE_USER, UC_PACK, full_price, discount_choice="none"),
        )
        self.assertEqual(status, 200, order)
        self.assertEqual(int(order.get("final_price") or 0), full_price)
        self.assertEqual(int(order.get("discount") or 0), 0)
        self.assertEqual(int(order.get("vip_pct") or 0), 0)
        used = self.main.db_query_one("SELECT used FROM user_bonuses WHERE id=?", (bonus_id,))
        self.assertEqual(int(used[0] or 0), 0)
        row = self.main.db_query_one("SELECT bonus_id FROM orders WHERE id=?", (order["order_id"],))
        self.assertFalse(row[0])

    def test_vip_choice_applies_vip_without_consuming_coupon(self):
        self._reset_user(VIP_USER)
        self.plus.grant_vip(VIP_USER, 2, days=30, source="admin")
        bonus_id = self._insert_bonus(VIP_USER, "discount_small_4", 4)
        quote = self.plus.quote_pubg_order(VIP_USER, [UC_PACK], 0, apply_vip=True)
        status, options = self._options(VIP_USER, UC_PACK)
        self.assertEqual(status, 200, options)
        vip_opt = next(item for item in options["options"] if item["id"] == "vip")
        self.assertEqual(int(vip_opt["price"]), int(quote["final_price"]))
        self.assertEqual(int(vip_opt["pct"]), 2)
        status, order = self._user(
            "/api/submit-order",
            VIP_USER,
            method="POST",
            body=self._order_body(VIP_USER, UC_PACK, quote["final_price"], discount_choice="vip"),
        )
        self.assertEqual(status, 200, order)
        self.assertEqual(int(order.get("final_price") or 0), int(quote["final_price"]))
        self.assertEqual(int(order.get("vip_pct") or 0), 2)
        self.assertEqual(int(order.get("promo_discount") or 0), 0)
        used = self.main.db_query_one("SELECT used FROM user_bonuses WHERE id=?", (bonus_id,))
        self.assertEqual(int(used[0] or 0), 0)

    def test_specific_personal_discount_is_honored_over_best_auto(self):
        self._reset_user(PICK_USER)
        small_id = self._insert_bonus(PICK_USER, "discount_small_2", 2)
        best_id = self._insert_bonus(PICK_USER, "discount_custom_8", 8)
        auto_pct, _src, auto_id = self.main.get_user_discount(PICK_USER, UC_PACK)
        self.assertEqual((auto_pct, auto_id), (8, best_id))
        chosen = self.plus.quote_pubg_order(PICK_USER, [UC_PACK], 2)
        status, options = self._options(PICK_USER, UC_PACK)
        self.assertEqual(status, 200, options)
        ids = {item["id"] for item in options["options"]}
        self.assertIn(f"bonus:{small_id}", ids)
        self.assertIn(f"bonus:{best_id}", ids)
        small_opt = next(item for item in options["options"] if item["id"] == f"bonus:{small_id}")
        self.assertEqual(int(small_opt["price"]), int(chosen["final_price"]))
        status, order = self._user(
            "/api/submit-order",
            PICK_USER,
            method="POST",
            body=self._order_body(
                PICK_USER,
                UC_PACK,
                chosen["final_price"],
                discount_choice=f"bonus:{small_id}",
            ),
        )
        self.assertEqual(status, 200, order)
        self.assertEqual(int(order.get("final_price") or 0), int(chosen["final_price"]))
        self.assertEqual(int(order.get("promo_discount") or 0), 2)
        used_small = self.main.db_query_one("SELECT used FROM user_bonuses WHERE id=?", (small_id,))
        used_best = self.main.db_query_one("SELECT used FROM user_bonuses WHERE id=?", (best_id,))
        self.assertEqual(int(used_small[0] or 0), 1)
        self.assertEqual(int(used_best[0] or 0), 0)

    def test_rejects_ineligible_expired_and_foreign_discounts(self):
        self._reset_user(INELIGIBLE_USER)
        self._reset_user(FOREIGN_OWNER)
        self._reset_user(FOREIGN_BUYER)
        self._reset_user(EXPIRED_USER)
        small_id = self._insert_bonus(INELIGIBLE_USER, "discount_small_5", 5)
        restricted_id = self._insert_bonus(INELIGIBLE_USER, "discount_custom_10", 10, min_uc=1800, max_uc=8100)
        foreign_id = self._insert_bonus(FOREIGN_OWNER, "discount_small_3", 3)
        rp_price = self.main.get_effective_price(RP_PACK)
        prime_price = self.main.get_effective_price(PRIME_PACK)
        uc_price = self.main.get_effective_price(UC_PACK)

        status, rp_order = self._user(
            "/api/submit-order",
            INELIGIBLE_USER,
            method="POST",
            body=self._order_body(INELIGIBLE_USER, RP_PACK, rp_price, discount_choice=f"bonus:{small_id}"),
        )
        self.assertEqual(status, 400, rp_order)
        self.assertIn("недоступна", rp_order.get("error", "").lower())

        status, prime_order = self._user(
            "/api/submit-order",
            INELIGIBLE_USER,
            method="POST",
            body=self._order_body(INELIGIBLE_USER, PRIME_PACK, prime_price, discount_choice=f"bonus:{restricted_id}"),
        )
        self.assertEqual(status, 400, prime_order)

        status, foreign_order = self._user(
            "/api/submit-order",
            FOREIGN_BUYER,
            method="POST",
            body=self._order_body(FOREIGN_BUYER, UC_PACK, uc_price, discount_choice=f"bonus:{foreign_id}"),
        )
        self.assertEqual(status, 400, foreign_order)
        used_foreign = self.main.db_query_one("SELECT used FROM user_bonuses WHERE id=?", (foreign_id,))
        self.assertEqual(int(used_foreign[0] or 0), 0)

        self.plus.grant_vip(EXPIRED_USER, 3, days=30, source="admin")
        expired_at = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        self.main.db_exec("UPDATE user_vip SET expires_at=? WHERE user_id=?", (expired_at, EXPIRED_USER))
        self.main.invalidate_all_read_caches()
        status, expired_order = self._user(
            "/api/submit-order",
            EXPIRED_USER,
            method="POST",
            body=self._order_body(EXPIRED_USER, UC_PACK, uc_price, discount_choice="vip"),
        )
        self.assertEqual(status, 400, expired_order)
        self.assertIn("vip", expired_order.get("error", "").lower())

        status, none_vip = self._user(
            "/api/submit-order",
            INELIGIBLE_USER,
            method="POST",
            body=self._order_body(INELIGIBLE_USER, UC_PACK, uc_price, discount_choice="vip"),
        )
        self.assertEqual(status, 400, none_vip)

        status, rp_options = self._options(INELIGIBLE_USER, RP_PACK)
        self.assertEqual(status, 200, rp_options)
        rp_ids = {item["id"] for item in rp_options["options"]}
        self.assertNotIn(f"bonus:{small_id}", rp_ids)
        self.assertNotIn(f"bonus:{restricted_id}", rp_ids)

    def test_displayed_option_price_matches_created_order(self):
        self._reset_user(PRICE_USER)
        self.plus.grant_vip(PRICE_USER, 3, days=30, source="admin")
        bonus_id = self._insert_bonus(PRICE_USER, "discount_small_2", 2)
        status, options = self._options(PRICE_USER, UC_PACK)
        self.assertEqual(status, 200, options)
        bonus_opt = next(item for item in options["options"] if item["id"] == f"bonus:{bonus_id}")
        stacked = self.plus.quote_pubg_order(PRICE_USER, [UC_PACK], 2, apply_vip=True)
        self.assertEqual(int(bonus_opt["price"]), int(stacked["final_price"]))
        self.assertEqual(int(bonus_opt["discount_pct"]), 5)
        status, order = self._user(
            "/api/submit-order",
            PRICE_USER,
            method="POST",
            body=self._order_body(
                PRICE_USER,
                UC_PACK,
                bonus_opt["price"],
                discount_choice=f"bonus:{bonus_id}",
            ),
        )
        self.assertEqual(status, 200, order)
        self.assertEqual(int(order.get("final_price") or 0), int(bonus_opt["price"]))
        self.assertEqual(int(order.get("discount") or 0), 5)
        self.assertEqual(int(order.get("vip_pct") or 0), 3)
        self.assertEqual(int(order.get("promo_discount") or 0), 2)

        mix_packs = [UC_PACK, UC_PACK_B]
        status, mix_options = self._options(PRICE_USER, UC_PACK, mix_packs=mix_packs)
        self.assertEqual(status, 200, mix_options)
        mix_none = next(item for item in mix_options["options"] if item["id"] == "none")
        mix_quote = self.plus.quote_pubg_order(PRICE_USER, mix_packs, 0, apply_vip=False)
        self.assertEqual(int(mix_none["price"]), int(mix_quote["final_price"]))
        status, mix_order = self._user(
            "/api/submit-order",
            PRICE_USER,
            method="POST",
            body={
                "user_id": PRICE_USER,
                "username": "discuser",
                "pack": "mix",
                "player_id": "51238830",
                "player_nick": "DiscBuyer",
                "amount": mix_none["price"],
                "mix_packs": mix_packs,
                "discount_choice": "none",
            },
        )
        self.assertEqual(status, 200, mix_order)
        self.assertEqual(int(mix_order.get("final_price") or 0), int(mix_none["price"]))
        used = self.main.db_query_one("SELECT used FROM user_bonuses WHERE id=?", (bonus_id,))
        self.assertEqual(int(used[0] or 0), 1)

    def test_cancel_restores_consumed_discount_once(self):
        self._reset_user(CANCEL_USER)
        bonus_id = self._insert_bonus(CANCEL_USER, "discount_small_5", 5)
        quote = self.plus.quote_pubg_order(CANCEL_USER, [UC_PACK], 5)
        status, order = self._user(
            "/api/submit-order",
            CANCEL_USER,
            method="POST",
            body=self._order_body(
                CANCEL_USER,
                UC_PACK,
                quote["final_price"],
                discount_choice=f"bonus:{bonus_id}",
            ),
        )
        self.assertEqual(status, 200, order)
        used = self.main.db_query_one("SELECT used FROM user_bonuses WHERE id=?", (bonus_id,))
        self.assertEqual(int(used[0] or 0), 1)
        status, canceled = self._admin(
            "/api/admin/action",
            method="POST",
            body={"order_id": order["order_id"], "action": "no"},
        )
        self.assertEqual(status, 200, canceled)
        restored = self.main.db_query_one("SELECT used FROM user_bonuses WHERE id=?", (bonus_id,))
        self.assertEqual(int(restored[0] or 0), 0)
        self.main.cancel_order_and_refund(order["order_id"])
        restored_again = self.main.db_query_one("SELECT used FROM user_bonuses WHERE id=?", (bonus_id,))
        self.assertEqual(int(restored_again[0] or 0), 0)

        self.main.db_exec(
            "INSERT INTO ref_discounts (user_id, created_at) VALUES (?,?)",
            (REF_USER, self.main.created_at_now()),
        )
        ref_id = self.main.db_query_one("SELECT id FROM ref_discounts WHERE user_id=?", (REF_USER,))[0]
        ref_quote = self.plus.quote_pubg_order(REF_USER, [UC_PACK], 1)
        status, ref_order = self._user(
            "/api/submit-order",
            REF_USER,
            method="POST",
            body=self._order_body(REF_USER, UC_PACK, ref_quote["final_price"], discount_choice=f"ref:{ref_id}"),
        )
        self.assertEqual(status, 200, ref_order)
        self.assertFalse(self.main.db_query_one("SELECT id FROM ref_discounts WHERE user_id=?", (REF_USER,)))
        self.main.cancel_order_and_refund(ref_order["order_id"])
        self.assertTrue(self.main.db_query_one("SELECT id FROM ref_discounts WHERE user_id=?", (REF_USER,)))

        none_price = self.main.get_effective_price(UC_PACK)
        status, none_order = self._user(
            "/api/submit-order",
            CANCEL_USER,
            method="POST",
            body=self._order_body(CANCEL_USER, UC_PACK, none_price, discount_choice="none"),
        )
        self.assertEqual(status, 200, none_order)
        unused = self.main.db_query_one("SELECT used FROM user_bonuses WHERE id=?", (bonus_id,))
        self.assertEqual(int(unused[0] or 0), 0)
        self.main.cancel_order_and_refund(none_order["order_id"])
        still_unused = self.main.db_query_one("SELECT used FROM user_bonuses WHERE id=?", (bonus_id,))
        self.assertEqual(int(still_unused[0] or 0), 0)

    def test_legacy_client_without_choice_keeps_auto_discount(self):
        self._reset_user(LEGACY_USER)
        bonus_id = self._insert_bonus(LEGACY_USER, "discount_small_5", 5)
        quote = self.plus.quote_pubg_order(LEGACY_USER, [UC_PACK], 5)
        status, order = self._user(
            "/api/submit-order",
            LEGACY_USER,
            method="POST",
            body=self._order_body(LEGACY_USER, UC_PACK, quote["final_price"]),
        )
        self.assertEqual(status, 200, order)
        self.assertEqual(int(order.get("final_price") or 0), int(quote["final_price"]))
        self.assertEqual(int(order.get("promo_discount") or 0), 5)
        used = self.main.db_query_one("SELECT used FROM user_bonuses WHERE id=?", (bonus_id,))
        self.assertEqual(int(used[0] or 0), 1)

    def test_concurrent_choice_cannot_double_spend_coupon(self):
        self._reset_user(RACE_USER)
        bonus_id = self._insert_bonus(RACE_USER, "discount_small_4", 4)
        quote = self.plus.quote_pubg_order(RACE_USER, [UC_PACK], 4)
        results = []

        def _submit():
            results.append(
                self._user(
                    "/api/submit-order",
                    RACE_USER,
                    method="POST",
                    body=self._order_body(
                        RACE_USER,
                        UC_PACK,
                        quote["final_price"],
                        discount_choice=f"bonus:{bonus_id}",
                    ),
                )
            )

        threads = [threading.Thread(target=_submit) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        successes = [payload for status, payload in results if status == 200 and payload.get("ok")]
        failures = [payload for status, payload in results if status != 200 or not payload.get("ok")]
        self.assertEqual(len(successes), 1, results)
        self.assertEqual(len(failures), 1, results)
        used = self.main.db_query_one("SELECT used FROM user_bonuses WHERE id=?", (bonus_id,))
        self.assertEqual(int(used[0] or 0), 1)
        pending = self.main.db_query(
            "SELECT id FROM orders WHERE chat_id=? AND status='pending'",
            (RACE_USER,),
        )
        self.assertEqual(len(pending), 1)


if __name__ == "__main__":
    unittest.main()
