"""Every workspace reader loads .draft/external_sdps the way validate.py does (#520)."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

from framework.tools import generate_backstage, generate_browser, generate_c4, validate
from framework.tools.indexes import build_catalog_indexes

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "external_sdps_workspace"
CACHE = Path(".draft") / "external_sdps" / "example-org__absence-service"
SYNCED_UIDS = {"01M7SYNC01-SDP1", "01M7SYNC02-PC01"}
CENTRAL_UID = "01M7SYNC03-RT01"


class ExternalSdpsLoadingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name) / "workspace"
        shutil.copytree(FIXTURE, self.workspace)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def validate_uids(self, workspace_only: bool = False) -> set[str]:
        uids: set[str] = set()
        for path in validate.discover_workspace_yaml_files(self.workspace):
            if workspace_only and not path.resolve().is_relative_to(self.workspace.resolve()):
                continue
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("uid"):
                uids.add(str(data["uid"]))
        return uids

    def test_validate_loads_the_cache(self) -> None:
        self.assertTrue(SYNCED_UIDS | {CENTRAL_UID} <= self.validate_uids())

    def test_browser_and_indexes_load_the_cache(self) -> None:
        roots = generate_browser.workspace_yaml_roots(self.workspace)
        self.assertIn(self.workspace / ".draft" / "external_sdps", roots)
        registry = generate_browser.load_objects(self.workspace)
        self.assertTrue(SYNCED_UIDS | {CENTRAL_UID} <= set(registry))
        index_ids = {entry.get("uid") for entry in build_catalog_indexes(registry)["objects"]}
        self.assertTrue(SYNCED_UIDS <= index_ids)

    def test_c4_and_backstage_load_the_cache(self) -> None:
        for module in (generate_c4, generate_backstage):
            with self.subTest(module=module.__name__):
                self.assertTrue(SYNCED_UIDS | {CENTRAL_UID} <= set(module.load_catalog(self.workspace)))

    def test_readers_agree_with_validate(self) -> None:
        # C4 and Backstage export only workspace content, so compare what validate.py reads from the workspace.
        validated = self.validate_uids(workspace_only=True)
        for name, loaded in (
            ("generate_browser", set(generate_browser.load_objects(self.workspace))),
            ("generate_c4", set(generate_c4.load_catalog(self.workspace))),
            ("generate_backstage", set(generate_backstage.load_catalog(self.workspace))),
        ):
            with self.subTest(reader=name):
                self.assertEqual(validated - loaded, set(), f"{name} misses objects validate.py loads")

    def test_no_cache_folder_changes_nothing(self) -> None:
        shutil.rmtree(self.workspace / ".draft")
        self.assertNotIn(self.workspace / ".draft" / "external_sdps", generate_browser.workspace_yaml_roots(self.workspace))
        self.assertEqual(set(generate_c4.load_catalog(self.workspace)) & SYNCED_UIDS, set())

    def run_repair(self, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(REPO_ROOT / "framework" / "tools" / "repair_uids.py"), "--workspace", str(self.workspace), *extra],
            capture_output=True, text=True, check=False,
        )

    def snapshot_bytes(self) -> dict[str, bytes]:
        root = self.workspace / CACHE
        return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*.yaml"))}

    def test_repair_uids_never_rewrites_the_snapshot(self) -> None:
        before = self.snapshot_bytes()
        # A legacy id in the snapshot would be repaired if the snapshot were writable.
        legacy = self.workspace / CACHE / "catalog" / "product-components" / "legacy.yaml"
        legacy.write_text("schemaVersion: '1.0'\nid: legacy-component\ntype: product_component\nname: Legacy\n", encoding="utf-8")
        before["catalog/product-components/legacy.yaml"] = legacy.read_bytes()
        # The central runtime loses its UID and must get a fresh one.
        central = self.workspace / "catalog" / "engineering" / "runtime-services" / "runtime-service-absence.yaml"
        data = yaml.safe_load(central.read_text(encoding="utf-8"))
        data.pop("uid")
        central.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

        result = self.run_repair()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.snapshot_bytes(), before)
        self.assertNotIn("external_sdps", result.stdout)
        repaired = yaml.safe_load(central.read_text(encoding="utf-8"))
        self.assertTrue(repaired.get("uid"))
        self.assertNotIn(repaired["uid"], SYNCED_UIDS)

    def test_repair_uids_reports_nothing_for_a_clean_workspace(self) -> None:
        result = self.run_repair("--dry-run")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("No UID repairs needed.", result.stdout)


if __name__ == "__main__":
    unittest.main()
