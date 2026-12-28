#!/usr/bin/env python3
"""Mini App Telegram-style pill category tab bars."""
from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML_PATH = ROOT / "miniapp.html"


def _html() -> str:
    return HTML_PATH.read_text(encoding="utf-8")


def _inline_scripts(html: str) -> list[str]:
    return re.findall(r"<script>(.*?)</script>", html, flags=re.S)


class MiniAppPillTabsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _html()

    def test_pill_tab_bar_markup_and_css(self):
        html = self.html
        self.assertIn(".pill-tab-bar{", html)
        self.assertIn("border-radius:999px", html)
        self.assertIn("scrollbar-width:none", html)
        self.assertIn("::-webkit-scrollbar{display:none}", html.replace(" ", ""))
        self.assertIn("overflow-x:auto", html)
        self.assertIn("-webkit-overflow-scrolling:touch", html)
        self.assertIn("backdrop-filter:blur", html)
        self.assertIn('id="svcCatBar"', html)
        self.assertIn('id="adminCatBar"', html)
        self.assertIn('id="profilePillBar"', html)
        self.assertLess(html.find('id="adminCatBar"'), html.find('id="atab-aords"'))
        self.assertLess(html.find('id="svcCatBar"'), html.find('id="svc-bonus"'))
        self.assertLess(html.find('id="langCard"'), html.find('id="profilePillBar"'))
        self.assertIn("pill-tab-sticky", html)
        self.assertIn("pill-tab-badge", html)

    def test_js_switching_helpers_center_and_remember(self):
        html = self.html
        self.assertIn("function scrollPillIntoView(", html)
        self.assertIn("inline: 'center'", html)
        self.assertIn("behavior: 'smooth'", html)
        self.assertIn("block: 'nearest'", html)
        self.assertIn("function activateServicePane(", html)
        self.assertIn("function activateAdminPane(", html)
        self.assertIn("function switchProfilePane(", html)
        self.assertIn("function openProfilePane(", html)
        self.assertIn("function openServicePane(", html)
        self.assertIn("function openAdminPane(", html)
        self.assertIn("function restoreServiceCategory(", html)
        self.assertIn("function restoreAdminCategory(", html)
        self.assertIn("function restoreProfilePane(", html)
        self.assertIn("rememberPill('svc-cat'", html)
        self.assertIn("rememberPill('admin-cat'", html)
        self.assertIn("rememberPill('profile-pane'", html)
        self.assertIn("switchProfilePane('vip')", html)
        self.assertIn("openProfilePane('achs')", html)
        self.assertIn("openProfilePane('vip')", html)

    def test_services_admin_profile_category_pills(self):
        html = self.html
        for label in (
            "Бонуси й ігри",
            "Промо й реферали",
            "Спільнота",
            "Підтримка й інфо",
            "Усі",
        ):
            self.assertIn(label, html)
        for cat, label in (
            ("orders", "Замовлення"),
            ("cards", "Картки"),
            ("catalog", "Каталог/Ціни"),
            ("promo", "Промо/Бонуси"),
            ("users", "Користувачі"),
            ("broadcast", "Розсилки"),
            ("support", "Підтримка"),
            ("settings", "Налаштування"),
        ):
            self.assertIn(f'data-admin-cat="{cat}"', html)
            self.assertIn(label, html)
        self.assertIn('data-ptab="profile"', html)
        self.assertIn('Профіль', html)
        self.assertIn('data-ptab="achs"', html)
        self.assertIn('Досягнення', html)
        self.assertIn('data-ptab="vip">VIP', html)
        self.assertIn('id="ptab-profile"', html)
        self.assertIn('id="ptab-achs"', html)
        self.assertIn('id="ptab-vip"', html)
        self.assertIn('id="adminOrdersBadge"', html)
        self.assertIn("setPillBadge('adminOrdersBadge'", html)
        self.assertIn("setPillBadge('adminSupportBadge'", html)

    def test_existing_ids_handlers_and_panes_remain(self):
        html = self.html
        for svc in (
            "bonus",
            "referral",
            "wheel",
            "top",
            "reviews",
            "points",
            "support",
            "calc",
            "policy",
            "help",
        ):
            self.assertIn(f'id="svc-{svc}"', html)
            self.assertIn(f'data-svc="{svc}"', html)
        for atab in (
            "aords",
            "astats",
            "aadmins",
            "apromos",
            "aprices",
            "apointsprices",
            "atgprices",
            "areviews",
            "aachiev",
            "afind",
            "abroadcast",
            "agrowth",
            "awheel",
            "acart",
            "atickets",
            "apolicy",
            "asales",
            "auserfull",
            "acards",
        ):
            self.assertIn(f'id="atab-{atab}"', html)
            self.assertIn(f'data-atab="{atab}"', html)
        for marker in (
            'id="svcTabs"',
            'id="aTabs"',
            'id="promoCode"',
            'onclick="activatePromo()"',
            'id="vipCard"',
            'id="achGrid"',
            'id="checkinBtn"',
            'onclick="doCheckin()"',
            'id="adminMonoCardDisplay"',
            "Додати картку іншого банку",
            'onclick="saveCard()"',
            "async function buyVipPack(pack)",
            "activateMiniTab('profile')",
            "function switchOrdersTab(",
            "function switchAOrdersStatus(",
            "function loadACards(",
            "Promise.all([loadAPrices(), loadAutoPricing()])",
            'id="refWithdrawBtn"',
            'onclick="submitReferralWithdraw()"',
            'onclick="doFreeSpin()"',
            'onclick="submitTicket()"',
        ):
            self.assertIn(marker, html)

    def test_inline_script_parses_with_node(self):
        scripts = _inline_scripts(self.html)
        self.assertTrue(scripts, "miniapp.html is missing an inline <script> block")
        extracted = ROOT / "tests" / "_miniapp_pill_tabs_extract.js"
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


if __name__ == "__main__":
    unittest.main()
