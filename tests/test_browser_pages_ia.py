"""Catalog Pages redesign: left nav, Home (Business Pillar tiles) and route aliases.

The browser script is loaded in a small fake DOM (tests/browser_harness.js) and
rendered from synthetic browser data, so these tests read the markup a visitor
would get. Every name here is synthetic ("adopting company" style), never a
real catalog's.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
HARNESS = REPO_ROOT / "tests" / "browser_harness.js"
BROWSER_JS = REPO_ROOT / "framework" / "browser" / "draft-browser.js"

LIFECYCLE_COLORS = {"preferred": "1f8a5b", "existing-only": "2a6fdb", "deprecated": "c47a14",
                    "retired": "b93a3a", "candidate": "7c3a6b", "unknown": "7a6e60"}


def obj(uid: str, type_: str, name: str, **extra) -> dict:
    base = {"id": uid, "uid": uid, "type": type_, "name": name, "typeLabel": type_.replace("_", " ").title(),
            "catalogStatus": "approved", "lifecycleStatus": "", "referencedBy": [], "outboundRefs": [],
            "description": "", "detail": "{}", "owner": {}, "existsInCatalog": True}
    base.update(extra)
    return base


def browser_payload(objects: list[dict], pillars: list[dict] | None = None, **extra) -> dict:
    data = {
        "objects": objects,
        "lookup": {o["uid"]: o for o in objects},
        "lifecycleColors": LIFECYCLE_COLORS,
        "filterValues": sorted({o["type"] for o in objects}),
        "indexes": {},
        "warnings": [],
        "requirements": {"groups": []},
        "vocabulary": {},
        "businessTaxonomy": {"pillars": pillars or [], "hierarchy": []},
        "browserConfig": {},
        "catalogName": "example-drafting-table",
        "logoDataUri": "",
        "topologyEdges": [],
    }
    data.update(extra)
    return data


PILLARS = [
    {"id": "business-pillar.alpha", "name": "Pillar Alpha", "description": "Synthetic pillar with patterns"},
    {"id": "business-pillar.beta", "name": "Pillar Beta"},
    {"id": "business-pillar.empty", "name": "Pillar Empty"},
]


def sample_objects(*, with_unassigned: bool = True) -> list[dict]:
    objects = [
        obj("sdp-a1", "software_deployment_pattern", "Pattern A1", lifecycleStatus="preferred",
            businessContext={"pillar": "business-pillar.alpha"}),
        obj("sdp-a2", "software_deployment_pattern", "Pattern A2", lifecycleStatus="deprecated",
            businessContext={"pillar": "business-pillar.alpha"}),
        obj("sdp-b1", "software_deployment_pattern", "Pattern B1", lifecycleStatus="candidate",
            businessContext={"pillar": "business-pillar.beta"}),
        obj("tc-1", "technology_component", "Technology One", lifecycleStatus="preferred"),
    ]
    if with_unassigned:
        objects.append(obj("sdp-x", "software_deployment_pattern", "Pattern Without Pillar"))
    return objects


class HarnessMixin:
    def setUp(self) -> None:  # noqa: D401 - unittest hook
        if shutil.which("node") is None:
            self.skipTest("node is not on PATH; cannot render the browser")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def render(self, data: dict, hash_: str = "", action: str = "", *, page: str = "") -> dict:
        """Render in the fake DOM; ``page="manual"`` loads it the way user-manual.html does."""
        tmp = Path(self._tmp.name)
        data_path = tmp / "data.json"
        data_path.write_text(json.dumps(data), encoding="utf-8")
        args = ["node", str(HARNESS), str(data_path), hash_]
        if action:
            action_path = tmp / "action.js"
            action_path.write_text(action, encoding="utf-8")
            args.append(str(action_path))
        env = {**os.environ, "HARNESS_PAGE": page}
        result = subprocess.run(args, capture_output=True, text=True, cwd=str(REPO_ROOT), env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)


class LeftNavTests(HarnessMixin, unittest.TestCase):
    def test_nav_has_exactly_home_technology_standards_user_manual(self) -> None:
        out = self.render(browser_payload(sample_objects(), PILLARS))
        nav = out["nav"]
        labels = [part.split("</span>")[0] for part in nav.split("<span>")[1:]]
        self.assertEqual(labels, ["Home", "Technology Standards", "User Manual"])
        for retired in ("Overview", "Drafting Table", "Acceptable Use", "Topology", "Diagrams",
                        "Object Types", "Onboarding", "Vocabulary", "Tools"):
            self.assertNotIn(f"<span>{retired}</span>", nav)

    def test_nav_links_are_relative(self) -> None:
        out = self.render(browser_payload(sample_objects(), PILLARS))
        hrefs = [chunk.split('"')[0] for chunk in out["nav"].split('href="')[1:]]
        self.assertEqual(hrefs, ["index.html#view=home", "index.html#view=technology-standards", "user-manual.html"])
        for href in hrefs:
            self.assertFalse(href.startswith("/"), href)
            self.assertNotIn("://", href)

    def test_active_entry_follows_the_view(self) -> None:
        action = """
return {
  home: navSectionForMode('home'),
  pillar: navSectionForMode('pillar-sdps'),
  alerts: navSectionForMode('alerts'),
  legacyHome: navSectionForMode('executive'),
  tech: navSectionForMode('technology-standards'),
  acceptable: navSectionForMode('acceptable-use'),
  lifecycle: navSectionForMode('technologies'),
  detail: navSectionForMode('detail'),
  markup: sidebarNavMarkup('home'),
};"""
        result = self.render(browser_payload(sample_objects(), PILLARS), "", action)["result"]
        self.assertEqual([result[k] for k in ("home", "pillar", "alerts", "legacyHome")], ["home"] * 4)
        self.assertEqual([result[k] for k in ("tech", "acceptable", "lifecycle")], ["technology-standards"] * 3)
        self.assertIsNone(result["detail"])
        self.assertEqual(result["markup"].count('aria-current="page"'), 1)
        self.assertIn('data-nav="home" href="index.html#view=home" aria-current="page"', result["markup"])


class HomeTests(HarnessMixin, unittest.TestCase):
    def test_root_is_home_with_declared_pillars_including_empty(self) -> None:
        out = self.render(browser_payload(sample_objects(), PILLARS), "")
        self.assertEqual(out["hash"], "#view=home")
        self.assertEqual(out["replaced"], ["#view=home"])  # settled with replaceState, no new history entry
        page = out["page"]
        for name in ("Pillar Alpha", "Pillar Beta", "Pillar Empty"):
            self.assertIn(f'<span class="home-tile-title">{name}</span>', page)
        self.assertIn('aria-label="Pillar Empty: 0 patterns"', page)
        self.assertIn('aria-label="Pillar Alpha: 2 patterns"', page)
        self.assertIn("Synthetic pillar with patterns", page)
        self.assertIn("Unassigned Business Pillar", page)
        # Declared order first, Unassigned last.
        order = [page.index(n) for n in ("Pillar Alpha", "Pillar Beta", "Pillar Empty", "Unassigned Business Pillar")]
        self.assertEqual(order, sorted(order))

    def test_home_drops_the_old_tile_columns(self) -> None:
        page = self.render(browser_payload(sample_objects(), PILLARS), "#view=home")["page"]
        for gone in ("Draftsman's Office", "Draftsman&#39;s Office", "home-column-label", "Built-In DRAFT Configurations",
                     "Vocabulary Lists", "Requirement Groups", "Technology Lifecycle"):
            self.assertNotIn(gone, page)
        self.assertNotIn("🏛", page)  # no hardcoded pillar icon; monogram instead
        self.assertIn('class="tile-monogram"', page)
        self.assertIn('data-executive-target="pillar-sdps:business-pillar.empty"', page)

    def test_unassigned_only_when_a_pattern_has_no_pillar(self) -> None:
        page = self.render(browser_payload(sample_objects(with_unassigned=False), PILLARS), "#view=home")["page"]
        self.assertNotIn("Unassigned", page)

    def test_pillar_tiles_are_buttons(self) -> None:
        page = self.render(browser_payload(sample_objects(), PILLARS), "#view=home")["page"]
        self.assertEqual(page.count('<button type="button" class="home-tile sdp-pillar-tile"'), 4)
        self.assertNotIn('role="button"', page.split("sdp-pillar-grid")[1])

    def test_no_pillars_and_no_patterns_has_an_empty_state(self) -> None:
        page = self.render(browser_payload([obj("tc-1", "technology_component", "Tech")]), "#view=home")["page"]
        self.assertIn("No business pillars are declared", page)

    def test_old_home_hashes_land_on_home(self) -> None:
        for old in ("#view=executive", "#view=sdps-by-pillar"):
            with self.subTest(old=old):
                out = self.render(browser_payload(sample_objects(), PILLARS), old)
                self.assertEqual(out["hash"], "#view=home")
                self.assertIn("Pillar Alpha", out["page"])

    def test_pillar_detail_keeps_lifecycle_groups_and_backs_to_home(self) -> None:
        out = self.render(browser_payload(sample_objects(), PILLARS), "#view=pillar-sdps&id=business-pillar.alpha")
        page = out["page"]
        self.assertEqual(out["hash"], "#view=pillar-sdps&id=business-pillar.alpha")
        self.assertIn('data-executive-target="home">← Home', page)
        self.assertIn("Pattern A1", page)
        self.assertLess(page.index("Preferred"), page.index("Deprecated"))

    def test_empty_pillar_detail_has_an_empty_state(self) -> None:
        out = self.render(browser_payload(sample_objects(), PILLARS), "#view=pillar-sdps&id=business-pillar.empty")
        self.assertEqual(out["hash"], "#view=pillar-sdps&id=business-pillar.empty")
        self.assertIn("No patterns in this pillar.", out["page"])

    def test_unknown_pillar_falls_back_to_home(self) -> None:
        out = self.render(browser_payload(sample_objects(), PILLARS), "#view=pillar-sdps&id=nope")
        self.assertEqual(out["hash"], "#view=home")

    def test_old_object_list_links_still_open_the_list(self) -> None:
        out = self.render(browser_payload(sample_objects(), PILLARS), "#category=framework")
        self.assertNotEqual(out["hash"], "#view=home")
        self.assertNotIn("home-pillars", out["page"])


class PaletteTests(HarnessMixin, unittest.TestCase):
    def test_every_palette_view_can_be_opened(self) -> None:
        action = "return PALETTE_VIEWS.filter(v => !v.href && !VIEW_OPENERS[v.id]).map(v => v.id);"
        self.assertEqual(self.render(browser_payload(sample_objects(), PILLARS), "", action)["result"], [])

    def test_pages_that_left_the_nav_stay_in_the_palette(self) -> None:
        action = "return PALETTE_VIEWS.map(v => v.id);"
        ids = self.render(browser_payload(sample_objects(), PILLARS), "", action)["result"]
        for view_id in ("home", "technology-standards", "manual", "list", "topology", "diagrams", "object-types",
                        "onboarding", "deployment-targets", "teams", "requirement-groups", "built-in-configs",
                        "vocabularies", "taxonomies", "vocabulary"):
            self.assertIn(view_id, ids)

    def test_old_labels_are_palette_aliases(self) -> None:
        action = """
const find = q => PALETTE_VIEWS.filter(v => paletteViewMatches(v, q)).map(v => v.id);
return { overview: find('overview'), acceptable: find('acceptable use'), table: find('drafting table') };"""
        result = self.render(browser_payload(sample_objects(), PILLARS), "", action)["result"]
        self.assertEqual(result["overview"], ["home"])
        self.assertEqual(result["acceptable"], ["technology-standards"])
        self.assertEqual(result["table"], ["list"])


class MonogramTests(HarnessMixin, unittest.TestCase):
    def test_monogram_text_and_stable_colour(self) -> None:
        action = """
return {
  amp: monogramText('Alpha & Beta'),
  three: monogramText('Gamma & Delta Epsilon'),
  one: monogramText('Zeta'),
  acronym: monogramText('QA & Release'),
  empty: monogramText(''),
  hueA: stableHue('01ABC-0001'), hueA2: stableHue('01ABC-0001'), hueB: stableHue('01ABC-0002'),
};"""
        result = self.render(browser_payload(sample_objects(), PILLARS), "", action)["result"]
        self.assertEqual(result["amp"], "A&B")
        self.assertEqual(result["three"], "GDE")
        self.assertEqual(result["one"], "Z")
        self.assertEqual(result["acronym"], "QAR")
        self.assertEqual(result["empty"], "?")
        self.assertEqual(result["hueA"], result["hueA2"])
        self.assertTrue(0 <= result["hueA"] < 360)
        self.assertNotEqual(result["hueA"], result["hueB"])


class RegressionTests(HarnessMixin, unittest.TestCase):
    def test_kept_views_still_render(self) -> None:
        data = browser_payload(sample_objects(), PILLARS)
        for hash_, marker in (("#view=detail&id=tc-1", "Technology One"), ("#view=object-types", "Object Types"),
                              ("#view=teams", "Teams"), ("#view=taxonomies", "Pillar Alpha")):
            with self.subTest(hash=hash_):
                out = self.render(data, hash_)
                self.assertEqual(out["hash"], hash_)
                self.assertIn(marker, out["page"])

    def test_node_check_passes(self) -> None:
        result = subprocess.run(["node", "--check", str(BROWSER_JS)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
