"""Catalog Pages redesign: one Technology Standards page built from Domain objects.

Synthetic domains and capabilities only. The last test guards the "no
hardcoded domain names" contract against the framework's built-in domains.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

from tests.test_browser_pages_ia import BROWSER_JS, PILLARS, REPO_ROOT, HarnessMixin, browser_payload, obj

DOMAINS_DIR = REPO_ROOT / "framework" / "configurations" / "domains"


def standards_objects() -> list[dict]:
    return [
        obj("dom-zeta", "domain", "Zeta Domain", description="Synthetic domain with technologies"),
        obj("dom-alpha", "domain", "Alpha Domain"),  # capability, no technologies
        obj("dom-empty", "domain", "Empty Domain"),  # no capabilities at all
        obj("cap-z1", "capability", "Capability Z1", domain="dom-zeta",
            implementations=[{"ref": "tc-pref", "lifecycleStatus": "preferred"},
                             {"ref": "tc-dep", "lifecycleStatus": "deprecated"}]),
        obj("cap-a1", "capability", "Capability A1", domain="dom-alpha", implementations=[]),
        obj("cap-loose", "capability", "Loose Capability", domain="",
            implementations=[{"ref": "tc-pref", "lifecycleStatus": "existing-only"}]),
        obj("tc-pref", "technology_component", "Preferred Tech", lifecycleStatus="preferred", vendor="Example Vendor"),
        obj("tc-dep", "technology_component", "Deprecated Tech", lifecycleStatus="deprecated"),
    ]


def domain_capability_index(objects: list[dict]) -> dict:
    """The shape framework/tools/indexes.py emits (domainCapability)."""
    domains = {o["uid"]: {"id": o["uid"], "uid": o["uid"], "name": o["name"], "description": o.get("description", ""),
                          "capabilities": []} for o in objects if o["type"] == "domain"}
    for cap in (o for o in objects if o["type"] == "capability"):
        domain_id = cap.get("domain") or "domain.unassigned"
        domains.setdefault(domain_id, {"id": domain_id, "uid": domain_id, "name": "Unassigned Domain",
                                       "description": "", "capabilities": []})
        domains[domain_id]["capabilities"].append({
            "id": cap["uid"], "uid": cap["uid"], "name": cap["name"], "description": "", "owner": {},
            "implementations": cap.get("implementations", []),
        })
    return {"version": 1, "source": "capability.domain",
            "domains": sorted(domains.values(), key=lambda d: d["name"].lower())}


def payload(*, with_index: bool) -> dict:
    objects = standards_objects()
    indexes = {"domainCapability": domain_capability_index(objects)} if with_index else {}
    return browser_payload(objects, PILLARS, indexes=indexes)


class TechnologyStandardsTileTests(HarnessMixin, unittest.TestCase):
    def test_one_tile_per_domain_including_empty_ones(self) -> None:
        for with_index in (True, False):
            with self.subTest(index=with_index):
                out = self.render(payload(with_index=with_index), "#view=technology-standards")
                page = out["page"]
                self.assertEqual(out["hash"], "#view=technology-standards")
                self.assertIn("<h1>Technology Standards</h1>", page)
                titles = re.findall(r'<span class="home-tile-title">([^<]+)</span>', page)
                self.assertEqual(titles, ["Alpha Domain", "Empty Domain", "Zeta Domain", "Unassigned"])
                self.assertIn('aria-label="Empty Domain: 0 capabilities · 0 components"', page)
                self.assertIn('aria-label="Zeta Domain: 1 capability · 2 components"', page)
                self.assertIn('class="tile-monogram"', page)
                self.assertNotIn("Synthetic domain with technologies", page)  # description is on the detail page

    def test_no_unassigned_tile_when_every_capability_has_a_domain(self) -> None:
        objects = [o for o in standards_objects() if o["uid"] != "cap-loose"]
        data = browser_payload(objects, PILLARS, indexes={"domainCapability": domain_capability_index(objects)})
        page = self.render(data, "#view=technology-standards")["page"]
        self.assertNotIn("Unassigned", page)

    def test_new_domain_appears_without_code_change(self) -> None:
        objects = standards_objects() + [obj("dom-new", "domain", "Brand New Domain")]
        data = browser_payload(objects, PILLARS, indexes={"domainCapability": domain_capability_index(objects)})
        self.assertIn("Brand New Domain", self.render(data, "#view=technology-standards")["page"])

    def test_nav_entry_is_active(self) -> None:
        out = self.render(payload(with_index=True), "#view=technology-standards&domain=dom-zeta",
                          "return navSectionForMode(currentMode);")
        self.assertEqual(out["result"], "technology-standards")


class DomainDetailTests(HarnessMixin, unittest.TestCase):
    def test_domain_detail_merges_header_and_grouped_components(self) -> None:
        out = self.render(payload(with_index=True), "#view=technology-standards&domain=dom-zeta")
        page = out["page"]
        self.assertEqual(out["hash"], "#view=technology-standards&domain=dom-zeta")
        self.assertIn('data-executive-target="technology-standards">← Technology Standards', page)
        self.assertIn("Synthetic domain with technologies", page)
        self.assertIn("acceptable-use-lifecycle-strip", page)
        self.assertIn('data-acceptable-domain="dom-zeta" data-acceptable-capability="cap-z1">Capability Z1</button>', page)
        self.assertIn('href="#view=detail&amp;id=tc-pref">Preferred Tech</a>', page)
        self.assertIn('href="#view=detail&amp;id=tc-dep">Deprecated Tech</a>', page)
        self.assertLess(page.index("Preferred Tech"), page.index("Deprecated Tech"))  # lifecycle order
        # Lifecycle is never colour alone: a text badge sits next to the dot.
        self.assertIn('<span class="badge">preferred</span>', page)
        self.assertIn('<span class="badge">deprecated</span>', page)

    def test_empty_domains_keep_the_header_and_say_why(self) -> None:
        page = self.render(payload(with_index=True), "#view=technology-standards&domain=dom-empty")["page"]
        self.assertIn("<h2>Empty Domain</h2>", page)
        self.assertIn("No capabilities are assigned to this domain yet", page)
        page = self.render(payload(with_index=True), "#view=technology-standards&domain=dom-alpha")["page"]
        self.assertIn("No Technology Components are mapped in this domain yet", page)
        self.assertIn("No Technology Components are mapped to this capability yet", page)

    def test_capability_drill_down_is_kept(self) -> None:
        out = self.render(payload(with_index=True), "#view=technology-standards&domain=dom-zeta&capability=cap-z1")
        page = out["page"]
        self.assertEqual(out["hash"], "#view=technology-standards&domain=dom-zeta&capability=cap-z1")
        self.assertIn('data-executive-target="technology-standards-domain:dom-zeta">← Zeta Domain', page)
        self.assertIn("acceptable-use-tech-card", page)
        self.assertIn("Example Vendor", page)

    def test_unknown_domain_falls_back_to_the_tiles(self) -> None:
        out = self.render(payload(with_index=True), "#view=technology-standards&domain=nope")
        self.assertEqual(out["hash"], "#view=technology-standards")
        self.assertIn("<h1>Technology Standards</h1>", out["page"])


class TechnologyStandardsAliasTests(HarnessMixin, unittest.TestCase):
    def test_old_hashes_land_on_the_matching_view(self) -> None:
        cases = {
            "#view=technologies": "#view=technology-standards",
            "#view=acceptable-use": "#view=technology-standards",
            "#view=acceptable-use&domain=dom-zeta": "#view=technology-standards&domain=dom-zeta",
            "#view=acceptable-use&domain=dom-zeta&capability=cap-z1":
                "#view=technology-standards&domain=dom-zeta&capability=cap-z1",
            "#view=technologies&domain=dom-alpha": "#view=technology-standards&domain=dom-alpha",
        }
        for old, new in cases.items():
            with self.subTest(old=old):
                self.assertEqual(self.render(payload(with_index=True), old)["hash"], new)


class NoHardcodedDomainsTests(unittest.TestCase):
    def test_browser_script_does_not_hardcode_built_in_domains(self) -> None:
        js = BROWSER_JS.read_text(encoding="utf-8")
        domain_files = sorted(DOMAINS_DIR.glob("*.yaml"))
        self.assertTrue(domain_files, "expected built-in domain YAMLs")
        for path in domain_files:
            domain = yaml.safe_load(path.read_text(encoding="utf-8"))
            name, uid = domain["name"], domain["uid"]
            with self.subTest(domain=path.name):
                self.assertNotIn(uid, js)
                for quote in ("'", '"', "`"):
                    self.assertNotIn(f"{quote}{name}{quote}", js, f"{name!r} is hardcoded in draft-browser.js")


if __name__ == "__main__":
    unittest.main()
