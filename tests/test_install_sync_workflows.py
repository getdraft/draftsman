"""Gap 5b (#516): a new workspace gets the drafting table's sync workflows, and the installer says how to connect it."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "framework" / "tools"))

from draft_table import repo  # noqa: E402
import sync_templates  # noqa: E402

WORKFLOWS = sorted(sync_templates.CENTRAL_WORKFLOWS.values())


class InstallSyncWorkflowsTests(unittest.TestCase):
    def workspace(self) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name) / "example-drafting-table"

    def test_a_new_workspace_gets_the_validation_receiver_and_merge_workflows(self) -> None:
        ws = self.workspace()
        created = repo.ensure_workspace_layout(ws, ROOT)
        for relative in WORKFLOWS:
            with self.subTest(relative):
                self.assertIn(ws / relative, created)
                template = next(t for t, r in sync_templates.CENTRAL_WORKFLOWS.items() if r == relative)
                self.assertEqual((ws / relative).read_text(encoding="utf-8"), sync_templates.render_template(template))
        self.assertEqual(sync_templates.render_central_workflows(ws, check=True), {r: "unchanged" for r in WORKFLOWS})

    def test_a_rerun_changes_nothing_and_keeps_edited_workflows(self) -> None:
        ws = self.workspace()
        repo.ensure_workspace_layout(ws, ROOT)
        edited = ws / WORKFLOWS[0]
        edited.write_text("name: edited\n", encoding="utf-8")
        self.assertEqual([p for p in repo.ensure_workspace_layout(ws, ROOT) if ".github/workflows/draft-" in p.as_posix()], [])
        self.assertEqual(edited.read_text(encoding="utf-8"), "name: edited\n")

    def test_the_recorded_validation_workflow_name_is_used(self) -> None:
        ws = self.workspace()
        (ws / ".draft").mkdir(parents=True)
        (ws / ".draft" / "bootstrap.yaml").write_text("validateWorkflow: Validate DRAFT Workspace\n", encoding="utf-8")
        repo.ensure_workspace_layout(ws, ROOT)
        merge = (ws / ".github/workflows/draft-sdp-sync-merge.yml").read_text(encoding="utf-8")
        self.assertIn('workflows: ["Validate DRAFT Workspace"]', merge)
        self.assertIn('name: "Validate DRAFT Workspace"', (ws / ".github/workflows/draft-validate.yml").read_text(encoding="utf-8"))

    def test_a_vendored_framework_copy_installs_them_too(self) -> None:
        first = self.workspace()
        repo.ensure_workspace_layout(first, ROOT)
        second = first.parent / "second-table"
        created = repo.ensure_workspace_layout(second, first / ".draft" / "framework")
        for relative in WORKFLOWS:
            self.assertIn(second / relative, created)

    def test_the_installer_points_at_the_bootstrap(self) -> None:
        script = (ROOT / "install-draft-table.sh").read_text(encoding="utf-8")
        self.assertIn("framework/tools/bootstrap_preflight.py", script)
        self.assertIn("framework/tools/bootstrap_table.py", script)
        self.assertIn("draftsman-bootstrap", script)


if __name__ == "__main__":
    unittest.main()
