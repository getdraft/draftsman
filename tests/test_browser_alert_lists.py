"""Catalog Pages redesign: the CRITICAL / WARNING / INFO banners open alert list pages.

Synthetic fixture objects cover all three predicates and the objects that must
stay out of each list.
"""
from __future__ import annotations

import unittest

from tests.test_browser_pages_ia import PILLARS, HarnessMixin, browser_payload, obj


def alert_objects() -> list[dict]:
    return [
        # critical: risk decision records that are open or accepted
        obj("ard-open", "decision_record", "Risk: example single zone", category="risk", status="open",
            linkedObject="svc-1"),
        obj("ard-accepted", "decision_record", "Risk: example unpatched host", category="risk", status="accepted"),
        obj("ard-closed", "decision_record", "Risk: example mitigated", category="risk", status="mitigated"),
        obj("ard-decision", "decision_record", "Decision: example choice", category="decision", status="accepted"),
        # warning: retired with inbound references
        obj("tc-retired", "technology_component", "Retired Tech", lifecycleStatus="retired",
            referencedBy=[{"source": f"ref-{i:02d}", "path": "x"} for i in range(12)] + [{"source": "ref-00", "path": "y"}]),
        obj("tc-retired-unused", "technology_component", "Retired Unused Tech", lifecycleStatus="retired"),
        *[obj(f"ref-{i:02d}", "host", f"Referrer {i:02d}") for i in range(12)],
        obj("svc-1", "runtime_service", "Example Service"),
        # info: stubs
        obj("stub-host", "host", "Stub Host", catalogStatus="stub", typeLabel="Host"),
        obj("stub-tc-b", "technology_component", "Stub Tech B", catalogStatus="stub", typeLabel="Technology Component"),
        obj("stub-tc-a", "technology_component", "Stub Tech A", catalogStatus="stub", typeLabel="Technology Component"),
    ]


class AlertBannerTests(HarnessMixin, unittest.TestCase):
    def test_all_three_banners_navigate_with_accessible_labels(self) -> None:
        page = self.render(browser_payload(alert_objects(), PILLARS), "#view=home")["page"]
        self.assertIn('data-executive-target="alerts:critical"', page)
        self.assertIn('data-executive-target="alerts:warning"', page)
        self.assertIn('data-executive-target="alerts:info"', page)
        self.assertIn('aria-label="Critical: 2 open risks"', page)
        self.assertIn('aria-label="Warning: 1 retired component still referenced"', page)
        self.assertIn('aria-label="Info: 3 stubs awaiting authoring"', page)
        self.assertNotIn('data-executive-target="drafting-table"', page)

    def test_zero_count_banner_is_not_rendered(self) -> None:
        objects = [o for o in alert_objects() if o["uid"] not in ("ard-open", "ard-accepted")]
        page = self.render(browser_payload(objects, PILLARS), "#view=home")["page"]
        self.assertNotIn("alerts:critical", page)
        self.assertIn("alerts:warning", page)

    def test_banner_target_opens_the_list(self) -> None:
        action = "navigateExecutiveTarget('alerts:warning'); return window.location.hash;"
        out = self.render(browser_payload(alert_objects(), PILLARS), "#view=home", action)
        self.assertEqual(out["result"], "#view=alerts&type=warning")
        self.assertIn("Retired Tech", out["page"])


class AlertListTests(HarnessMixin, unittest.TestCase):
    def test_critical_lists_open_and_accepted_risks_with_links(self) -> None:
        out = self.render(browser_payload(alert_objects(), PILLARS), "#view=alerts&type=critical")
        page = out["page"]
        self.assertEqual(out["hash"], "#view=alerts&type=critical")
        self.assertIn('href="#view=detail&amp;id=ard-open"', page)
        self.assertIn('href="#view=detail&amp;id=ard-accepted"', page)
        self.assertIn('href="#view=detail&amp;id=svc-1">Example Service</a>', page)  # linkedObject
        self.assertNotIn("ard-closed", page)
        self.assertNotIn("ard-decision", page)
        self.assertIn("Decision records with open or accepted-but-unmitigated risk", page)
        self.assertIn('<span class="alert-list-count">2</span>', page)
        self.assertIn('data-executive-target="home">← Home', page)

    def test_warning_lists_retired_objects_and_caps_referrers(self) -> None:
        page = self.render(browser_payload(alert_objects(), PILLARS), "#view=alerts&type=warning")["page"]
        self.assertIn('href="#view=detail&amp;id=tc-retired"', page)
        self.assertNotIn("tc-retired-unused", page)
        self.assertIn("13 references", page)
        self.assertEqual(page.count('href="#view=detail&amp;id=ref-'), 10)
        self.assertIn("and 2 more", page)
        self.assertIn("Technology Component", page)

    def test_info_lists_stubs_by_type_then_name_not_the_object_list(self) -> None:
        page = self.render(browser_payload(alert_objects(), PILLARS), "#view=alerts&type=info")["page"]
        self.assertNotIn("catalog-search", page)  # not the generic object list
        host = page.index("Stub Host")
        tech_a = page.index("Stub Tech A")
        tech_b = page.index("Stub Tech B")
        self.assertLess(host, tech_a)  # Host group before Technology Component group
        self.assertLess(tech_a, tech_b)
        for uid in ("stub-host", "stub-tc-a", "stub-tc-b"):
            self.assertIn(f'href="#view=detail&amp;id={uid}"', page)

    def test_alerts_without_type_goes_to_first_non_empty_list(self) -> None:
        out = self.render(browser_payload(alert_objects(), PILLARS), "#view=alerts")
        self.assertEqual(out["hash"], "#view=alerts&type=critical")
        no_risks = [o for o in alert_objects() if o["uid"] not in ("ard-open", "ard-accepted")]
        out = self.render(browser_payload(no_risks, PILLARS), "#view=alerts")
        self.assertEqual(out["hash"], "#view=alerts&type=warning")

    def test_alerts_without_anything_goes_home(self) -> None:
        out = self.render(browser_payload([obj("tc", "technology_component", "Tech")], PILLARS), "#view=alerts")
        self.assertEqual(out["hash"], "#view=home")

    def test_stale_bookmark_shows_an_empty_state(self) -> None:
        out = self.render(browser_payload([obj("tc", "technology_component", "Tech")], PILLARS), "#view=alerts&type=critical")
        self.assertEqual(out["hash"], "#view=alerts&type=critical")
        self.assertIn("Nothing to show", out["page"])

    def test_alert_lists_keep_home_active_in_the_nav(self) -> None:
        action = "return navSectionForMode(currentMode);"
        out = self.render(browser_payload(alert_objects(), PILLARS), "#view=alerts&type=info", action)
        self.assertEqual(out["result"], "home")

    def test_banner_counts_match_the_lists(self) -> None:
        action = "return ALERT_TYPES.map(a => [a.type, alertObjects(a.type).length]);"
        out = self.render(browser_payload(alert_objects(), PILLARS), "#view=home", action)
        self.assertEqual(out["result"], [["critical", 2], ["warning", 1], ["info", 3]])


if __name__ == "__main__":
    unittest.main()
