from __future__ import annotations

import unittest
from pathlib import Path

from draft_table.web import INDEX_HTML
from framework.tools.generate_browser import BROWSER_STATIC_ASSET_NAMES


BROWSER_JS = (Path(__file__).resolve().parents[1] / "framework" / "browser" / "draft-browser.js").read_text(encoding="utf-8")
MERMAID_CONFIG_JS = (Path(__file__).resolve().parents[1] / "framework" / "browser" / "mermaid-config.js").read_text(encoding="utf-8")
INDEX_TEMPLATE_HTML = (Path(__file__).resolve().parents[1] / "framework" / "browser" / "index.template.html").read_text(encoding="utf-8")


class WebTests(unittest.TestCase):
    def test_chat_ui_replaces_thinking_on_errors(self) -> None:
        self.assertIn("replaceLastDraftsmanMessage", INDEX_HTML)
        self.assertIn("The Draftsman request failed", INDEX_HTML)
        self.assertIn("readJson(response)", INDEX_HTML)

    def test_ui_includes_draft_logo(self) -> None:
        self.assertIn('src="/assets/draftlogo.png"', INDEX_HTML)
        self.assertIn("brand-logo", INDEX_HTML)

    def test_chat_enter_sends_message(self) -> None:
        self.assertIn("event.key === 'Enter' && !event.shiftKey", INDEX_HTML)
        self.assertIn("event.preventDefault()", INDEX_HTML)
        self.assertIn("sendMessage()", INDEX_HTML)

    def test_ui_includes_configuration_commands(self) -> None:
        self.assertIn("draft-table onboard", INDEX_HTML)
        self.assertIn("draft-table ai doctor", INDEX_HTML)
        self.assertIn("draft-table framework refresh", INDEX_HTML)

    def test_ui_includes_new_user_guide(self) -> None:
        self.assertIn('data-side-tab="guide"', INDEX_HTML)
        self.assertIn("What DRAFT Is", INDEX_HTML)
        self.assertIn("How To Navigate", INDEX_HTML)
        self.assertIn("How Content Gets Updated", INDEX_HTML)
        self.assertIn("TechnologyComponent", INDEX_HTML)
        self.assertIn("SoftwareDeploymentPattern", INDEX_HTML)
    def test_browser_resolves_relationship_and_alias_refs(self) -> None:
        self.assertIn("const objectAliasLookup", BROWSER_JS)
        self.assertIn("function relationshipResolutionForImplementation", BROWSER_JS)
        self.assertIn("rel.targetUid, rel.targetName, rel.name, rel.label", BROWSER_JS)
        self.assertIn("resolveImplementationReference(object, implementation)", BROWSER_JS)

    def test_sdp_internal_interactions_link_to_service_groups(self) -> None:
        self.assertIn("function findSdpServiceGroup", BROWSER_JS)
        self.assertIn("data-service-group-link", BROWSER_JS)
        self.assertIn("data-service-group-name", BROWSER_JS)
        self.assertIn("scrollIntoView({ behavior: 'smooth', block: 'start' })", BROWSER_JS)
    def test_browser_uses_generated_catalog_indexes(self) -> None:
        self.assertIn("const catalogIndexes = browserData.indexes || {}", BROWSER_JS)
        self.assertIn("catalogIndexes.domainCapability?.domains", BROWSER_JS)
        self.assertIn("catalogIndexes.requirementImplementations?.rows", BROWSER_JS)

    def test_browser_resolves_requirement_group_inheritance_lists(self) -> None:
        self.assertIn("function requirementGroupParentIds(group)", BROWSER_JS)
        self.assertIn("Array.isArray(inherits)", BROWSER_JS)
        self.assertIn("flatMap(parentId => resolvedRequirementsForGroup(parentId, stack))", BROWSER_JS)

    def test_sdp_business_pillar_grouping_prefers_pillar_over_owner_node(self) -> None:
        # Regression: businessPillarForObject looked up businessContext.ownerNode
        # before businessContext.pillar, so SDPs with both fields set were grouped
        # by the (often much more specific) owner node instead of their primary
        # business pillar, contradicting the documented model in workspaces.md
        # ("the primary pillar drives browser grouping").
        start = BROWSER_JS.index("function businessPillarForObject(object) {")
        end = BROWSER_JS.index("\nfunction ", start + 1)
        body = BROWSER_JS[start:end]
        pillar_check_pos = body.index("object.businessContext?.pillar")
        owner_node_check_pos = body.index("object.businessContext?.ownerNode")
        self.assertLess(
            pillar_check_pos, owner_node_check_pos,
            "businessContext.pillar must be checked before businessContext.ownerNode "
            "so the primary pillar drives grouping and ownerNode is only a fallback "
            "used when no pillar is declared.",
        )

    def test_sdp_detail_page_embeds_scoped_diagram(self) -> None:
        # The detail view embeds the generated diagram page's two figures (S2);
        # the old Mermaid-based section and its builder call are gone (S3).
        self.assertIn("function _sdpApplicationMarkup(", BROWSER_JS)
        self.assertIn("function _sdpDeploymentMarkup(", BROWSER_JS)
        self.assertIn("function _sdpLoadDiagramEmbeds(", BROWSER_JS)
        self.assertIn("object.diagramPage", BROWSER_JS)
        self.assertNotIn("function _sdpDiagramsMarkup", BROWSER_JS)
        self.assertNotIn("window.DraftDiagrams.buildSdpDiagram(object)", BROWSER_JS)

    def test_sdp_diagram_initial_render_waits_for_dom_content_loaded(self) -> None:
        # Regression: draft-browser.js called applyRouteFromHash() (the initial
        # page render) synchronously at the bottom of the script. Both this
        # script and mermaid-config.js load with `defer`, so they execute in
        # document order before DOMContentLoaded fires — but a synchronous call
        # here ran before mermaid-config.js (next in the defer queue) had
        # installed window.DraftDiagrams, so a direct/bookmarked SDP detail URL
        # would render with the scoped diagram section silently skipped.
        # Gating the initial render on DOMContentLoaded guarantees every
        # deferred script has already run first.
        self.assertIn("function initialRender() {", BROWSER_JS)
        self.assertIn("document.addEventListener('DOMContentLoaded', initialRender)", BROWSER_JS)
        initial_render_pos = BROWSER_JS.index("function initialRender() {")
        dom_gate_pos = BROWSER_JS.index("document.addEventListener('DOMContentLoaded', initialRender)")
        self.assertGreater(
            dom_gate_pos, initial_render_pos,
            "the DOMContentLoaded gate must come after initialRender is defined",
        )
        # There must be no bare top-level applyRouteFromHash() call outside of
        # initialRender()/the hashchange listener that would reintroduce the race.
        top_level_calls = BROWSER_JS.count("\napplyRouteFromHash();")
        self.assertEqual(
            top_level_calls, 0,
            "applyRouteFromHash() must only run inside initialRender(), gated on "
            "DOMContentLoaded, not as a bare top-level statement",
        )

    def test_mermaid_config_patches_max_text_size_and_exposes_sdp_api(self) -> None:
        # Generated C4/flowchart diagrams for catalogs with many deployable
        # objects were exceeding Mermaid's 50 KB default text-size limit.
        # We now also provide better defaults for dense/complex application diagrams.
        self.assertIn("maxTextSize: safeConfig.maxTextSize ?? MERMAID_MAX_TEXT_SIZE", MERMAID_CONFIG_JS)
        self.assertIn("flowchart:", MERMAID_CONFIG_JS)
        self.assertIn("nodeSpacing: 25", MERMAID_CONFIG_JS)
        self.assertIn("function buildSdpDiagram(sdp)", MERMAID_CONFIG_JS)
        self.assertIn("window.DraftDiagrams = {", MERMAID_CONFIG_JS)
        self.assertIn("renderDiagramsIntoSlots", MERMAID_CONFIG_JS)

    def test_index_template_loads_mermaid_config_after_browser_bundle(self) -> None:
        browser_pos = INDEX_TEMPLATE_HTML.index('<script defer src="assets/draft-browser.js"></script>')
        mermaid_config_pos = INDEX_TEMPLATE_HTML.index('<script defer src="assets/mermaid-config.js"></script>')
        self.assertGreater(
            mermaid_config_pos, browser_pos,
            "mermaid-config.js must load after draft-browser.js so its mermaid.initialize patch applies "
            "before any view calls mermaid.initialize.",
        )

    def test_generator_copies_mermaid_config_as_a_shell_asset(self) -> None:
        # Regression: mermaid-config.js was added directly under framework/browser/
        # without being added to the generator's static-asset list, so a fresh
        # install or --refresh-shell run would never copy it and the script tag
        # added in index.template.html would 404.
        self.assertIn("mermaid-config.js", BROWSER_STATIC_ASSET_NAMES)


    def test_sdp_application_section_mounts_interactive_diagram(self) -> None:
        diagram_js = (Path(__file__).resolve().parents[1] / "framework" / "browser" / "draft-browser-diagram.js").read_text(encoding="utf-8")
        self.assertIn("window.DraftSdpDiagram = {", diagram_js)
        self.assertIn("function layeredRun(", diagram_js, "a layout fallback must exist when dagre does not load")
        self.assertIn("function _sdpMountInteractiveDiagram(", BROWSER_JS)
        self.assertIn("window.DraftSdpDiagram.mount(", BROWSER_JS)
        self.assertIn("data-sdp-interactive", BROWSER_JS)

    def test_interactive_diagram_assets_are_shell_assets_and_loaded(self) -> None:
        self.assertIn("draft-browser-diagram.js", BROWSER_STATIC_ASSET_NAMES)
        self.assertIn("draft-browser-diagram.css", BROWSER_STATIC_ASSET_NAMES)
        self.assertIn('<link rel="stylesheet" href="assets/draft-browser-diagram.css">', INDEX_TEMPLATE_HTML)
        diagram_pos = INDEX_TEMPLATE_HTML.index('<script defer src="assets/draft-browser-diagram.js"></script>')
        browser_pos = INDEX_TEMPLATE_HTML.index('<script defer src="assets/draft-browser.js"></script>')
        self.assertLess(diagram_pos, browser_pos)
        self.assertIn("dagre", INDEX_TEMPLATE_HTML)

if __name__ == "__main__":
    unittest.main()
