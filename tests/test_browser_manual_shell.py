"""Catalog Pages redesign: the User Manual renders inside the catalog shell.

user-manual.html and index.html get the same left sidebar and ⌘K palette from
framework/browser/shell-*.html, and draft-browser.js drives the nav on the
manual without taking over its own #part-N anchors. Synthetic data only.
"""
from __future__ import annotations

import re
import sys
import tempfile
import unittest
from pathlib import Path

from test_browser_pages_ia import PILLARS, REPO_ROOT, HarnessMixin, browser_payload, sample_objects

sys.path.insert(0, str(REPO_ROOT / "framework" / "tools"))
import generate_browser  # noqa: E402

MANUAL_TEMPLATE = REPO_ROOT / "framework" / "browser" / "user-manual.html"


def aside_markup(page: str) -> str:
    match = re.search(r'<aside class="sidebar">.*?</aside>', page, re.DOTALL)
    assert match, "page has no catalog sidebar"
    return match.group(0)


class ManualShellGeneratorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        root = Path(cls._tmp.name)
        workspace = root / "ws"
        workspace.mkdir()
        index_path = root / "docs" / "index.html"
        manual_path = root / "docs" / "user-manual.html"
        generate_browser.write_browser({}, index_path, workspace, refresh_shell=True)
        generate_browser.write_user_manual(generate_browser.USER_MANUAL_SOURCE_PATH, manual_path)
        cls.index = index_path.read_text(encoding="utf-8")
        cls.manual = manual_path.read_text(encoding="utf-8")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_manual_is_wrapped_in_the_catalog_page_shell(self) -> None:
        self.assertIn('<body data-draft-page="manual">', self.manual)
        shell = self.manual.index('<div class="page-shell">')
        aside = self.manual.index('<aside class="sidebar">')
        main = self.manual.index('<main class="main manual-main"')
        self.assertLess(shell, aside)
        self.assertLess(aside, main)
        for element_id in ("sidebar-nav", "sidebar-content", "open-palette", "cmd-overlay", "cmd-input", "draft-logo"):
            self.assertIn(f'id="{element_id}"', self.manual)

    def test_manual_has_no_lifecycle_legend(self) -> None:
        self.assertNotIn('id="legend"', self.manual)
        self.assertNotIn("Lifecycle Legend", self.manual)
        self.assertIn('id="legend"', self.index)

    def test_placeholders_are_all_filled(self) -> None:
        for page in (self.index, self.manual):
            self.assertNotIn("draft:shell", page)

    def test_both_pages_share_the_same_sidebar_apart_from_the_legend(self) -> None:
        index_aside = re.sub(r'\s*<div class="legend-block">.*?</div>\s*</div>', "", aside_markup(self.index), flags=re.DOTALL)
        self.assertEqual(re.sub(r"\s+", " ", index_aside), re.sub(r"\s+", " ", aside_markup(self.manual)))

    def test_manual_toc_and_parts_move_into_main(self) -> None:
        main_start = self.manual.index('<main class="main manual-main"')
        main_end = self.manual.index("</main>")
        toc = self.manual.index('<nav class="manual-toc" aria-label="Page navigation">')
        self.assertLess(main_start, toc)
        self.assertLess(toc, main_end)
        for part in range(1, 5):
            anchor = self.manual.index(f'id="part-{part}"')
            self.assertLess(main_start, anchor)
            self.assertLess(anchor, main_end)
            self.assertIn(f'href="#part-{part}"', self.manual)

    def test_manual_loads_catalog_styles_and_scripts_in_order(self) -> None:
        css = self.manual.index('<link rel="stylesheet" href="assets/draft-browser.css">')
        own_styles = self.manual.index("<style>")
        self.assertLess(css, own_styles, "manual styles must load after the catalog CSS")
        data = self.manual.index('<script defer src="assets/browser-data.js"></script>')
        script = self.manual.index('<script defer src="assets/draft-browser.js"></script>')
        self.assertLess(data, script)

    def test_manual_styles_leave_the_shared_sidebar_alone(self) -> None:
        style = MANUAL_TEMPLATE.read_text(encoding="utf-8").split("<style>", 1)[1].split("</style>", 1)[0]
        self.assertIsNone(re.search(r"(?<!> )\.sidebar\b", style), "manual CSS must not restyle the catalog sidebar (print may hide it)")
        self.assertNotIn(":root", style)
        self.assertIsNone(re.search(r"^\s*(body|main|footer|a|code)\s*\{", style, re.MULTILINE))

    def test_template_without_placeholders_is_unchanged(self) -> None:
        page = "<!doctype html><html><body><p>custom</p></body></html>\n"
        self.assertEqual(generate_browser.render_shell_page(page), page)


class ManualShellScriptTests(HarnessMixin, unittest.TestCase):
    def render_manual(self, hash_: str = "", action: str = "") -> dict:
        return self.render(browser_payload(sample_objects(), PILLARS), hash_, action, page="manual")

    def test_user_manual_is_the_active_nav_item(self) -> None:
        nav = self.render_manual()["nav"]
        self.assertIn('data-nav="manual" href="user-manual.html" aria-current="page"', nav)
        self.assertEqual(nav.count('aria-current="page"'), 1)
        self.assertIn('href="index.html#view=home"', nav)
        self.assertIn('href="index.html#view=technology-standards"', nav)

    def test_manual_anchor_hash_is_left_alone(self) -> None:
        out = self.render_manual("#part-3")
        self.assertEqual(out["hash"], "#part-3")
        self.assertEqual(out["replaced"], [])
        self.assertIsNone(out["page"])

    def test_views_open_in_the_catalog_from_the_manual(self) -> None:
        out = self.render_manual(action="openView('technology-standards');")
        self.assertEqual(out["href"], "index.html#view=technology-standards")

    def test_palette_object_opens_its_catalog_detail_page(self) -> None:
        action = "paletteItems = [{ type: 'object', id: 'sdp-a1' }]; selectPaletteItem(0);"
        out = self.render_manual(action=action)
        self.assertEqual(out["href"], "index.html#view=detail&id=sdp-a1")

    def test_catalog_page_still_routes_in_place(self) -> None:
        out = self.render(browser_payload(sample_objects(), PILLARS), "#view=home")
        self.assertIn("Business Pillars", out["page"])
        self.assertEqual(out["href"], "file:///catalog/index.html")


if __name__ == "__main__":
    unittest.main()
