"""Catalog Pages redesign: optional Domain `icon`, framework pictograms and the monogram fallback.

Builds a synthetic workspace in a temp folder and runs the real generator.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
BROWSER_TOOL = REPO_ROOT / "framework" / "tools" / "generate_browser.py"
HARNESS = REPO_ROOT / "tests" / "browser_harness.js"
SCHEMA = REPO_ROOT / "framework" / "schemas" / "domain.schema.yaml"
PICTOGRAMS = REPO_ROOT / "framework" / "browser" / "domain-icons"

SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 4 4"><rect width="4" height="4"/></svg>\n'


def domain(uid: str, name: str, **extra) -> dict:
    return {"schemaVersion": "1.0", "uid": uid, "type": "domain", "name": name, **extra}


class DomainIconGeneratorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.workspace = self.root / "ws"
        catalog = self.workspace / "catalog" / "domains"
        catalog.mkdir(parents=True)
        (self.workspace / ".draft").mkdir()
        (self.workspace / ".draft" / "workspace.yaml").write_text(yaml.safe_dump({
            "workspace": {"name": "example-drafting-table"},
            "businessTaxonomy": {"pillars": [
                {"id": "business-pillar.alpha", "name": "Pillar Alpha", "icon": "assets/brand/alpha.svg"},
                {"id": "business-pillar.beta", "name": "Pillar Beta"},
            ]},
        }), encoding="utf-8")
        (self.workspace / "assets" / "brand").mkdir(parents=True)
        (self.workspace / "assets" / "brand" / "alpha.svg").write_text(SVG, encoding="utf-8")
        (self.workspace / "assets" / "brand" / "payments.svg").write_text(SVG, encoding="utf-8")
        (catalog / "local.svg").write_text(SVG, encoding="utf-8")
        (self.root / "outside.svg").write_text(SVG, encoding="utf-8")
        objects = [
            domain("01EXAMPLE0-PATH", "Example Payments", icon="assets/brand/payments.svg"),
            domain("01EXAMPLE0-LOCL", "Example Local", icon="local.svg"),
            domain("01EXAMPLE0-KEYS", "Example Guarding", icon="security"),
            domain("01EXAMPLE0-BADK", "Example Unknown Key", icon="no-such-pictogram"),
            domain("01EXAMPLE0-MISS", "Example Missing File", icon="assets/brand/missing.svg"),
            domain("01EXAMPLE0-OUTS", "Example Outside", icon="../../outside.svg"),
            domain("01EXAMPLE0-HINT", "Example Data Services"),
            domain("01EXAMPLE0-NONE", "Quux"),
            domain("01EXAMPLE0-PTCH", "Example Patched"),
            {"schemaVersion": "1.0", "uid": "01EXAMPLE0-OBJP", "type": "object_patch", "name": "Patch icon",
             "target": "01EXAMPLE0-PTCH", "patch": {"icon": "network"},
             "catalogStatus": "complete", "lifecycleStatus": "preferred"},
        ]
        for obj in objects:
            (catalog / f"{obj['uid'].lower()}.yaml").write_text(yaml.safe_dump(obj, sort_keys=False), encoding="utf-8")
        self.out = self.root / "docs"
        result = subprocess.run(
            [sys.executable, str(BROWSER_TOOL), "--workspace", str(self.workspace), "--output", str(self.out / "index.html"),
             "--skip-validation", "--skip-user-manual", "--skip-diagrams"],
            capture_output=True, text=True, cwd=str(REPO_ROOT),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.stderr = result.stderr
        text = (self.out / "assets" / "browser-data.js").read_text(encoding="utf-8")
        self.data = json.loads(text[text.index("{"):text.rindex("}") + 1])
        self.by_uid = {o["uid"]: o for o in self.data["objects"]}

    def icon(self, uid: str) -> tuple[str | None, str | None]:
        obj = self.by_uid[uid]
        return obj.get("iconSrc"), obj.get("iconKind")

    def test_image_path_is_copied_and_linked_relatively(self) -> None:
        src, kind = self.icon("01EXAMPLE0-PATH")
        self.assertEqual(kind, "image")
        self.assertTrue(src.startswith("assets/domain-icons/"), src)
        self.assertEqual((self.out / src).read_text(encoding="utf-8"), SVG)

    def test_image_path_relative_to_the_object_folder(self) -> None:
        src, kind = self.icon("01EXAMPLE0-LOCL")
        self.assertEqual(kind, "image")
        self.assertTrue((self.out / src).is_file())

    def test_icon_key_uses_the_framework_pictogram(self) -> None:
        self.assertEqual(self.icon("01EXAMPLE0-KEYS"), ("assets/domain-icons/security.svg", "pictogram"))
        self.assertEqual((self.out / "assets/domain-icons/security.svg").read_bytes(),
                         (PICTOGRAMS / "security.svg").read_bytes())

    def test_name_hint_finds_a_pictogram(self) -> None:
        self.assertEqual(self.icon("01EXAMPLE0-HINT"), ("assets/domain-icons/data.svg", "pictogram"))

    def test_no_icon_and_no_hint_means_monogram(self) -> None:
        self.assertEqual(self.icon("01EXAMPLE0-NONE"), (None, None))

    def test_unknown_key_missing_file_and_outside_path_fall_back_with_a_warning(self) -> None:
        for uid in ("01EXAMPLE0-BADK", "01EXAMPLE0-MISS", "01EXAMPLE0-OUTS"):
            with self.subTest(uid=uid):
                self.assertEqual(self.icon(uid), (None, None))
                self.assertIn(uid, self.stderr)
        self.assertFalse(any("outside" in p.name for p in (self.out / "assets" / "domain-icons").iterdir()))

    def test_object_patch_sets_an_icon_without_code_changes(self) -> None:
        self.assertEqual(self.icon("01EXAMPLE0-PTCH"), ("assets/domain-icons/network.svg", "pictogram"))

    def test_built_in_domains_get_pictograms_from_their_names(self) -> None:
        built_in = [o for o in self.data["objects"] if o["type"] == "domain" and not o["uid"].startswith("01EXAMPLE0")]
        self.assertTrue(built_in)
        for obj in built_in:
            self.assertEqual(obj.get("iconKind"), "pictogram", obj["name"])

    def test_pillar_icon_is_resolved_and_others_keep_the_monogram(self) -> None:
        pillars = {p["id"]: p for p in self.data["businessTaxonomy"]["pillars"]}
        self.assertEqual(pillars["business-pillar.alpha"].get("iconKind"), "image")
        self.assertNotIn("iconSrc", pillars["business-pillar.beta"])

    def test_private_icon_file_map_is_not_published(self) -> None:
        self.assertNotIn("_iconFiles", self.data)
        published = (self.out / "assets" / "browser-data.js").read_text(encoding="utf-8")
        self.assertNotIn(str(self.workspace / "assets"), published)  # no local icon file paths
        self.assertNotIn(str(PICTOGRAMS), published)

    def test_unused_icons_are_removed_on_the_next_run(self) -> None:
        stale = self.out / "assets" / "domain-icons" / "stale.svg"
        stale.write_text(SVG, encoding="utf-8")
        subprocess.run(
            [sys.executable, str(BROWSER_TOOL), "--workspace", str(self.workspace), "--output", str(self.out / "index.html"),
             "--skip-validation", "--skip-user-manual", "--skip-diagrams"],
            capture_output=True, text=True, cwd=str(REPO_ROOT), check=True,
        )
        self.assertFalse(stale.exists())

    def test_tiles_render_the_resolved_icons(self) -> None:
        if shutil.which("node") is None:
            self.skipTest("node is not on PATH; cannot render the browser")
        data_path = self.root / "data.json"
        data_path.write_text(json.dumps(self.data), encoding="utf-8")
        result = subprocess.run(["node", str(HARNESS), str(data_path), "#view=technology-standards"],
                                capture_output=True, text=True, cwd=str(REPO_ROOT))
        self.assertEqual(result.returncode, 0, result.stderr)
        page = json.loads(result.stdout)["page"]
        self.assertIn('<img src="assets/domain-icons/security.svg"', page)
        self.assertIn('class="tile-image"', page)
        self.assertIn('class="tile-monogram" aria-hidden="true"', page)  # Quux
        result = subprocess.run(["node", str(HARNESS), str(data_path), "#view=home"],
                                capture_output=True, text=True, cwd=str(REPO_ROOT))
        home = json.loads(result.stdout)["page"]
        self.assertIn("assets/domain-icons/business-pillar-alpha-alpha.svg", home)


class DomainIconContractTests(unittest.TestCase):
    def test_schema_declares_optional_string_icon(self) -> None:
        schema = yaml.safe_load(SCHEMA.read_text(encoding="utf-8"))
        self.assertIn("icon", schema["optionalFields"])
        self.assertNotIn("icon", schema["requiredFields"])
        self.assertEqual(schema["fieldTypes"]["icon"], "str")
        self.assertIn("icon", schema["fieldDescriptions"])

    def test_pictogram_set_is_keyed_by_generic_names(self) -> None:
        keys = {p.stem for p in PICTOGRAMS.glob("*.svg")}
        self.assertEqual(keys, {"analytics", "compute", "data", "identity", "integration", "network",
                                "observability", "security", "delivery", "ai", "testing", "generic"})
        for path in PICTOGRAMS.glob("*.svg"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("<script", text.lower(), path.name)
            self.assertIn('viewBox="0 0 24 24"', text, path.name)

    def test_browser_only_uses_relative_icon_paths(self) -> None:
        if shutil.which("node") is None:
            self.skipTest("node is not on PATH")
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        data = {"objects": [], "lookup": {}, "lifecycleColors": {"unknown": "7a6e60"}}
        (root / "d.json").write_text(json.dumps(data), encoding="utf-8")
        (root / "a.js").write_text("""return [
  safeTileIconSrc('assets/domain-icons/x.svg'),
  safeTileIconSrc('/assets/domain-icons/x.svg'),
  safeTileIconSrc('https://example.com/x.svg'),
  safeTileIconSrc('assets/domain-icons/../../x.svg'),
  safeTileIconSrc('javascript:alert(1)'),
];""", encoding="utf-8")
        result = subprocess.run(["node", str(HARNESS), str(root / "d.json"), "", str(root / "a.js")],
                                capture_output=True, text=True, cwd=str(REPO_ROOT))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["result"], ["assets/domain-icons/x.svg", "", "", "", ""])


if __name__ == "__main__":
    unittest.main()
