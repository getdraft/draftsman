from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
VALIDATE = REPO_ROOT / "framework" / "tools" / "validate.py"
ADOPTERS = Path("/workspace/draftsman-transfer-plan/adopters")

OLD = "https://github.com/getdraft/draftsman.git"
NEW = "https://github.com/BeerCanLabs/draftsman.git"

LOCK = """schemaVersion: '1.0'
framework:
  source: {source}
  vendoredPath: .draft/framework
  updatePolicy: explicit
  syncedRef: v1.27.2
  syncedCommit: 0000000000000000000000000000000000000000
  version: 1.27.2
  syncedTag: v1.27.2
"""

WORKSPACE = """schemaVersion: "1.0"
workspace:
  name: example-drafting-table
  displayName: Example DRAFT Workspace
  companyName: Example Company

repository:
  provider: github
  owner: example-org
  name: example-drafting-table
  defaultBranch: main

framework:
  source: {source}
  vendoredPath: .draft/framework
  updatePolicy: explicit
  updateWorkflow: enabled

paths:
  catalog: catalog
  configurations: configurations
"""

WORKFLOW = """name: DRAFT Framework Update

on:
  workflow_dispatch:

env:
  DRAFT_FRAMEWORK_SOURCE: {source}

jobs:
  update:
    runs-on: ubuntu-latest
    steps:
      - name: Refresh vendored framework
        run: |
          source = os.environ.get("DRAFT_FRAMEWORK_SOURCE", "{source}")
          release = "{source}"
"""


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout


class LegacyFrameworkSourceMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="draft-source-migration-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def make_table(
        self,
        name: str = "table",
        lock_source: str | None = OLD,
        workspace_source: str | None = OLD,
        workflow_source: str | None = OLD,
        adopter: str | None = None,
        git_init: bool = True,
    ) -> Path:
        root = self.tmp / name
        (root / ".draft").mkdir(parents=True)
        (root / "catalog").mkdir()
        if adopter:
            src = ADOPTERS / adopter
            shutil.copy2(src / ".draft" / "framework.lock", root / ".draft" / "framework.lock")
            shutil.copy2(src / ".draft" / "workspace.yaml", root / ".draft" / "workspace.yaml")
            (root / ".github" / "workflows").mkdir(parents=True)
            shutil.copy2(src / ".github" / "workflows" / "draft-framework-update.yml", root / ".github" / "workflows" / "draft-framework-update.yml")
        else:
            if lock_source is not None:
                (root / ".draft" / "framework.lock").write_text(LOCK.format(source=lock_source), encoding="utf-8")
            if workspace_source is not None:
                (root / ".draft" / "workspace.yaml").write_text(WORKSPACE.format(source=workspace_source), encoding="utf-8")
            if workflow_source is not None:
                (root / ".github" / "workflows").mkdir(parents=True)
                (root / ".github" / "workflows" / "draft-framework-update.yml").write_text(
                    WORKFLOW.format(source=workflow_source, web=workflow_source.removesuffix(".git")), encoding="utf-8"
                )
        if git_init:
            git(root, "init", "-q")
            git(root, "add", "-A")
            git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "fixture")
        return root

    def run_validate(self, root: Path, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(VALIDATE), "--workspace", str(root), *extra],
            capture_output=True, text=True, check=False,
        )

    def read(self, root: Path, rel: str) -> str:
        return (root / rel).read_text(encoding="utf-8")

    def snapshot(self, root: Path) -> dict[str, str]:
        return {
            str(p.relative_to(root)): p.read_text(encoding="utf-8")
            for p in sorted(root.rglob("*"))
            if p.is_file() and ".git/" not in str(p.relative_to(root)) + "/"
        }

    def assert_migrated(self, root: Path) -> None:
        for rel in (".draft/framework.lock", ".draft/workspace.yaml", ".github/workflows/draft-framework-update.yml"):
            text = self.read(root, rel)
            self.assertNotIn("github.com/getdraft/draftsman", text, rel)
            self.assertIn("BeerCanLabs/draftsman", text, rel)

    # (a) old-style drafting tables copied from the adopter shapes
    def test_adopter_shaped_fixtures_are_rewritten(self) -> None:
        for adopter in ("BeerCanLabs_skippys-drafting-table", "BeerCanLabs_sofaking-drafting-table"):
            with self.subTest(adopter=adopter):
                if not (ADOPTERS / adopter).exists():
                    root = self.make_table(name=adopter)
                else:
                    root = self.make_table(name=adopter, adopter=adopter)
                    self.assertIn(OLD, self.read(root, ".draft/framework.lock"))
                result = self.run_validate(root)
                self.assertIn(result.returncode, (0, 1), result.stderr)
                self.assert_migrated(root)
                lock = self.read(root, ".draft/framework.lock")
                self.assertIn(f"source: {NEW}\n", lock)
                # lock and workspace config are staged for the update commit
                staged = git(root, "diff", "--cached", "--name-only").split()
                self.assertIn(".draft/framework.lock", staged)
                self.assertIn(".draft/workspace.yaml", staged)
                # the workflow file is rewritten on disk but not staged (GITHUB_TOKEN cannot push workflow edits)
                self.assertNotIn(".github/workflows/draft-framework-update.yml", staged)

    def test_synthetic_old_style_fixture_is_rewritten(self) -> None:
        root = self.make_table()
        self.run_validate(root)
        self.assert_migrated(root)
        workflow = self.read(root, ".github/workflows/draft-framework-update.yml")
        self.assertIn(f"DRAFT_FRAMEWORK_SOURCE: {NEW}", workflow)
        self.assertIn(f'"DRAFT_FRAMEWORK_SOURCE", "{NEW}"', workflow)

    def test_trailing_slash_variant_is_rewritten(self) -> None:
        root = self.make_table(lock_source=OLD + "/", workspace_source=OLD + "/", workflow_source=OLD + "/")
        self.run_validate(root)
        self.assert_migrated(root)
        self.assertNotIn(NEW + "/", self.read(root, ".draft/framework.lock"))

    def test_write_baseline_invocation_also_migrates(self) -> None:
        root = self.make_table()
        self.run_validate(root, "--write-baseline")
        self.assert_migrated(root)

    # (b) forks and mirrors are left completely unchanged
    def test_fork_or_mirror_sources_are_unchanged(self) -> None:
        others = (
            "https://github.com/example-fork/draftsman.git",
            "https://github.com/getdraft/draftsman-mirror.git",
            "https://gitlab.example.com/getdraft/draftsman.git",
            "git@github.com:getdraft/draftsman.git",
            "https://github.com/getdraft/draftsman",
        )
        for index, other in enumerate(others):
            with self.subTest(source=other):
                root = self.make_table(name=f"other{index}", lock_source=other, workspace_source=other, workflow_source=other)
                before = self.snapshot(root)
                self.run_validate(root)
                self.assertEqual(before, self.snapshot(root))

    def test_workspace_pointing_elsewhere_is_not_rewritten(self) -> None:
        fork = "https://github.com/example-fork/draftsman.git"
        root = self.make_table(workspace_source=fork)
        self.run_validate(root)
        self.assertIn(f"source: {NEW}", self.read(root, ".draft/framework.lock"))
        self.assertIn(fork, self.read(root, ".draft/workspace.yaml"))

    # (c) idempotent
    def test_running_twice_makes_no_further_edits(self) -> None:
        root = self.make_table()
        self.run_validate(root)
        after_first = self.snapshot(root)
        self.run_validate(root)
        self.run_validate(root, "--write-baseline")
        after = self.snapshot(root)
        for key, value in after_first.items():
            if key.startswith(".draft/validation-baseline"):
                continue
            self.assertEqual(value, after.get(key), key)

    # (d) optional files absent
    def test_missing_optional_files_do_not_crash(self) -> None:
        root = self.make_table(workspace_source=None, workflow_source=None)
        result = self.run_validate(root)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn(f"source: {NEW}", self.read(root, ".draft/framework.lock"))
        self.assertFalse((root / ".draft" / "workspace.yaml").exists())

    def test_missing_lock_does_nothing(self) -> None:
        root = self.make_table(lock_source=None)
        before = self.snapshot(root)
        result = self.run_validate(root)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(before, self.snapshot(root))

    def test_without_git_repository_does_not_crash(self) -> None:
        root = self.make_table(git_init=False)
        result = self.run_validate(root)
        self.assertNotIn("Traceback", result.stderr)
        self.assert_migrated(root)

    def test_malformed_lock_does_not_crash(self) -> None:
        root = self.make_table()
        (root / ".draft" / "framework.lock").write_text("framework: [unclosed\n", encoding="utf-8")
        result = self.run_validate(root)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual("framework: [unclosed\n", self.read(root, ".draft/framework.lock"))


if __name__ == "__main__":
    unittest.main()
