#!/usr/bin/env python3
"""PUBG pass catalog, VIP access, and zero-cost growth/UX features."""
from __future__ import annotations

import json
import os
import re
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
from db_compat import _adapt_sql  # noqa: E402

BOT_TOKEN = "123456:TESTTOKENFORSECURITYTESTS"
ADMIN_PASSWORD = "unit-test-admin-password"
OWNER_ID = 1440236609
BUYER = 881001
UTM_USER = 881002
VIP_USER = 881003
WHEEL_USER = 881004
PRIME_USER = 881005
LEAD_A = 881006
LEAD_B = 881007
LEAD_C = 881008
CLAN_USER = 881009
STACK_USER = 881010
RP_PACK = "👑 Royal Pass (RP) - 220 грн"
RP_PLUS = "👑 Royal Pass Plus (RP+) - 420 грн"
BONUS_PASS = "🎁 Бонус Пасс (Bonus Pass) - 99 грн"
VIP1 = "VIP Сквад (30 днів) - 99 грн"
UC_PACK = "60 UC - 40 грн"


def _signed_init_data(user_id: int) -> str:
    user = json.dumps({"id": user_id, "first_name": "Plus", "username": "plususer"}, separators=(",", ":"))
    fields = {
        "auth_date": str(int(__import__("time").time())),
        "query_id": "AAEplus",
        "user": user,
    }
    return build_telegram_init_data(fields, BOT_TOKEN)


def _extract_js_block(src: str, start_pat: str) -> str:
    start = src.find(start_pat)
    if start < 0:
        raise AssertionError(f"missing JS block: {start_pat}")
    rest = src[start + 1 :]
    match = re.search(r"\n(?:async )?function |\n(?:let|const|var) ", rest)
    end = start + 1 + match.start() if match else len(src)
    return src[start:end]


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


class ShopPlusTests(unittest.TestCase):
    server = None
    thread = None
    base = None
    main = None
    plus = None
    token = None
    sent = None
    api_calls = None
    member_status = "member"
    member_fail = False
    channel_fail = False

    @classmethod
    def setUpClass(cls):
        os.environ["TELEGRAM_BOT_TOKEN"] = BOT_TOKEN
        os.environ["ADMIN_PASSWORD"] = ADMIN_PASSWORD
        os.environ["DISABLE_BOT"] = "1"
        os.environ["OWNER_ID"] = str(OWNER_ID)
        os.environ["DATA_DIR"] = "/tmp/nezuko-shop-plus-tests"
        os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
        db_path = os.path.join(os.environ["DATA_DIR"], "bot.db")
        if os.path.exists(db_path):
            os.remove(db_path)
        os.chdir(ROOT)
        import main as main_mod
        import shop_plus as plus_mod

        cls.main = main_mod
        cls.plus = plus_mod
        cls.sent = []
        cls.api_calls = []

        def fake_sender(chat_id, text, markup):
            cls.sent.append({"chat_id": chat_id, "text": text, "markup": markup})
            return True, "sent", ""

        def fake_api(method, payload):
            cls.api_calls.append({"method": method, "payload": payload})
            if method == "getChatMember":
                if cls.member_fail:
                    return {"ok": False, "description": "Bad Request: bot is not a member of the channel chat"}
                return {"ok": True, "result": {"status": cls.member_status}}
            if method == "sendMessage":
                if cls.channel_fail:
                    return {"ok": False, "description": "Bad Request: need administrator rights in the channel chat"}
                return {"ok": True, "result": {"message_id": 1}}
            return {"ok": True, "result": {}}

        plus_mod.configure(telegram_sender=fake_sender, telegram_api=fake_api)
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
        self.member_status = "member"
        self.member_fail = False
        self.channel_fail = False
        type(self).member_status = "member"
        type(self).member_fail = False
        type(self).channel_fail = False
        self.plus.stop_happy_hour()
        self.plus.save_settings({"channel_gate_enabled": False, "clan_discount_enabled": True})
        self.main.invalidate_prices_cache()
        self.main.invalidate_all_read_caches()
        self.plus._channel_member_cache.clear()
        self.plus._fulfillment_cache["payload"] = None
        self.plus.invalidate_settings_derived_caches()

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

    def test_pubg_pass_packs_are_in_catalog_prices_and_icons(self):
        for pack in (RP_PACK, RP_PLUS, BONUS_PASS, VIP1):
            self.assertIn(pack, self.main.ALL_PACKS)
        self.assertIn(RP_PACK, self.main.PUBG_PACKS)
        self.assertIn(RP_PLUS, self.main.PUBG_PACKS)
        self.assertIn(BONUS_PASS, self.main.PUBG_PACKS)
        self.assertNotIn(VIP1, self.main.PUBG_PACKS)
        self.assertEqual(list(self.plus.BONUS_PASS_PACKS), [BONUS_PASS])
        self.assertNotIn("🎁 Бонус Пасс Плюс - 199 грн", self.main.ALL_PACKS)
        status, payload = _http_json(f"{self.base}/api/prices")
        self.assertEqual(status, 200, payload)
        self.assertIn(RP_PACK, payload["prices"])
        self.assertIn(RP_PLUS, payload["prices"])
        self.assertIn(BONUS_PASS, payload["prices"])
        self.assertIn(VIP1, payload["prices"])
        self.assertNotIn("🎁 Бонус Пасс Плюс - 199 грн", payload["prices"])
        self.assertTrue(self.plus.is_auto_pricing_pack if hasattr(self.plus, "is_auto_pricing_pack") else True)
        self.assertTrue(self.main.growth_features.is_auto_pricing_pack(RP_PACK))
        self.assertTrue(self.main.growth_features.is_auto_pricing_pack(RP_PLUS))
        self.assertTrue(self.main.growth_features.is_auto_pricing_pack(BONUS_PASS))
        self.assertFalse(self.main.growth_features.is_auto_pricing_pack("🎁 Бонус Пасс Плюс - 199 грн"))
        self.assertFalse(self.main.growth_features.is_auto_pricing_pack(VIP1))
        catalog = payload.get("catalog") or {}
        self.assertEqual(catalog.get("bonus_pass_packs"), [BONUS_PASS])
        self.assertEqual((catalog.get("icons") or {}).get("bonus_pass"), "/bonus_pass.png")
        self.assertNotIn("bonus_pass_plus", catalog.get("icons") or {})
        for fname in ("rp.png", "rp_plus.png", "bonus_pass.png"):
            path = ROOT / "attached_assets" / fname
            self.assertTrue(path.exists(), fname)
            self.assertGreater(path.stat().st_size, 50)
        self.assertFalse((ROOT / "attached_assets" / "bonus_pass_plus.png").exists())
        banner = ROOT / "attached_assets" / "uc_packs_banner.jpg"
        self.assertTrue(banner.exists())
        self.assertGreater(banner.stat().st_size, 1000)
        from PIL import Image
        for fname in ("rp.png", "rp_plus.png", "bonus_pass.png"):
            im = Image.open(ROOT / "attached_assets" / fname)
            self.assertEqual(im.mode, "RGBA")
            self.assertEqual(im.getchannel("A").getextrema()[0], 0)
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        self.assertIn("Royal Pass (RP)", html)
        self.assertIn("Royal Pass Plus (RP+)", html)
        self.assertIn("Бонус Пасс", html)
        self.assertNotIn("Бонус Пасс Плюс", html)
        self.assertNotIn("bonuspassplus", html)
        self.assertNotIn("/bonus_pass_plus.png", html)
        self.assertIn("/rp.png", html)
        self.assertIn("/rp_plus.png", html)
        self.assertIn("/bonus_pass.png", html)
        self.assertIn("/uc_packs_banner.jpg", html)
        self.assertIn("uc_small", html)
        self.assertIn("object-fit:contain", html.replace(" ", ""))

    def test_pass_pack_manual_price_and_order_flow(self):
        status, payload = self._admin(
            "/api/admin/update-price",
            method="POST",
            body={"pack_name": RP_PACK, "price": 230},
        )
        self.assertEqual(status, 200, payload)
        self.main.invalidate_prices_cache()
        self.assertEqual(self.main.get_pack_price(RP_PACK), 230)
        status, payload = self._user(
            "/api/submit-order",
            BUYER,
            method="POST",
            body={
                "user_id": BUYER,
                "username": "plususer",
                "pack": RP_PACK,
                "player_id": "51239999",
                "player_nick": "RpBuyer",
                "amount": 230,
            },
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        self.assertEqual(payload.get("final_price"), 230)
        self._admin("/api/admin/update-price", method="POST", body={"pack_name": RP_PACK, "price": 220})
        self.main.db_exec("DELETE FROM price_overrides WHERE pack_name=?", (RP_PACK,))
        self.main.invalidate_prices_cache()

    def test_happy_hour_and_clan_discount_are_server_side(self):
        status, payload = self._admin("/api/admin/happy-hour", method="POST", body={"pct": 5, "hours": 2})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["happy_hour"]["active"])
        self.main.invalidate_prices_cache()
        discounted = self.main.get_effective_price(UC_PACK)
        self.assertEqual(discounted, 38)
        status, prices = _http_json(f"{self.base}/api/prices")
        self.assertEqual(prices["prices"][UC_PACK], 38)
        self.assertTrue(prices.get("happy_hour", {}).get("active"))
        quote = self.plus.clan_discount_quote(3, 1200)
        self.assertTrue(quote["reached"])
        self.assertEqual(quote["pct"], 3)
        self.assertEqual(quote["final_price"], 1164)
        quote2 = self.plus.clan_discount_quote(1, 1500)
        self.assertFalse(quote2["reached"])
        self.assertEqual(quote2["final_price"], 1500)
        miss = self.plus.clan_discount_quote(2, 200)
        self.assertFalse(miss["reached"])
        self.assertIn("клану", miss["hint"])
        self.plus.stop_happy_hour()
        self.main.invalidate_prices_cache()
        self.assertEqual(self.main.get_effective_price(UC_PACK), 40)

    def test_utm_source_is_saved_once_and_admin_stats_are_aggregated(self):
        self.main.update_user_profile(UTM_USER, username="utmuser")
        self.assertTrue(self.plus.record_acquisition_source(UTM_USER, "src_tiktok1", is_new_user=True))
        self.assertFalse(self.plus.record_acquisition_source(UTM_USER, "src_bloggerA", is_new_user=False))
        self.assertEqual(self.plus.sanitize_source("src_tiktok1"), "tiktok1")
        self.assertEqual(self.plus.sanitize_source("bad source!"), "badsource")
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, completed_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("UTMORD1", "utmuser", UC_PACK, "done", UTM_USER, "51230001", "2026-12-24 10:00:00", "40", "2026-12-24 10:03:00"),
        )
        status, payload = self._admin("/api/admin/utm-stats")
        self.assertEqual(status, 200, payload)
        sources = {row["source"]: row for row in payload.get("sources") or []}
        self.assertIn("tiktok1", sources)
        self.assertGreaterEqual(sources["tiktok1"]["signups"], 1)
        self.assertGreaterEqual(sources["tiktok1"]["paying_users"], 1)
        self.assertGreaterEqual(sources["tiktok1"]["revenue_uah"], 40)
        src = Path(self.plus.__file__).read_text(encoding="utf-8")
        self.assertIn("LEFT JOIN orders o ON o.chat_id = p.user_id", src)
        self.assertNotIn("for uid in", src.split("def utm_admin_stats")[1].split("def ")[0])

    def test_vip_purchase_activation_discount_and_admin_grant(self):
        status, payload = self._user(
            "/api/submit-order",
            VIP_USER,
            method="POST",
            body={"user_id": VIP_USER, "username": "vipuser", "pack": VIP1, "amount": 99},
        )
        self.assertEqual(status, 200, payload)
        order_id = payload["order_id"]
        self.main.db_exec("UPDATE orders SET status='done', completed_at=? WHERE id=?", (self.main.created_at_now(), order_id))
        self.plus.on_order_completed(order_id, VIP_USER, 99, VIP1, send_share=False)
        vip = self.plus.get_user_vip(VIP_USER)
        self.assertTrue(vip["active"])
        self.assertEqual(vip["tier"], 1)
        status, profile = self._user(f"/api/profile?user_id={VIP_USER}", VIP_USER)
        self.assertEqual(status, 200, profile)
        self.assertTrue(profile["vip"]["active"])
        self.assertTrue(profile.get("vip_catalog"))
        self.assertEqual(profile["vip"]["name"], "VIP Сквад")
        self.assertEqual(profile["vip_catalog"][0]["name"], "VIP Сквад")
        self.assertEqual(profile["vip_catalog"][1]["name"], "VIP Завойовник")
        self.assertEqual(profile["vip_catalog"][2]["name"], "VIP Імператор")
        self.assertTrue(profile.get("vip_terms"))
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        buy_fn = html.split("async function buyVipPack(pack)", 1)[1].split("let _channelGateUrl", 1)[0]
        self.assertNotIn("/api/submit-order", buy_fn)
        self.assertIn("shopPay", buy_fn)
        self.assertIn("loadPayCards", buy_fn)
        self.assertNotIn("preparePayPoints", buy_fn)
        for fname in ("vip_squad.png", "vip_conqueror.png", "vip_emperor.png"):
            self.assertTrue((ROOT / "attached_assets" / fname).exists(), fname)
        status, granted = self._admin("/api/admin/vip", method="POST", body={"user_id": VIP_USER, "tier": 2, "action": "grant"})
        self.assertEqual(status, 200, granted)
        self.assertEqual(self.plus.get_user_vip(VIP_USER)["tier"], 2)
        after, pct = self.plus.apply_vip_discount(VIP_USER, UC_PACK, 100)
        self.assertEqual(pct, 2)
        self.assertEqual(after, 98)
        status, revoked = self._admin("/api/admin/vip", method="POST", body={"user_id": VIP_USER, "action": "revoke"})
        self.assertTrue(revoked.get("ok"))
        self.assertFalse(self.plus.get_user_vip(VIP_USER)["active"])
        status, saved = self._admin(
            "/api/admin/growth-settings",
            method="POST",
            body={"vip_tiers": [{"tier": 3, "price": 359, "days": 30, "discount_pct": 3, "points_pct": 3}]},
        )
        self.assertEqual(status, 200, saved)
        self.assertEqual(self.plus.vip_tier_config(3)["price"], 359)

    def test_channel_gate_fail_open_and_block(self):
        self.plus.save_settings({"channel_gate_enabled": True, "channel_id": "@NezukoUCShop"})
        type(self).member_status = "left"
        self.plus._channel_member_cache.clear()
        blocked = self.plus.channel_gate_block_payload(WHEEL_USER)
        self.assertIsNotNone(blocked)
        self.assertTrue(blocked["need_subscribe"])
        status, payload = self._user(
            "/api/wheel/spin-free",
            WHEEL_USER,
            method="POST",
            body={"user_id": WHEEL_USER, "username": "wheel"},
        )
        self.assertEqual(status, 403, payload)
        self.assertTrue(payload.get("need_subscribe"))
        type(self).member_fail = True
        self.plus._channel_member_cache.clear()
        check = self.plus.check_channel_subscription(WHEEL_USER)
        self.assertTrue(check["fail_open"])
        self.assertTrue(check["subscribed"])
        self.assertIsNone(self.plus.channel_gate_block_payload(WHEEL_USER))

    def test_channel_post_requires_admin_rights_message(self):
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, completed_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("CHPOST1", "plususer", UC_PACK, "done", BUYER, "51239999", "2026-12-24 11:00:00", "40", "2026-12-24 11:02:00"),
        )
        type(self).channel_fail = True
        status, payload = self._admin("/api/admin/channel-post", method="POST", body={"kind": "order", "order_id": "CHPOST1"})
        self.assertEqual(status, 400, payload)
        self.assertIn("адміністратором", payload.get("error", ""))
        type(self).channel_fail = False
        status, payload = self._admin("/api/admin/channel-post", method="POST", body={"kind": "order", "order_id": "CHPOST1"})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"))

    def test_prime_renewal_reminder_is_deduped(self):
        done_at = (datetime.now() - timedelta(days=28)).strftime("%Y-%m-%d %H:%M:%S")
        self.main.db_exec(
            "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, completed_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("PRIME28", "primeuser", "👑 Prime 1 Місяць - 45 грн", "done", PRIME_USER, "51238888", done_at, "45", done_at),
        )
        first = self.plus.send_prime_renewal_reminders()
        second = self.plus.send_prime_renewal_reminders()
        self.assertGreaterEqual(first.get("sent", 0), 1)
        self.assertEqual(second.get("sent", 0), 0)
        row = self.main.db_query_one("SELECT order_id FROM prime_renewal_reminders WHERE order_id=?", ("PRIME28",))
        self.assertTrue(row)

    def test_leaderboard_and_quick_replies_and_fulfillment(self):
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for idx, uid in enumerate((LEAD_A, LEAD_B, LEAD_C), start=1):
            self.main.db_exec(
                "INSERT INTO orders (id, user, pack, status, chat_id, player_id, created_at, amount, completed_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (f"LEAD{idx}", f"lead{idx}", UC_PACK, "done", uid, "51237777", now, str(100 * idx), now),
            )
        status, board = self._user(f"/api/leaderboard?user_id={LEAD_C}", LEAD_C)
        self.assertEqual(status, 200, board)
        self.assertTrue(board.get("top"))
        self.assertEqual(board["top"][0]["spent"], 300)
        self.assertEqual(board["viewer"]["rank"], 1)
        self.assertIn("−5%", board.get("reward_text", ""))
        status, settings = _http_json(f"{self.base}/api/growth-settings")
        self.assertEqual(status, 200, settings)
        replies = settings["settings"].get("quick_replies") or []
        self.assertTrue(any("Player ID" in item for item in replies))
        badge = self.plus.get_fulfillment_badge()
        self.assertIn("show", badge)
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        plus_src = Path(self.plus.__file__).read_text(encoding="utf-8")
        self.assertIn("Поділитися з кланом", plus_src)
        self.assertIn("Щасливі години", html)
        self.assertIn("Джерела трафіку (UTM)", html)
        self.assertIn("VIP Сквад", html)
        self.assertIn("Умови та правила VIP-програми", html)
        self.assertIn("/vip_squad.png", html)

    def test_shop_back_navigation_does_not_reopen_packs_after_async_refresh(self):
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        back_to_cats = _extract_js_block(html, "function backToCats(")
        back_to_groups = _extract_js_block(html, "function backToGroups(")
        show_packs = _extract_js_block(html, "async function showPacks(")
        show_uc = _extract_js_block(html, "function showUCSizes(")
        select_pack = _extract_js_block(html, "async function selectPack(")
        toggle_alert = _extract_js_block(html, "async function togglePackPriceAlert(")
        can_refresh = _extract_js_block(html, "function canRefreshShopPacks(")
        visible = _extract_js_block(html, "function shopPacksAreVisible(")
        render_packs = _extract_js_block(html, "function renderPackList(")
        show_tg = _extract_js_block(html, "async function showTgShop(")
        submit_order = _extract_js_block(html, "async function submitOrder(")
        refresh_ux = _extract_js_block(html, "async function refreshCatalogUx(")

        self.assertIn("let uiNavToken = 0;", html)
        self.assertIn("function bumpUiNav(", html)
        self.assertRegex(back_to_cats, r"curCat\s*=\s*['\"]{2}")
        self.assertRegex(back_to_groups, r"curCat\s*=\s*['\"]{2}")
        self.assertIn("bumpUiNav()", back_to_cats)
        self.assertIn("bumpUiNav()", back_to_groups)
        self.assertIn("shopPacks", back_to_cats)
        self.assertIn("display = 'none'", back_to_cats)
        self.assertIn("Promise.all(jobs).then", show_packs)
        self.assertIn("isUiNavCurrent(token)", show_packs)
        self.assertIn("canRefreshShopPacks(cat)", show_packs)
        self.assertIn("curCat === cat", can_refresh)
        self.assertIn("shopPacksAreVisible()", can_refresh)
        self.assertIn("getElementById('shopPacks')?.style.display !== 'none'", visible)
        self.assertIn("if (curCat !== cat) return;", render_packs)
        self.assertIn("canRefreshShopPacks(curCat)", toggle_alert)
        self.assertIn("isUiNavCurrent(token)", toggle_alert)
        self.assertIn("canApplyShopNav(token)", select_pack)
        self.assertIn("curCat = ''", show_uc)
        self.assertIn("canApplyShopNav(token, 'shopTg')", show_tg)
        self.assertIn("canApplyShopNav(token, 'shopPay')", submit_order)
        self.assertIn("shopPacksAreVisible()", refresh_ux)
        self.assertIn("bumpUiNav();", html.split("document.querySelectorAll('.nav-item')")[1][:800])
        self.assertNotIn("if (curCat === cat) renderPackList(cat);", html)
        self.assertNotIn("if (curCat) showPacks(curCat);", toggle_alert)
        for marker in (
            "function backToPacks(",
            "function backToId(",
            "function backMixToId(",
            "function backTgToCats(",
            "function backGiftsToCats(",
            "function backToGifts(",
            "function backToTgStep1(",
            "function closeTicketChat(",
            "function closeAdminTicketChat(",
            "function cancelPaidSpinPay(",
        ):
            self.assertIn("bumpUiNav()", _extract_js_block(html, marker), marker)

        helpers = "\n".join(
            [
                "let uiNavToken = 0;",
                "let vipCheckoutActive = false;",
                "function setVipPayExtrasVisible() {}",
                _extract_js_block(html, "function bumpUiNav("),
                _extract_js_block(html, "function currentUiNav("),
                _extract_js_block(html, "function isUiNavCurrent("),
                _extract_js_block(html, "function isScreenVisible("),
                _extract_js_block(html, "function isTabActive("),
                _extract_js_block(html, "function canApplyShopNav("),
                _extract_js_block(html, "function shopPacksAreVisible("),
                _extract_js_block(html, "function canRefreshShopPacks("),
                show_packs,
                back_to_groups,
                back_to_cats,
                toggle_alert,
                select_pack,
            ]
        )
        script = r"""
const els = {
  shopPacks: { style: { display: 'none' } },
  shopSubCats: { style: { display: '' } },
  shopCats: { style: { display: 'none' } },
  shopId: { style: { display: 'none' } },
  selPackName: { textContent: '' },
  selPackPrice: { textContent: '', innerHTML: '' },
  discInfo: { textContent: '', innerHTML: '' },
  addToCartBtn: { style: { display: '' } },
  'tab-shop': { classList: { contains: (name) => name === 'active' }, style: { display: '' } },
};
global.document = { getElementById: (id) => els[id] || { style: { display: 'none' }, classList: { contains: () => false } } };
var uid = 1;
var curCat = null;
var curPack = null;
var curGroup = 'pubg';
var shopSubView = 'group';
var bonusesFetchedAt = 0;
var BONUSES_FRESH_MS = 30000;
var userBonuses = [];
var prices = { '60 UC - 40 грн': 40 };
let renderCount = 0;
function renderPackList(cat) {
  renderCount += 1;
  els.shopPacks.style.display = '';
  els.shopSubCats.style.display = 'none';
  els.shopCats.style.display = 'none';
}
function showWithAnim(el) { el.style.display = ''; }
function loadUserBonuses() { return new Promise((resolve) => setTimeout(resolve, 40)); }
function loadPriceAlerts() { return new Promise((resolve) => setTimeout(resolve, 40)); }
function api() { return Promise.resolve({ ok: true, active: true }); }
function toast() {}
function stripPackPrice(name) { return String(name || ''); }
function getPackDiscount() { return 0; }
function discountedPrice(base) { return base; }
function pricedPack(name) { return prices[name] || 0; }
function effectivePackDiscountPct() { return 0; }
function vipDiscountForPack() { return 0; }
function isVipPackName() { return false; }
function renderSavedPlayerChips() {}
function loadSavedPlayers() {}
""" + helpers + r"""
(async () => {
  async function assertNoSnapBack(cat) {
    await showPacks(cat);
    if (els.shopPacks.style.display === 'none') throw new Error(cat + ': showPacks should open pack list');
    backToCats();
    if (curCat !== '') throw new Error(cat + ': backToCats must clear curCat');
    if (els.shopPacks.style.display !== 'none') throw new Error(cat + ': backToCats must hide shopPacks');
    if (els.shopSubCats.style.display === 'none') throw new Error(cat + ': backToCats should restore subcategories');
    await new Promise((resolve) => setTimeout(resolve, 80));
    if (els.shopPacks.style.display !== 'none') throw new Error(cat + ': stale showPacks refresh reopened shopPacks');
    if (els.shopSubCats.style.display === 'none') throw new Error(cat + ': stale refresh hid subcategories');
    if (curCat) throw new Error(cat + ': stale refresh restored curCat');
  }

  await assertNoSnapBack('rp');
  await assertNoSnapBack('rpplus');
  await assertNoSnapBack('bonuspass');
  await assertNoSnapBack('uc_small');
  await assertNoSnapBack('uc_medium');
  await assertNoSnapBack('uc_large');

  await showPacks('bonuspass');
  const rendersAfterOpen = renderCount;
  const alertPromise = togglePackPriceAlert('🎁 Бонус Пасс (Bonus Pass) - 99 грн');
  backToCats();
  await alertPromise;
  await new Promise((resolve) => setTimeout(resolve, 80));
  if (els.shopPacks.style.display !== 'none') throw new Error('togglePackPriceAlert snapped user back into packs');
  if (renderCount < rendersAfterOpen) throw new Error('unexpected render accounting');

  await showPacks('uc_small');
  const packPromise = selectPack('60 UC - 40 грн');
  backToCats();
  await packPromise;
  await new Promise((resolve) => setTimeout(resolve, 80));
  if (els.shopId.style.display !== 'none') throw new Error('selectPack snapped user into shopId after Back');
  if (els.shopPacks.style.display !== 'none') throw new Error('selectPack reopened shopPacks after Back');
  if (els.shopSubCats.style.display === 'none') throw new Error('selectPack hid subcategories after Back');

  await showPacks('rp');
  els['tab-shop'].classList.contains = () => false;
  bumpUiNav();
  await new Promise((resolve) => setTimeout(resolve, 80));
  if (els.shopSubCats.style.display !== 'none' && els.shopPacks.style.display !== 'none') {
    throw new Error('tab switch left both packs and subcats visible');
  }
  process.stdout.write('ok');
})().catch((err) => {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
"""
        result = subprocess.run(
            ["node", "-e", script],
            check=False,
            capture_output=True,
            text=True,
            timeout=8,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(result.stdout.strip(), "ok")

    def test_stacked_vip_bonus_discount_single_step_and_badge_pct(self):
        small_packs = [
            ("30 UC - 19 грн", 25),
            ("60 UC - 40 грн", 45),
            ("120 UC - 78 грн", 90),
            ("180 UC - 111 грн", 135),
            ("325 UC - 195 грн", 220),
            ("660 UC - 389 грн", 440),
        ]
        self.plus.grant_vip(STACK_USER, 3, days=30, source="admin")
        self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (STACK_USER,))
        self.main.db_exec(
            "INSERT INTO user_bonuses (user_id, bonus_type, bonus_value, used, created_at) VALUES (?,?,?,0,?)",
            (STACK_USER, "discount_small_2", 2, self.main.created_at_now()),
        )
        for pack, price in small_packs:
            self.main.db_exec(
                "INSERT OR REPLACE INTO price_overrides (pack_name, price, updated_at) VALUES (?,?,?)",
                (pack, price, self.main.created_at_now()),
            )
        self.main.invalidate_prices_cache()
        self.main.invalidate_all_read_caches()

        expected_prices = {}
        try:
            for pack, price in small_packs:
                self.assertEqual(self.main.get_effective_price(pack), price)
                expected = max(1, (price * 95) // 100)
                double_floor = max(1, ((price * 97) // 100) * 98 // 100)
                quote = self.plus.quote_pubg_order(STACK_USER, [pack], 2)
                self.assertEqual(quote["final_price"], expected, pack)
                self.assertEqual(quote["discount_pct"], 5, pack)
                self.assertEqual(quote["vip_pct"], 3, pack)
                if double_floor != expected:
                    self.assertNotEqual(quote["final_price"], double_floor, pack)
                expected_prices[pack] = expected

            html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
            js_prices = {pack: price for pack, price in small_packs}
            js_prices[RP_PACK] = 220
            js_prices["👑 Prime 1 Місяць - 45 грн"] = 45
            js = "\n".join(
                [
                    f"let prices = {json.dumps(js_prices, ensure_ascii=False)};",
                    "let _userVip = {active: true, discount_pct: 3};",
                    _extract_js_function(html, "isVipPackName"),
                    _extract_js_function(html, "vipDiscountForPack"),
                    _extract_js_function(html, "discountedPrice"),
                    _extract_js_function(html, "getPackDiscount"),
                    _extract_js_function(html, "stackedPackDiscountPct"),
                    _extract_js_function(html, "pricedPack"),
                    _extract_js_function(html, "effectivePackDiscountPct"),
                    r"""
const stacked = [{type:'discount_small_2'}];
const packs = [
  ['30 UC - 19 грн', 25, 23],
  ['60 UC - 40 грн', 45, 42],
  ['120 UC - 78 грн', 90, 85],
  ['180 UC - 111 грн', 135, 128],
  ['325 UC - 195 грн', 220, 209],
  ['660 UC - 389 грн', 440, 418],
];
for (const [pack, base, want] of packs) {
  const shown = pricedPack(pack, stacked);
  const pct = effectivePackDiscountPct(pack, stacked);
  if (shown !== want) throw new Error(pack + ' stacked price ' + shown);
  if (pct !== 5) throw new Error(pack + ' stacked badge ' + pct);
}
if (effectivePackDiscountPct('30 UC - 19 грн', []) !== 3) throw new Error('VIP-only badge');
if (pricedPack('30 UC - 19 грн', []) !== 24) throw new Error('VIP-only price');
if (effectivePackDiscountPct('👑 Royal Pass (RP) - 220 грн', []) !== 3) throw new Error('RP VIP badge');
if (pricedPack('👑 Royal Pass (RP) - 220 грн', []) !== 213) throw new Error('RP VIP price');
if (effectivePackDiscountPct('👑 Prime 1 Місяць - 45 грн', []) !== 3) throw new Error('Prime VIP badge');
if (pricedPack('👑 Prime 1 Місяць - 45 грн', []) !== 43) throw new Error('Prime VIP price');
process.stdout.write('ok');
""",
                ]
            )
            result = subprocess.run(["node", "-e", js], check=False, capture_output=True, text=True, timeout=8)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            self.assertEqual(result.stdout.strip(), "ok")

            order_pack, order_base = small_packs[3]
            expected_order = expected_prices[order_pack]
            status, order = self._user(
                "/api/submit-order",
                STACK_USER,
                method="POST",
                body={
                    "user_id": STACK_USER,
                    "username": "stackuser",
                    "pack": order_pack,
                    "player_id": "51238810",
                    "player_nick": "StackUc",
                    "amount": expected_order,
                },
            )
            self.assertEqual(status, 200, order)
            self.assertEqual(int(order.get("final_price") or 0), expected_order)
            self.assertEqual(int(order.get("discount") or 0), 5)
            self.assertEqual(int(order.get("vip_pct") or 0), 3)
            self.assertNotEqual(expected_order, max(1, ((order_base * 97) // 100) * 98 // 100))
        finally:
            for pack, _price in small_packs:
                self.main.db_exec("DELETE FROM price_overrides WHERE pack_name=?", (pack,))
            self.main.db_exec("DELETE FROM user_bonuses WHERE user_id=?", (STACK_USER,))
            self.plus.revoke_vip(STACK_USER)
            self.main.invalidate_prices_cache()
            self.main.invalidate_all_read_caches()

    def test_postgres_sql_adaptation_for_new_tables(self):
        sql = "INSERT OR IGNORE INTO user_vip (user_id, tier, expires_at, granted_at, source, order_id) VALUES (?,?,?,?,?,?)"
        adapted = _adapt_sql(sql)
        self.assertIn("ON CONFLICT", adapted)
        sql2 = "INSERT OR REPLACE INTO prime_renewal_reminders (order_id, user_id, sent_at) VALUES (?,?,?)"
        adapted2 = _adapt_sql(sql2)
        self.assertIn("ON CONFLICT", adapted2)
        src = Path(self.plus.__file__).read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS user_vip", src)
        self.assertIn("CREATE TABLE IF NOT EXISTS prime_renewal_reminders", src)
        self.plus.ensure_schema()
        row = self.main.db_query_one("SELECT name FROM sqlite_master WHERE type='table' AND name='user_vip'")
        self.assertTrue(row)
        pay = (ROOT / "payment_service.py").read_text(encoding="utf-8")
        self.assertNotIn("shop_plus", pay)
        self.assertNotIn("happy_hour", pay)


if __name__ == "__main__":
    unittest.main()
