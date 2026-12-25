#!/usr/bin/env python3
"""Regression tests for the blank Mini App shop tab after VIP checkout."""
from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML_PATH = ROOT / "miniapp.html"

SHOP_SCREEN_IDS = (
    "shopCats",
    "shopSubCats",
    "shopPacks",
    "shopId",
    "shopMix",
    "shopPay",
    "shopDone",
    "shopTg",
    "shopTgPay",
    "shopGifts",
    "shopGiftPay",
)


def _html() -> str:
    return HTML_PATH.read_text(encoding="utf-8")


def _inline_scripts(html: str) -> list[str]:
    return re.findall(r"<script>(.*?)</script>", html, flags=re.S)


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


def _slice_between(source: str, start_marker: str, end_marker: str) -> str:
    start = source.index(start_marker)
    end = source.index(end_marker, start)
    return source[start:end]


class ShopTabRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _html()

    def test_inline_script_parses_with_node(self):
        scripts = _inline_scripts(self.html)
        self.assertTrue(scripts, "miniapp.html is missing an inline <script> block")
        extracted = ROOT / "tests" / "_miniapp_shop_tab_extract.js"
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

    def test_recovery_hooks_are_wired(self):
        html = self.html
        helper = _extract_js_function(html, "ensureShopScreenVisible")
        ids_decl = _slice_between(html, "const SHOP_SCREEN_IDS = [", "];")
        for screen_id in SHOP_SCREEN_IDS:
            self.assertIn(f"'{screen_id}'", ids_decl)
        self.assertIn("SHOP_SCREEN_IDS", helper)
        self.assertIn("style.display !== 'none'", helper)
        self.assertIn("shopCats", helper)

        back = _extract_js_function(html, "backFromPay")
        vip_branch = back.split("if (vipCheckoutActive)", 1)[1]
        self.assertIn("resetShop()", vip_branch)
        self.assertLess(vip_branch.index("resetShop()"), vip_branch.index("activateMiniTab('profile')"))

        activate = _extract_js_function(html, "activateMiniTab")
        self.assertIn("tab === 'shop'", activate)
        self.assertIn("ensureShopScreenVisible()", activate)
        self.assertIn("window.scrollTo(0, 0)", activate)

        nav = _slice_between(
            html,
            "document.querySelectorAll('.nav-item').forEach(el => {",
            "// ─── TELEGRAM-STYLE PILL TABS",
        )
        self.assertIn("tab === 'shop'", nav)
        self.assertIn("ensureShopScreenVisible()", nav)
        self.assertIn("window.scrollTo(0, 0)", nav)

    def test_vip_back_and_shop_tab_restore_visible_screen(self):
        html = self.html
        helper = _extract_js_function(html, "ensureShopScreenVisible")
        activate = _extract_js_function(html, "activateMiniTab")
        back = _extract_js_function(html, "backFromPay")
        ids_decl = "const SHOP_SCREEN_IDS = ['shopCats','shopSubCats','shopPacks','shopId','shopMix','shopPay','shopDone','shopTg','shopTgPay','shopGifts','shopGiftPay'];"
        self.assertIn(ids_decl, html)

        js = f"""
{ids_decl}
const screens = {{}};
for (const id of SHOP_SCREEN_IDS) screens[id] = {{ style: {{ display: 'none' }} }};
screens.shopCats.style.display = '';
const tabs = {{
  'tab-shop': {{ classList: {{ add() {{}}, remove() {{}}, contains() {{ return true; }} }} }},
  'tab-profile': {{ classList: {{ add() {{}}, remove() {{}}, contains() {{ return false; }} }} }},
}};
const navItems = [
  {{ dataset: {{ tab: 'shop' }}, classList: {{ add() {{}}, remove() {{}} }} }},
  {{ dataset: {{ tab: 'profile' }}, classList: {{ add() {{}}, remove() {{}} }} }},
];
let vipCheckoutActive = false;
let _curTabIdx = 0;
const _TAB_ORDER = ['shop','orders','services','profile','admin'];
let scrolled = null;
global.window = {{ scrollTo(x, y) {{ scrolled = [x, y]; }} }};
global.document = {{
  getElementById(id) {{ return screens[id] || tabs[id] || null; }},
  querySelectorAll(sel) {{
    if (sel === '.tab') return Object.values(tabs);
    if (sel === '.nav-item') return navItems;
    return [];
  }},
  querySelector(sel) {{
    const match = String(sel).match(/data-tab=\"([^\"]+)\"/);
    return match ? navItems.find(n => n.dataset.tab === match[1]) || null : null;
  }},
}};
function bumpUiNav() {{}}
function setVipPayExtrasVisible() {{}}
function switchProfilePane() {{}}
function loadProfile() {{}}
function resetShop() {{
  for (const id of SHOP_SCREEN_IDS) {{
    if (screens[id]) screens[id].style.display = 'none';
  }}
  screens.shopCats.style.display = '';
}}
{helper}
{activate}
{back}

function hideAllShopScreens() {{
  for (const id of SHOP_SCREEN_IDS) screens[id].style.display = 'none';
}}
function visibleShopScreens() {{
  return SHOP_SCREEN_IDS.filter(id => screens[id].style.display !== 'none');
}}

// VIP checkout hides every shop screen except payment.
hideAllShopScreens();
screens.shopPay.style.display = '';
vipCheckoutActive = true;
backFromPay();
if (vipCheckoutActive) throw new Error('vip flag still set');
if (screens.shopPay.style.display !== 'none') throw new Error('shopPay still visible after back');
if (screens.shopCats.style.display === 'none') throw new Error('shopCats not restored after VIP back');
if (!visibleShopScreens().length) throw new Error('shop tab blank after VIP back');
if (!scrolled || scrolled[0] !== 0 || scrolled[1] !== 0) throw new Error('profile switch did not scroll to top');

// Safety net: if every shop screen is hidden, opening Магазин must recover.
hideAllShopScreens();
scrolled = null;
activateMiniTab('shop');
if (screens.shopCats.style.display === 'none') throw new Error('ensureShopScreenVisible did not restore shopCats');
if (!visibleShopScreens().includes('shopCats')) throw new Error('shop tab still blank after activateMiniTab');
if (!scrolled || scrolled[0] !== 0 || scrolled[1] !== 0) throw new Error('shop switch did not scroll to top');

// Do not clobber an in-progress shop screen.
hideAllShopScreens();
screens.shopPay.style.display = '';
ensureShopScreenVisible();
if (screens.shopPay.style.display === 'none') throw new Error('visible shopPay was hidden');
if (screens.shopCats.style.display !== 'none') throw new Error('shopCats shown while shopPay is visible');

process.stdout.write('ok');
"""
        result = subprocess.run(
            ["node", "-e", js],
            check=False,
            capture_output=True,
            text=True,
            timeout=8,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(result.stdout, "ok")


if __name__ == "__main__":
    unittest.main()
