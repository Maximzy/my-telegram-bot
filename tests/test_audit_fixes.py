import io
import os
import re
import tempfile
import unittest
from pathlib import Path

_TMP_DB_DIR = tempfile.mkdtemp(prefix="nezuko-audit-fixes-")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("OWNER_ID", "1")
os.environ.setdefault("DB_PATH", os.path.join(_TMP_DB_DIR, "test.db"))
os.environ.pop("DATABASE_URL", None)

import main

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "miniapp.html").read_text(encoding="utf-8")


def _main_script():
    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", HTML, re.S)
    return max(scripts, key=len)


class _DummyHandler:
    def __init__(self):
        self.status = None
        self.headers = {}
        self.wfile = io.BytesIO()

    def send_response(self, code):
        self.status = code

    def send_header(self, k, v):
        self.headers[k.lower()] = v

    def end_headers(self):
        pass


class TestAuditFixes(unittest.TestCase):
    def test_visibility_state_declared_before_any_top_level_render(self):
        js = _main_script()
        decl = js.index("var serviceVisibility = {};")
        for name in ("SVC_PANE_KEYS", "SHOP_VIS_KEYS", "PUBG_VIS_KEYS", "CAT_VIS_KEY"):
            pos = js.index("var " + name + " =")
            self.assertLess(pos, js.index("function renderPopular()"))
        self.assertNotIn("let serviceVisibility", js)
        self.assertNotIn("const SVC_PANE_KEYS", js)
        # No synchronous cached-price render remains at the old startup spot.
        self.assertNotIn("if (loadPricesFromStorage()) {\n  renderPopular();", js)
        cached_render = js.index("if (_cachedPricesLoaded) {")
        self.assertGreater(cached_render, decl)
        last_decl = max(js.rfind("\nlet "), js.rfind("\nconst "))
        self.assertGreater(cached_render, last_decl, "cached render must run after every let/const declaration")
        self.assertGreater(cached_render, js.index("loadServiceVisibility();"))
        self.assertLess(decl, js.index("var _cachedPricesLoaded = loadPricesFromStorage();"))

    def test_wheel_handles_empty_prizes(self):
        js = _main_script()
        build = js[js.index("function buildTapeItems("):]
        build = build[:build.index("\n}\n")]
        self.assertIn("if (!Array.isArray(prizes) || !prizes.length) return [];", build)
        tape = js[js.index("function renderTape("):]
        tape = tape[:tape.index("\n}\n")]
        self.assertIn("if (!items || !items.length)", tape)
        self.assertIn("items.filter(p => !!p)", tape)

    def test_csp_allows_google_fonts(self):
        handler = _DummyHandler()
        main._html_response(handler, "<html></html>")
        csp = handler.headers.get("content-security-policy", "")
        style = re.search(r"style-src([^;]*);", csp).group(1)
        self.assertIn("https://fonts.googleapis.com", style)
        font = re.search(r"font-src([^;]*);", csp)
        self.assertIsNotNone(font)
        self.assertIn("https://fonts.gstatic.com", font.group(1))
        self.assertIn("frame-ancestors", csp)

    def test_show_group_and_tg_shop_hide_all_shop_screens(self):
        js = _main_script()
        self.assertIn("function hideAllShopScreens()", js)
        helper = js[js.index("function hideAllShopScreens()"):]
        helper = helper[:helper.index("\n}\n")]
        self.assertIn("SHOP_SCREEN_IDS", helper)
        self.assertIn(".forEach(", helper)
        for fn in ("function showGroup(group) {", "async function showTgShop(cat) {"):
            body = js[js.index(fn):]
            body = body[:body.index("\n}\n")]
            self.assertIn("hideAllShopScreens();", body, fn)
        ids = re.search(r"const SHOP_SCREEN_IDS = \[([^\]]*)\]", js).group(1)
        for sid in ("shopCats", "shopSubCats", "shopPacks", "shopId", "shopMix", "shopPay", "shopDone", "shopTg", "shopTgPay"):
            self.assertIn(sid, ids)
            self.assertIn(sid, js[js.index("function hideAllShopScreens()"):js.index("function showGroup(group) {")])

    def test_checkout_summary_title_is_singular(self):
        self.assertEqual(HTML.count('data-i18n="order_summary_title"'), 2)
        self.assertIn('"order_summary_title": "Замовлення"', HTML)
        self.assertIn('"order_summary_title": "Заказ"', HTML)
        self.assertIn('"order_summary_title": "Order"', HTML)
        self.assertIn('data-i18n="str_22"', HTML)  # orders tab keeps plural

    def test_tg_crypto_quote_uses_state_not_ukrainian_regex(self):
        js = _main_script()
        fn = js[js.index("function refreshTgCryptoQuote()"):]
        fn = fn[:fn.index("\n}\n")]
        self.assertIn("curTgCat === 'stars'", fn)
        self.assertIn("curTgCat === 'premium'", fn)
        self.assertIn("dataset.pack", fn)
        self.assertIn("function localizedTgPayPackName(", js)
        self.assertIn("refreshTgPayPackLabel()", js)
        self.assertIn("tgPayNameEl.dataset.pack || tgPayNameEl.textContent", js)


if __name__ == "__main__":
    unittest.main()
