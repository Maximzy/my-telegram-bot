#!/usr/bin/env python3
"""Admin service visibility toggles (Mini App + Telegram bot)."""
from __future__ import annotations

import json
import os
import re
import shutil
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
OWNER_ID = 1440236609
USER_ID = 884377
DATA_DIR = "/tmp/nezuko-service-visibility-tests"


def _http_json(url, method="GET", body=None, headers=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw) if raw else {}
        except Exception:
            return exc.code, {"raw": raw}


def _signed(uid):
    return build_telegram_init_data(
        {"auth_date": str(int(time.time())), "query_id": "AAVisibility", "user": json.dumps({"id": uid, "first_name": "Vis"})},
        BOT_TOKEN,
    )


class ServiceVisibilityTests(unittest.TestCase):
    server = None

    @classmethod
    def setUpClass(cls):
        os.environ["TELEGRAM_BOT_TOKEN"] = BOT_TOKEN
        os.environ["ADMIN_PASSWORD"] = ADMIN_PASSWORD
        os.environ["DISABLE_BOT"] = "1"
        os.environ["OWNER_ID"] = str(OWNER_ID)
        os.environ["DATA_DIR"] = DATA_DIR
        shutil.rmtree(DATA_DIR, ignore_errors=True)
        os.makedirs(DATA_DIR, exist_ok=True)
        os.chdir(ROOT)
        import main as main_mod
        cls.main = main_mod
        main_mod._tg_api_request = lambda *a, **k: True
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), main_mod.PolicyHandler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        host, port = cls.server.server_address
        cls.base = f"http://{host}:{port}"
        status, payload = _http_json(f"{cls.base}/api/admin/auth", method="POST", body={"password": ADMIN_PASSWORD})
        if status != 200 or not payload.get("token"):
            raise RuntimeError(f"admin auth failed: {status} {payload}")
        cls.token = payload["token"]

    @classmethod
    def tearDownClass(cls):
        if cls.server:
            cls.server.shutdown()
            cls.server.server_close()
        shutil.rmtree(DATA_DIR, ignore_errors=True)

    def setUp(self):
        self._reset()
        self.main.reset_rate_limits()

    def tearDown(self):
        self._reset()

    def _reset(self):
        self.main.db_exec("DELETE FROM settings WHERE key=?", (self.main.SERVICE_VISIBILITY_SETTING,))
        self.main.invalidate_settings_cache(self.main.SERVICE_VISIBILITY_SETTING)

    def _admin(self, path, method="GET", body=None, token=True):
        return _http_json(f"{self.base}{path}", method=method, body=body,
                          headers={"X-Admin-Token": self.token} if token else {})

    def _user(self, path, method="GET", body=None):
        return _http_json(f"{self.base}{path}", method=method, body=body,
                          headers={"X-Telegram-Init-Data": _signed(USER_ID)})

    def _hide(self, **services):
        status, payload = self._admin("/api/admin/service-visibility", "POST", {"services": services})
        self.assertEqual(status, 200, payload)
        return payload

    def _flat(self, kb):
        return [b for row in kb for b in row]

    # ── tests ──
    def test_default_all_visible(self):
        status, pub = _http_json(f"{self.base}/api/service-visibility")
        self.assertEqual(status, 200, pub)
        forced = set(self.main.FORCE_DISABLED_SERVICES)
        self.assertEqual(set(pub.get("hidden") or []), forced)
        self.assertTrue(pub["visible"])
        self.assertTrue(all(v for k, v in pub["visible"].items() if k not in forced))
        self.assertTrue(all(not pub["visible"][k] for k in forced))
        status, adm = self._admin("/api/admin/service-visibility")
        self.assertEqual(status, 200, adm)
        keys = {s["key"] for s in adm["services"]}
        for expected in ("uc", "prime", "prime_plus", "rise", "rp", "rp_plus", "bonus_pass", "vip",
                         "tg_stars", "tg_premium", "bonus", "wheel", "points", "referral", "top",
                         "reviews", "support", "calc", "policy", "help", "achievements", "checkin"):
            self.assertIn(expected, keys)
        self.assertTrue(all(s["visible"] for s in adm["services"] if s["key"] not in forced))
        self.assertTrue(all(not s["visible"] for s in adm["services"] if s["key"] in forced))
        self.assertTrue(all(s["label"] and s["group_label"] for s in adm["services"]))

    def test_admin_auth_required(self):
        status, _ = self._admin("/api/admin/service-visibility", token=False)
        self.assertEqual(status, 403)
        status, _ = self._admin("/api/admin/service-visibility", "POST", {"key": "uc", "visible": False}, token=False)
        self.assertEqual(status, 403)
        status, _ = _http_json(f"{self.base}/api/admin/service-visibility", method="POST",
                               body={"key": "uc", "visible": False}, headers={"X-Admin-Token": "wrong"})
        self.assertEqual(status, 403)
        self.assertEqual(self.main.get_hidden_services(), set())

    def test_toggle_and_persistence(self):
        payload = self._hide(uc=False, wheel=False)
        hidden = {s["key"] for s in payload["services"] if not s["visible"]}
        self.assertEqual(hidden, {"uc", "wheel"} | set(self.main.FORCE_DISABLED_SERVICES))
        stored = json.loads(self.main.db_query_one(
            "SELECT value FROM settings WHERE key=?", (self.main.SERVICE_VISIBILITY_SETTING,))[0])
        self.assertEqual(sorted(stored), ["uc", "wheel"])
        # Simulate restart: drop the in-memory settings cache and reload from DB.
        self.main.invalidate_settings_cache()
        self.assertEqual(self.main.get_hidden_services(), {"uc", "wheel"})
        status, payload = self._admin("/api/admin/service-visibility", "POST", {"key": "uc", "visible": True})
        self.assertEqual(status, 200, payload)
        self.assertEqual(self.main.get_hidden_services(), {"wheel"})
        status, payload = self._admin("/api/admin/service-visibility", "POST", {"key": "nope", "visible": False})
        self.assertEqual(status, 400)

    def test_public_endpoint_reflects_hidden(self):
        self._hide(tg_premium=False)
        status, pub = _http_json(f"{self.base}/api/service-visibility")
        self.assertEqual(status, 200)
        self.assertEqual(set(pub["hidden"]), {"tg_premium"} | set(self.main.FORCE_DISABLED_SERVICES))
        self.assertFalse(pub["visible"]["tg_premium"])
        self.assertTrue(pub["visible"]["tg_stars"])

    def test_backend_blocks_hidden_orders(self):
        uc_pack = next(iter(self.main.PACKS))
        body = {"user_id": USER_ID, "username": "vis", "pack": uc_pack, "player_id": "5123456789",
                "player_nick": "Vis", "amount": self.main.PACKS[uc_pack]}
        self._hide(uc=False)
        status, res = self._user("/api/submit-order", "POST", body)
        self.assertEqual(status, 403, res)
        self.assertIn("недоступна", res.get("error", ""))
        status, res = self._user("/api/cart/add", "POST", {"user_id": USER_ID, "pack": uc_pack})
        self.assertEqual(status, 403, res)
        # Other products still order normally.
        prime = next(iter(self.main.PRIME_PACKS))
        status, res = self._user("/api/submit-order", "POST", dict(body, pack=prime, amount=self.main.PRIME_PACKS[prime]))
        self.assertEqual(status, 200, res)
        self._hide(uc=True)
        status, res = self._user("/api/submit-order", "POST", body)
        self.assertEqual(status, 200, res)

    def test_backend_blocks_hidden_tg_and_services(self):
        self._hide(tg_stars=False, wheel=False, bonus=False)
        status, res = self._user("/api/submit-tg-order", "POST", {
            "user_id": USER_ID, "username": "vis", "pack": "⭐ 100 Зірок Telegram", "tg_tag": "@visuser"})
        self.assertEqual(status, 403, res)
        status, res = self._user("/api/wheel/spin-free", "POST", {"user_id": USER_ID})
        self.assertEqual(status, 403, res)
        status, res = self._user("/api/promo", "POST", {"user_id": USER_ID, "code": "NONE"})
        self.assertEqual(status, 403, res)
        prem = self.main.get_effective_premium_packs()[0]
        status, res = self._user("/api/submit-tg-order", "POST", {
            "user_id": USER_ID, "username": "vis", "pack": prem["id"], "tg_tag": "@visuser"})
        self.assertNotEqual(status, 403, res)

    def test_bot_keyboard_omits_hidden_services(self):
        m = self.main
        before_main = self._flat(m.get_main_kb(USER_ID))
        before_shop = self._flat(m.get_shop_kb(USER_ID).keyboard and [[b.text for b in row] for row in m.get_shop_kb(USER_ID).keyboard])
        self.assertIn("🏆 Топ донатерів", before_main)
        self.assertIn("💸 Купити UC", before_shop)
        self._hide(uc=False, top=False, prime=False)
        main_kb = self._flat(m.get_main_kb(USER_ID))
        shop_kb = self._flat([[b.text for b in row] for row in m.get_shop_kb(USER_ID).keyboard])
        self.assertNotIn("🏆 Топ донатерів", main_kb)
        self.assertIn("🛍 Магазин", main_kb)
        self.assertNotIn("💸 Купити UC", shop_kb)
        self.assertNotIn("👑 Prime", shop_kb)
        self.assertIn("👑 Prime Plus", shop_kb)
        self.assertIn("🔙 Назад", shop_kb)
        self.assertTrue(all(len(row) > 0 for row in m.get_shop_kb(USER_ID).keyboard))
        for lang in ("ru", "en"):
            m.i18n.set_user_lang(USER_ID, lang)
            loc = self._flat(m.get_main_kb(USER_ID))
            self.assertNotIn(m.i18n.BOT[lang]["btn_top"], loc)
        m.i18n.set_user_lang(USER_ID, "uk")
        self.assertIn("тимчасово недоступна", m.service_unavailable_text(lang="uk"))
        self.assertIn("temporarily unavailable", m.service_unavailable_text(lang="en"))

    def test_miniapp_has_visibility_ui(self):
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        self.assertIn("👁 Видимість послуг", html)
        self.assertIn('id="adminVisibilityList"', html)
        self.assertIn('data-atab="avisibility"', html)
        self.assertIn("/api/service-visibility", html)
        self.assertIn("/api/admin/service-visibility", html)
        self.assertIn("function applyServiceVisibilityUi", html)
        self.assertIn("function toggleServiceVisibility", html)
        self.assertIn(".svc-off{display:none!important}", html)
        self.assertIn("Показано", html)
        self.assertIn("Приховано", html)

    def test_toast_hidden_cleanly_when_inactive(self):
        html = (ROOT / "miniapp.html").read_text(encoding="utf-8")
        m = re.search(r"\n\.toast\{([^}]*)\}", html)
        self.assertTrue(m)
        base = m.group(1)
        self.assertIn("opacity:0", base)
        self.assertIn("visibility:hidden", base)
        self.assertIn("pointer-events:none", base)
        self.assertIn("translateY(calc(100% + 140px", base)
        self.assertNotIn("translateY(120px)", base)
        shown = re.search(r"\.toast\.show\{([^}]*)\}", html).group(1)
        self.assertIn("opacity:1", shown)
        self.assertIn("visibility:visible", shown)
        self.assertIn("translateY(0)", shown)


if __name__ == "__main__":
    unittest.main()
