#!/usr/bin/env python3
"""Stars / Premium checkout recommends paying with crypto (uk / ru / en)."""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "miniapp.html").read_text(encoding="utf-8")

EXPECTED = {
    "uk": {
        "pay_crypto_recommended": "(рекомендовано)",
        "pay_crypto_faster": "⚡ Криптою швидше — замовлення обробляється миттєво",
    },
    "ru": {
        "pay_crypto_recommended": "(рекомендовано)",
        "pay_crypto_faster": "⚡ Криптой быстрее — выдача проходит быстрее",
    },
    "en": {
        "pay_crypto_recommended": "(recommended)",
        "pay_crypto_faster": "⚡ Faster with crypto — quicker delivery",
    },
}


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


def _block(html: str, element_id: str) -> str:
    """Return the markup of the <div id=...> block, balanced by nested <div> tags."""
    marker = f'id="{element_id}"'
    start = html.find(marker)
    if start < 0:
        raise AssertionError(f"missing #{element_id}")
    start = html.rfind("<div", 0, start)
    depth = 0
    for m in re.finditer(r"<div\b|</div>", html[start:]):
        depth += 1 if m.group(0) == "<div" else -1
        if depth == 0:
            return html[start : start + m.end()]
    raise AssertionError(f"unbalanced #{element_id}")


class RecommendCryptoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.i18n = _extract_i18n(HTML)
        cls.tg_pay = _block(HTML, "shopTgPay")
        cls.method = _block(HTML, "tgPayMethodCard")
        cls.pubg_pay = _block(HTML, "shopPay")

    def test_badge_is_next_to_crypto_option(self):
        crypto_btn = re.search(
            r'<button[^>]*id="tgPayMethodCryptoBtn"[^>]*>(.*?)</button>', self.method, re.S
        )
        self.assertIsNotNone(crypto_btn)
        inner = crypto_btn.group(1)
        self.assertIn('data-i18n="pay_crypto"', inner)
        self.assertIn('id="tgPayCryptoRecommended"', inner)
        self.assertIn('data-i18n="pay_crypto_recommended"', inner)
        self.assertIn("(рекомендовано)", inner)
        self.assertIn("onclick=\"selectTgPayMethod('crypto')\"", crypto_btn.group(0))

    def test_card_option_has_no_badge(self):
        card_btn = re.search(
            r'<button[^>]*id="tgPayMethodCardBtn"[^>]*>(.*?)</button>', self.method, re.S
        )
        self.assertIsNotNone(card_btn)
        self.assertNotIn("pay_crypto_recommended", card_btn.group(1))
        self.assertIn('data-i18n="pay_card_uah"', card_btn.group(0))

    def test_faster_note_sits_under_selector(self):
        note = re.search(r'<div[^>]*id="tgPayCryptoFasterNote"[^>]*>(.*?)</div>', self.method, re.S)
        self.assertIsNotNone(note)
        self.assertIn('data-i18n="pay_crypto_faster"', note.group(0))
        self.assertIn("⚡", note.group(1))
        self.assertGreater(note.start(), self.method.find('id="tgPayMethodCryptoBtn"'))
        # Note lives inside the method card, so it hides together with the selector
        # when crypto is unavailable or the referral balance covers the whole order.
        self.assertIn('id="tgPayCryptoFasterNote"', self.tg_pay)

    def test_translations_in_all_three_languages(self):
        for lang, expected in EXPECTED.items():
            self.assertIn(lang, self.i18n)
            for key, value in expected.items():
                self.assertEqual(self.i18n[lang].get(key), value, f"{lang}.{key}")
        # Existing crypto label is untouched.
        self.assertEqual(self.i18n["uk"]["pay_crypto"], "💎 Крипта (GRAM / USDT TON)")
        self.assertEqual(self.i18n["en"]["pay_crypto"], "💎 Crypto (GRAM / USDT TON)")

    def test_pubg_uc_checkout_is_unchanged(self):
        for needle in (
            "tgPayCryptoRecommended",
            "tgPayCryptoFasterNote",
            "pay_crypto_recommended",
            "pay_crypto_faster",
            "tgPayMethodCryptoBtn",
            "рекомендовано",
            "(recommended)",
        ):
            self.assertNotIn(needle, self.pubg_pay, needle)
        self.assertEqual(HTML.count('id="tgPayCryptoRecommended"'), 1)
        self.assertEqual(HTML.count('id="tgPayCryptoFasterNote"'), 1)

    def test_selector_is_only_used_by_stars_and_premium(self):
        # shopTgPay is opened only from goToTgPay(), which serves Stars and Premium.
        self.assertEqual(HTML.count('onclick="goToTgPay()"'), 1)
        body = HTML[HTML.find("function goToTgPay()"):]
        body = body[: body.find("\nfunction ", 1)]
        self.assertIn("curTgCat === 'stars'", body)
        self.assertIn("shopTgPay", body)

    def test_mobile_layout_styles_present(self):
        self.assertIn(".tg-pay-method-row{display:flex", HTML)
        self.assertIn("#tgPayMethodCryptoBtn{flex-direction:column", HTML)
        self.assertIn("min-width:0", HTML[HTML.find(".tg-pay-method-row>button"):][:200])

    def test_method_switching_logic_untouched(self):
        self.assertIn("function selectTgPayMethod(method)", HTML)
        self.assertIn("cryptoBtn.className = _tgPayMethod === 'crypto' ? 'btn btn-sm' : 'btn-ghost btn btn-sm';", HTML)


if __name__ == "__main__":
    unittest.main()
