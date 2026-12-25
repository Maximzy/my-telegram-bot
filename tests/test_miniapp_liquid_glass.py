#!/usr/bin/env python3
"""Mini App Liquid Glass button styling tokens and markup validity."""
from __future__ import annotations

import re
import subprocess
import unittest
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML_PATH = ROOT / "miniapp.html"


def _html() -> str:
    return HTML_PATH.read_text(encoding="utf-8")


def _inline_scripts(html: str) -> list[str]:
    return re.findall(r"<script>(.*?)</script>", html, flags=re.S)


def _style_block(html: str) -> str:
    match = re.search(r"<style>(.*?)</style>", html, flags=re.S)
    if not match:
        raise AssertionError("miniapp.html is missing a <style> block")
    return match.group(1)


class _MiniAppHTMLValidator(HTMLParser):
    def __init__(self):
        super().__init__()
        self.errors: list[str] = []
        self.tags: list[str] = []

    def error(self, message):  # pragma: no cover - HTMLParser API
        self.errors.append(message)

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)


class MiniAppLiquidGlassTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _html()
        cls.css = _style_block(cls.html)

    def test_liquid_glass_design_tokens_exist(self):
        css = self.css
        for token in (
            "--lg-blur:18px",
            "--lg-blur-soft:16px",
            "--lg-filter:blur(18px) saturate(160%)",
            "--lg-filter-soft:blur(16px) saturate(150%)",
            "--lg-rim:inset 0 1px 0 rgba(255,255,255,0.42)",
            "--lg-rim-soft:inset 0 1px 0 rgba(255,255,255,0.22)",
            "--lg-border:1px solid rgba(255,170,210,0.42)",
            "--lg-border-soft:1px solid rgba(255,255,255,0.16)",
            "--lg-pink:",
            "--lg-neutral:linear-gradient(180deg, rgba(255,255,255,0.12), rgba(255,255,255,0.04))",
            "--lg-green:",
            "--lg-red:",
            "--lg-gold:",
            "--lg-shadow:",
            "--lg-shadow-green:",
            "--lg-shadow-red:",
            "--lg-shadow-gold:",
            "--lg-press:scale(0.97)",
        ):
            self.assertIn(token, css)

    def test_primary_secondary_and_semantic_glass_rules(self):
        css = self.css
        self.assertIn("-webkit-backdrop-filter:blur(18px) saturate(160%)", css)
        self.assertIn("backdrop-filter:blur(18px) saturate(160%)", css)
        self.assertIn("-webkit-backdrop-filter:blur(16px) saturate(150%)", css)
        self.assertIn("backdrop-filter:blur(16px) saturate(150%)", css)
        self.assertIn("inset 0 1px 0 rgba(255,255,255,0.42)", css)
        self.assertIn("inset 0 1px 0 rgba(255,255,255,0.22)", css)
        self.assertIn("1px solid rgba(255,170,210,0.42)", css)
        self.assertIn("1px solid rgba(255,255,255,0.16)", css)
        self.assertIn("linear-gradient(180deg, rgba(255,255,255,0.12), rgba(255,255,255,0.04))", css)
        self.assertIn(".btn,.btn-primary,.spin-btn{", css)
        self.assertIn(".btn-ghost,.btn-ghost.btn{", css)
        self.assertIn(".btn-danger,.btn.btn-danger,.btn-danger.btn{", css)
        self.assertIn('style*="background:var(--success)"', css)
        self.assertIn("--lg-green", css)
        self.assertIn("--lg-gold", css)
        self.assertIn("buyVipPack", css)
        self.assertIn("adminGrantVip()", css)
        self.assertIn("transform:var(--lg-press)", css)
        self.assertIn("button:disabled", css)
        self.assertIn("@supports not", css)
        self.assertIn('button[onclick*="setMixCount"]', css)
        self.assertIn("display:inline-flex!important", css)
        self.assertIn("align-items:center", css)
        self.assertIn("justify-content:center", css)
        self.assertIn("padding:0!important", css)
        self.assertIn("line-height:1!important", css)
        self.assertIn('id="shopMix"', self.html)
        self.assertIn("setMixCount(", self.html)

    def test_pill_bars_and_bottom_nav_stay_glass_and_functional(self):
        html = self.html
        css = self.css
        self.assertIn(".pill-tab-bar{", css)
        self.assertIn("border-radius:999px", css)
        self.assertIn("overflow-x:auto", css)
        self.assertIn("-webkit-overflow-scrolling:touch", css)
        self.assertIn(".pill-tab.active{", css)
        self.assertIn(".bottom-nav{", css)
        self.assertIn('id="svcCatBar"', html)
        self.assertIn('id="adminCatBar"', html)
        self.assertIn('id="profilePillBar"', html)
        self.assertIn('id="checkinBtn"', html)
        self.assertIn('onclick="activatePromo()"', html)
        self.assertIn('onclick="doCheckin()"', html)
        self.assertIn("✅ Виконано", html)
        self.assertIn("❌ Відхилити", html)
        self.assertIn("Вийти", html)
        self.assertIn("Написати клієнту", html)

    def test_miniapp_html_structure_remains_valid(self):
        html = self.html
        self.assertTrue(html.lstrip().lower().startswith("<!doctype html>"))
        self.assertIn('<html lang="uk">', html)
        self.assertIn("<title>UC Shop • Nezuko</title>", html)
        self.assertEqual(html.count("<style>"), 1)
        self.assertEqual(html.count("</style>"), 1)
        self.assertGreaterEqual(html.count("<script>"), 1)
        self.assertIn("</script>", html)
        self.assertIn('src="https://telegram.org/js/telegram-web-app.js"', html)
        self.assertEqual(self.css.count("{"), self.css.count("}"))
        parser = _MiniAppHTMLValidator()
        parser.feed(html)
        parser.close()
        self.assertFalse(parser.errors)
        for required in ("html", "head", "body", "style", "script", "button", "nav"):
            self.assertIn(required, parser.tags)

    def test_inline_script_parses_with_node(self):
        scripts = _inline_scripts(self.html)
        self.assertTrue(scripts, "miniapp.html is missing an inline <script> block")
        extracted = ROOT / "tests" / "_miniapp_liquid_glass_extract.js"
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
