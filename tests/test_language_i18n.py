#!/usr/bin/env python3
"""Language persistence, localized policy, bot copy, and Mini App i18n keys."""
from __future__ import annotations

import json
import os
import re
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
USER_ID = 424260
OTHER_USER_ID = 424261
HTML_PATH = ROOT / "miniapp.html"
PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
POLICY_MARKERS = {
    "uk": [
        "ПОЛІТИКА МАГАЗИНУ NEZUKO UC SHOP",
        "1. Оформлення замовлення",
        "2. Оплата",
        "3. Виконання замовлення",
        "4. Відповідальність клієнта",
        "5. Повернення коштів",
        "6. Підтримка",
        "7. Зміна правил",
        "8. Флуд в особисті повідомлення",
        "@Manager_Nezuko",
        "Де замовлення?",
    ],
    "ru": [
        "ПОЛИТИКА МАГАЗИНА NEZUKO UC SHOP",
        "1. Оформление заказа",
        "2. Оплата",
        "3. Выполнение заказа",
        "4. Ответственность клиента",
        "5. Возврат средств",
        "6. Поддержка",
        "7. Изменение правил",
        "8. Флуд в личные сообщения",
        "@Manager_Nezuko",
        "Где заказ?",
    ],
    "en": [
        "NEZUKO UC SHOP POLICY",
        "1. Placing an order",
        "2. Payment",
        "3. Order fulfillment",
        "4. Customer responsibility",
        "5. Refunds",
        "6. Support",
        "7. Changes to the rules",
        "8. Flooding private messages",
        "@Manager_Nezuko",
        "Where is my order?",
    ],
}


def _signed_init_data(user_id: int = USER_ID) -> str:
    user = json.dumps({"id": user_id, "first_name": "Lang", "username": "languser"}, separators=(",", ":"))
    fields = {
        "auth_date": str(int(time.time())),
        "query_id": "AAElang",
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
            payload = json.loads(resp.read().decode("utf-8"))
            return resp.status, payload
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            payload = json.loads(raw) if raw else {}
        except Exception:
            payload = {"raw": raw}
        return exc.code, payload


def _extract_i18n(html: str) -> dict:
    start = html.find("const I18N = ")
    if start < 0:
        raise AssertionError("miniapp.html is missing const I18N")
    start = html.find("{", start)
    depth = 0
    for idx in range(start, len(html)):
        ch = html[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return json.loads(html[start : idx + 1])
    raise AssertionError("I18N object is not closed")


class LanguageUnitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["TELEGRAM_BOT_TOKEN"] = BOT_TOKEN
        os.environ["ADMIN_PASSWORD"] = ADMIN_PASSWORD
        os.environ["DISABLE_BOT"] = "1"
        os.environ.setdefault("DATA_DIR", "/tmp/nezuko-language-i18n-tests")
        os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
        os.chdir(ROOT)
        import main as main_mod
        import i18n as i18n_mod

        cls.main = main_mod
        cls.i18n = i18n_mod

    def setUp(self):
        self.main.db_exec("DELETE FROM user_languages WHERE user_id IN (?,?)", (USER_ID, OTHER_USER_ID))
        self.i18n._lang_cache.clear()

    def test_default_language_is_uk(self):
        self.assertEqual(self.i18n.get_user_lang(USER_ID), "uk")
        self.assertEqual(self.i18n.normalize_lang(""), "uk")
        self.assertEqual(self.i18n.normalize_lang("de"), "uk")

    def test_language_persists_and_rejects_invalid_codes(self):
        self.assertEqual(self.i18n.set_user_lang(USER_ID, "ru"), "ru")
        self.assertEqual(self.i18n.get_user_lang(USER_ID), "ru")
        self.assertEqual(self.i18n.set_user_lang(USER_ID, "en"), "en")
        self.assertEqual(self.i18n.get_user_lang(USER_ID), "en")
        with self.assertRaises(ValueError):
            self.i18n.set_user_lang(USER_ID, "de")
        self.assertEqual(self.i18n.get_user_lang(USER_ID), "en")

    def test_policy_texts_are_complete_in_all_languages(self):
        for lang, markers in POLICY_MARKERS.items():
            text = self.i18n.default_policy(lang)
            for marker in markers:
                self.assertIn(marker, text, f"{lang} missing {marker}")
        self.assertEqual(self.main.DEFAULT_POLICY_TEXT, self.i18n.POLICY_TEXTS["uk"])
        self.assertIn("Royal Pass", self.main.DEFAULT_POLICY_TEXT)
        self.assertIn("Telegram Premium", self.main.DEFAULT_POLICY_TEXT)

    def test_stock_and_legacy_policy_are_localized(self):
        self.assertTrue(self.i18n.is_stock_policy(""))
        self.assertTrue(self.i18n.is_stock_policy(self.i18n.POLICY_TEXTS["uk"]))
        self.assertTrue(self.i18n.is_stock_policy(self.i18n.LEGACY_DEFAULT_POLICY_UK))
        self.assertTrue(self.i18n.is_stock_policy(self.i18n.LEGACY_DEFAULT_POLICY_UK.replace("\n", "\r\n")))
        self.assertTrue(self.i18n.is_stock_policy("  " + self.i18n.POLICY_TEXTS["uk"].replace("\n", "\r\n") + "  "))
        self.assertEqual(self.i18n.policy_for_lang("ru", self.i18n.LEGACY_DEFAULT_POLICY_UK), self.i18n.POLICY_TEXTS["ru"])
        self.assertEqual(self.i18n.policy_for_lang("en", ""), self.i18n.POLICY_TEXTS["en"])
        custom = "CUSTOM SHOP RULES ONLY"
        self.assertEqual(self.i18n.policy_for_lang("uk", custom), custom)
        self.assertEqual(self.i18n.policy_for_lang("ru", custom), self.i18n.POLICY_TEXTS["ru"])

    def test_telegram_policy_escapes_manager_underscore_in_all_languages(self):
        for lang in ("uk", "ru", "en"):
            raw = self.i18n.default_policy(lang)
            escaped = self.main.policy_text_for_telegram(raw)
            self.assertIn("@Manager\\_Nezuko", escaped)
            self.assertNotIn("@Manager_Nezuko", escaped.replace("@Manager\\_Nezuko", ""))

    def test_bot_start_and_menu_follow_saved_language(self):
        self.i18n.set_user_lang(USER_ID, "ru")
        self.assertIn("Привет!", self.i18n.tu(USER_ID, "start_hello"))
        self.assertEqual(self.i18n.tu(USER_ID, "btn_shop"), "🛍 Магазин")
        self.assertEqual(self.i18n.tu(USER_ID, "btn_policy"), "📄 Политика")
        self.i18n.set_user_lang(USER_ID, "en")
        self.assertIn("Welcome!", self.i18n.tu(USER_ID, "start_hello"))
        self.assertEqual(self.i18n.tu(USER_ID, "btn_orders"), "📋 My orders")
        self.assertIn("How to use the bot", self.i18n.tu(USER_ID, "help_text"))
        self.i18n.set_user_lang(USER_ID, "uk")
        self.assertIn("Вітаю!", self.i18n.tu(USER_ID, "start_hello"))
        kb = self.main.get_main_kb(USER_ID)
        flat = [cell for row in kb for cell in row]
        self.assertTrue(any("Мова" in cell or "Язык" in cell or "Language" in cell for cell in flat))

    def test_bot_button_matching_accepts_all_languages(self):
        self.assertTrue(self.i18n.is_btn("📄 Політика", "btn_policy"))
        self.assertTrue(self.i18n.is_btn("📄 Политика", "btn_policy"))
        self.assertTrue(self.i18n.is_btn("📄 Policy", "btn_policy"))
        self.assertTrue(self.i18n.is_btn("🛍 Shop", "btn_shop"))
        self.assertTrue(self.i18n.is_btn("⚙️ Адмін", "btn_admin"))
        self.assertTrue(self.i18n.is_btn("⚙️ Админ", "btn_admin"))
        self.assertTrue(self.i18n.is_btn("⚙️ Admin", "btn_admin"))
        self.assertFalse(self.i18n.is_btn("random", "btn_shop"))
        source = Path(self.main.__file__).read_text(encoding="utf-8")
        self.assertIn('i18n.is_btn(text, "btn_admin")', source)
        self.assertNotIn('if text == "⚙️ Адмін":', source)

    def test_bot_catalog_keys_match_across_languages(self):
        uk_keys = set(self.i18n.BOT["uk"])
        for lang in ("ru", "en"):
            self.assertEqual(uk_keys, set(self.i18n.BOT[lang]), lang)
            for key, uk_text in self.i18n.BOT["uk"].items():
                self.assertEqual(
                    set(PLACEHOLDER_RE.findall(uk_text)),
                    set(PLACEHOLDER_RE.findall(self.i18n.BOT[lang][key])),
                    f"{lang}:{key}",
                )

    def test_catalog_content_localizes_for_ru_and_en(self):
        self.assertEqual(self.i18n.localize_text("Новачок", "en"), "Newbie")
        self.assertEqual(self.i18n.localize_text("Новачок", "ru"), "Новичок")
        self.assertIn("Month", self.i18n.localize_text("👑 Prime 1 Місяць", "en"))
        self.assertIn("Месяц", self.i18n.localize_text("👑 Prime 1 Місяць", "ru"))
        payload = self.i18n.localize_payload(
            {"achievements": [{"name": "Новачок", "hint": "Зробити першу покупку.", "pack": "30 UC - 19 грн"}]},
            "en",
        )
        self.assertEqual(payload["achievements"][0]["name"], "Newbie")
        self.assertEqual(payload["achievements"][0]["pack"], "30 UC - 19 грн")
        self.assertEqual(self.i18n.localize_text("Замовлення не знайдено", "en"), "Order not found")


class MiniAppI18nKeyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = HTML_PATH.read_text(encoding="utf-8")
        cls.i18n = _extract_i18n(cls.html)

    def test_language_switcher_is_in_profile(self):
        self.assertIn('id="langCard"', self.html)
        self.assertIn('id="langSwitch"', self.html)
        self.assertNotIn('id="headerLangSwitch"', self.html)
        self.assertNotIn('header-lang', self.html)
        self.assertIn("🇺🇦 Українська", self.html)
        self.assertIn("🇷🇺 Русский", self.html)
        self.assertIn("🇬🇧 English", self.html)
        self.assertIn("function setLanguage(", self.html)
        self.assertIn("function applyI18n(", self.html)
        self.assertIn("/api/user/language", self.html)
        self.assertIn("nezuko_lang", self.html)
        self.assertIn("function refreshLocalizedViews(", self.html)
        self.assertIn("refreshLocalizedViews();", self.html)
        self.assertIn("UC — Оберіть розмір", self.html)
        self.assertIn("data-i18n=\"uc_choose_size\"", self.html)
        self.assertIn("data-i18n=\"help_step_1\"", self.html)
        self.assertIn("function money(", self.html)

    def test_translation_keys_exist_in_uk_ru_en_with_matching_placeholders(self):
        uk_keys = set(self.i18n["uk"])
        self.assertGreater(len(uk_keys), 100)
        for lang in ("uk", "ru", "en"):
            self.assertEqual(uk_keys, set(self.i18n[lang]), lang)
        for key in uk_keys:
            placeholders = {lang: set(PLACEHOLDER_RE.findall(self.i18n[lang][key])) for lang in ("uk", "ru", "en")}
            self.assertEqual(placeholders["uk"], placeholders["ru"], key)
            self.assertEqual(placeholders["uk"], placeholders["en"], key)
            for lang in ("uk", "ru", "en"):
                self.assertTrue(str(self.i18n[lang][key]).strip(), f"empty {lang}:{key}")
                self.assertNotIn("i18n_key", self.i18n[lang][key])

    def test_data_i18n_keys_exist_in_catalog(self):
        keys = set(re.findall(r'data-i18n(?:-html|-placeholder|-aria)?="([^"]+)"', self.html))
        missing = sorted(k for k in keys if k not in self.i18n["uk"])
        self.assertFalse(missing, missing)

    def test_buyer_chrome_is_wired_for_translation(self):
        self.assertIn('data-i18n="mood_sub"', self.html)
        self.assertIn('data-i18n-html="calc_hint_html"', self.html)
        self.assertIn('data-i18n="str_61"', self.html)
        self.assertIn("X-App-Lang", self.html)
        self.assertIn("function displayPackName(", self.html)
        self.assertIn("Настрій магазину", self.i18n["uk"]["mood_sub"])
        self.assertNotEqual(self.i18n["ru"]["mood_sub"], self.i18n["uk"]["mood_sub"])
        self.assertNotEqual(self.i18n["en"]["calc_hint_html"], self.i18n["uk"]["calc_hint_html"])

    def test_mood_card_omits_online_count(self):
        self.assertEqual(self.i18n["uk"]["mood_sub"], "Настрій магазину")
        self.assertEqual(self.i18n["ru"]["mood_sub"], "Настроение магазина")
        self.assertEqual(self.i18n["en"]["mood_sub"], "Shop mood")
        self.assertEqual(self.i18n["uk"]["str_241"], "Настрій магазину")
        self.assertEqual(self.i18n["ru"]["str_241"], "Настроение магазина")
        self.assertEqual(self.i18n["en"]["str_241"], "Shop mood")
        self.assertNotIn("nezukoOnlineCnt", self.html)
        self.assertNotIn("• онлайн:", self.html)
        self.assertNotIn("• online:", self.html)
        self.assertNotIn("getElementById('nezukoOnlineCnt')", self.html)
        main_src = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('if path == "/api/online-count":', main_src)


class LanguageApiTests(unittest.TestCase):
    server = None
    thread = None
    base = None
    main = None

    @classmethod
    def setUpClass(cls):
        os.environ["TELEGRAM_BOT_TOKEN"] = BOT_TOKEN
        os.environ["ADMIN_PASSWORD"] = ADMIN_PASSWORD
        os.environ["DISABLE_BOT"] = "1"
        os.environ.setdefault("DATA_DIR", "/tmp/nezuko-language-i18n-tests")
        os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
        os.chdir(ROOT)
        import main as main_mod

        cls.main = main_mod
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
        self.main.db_exec("DELETE FROM user_languages WHERE user_id=?", (USER_ID,))
        self.main.i18n._lang_cache.clear()
        self.main.invalidate_user_read_cache(USER_ID, "profile")

    def _headers(self):
        return {"X-Telegram-Init-Data": _signed_init_data(USER_ID)}

    def test_profile_returns_default_uk_and_language_can_be_updated(self):
        status, profile = _http_json(f"{self.base}/api/profile?user_id={USER_ID}", headers=self._headers())
        self.assertEqual(status, 200, profile)
        self.assertEqual(profile.get("lang"), "uk")

        status, saved = _http_json(
            f"{self.base}/api/user/language",
            method="POST",
            body={"lang": "ru"},
            headers=self._headers(),
        )
        self.assertEqual(status, 200, saved)
        self.assertEqual(saved.get("lang"), "ru")

        status, profile = _http_json(f"{self.base}/api/profile?user_id={USER_ID}", headers=self._headers())
        self.assertEqual(profile.get("lang"), "ru")

        status, saved = _http_json(
            f"{self.base}/api/user/language",
            method="POST",
            body={"lang": "en"},
            headers=self._headers(),
        )
        self.assertEqual(status, 200, saved)
        self.assertEqual(saved.get("lang"), "en")

    def test_invalid_language_is_rejected_with_400(self):
        status, payload = _http_json(
            f"{self.base}/api/user/language",
            method="POST",
            body={"lang": "de"},
            headers=self._headers(),
        )
        self.assertEqual(status, 400)
        self.assertFalse(payload.get("ok"))

    def test_language_endpoint_requires_init_data(self):
        status, payload = _http_json(f"{self.base}/api/user/language")
        self.assertEqual(status, 401)
        self.assertFalse(payload.get("ok", True))

    def test_policy_api_uses_query_lang_and_saved_language(self):
        status, uk = _http_json(f"{self.base}/api/policy?lang=uk")
        self.assertEqual(status, 200, uk)
        self.assertIn("ПОЛІТИКА МАГАЗИНУ NEZUKO UC SHOP", uk.get("policy") or "")

        status, ru = _http_json(f"{self.base}/api/policy?lang=ru")
        self.assertEqual(status, 200, ru)
        self.assertIn("ПОЛИТИКА МАГАЗИНА NEZUKO UC SHOP", ru.get("policy") or "")
        self.assertIn("@Manager_Nezuko", ru.get("policy") or "")

        status, en = _http_json(f"{self.base}/api/policy?lang=en")
        self.assertEqual(status, 200, en)
        self.assertIn("NEZUKO UC SHOP POLICY", en.get("policy") or "")

        _http_json(
            f"{self.base}/api/user/language",
            method="POST",
            body={"lang": "ru"},
            headers=self._headers(),
        )
        status, saved = _http_json(f"{self.base}/api/policy", headers=self._headers())
        self.assertEqual(status, 200, saved)
        self.assertEqual(saved.get("lang"), "ru")
        self.assertIn("ПОЛИТИКА МАГАЗИНА NEZUKO UC SHOP", saved.get("policy") or "")

        status, override = _http_json(f"{self.base}/api/policy?lang=en", headers=self._headers())
        self.assertEqual(override.get("lang"), "en")
        self.assertIn("NEZUKO UC SHOP POLICY", override.get("policy") or "")

    def test_achievements_api_respects_app_lang_header(self):
        status, uk = _http_json(
            f"{self.base}/api/achievements?user_id={USER_ID}",
            headers={**self._headers(), "X-App-Lang": "uk"},
        )
        self.assertEqual(status, 200, uk)
        names_uk = {item.get("id"): item.get("name") for item in uk.get("achievements") or []}
        self.assertEqual(names_uk.get("novice"), "Новачок")

        status, en = _http_json(
            f"{self.base}/api/achievements?user_id={USER_ID}",
            headers={**self._headers(), "X-App-Lang": "en"},
        )
        self.assertEqual(status, 200, en)
        names_en = {item.get("id"): item.get("name") for item in en.get("achievements") or []}
        self.assertEqual(names_en.get("novice"), "Newbie")

        status, ru = _http_json(
            f"{self.base}/api/achievements?user_id={USER_ID}",
            headers={**self._headers(), "X-App-Lang": "ru"},
        )
        self.assertEqual(status, 200, ru)
        names_ru = {item.get("id"): item.get("name") for item in ru.get("achievements") or []}
        self.assertEqual(names_ru.get("novice"), "Новичок")


if __name__ == "__main__":
    unittest.main()
