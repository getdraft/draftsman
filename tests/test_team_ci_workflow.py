"""#519: the team repository CI workflow template runs team_ci.py and the unchanged sync steps."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "templates" / "github"
TEAM = TEMPLATES / "product-repo-draft-ci.yml.tmpl"
SENDER = TEMPLATES / "product-repo-sync.yml.tmpl"
EXPRESSION = re.compile(r"\$\{\{.*?\}\}", re.S)
APP_TOKEN_ACTION = "actions/create-github-app-token@d72941d797fd3113feb6b93fd0dec494b13a2547"
FIXTURES = ROOT / "tests" / "fixtures" / "sdp_sync"
ENV = dict(os.environ, GIT_AUTHOR_NAME="Dev", GIT_AUTHOR_EMAIL="dev@example.com", GIT_COMMITTER_NAME="Dev",
           GIT_COMMITTER_EMAIL="dev@example.com", GIT_TERMINAL_PROMPT="0")


def workflow(path: Path = TEAM) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def job_step(job: str, name: str, path: Path = TEAM) -> dict:
    jobs = workflow(path)["jobs"]
    (found,) = [s for s in jobs[job]["steps"] if s.get("name") == name]
    return found


class TemplateShapeTests(unittest.TestCase):
    def test_triggers_and_least_privilege(self) -> None:
        wf = workflow()
        on = wf[True] if True in wf else wf["on"]
        self.assertEqual(set(on["pull_request"]["types"]), {"opened", "synchronize", "reopened", "labeled", "unlabeled"})
        self.assertEqual(on["push"]["branches"], ["main", "master"])
        self.assertEqual(wf["permissions"], {"contents": "read"})
        jobs = wf["jobs"]
        self.assertEqual(jobs["sync"]["permissions"], {"id-token": "write", "contents": "read"})
        self.assertEqual(jobs["yaml_pr"]["permissions"], {"contents": "write", "pull-requests": "write"})
        self.assertEqual(jobs["yaml_pr"]["concurrency"]["group"], "draft-yaml-pr")
        self.assertNotIn("permissions", jobs["drift"])
        self.assertNotIn("permissions", jobs["preview"])

    def test_the_check_names_are_configurable_with_defaults(self) -> None:
        jobs = workflow()["jobs"]
        self.assertEqual(jobs["drift"]["name"], "${{ vars.DRAFT_DRIFT_CHECK_NAME || 'DRAFT YAML drift' }}")
        self.assertEqual(jobs["preview"]["name"], "${{ vars.DRAFT_PREVIEW_CHECK_NAME || 'DRAFT preview' }}")

    def test_no_run_step_contains_an_expression(self) -> None:
        for job, body in workflow()["jobs"].items():
            for s in body["steps"]:
                if "run" in s:
                    with self.subTest(job=job, step=s.get("name")):
                        self.assertIsNone(EXPRESSION.search(s["run"]))

    def test_sync_runs_on_push_after_the_preview_and_only_when_the_yaml_changed(self) -> None:
        jobs = workflow()["jobs"]
        self.assertEqual(jobs["sync"]["if"], "github.event_name == 'push'")
        self.assertEqual(jobs["sync"]["needs"], ["preview"])
        for name in ("Generate Ephemeral App Token for Central Workspace", "Pack SDP Payload",
                     "Dispatch SDP Payload to Central Workspace", "Await Central Result"):
            with self.subTest(name):
                team, sender = job_step("sync", name), job_step("transmit_sdp", name, SENDER)
                self.assertEqual(team["if"], "steps.drift.outputs.draft_changed == 'true'")
                self.assertEqual({k: v for k, v in team.items() if k != "if"}, sender, "the sync steps are the sync workflow's own")

    def test_the_app_token_is_pinned_and_the_table_checkout_keeps_no_credentials(self) -> None:
        for job in ("preview", "sync"):
            self.assertEqual(job_step(job, "Generate Ephemeral App Token for Central Workspace")["uses"], APP_TOKEN_ACTION)
        table = job_step("preview", "Checkout the Drafting Table (read only)")
        self.assertFalse(table["with"]["persist-credentials"])
        self.assertEqual(table["with"]["token"], "${{ steps.generate_token.outputs.token }}")

    def test_every_preview_step_waits_for_the_app_secret(self) -> None:
        steps = workflow()["jobs"]["preview"]["steps"]
        self.assertEqual(steps[0]["name"], "Check for the Dispatch App")
        for s in steps[1:]:
            with self.subTest(s["name"]):
                self.assertEqual(s["if"], "steps.app.outputs.present == 'true'")

    def test_the_yaml_pull_request_uses_the_workflow_token(self) -> None:
        env = job_step("yaml_pr", "Open or Extend the YAML Pull Request")["env"]
        self.assertEqual(env["GH_TOKEN"], "${{ github.token }}")
        self.assertNotIn("secrets.", yaml.safe_dump(workflow()["jobs"]["yaml_pr"]))

    def test_templates_carry_no_company_names(self) -> None:
        for path in (TEAM, SENDER):
            self.assertNotIn("frontline", path.read_text(encoding="utf-8").lower())


class ScriptTests(unittest.TestCase):
    """Run the template's own scripts in a product repository, with the tools linked in."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.product = self.tmp / "product"
        shutil.copytree(FIXTURES / "product_repo", self.product)
        (self.product / ".draft-sync-tool").symlink_to(ROOT)
        self.git("init", "-q", "-b", "main")
        (self.product / ".gitignore").write_text(".draft-sync-tool\n")
        self.base = self.commit({"src/app.py": "1\n"})
        self.summary = self.tmp / "summary.md"

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.product, capture_output=True, text=True, check=True, env=ENV).stdout.strip()

    def commit(self, files: dict) -> str:
        for relative, text in files.items():
            (self.product / relative).parent.mkdir(parents=True, exist_ok=True)
            (self.product / relative).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "change")
        return self.git("rev-parse", "HEAD")

    def bash(self, script: str, env: dict) -> subprocess.CompletedProcess:
        script = script.replace("python3 ", f"{sys.executable} ")
        return subprocess.run(["bash", "-e", "-c", script], cwd=self.product, capture_output=True, text=True, check=False,
                              env={**ENV, "GITHUB_STEP_SUMMARY": str(self.summary), **env})

    def test_the_drift_script_flags_and_treats_labels_as_data(self) -> None:
        head = self.commit({"src/app.py": "2\n"})
        canary = self.tmp / "canary"
        run = job_step("drift", "Check DRAFT YAML Drift")["run"]
        out = self.bash(run, {"BASE": self.base, "HEAD": head, "LABELS": f'x"; touch {canary}; echo "'})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("::warning title=DRAFT YAML::", out.stdout)
        self.assertFalse(canary.exists())
        self.assertIn("DRAFT drift check", self.summary.read_text())

    def test_the_push_drift_step_tells_the_sync_whether_the_yaml_changed(self) -> None:
        sdp = (self.product / ".draft" / "sdp.yaml").read_text() + "# x\n"
        head = self.commit({".draft/sdp.yaml": sdp})
        output = self.tmp / "out"
        output.write_text("")
        run = job_step("sync", "Did the DRAFT YAML change")["run"]
        out = self.bash(run, {"BASE": self.base, "HEAD": head, "GITHUB_OUTPUT": str(output)})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("draft_changed=true", output.read_text())
        out = self.bash(run, {"BASE": "f" * 40, "HEAD": head, "GITHUB_OUTPUT": str(output)})
        self.assertEqual(out.returncode, 0, "a vanished previous tip falls back to the head commit: " + out.stdout)

    def test_the_preview_script_validates_against_a_table_checkout(self) -> None:
        shutil.copytree(FIXTURES / "central_workspace", self.product / ".draft-table")
        run = job_step("preview", "Preview the Drafting Table with this YAML")["run"]
        out = self.bash(run, {"REPOSITORY": "example-org/absence-service", "COMMIT": "a" * 40})
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("DRAFT preview: valid", self.summary.read_text())


if __name__ == "__main__":
    unittest.main()
