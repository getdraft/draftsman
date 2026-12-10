"""sync_templates.py renders one validation workflow name into the receiver and merge workflows (#519)."""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

TOOLS = Path(__file__).resolve().parents[1] / "framework" / "tools"
sys.path.insert(0, str(TOOLS))

import sdp_sync  # noqa: E402
import sync_templates  # noqa: E402

CUSTOM = "Validate DRAFT Workspace"


def trigger(doc: dict) -> dict:
    return doc.get("on", doc.get(True))


def step(doc: dict, name: str) -> dict:
    for job in doc["jobs"].values():
        for item in job["steps"]:
            if item.get("name") == name:
                return item
    raise AssertionError(f"no step {name!r}")


class SyncTemplatesTests(unittest.TestCase):
    def rendered(self, template: str, name: str = CUSTOM) -> tuple[str, dict]:
        text = sync_templates.render_template(template, name)
        return text, yaml.safe_load(text)

    def test_default_matches_sdp_sync(self) -> None:
        self.assertEqual(sync_templates.DEFAULT_VALIDATE_WORKFLOW, sdp_sync.VALIDATE_WORKFLOW_NAME)
        self.assertEqual(sync_templates.WORKFLOW_NAME.pattern, sdp_sync._WORKFLOW_NAME.pattern)

    def test_default_render_is_the_shipped_template(self) -> None:
        for template in sync_templates.CENTRAL_WORKFLOWS:
            with self.subTest(template=template):
                shipped = (sync_templates.TEMPLATES_ROOT / template).read_text(encoding="utf-8")
                self.assertEqual(sync_templates.render_template(template), shipped)

    def test_custom_name_reaches_all_three_places(self) -> None:
        merge_text, merge = self.rendered("drafting-table-sync-merge.yml.tmpl")
        receiver_text, receiver = self.rendered("drafting-table-receiver.yml.tmpl")
        self.assertEqual(trigger(merge)["workflow_run"]["workflows"], [CUSTOM])
        merge_step = step(merge, "Merge Confined Sync Pull Request")
        publish = step(receiver, "Publish Sync Pull Request")
        self.assertEqual(merge_step["env"]["VALIDATE_WORKFLOW"], CUSTOM)
        self.assertEqual(publish["env"]["VALIDATE_WORKFLOW"], CUSTOM)
        self.assertIn(f'--validate-workflow "${{VALIDATE_WORKFLOW:-{CUSTOM}}}"', merge_step["run"])
        self.assertIn(f'--validate-workflow "${{VALIDATE_WORKFLOW:-{CUSTOM}}}"', publish["run"])
        _, validate_doc = self.rendered("drafting-table-validate.yml.tmpl")
        self.assertEqual(validate_doc["name"], CUSTOM)
        self.assertIn("validate", validate_doc["jobs"])  # ruleset A's required check
        for text in (merge_text, receiver_text):
            # Comments may still mention the framework's own name; no setting may.
            settings = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
            self.assertFalse([line for line in settings if "Validate Catalog" in line])

    def test_name_that_yaml_would_retype_stays_a_string(self) -> None:
        for name in ("123", "true", "1.0"):
            with self.subTest(name=name):
                _, merge = self.rendered("drafting-table-sync-merge.yml.tmpl", name)
                self.assertEqual(trigger(merge)["workflow_run"]["workflows"], [name])
                self.assertEqual(step(merge, "Merge Confined Sync Pull Request")["env"]["VALIDATE_WORKFLOW"], name)

    def test_invalid_names_are_refused(self) -> None:
        for name in ("", " ", "-leading", "has\"quote", "with $(cmd)", "new\nline", "x" * 202):
            with self.subTest(name=name):
                with self.assertRaises(sync_templates.TemplateError):
                    sync_templates.render_template("drafting-table-sync-merge.yml.tmpl", name)

    def test_template_without_the_name_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "drafting-table-sync-merge.yml.tmpl").write_text("name: x\n", encoding="utf-8")
            with self.assertRaises(sync_templates.TemplateError):
                sync_templates.render_template("drafting-table-sync-merge.yml.tmpl", CUSTOM, root)

    def test_write_is_idempotent_and_check_reports_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            paths = set(sync_templates.CENTRAL_WORKFLOWS.values())
            self.assertEqual(set(sync_templates.render_central_workflows(ws, CUSTOM, check=True).values()), {"missing"})
            self.assertEqual(set(sync_templates.render_central_workflows(ws, CUSTOM).values()), {"created"})
            self.assertEqual(set(sync_templates.render_central_workflows(ws, CUSTOM).keys()), paths)
            self.assertEqual(set(sync_templates.render_central_workflows(ws, CUSTOM).values()), {"unchanged"})
            self.assertEqual(set(sync_templates.render_central_workflows(ws, CUSTOM, check=True).values()), {"unchanged"})
            self.assertEqual(set(sync_templates.render_central_workflows(ws, check=True).values()), {"differs"})
            self.assertEqual(set(sync_templates.render_central_workflows(ws).values()), {"updated"})

    def test_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(sync_templates.main(["--workspace", tmp, "--validate-workflow", CUSTOM]), 0)
            self.assertIn(".github/workflows/draft-sdp-sync-merge.yml: created", out.getvalue())
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(sync_templates.main(["--workspace", tmp, "--validate-workflow", CUSTOM, "--check"]), 0)
                self.assertEqual(sync_templates.main(["--workspace", tmp, "--check"]), 1)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(sync_templates.main(["--workspace", tmp, "--validate-workflow", "bad\"name"]), 2)

    def test_runs_from_a_vendored_framework_copy(self) -> None:
        import shutil
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            vendored = ws / ".draft" / "framework"
            (vendored / "tools").mkdir(parents=True)
            shutil.copy2(TOOLS / "sync_templates.py", vendored / "tools" / "sync_templates.py")
            shutil.copytree(sync_templates.TEMPLATES_ROOT, vendored / "templates" / "github")
            result = subprocess.run(
                [sys.executable, str(vendored / "tools" / "sync_templates.py"), "--workspace", str(ws),
                 "--validate-workflow", CUSTOM],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            merge = yaml.safe_load((ws / ".github" / "workflows" / "draft-sdp-sync-merge.yml").read_text(encoding="utf-8"))
            self.assertEqual(trigger(merge)["workflow_run"]["workflows"], [CUSTOM])


if __name__ == "__main__":
    unittest.main()
