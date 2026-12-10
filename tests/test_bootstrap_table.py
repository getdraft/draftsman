"""The drafting table bootstrap: repository, workspace, settings, rulesets, self-check, reruns (#516)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from tests.bootstrap_fakes import AppGitHub, FakePrompter, Response, manifest_codes, test_private_key_pem

import bootstrap_rulesets as rs  # noqa: E402
import bootstrap_table as bt  # noqa: E402

ENV = dict(os.environ, GIT_AUTHOR_NAME="Example Admin", GIT_AUTHOR_EMAIL="admin@example.com",
           GIT_COMMITTER_NAME="Example Admin", GIT_COMMITTER_EMAIL="admin@example.com", GIT_TERMINAL_PROMPT="0")


def git(args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False, env=ENV)


class BootstrapTableTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.origin = root / "origin.git"
        seed = root / "seed"
        git(["init", "-q", "--bare", "-b", "main", str(self.origin)], root)
        git(["init", "-q", "-b", "main", str(seed)], root)
        (seed / "README.md").write_text("# drafting table\n", encoding="utf-8")
        git(["add", "-A"], seed)
        git(["commit", "-q", "-m", "init"], seed)
        git(["push", "-q", str(self.origin), "HEAD:refs/heads/main"], seed)
        self.workdir = root / "work"
        self.fake = AppGitHub()
        self.pem = test_private_key_pem()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def options(self, **extra) -> bt.Options:
        return bt.Options(owner="example-org", table="drafting-table", workdir=self.workdir, remote_url=str(self.origin), **extra)

    def session(self, **extra) -> bt.Session:
        self.prompter = FakePrompter(self.fake, install_on=["drafting-table"])
        return bt.Session(self.options(install_wait=0, **extra), self.fake, git=git, prompt=self.prompter,
                          code_source=manifest_codes(self.fake, self.pem))

    def origin_file(self, path: str, ref: str = "main") -> str:
        proc = git(["show", f"{ref}:{path}"], self.origin)
        return proc.stdout if proc.returncode == 0 else ""

    def states(self, results) -> dict:
        return {r.step: r.state for r in results}

    def test_fresh_organization_reaches_a_complete_table(self) -> None:
        results = bt.run(self.session())
        got = self.states(results)
        self.assertEqual(got, {"preflight": "done", "repository": "done", "workspace": "done", "apps": "done",
                               "settings": "done", "rulesets": "done", "self-check": "done"}, bt.report(results))
        self.assertTrue(self.origin_file(".draft/framework/tools/validate.py"))
        for relative in sync_paths():
            self.assertTrue(self.origin_file(relative), relative)
        state = yaml.safe_load(self.origin_file(".draft/bootstrap.yaml"))
        self.assertEqual(state["requiredCheck"], "validate")
        self.assertEqual(state["validateWorkflow"], "Validate Catalog")
        self.assertEqual(set(state), {"requiredCheck", "validateWorkflow"})
        records = json.loads(self.fake.variables["DRAFT_BOOTSTRAP_APPS"])
        self.assertEqual(set(records), {"dispatch", "receiver"})
        self.assertEqual(set(records["receiver"]), {"id", "slug", "owner"})
        self.assertTrue(self.fake.repo["allow_auto_merge"])
        self.assertTrue(self.fake.workflow_permissions["can_approve_pull_request_reviews"])
        self.assertEqual(self.fake.variables["DRAFT_SYNC_AUTO_MERGE"], "true")
        self.assertEqual(sorted(r["name"] for r in self.fake.rulesets.values()), sorted([rs.RULESET_A, rs.RULESET_B, rs.RULESET_C]))
        self.assertIn(("POST", "/orgs/example-org/repos"), [(m, p) for m, p, _ in self.fake.calls])
        self.assertEqual(set(self.fake.secrets["example-org/drafting-table"]), {"DRAFT_RECEIVER_APP_ID", "DRAFT_RECEIVER_APP_PRIVATE_KEY"})
        self.assertEqual(self.fake.secrets["org:example-org"]["DRAFT_CENTRAL_REPO_NAME"], "drafting-table")
        self.assertEqual(self.fake.secrets["org:example-org"]["DRAFT_APP_PRIVATE_KEY"], self.pem)
        # Two consent screens per App, each explained before it opens.
        self.assertEqual([title for title, _ in self.prompter.explained],
                         ["Create the dispatch App", "Install the dispatch App", "Create the receiver App", "Install the receiver App"])
        self.assertEqual([m["default_permissions"] for m, _ in self.fake.manifests],
                         [{"contents": "write"}, {"contents": "write", "pull_requests": "write"}])
        self.assertTrue(all(u.startswith("https://github.com/organizations/example-org/settings/apps/new?state=") for _, u in self.fake.manifests))

    def test_the_private_key_is_never_written_or_printed(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = bt.main(["--owner", "example-org", "--table", "drafting-table", "--workdir", str(self.workdir), "--install-wait", "0"],
                           client=self.fake, git=git, prompt=FakePrompter(self.fake, install_on=["drafting-table"]),
                           code_source=manifest_codes(self.fake, self.pem), remote_url=str(self.origin))
        self.assertEqual(code, 0, out.getvalue())
        marker = self.pem.splitlines()[1]
        self.assertNotIn(marker, out.getvalue())
        for path in (self.workdir / "drafting-table").rglob("*"):
            if path.is_file() and ".git" not in path.parts:
                self.assertNotIn(marker, path.read_text(encoding="utf-8", errors="ignore"), path)
        log = git(["log", "-p", "--all"], self.origin).stdout
        self.assertNotIn(marker, log)
        self.assertNotIn("not-for-storage", log)  # the App's client secret is dropped too

    def test_complete_run_then_rerun_changes_nothing(self) -> None:
        bt.run(self.session())
        b = next(r for r in self.fake.rulesets.values() if r["name"] == rs.RULESET_B)
        c = next(r for r in self.fake.rulesets.values() if r["name"] == rs.RULESET_C)
        receiver_id = json.loads(self.fake.variables["DRAFT_BOOTSTRAP_APPS"])["receiver"]["id"]
        self.assertEqual(b["bypass_actors"], [{"actor_id": receiver_id, "actor_type": "Integration", "bypass_mode": "pull_request"}])
        self.assertEqual(c["bypass_actors"][0]["bypass_mode"], "always")
        self.assertEqual(c["conditions"]["ref_name"]["include"], ["refs/heads/draft-sync/**"])
        head = git(["rev-parse", "main"], self.origin).stdout
        before = len(self.fake.writes())
        results = bt.run(self.session())
        self.assertTrue(all(r.state in ("done", "unchanged") for r in results), bt.report(results))
        self.assertEqual({r.step: r.state for r in results if r.step not in ("preflight", "self-check", "apps")},
                         {"repository": "unchanged", "workspace": "unchanged", "settings": "unchanged", "rulesets": "unchanged"})
        self.assertEqual(len(self.fake.writes()), before, "a rerun must not write")
        self.assertEqual(len(self.fake.apps), 2, "a rerun must not create another App")
        self.assertEqual(git(["rev-parse", "main"], self.origin).stdout, head)

    def test_rerun_behind_rulesets_proposes_a_pull_request(self) -> None:
        bt.run(self.session())
        # A later framework or template change: the default branch is protected now.
        clone = self.workdir / "drafting-table"
        results = bt.run(self.session(validate_workflow="Validate DRAFT Workspace"))
        self.assertEqual(self.states(results)["workspace"], "waiting", bt.report(results))
        self.assertEqual(len(self.fake.pulls), 1)
        head_ref = self.fake.pulls[0]["head"]["ref"]
        self.assertTrue(head_ref.startswith("draft-bootstrap/"))
        self.assertIn('name: "Validate DRAFT Workspace"', self.origin_file(".github/workflows/draft-validate.yml", head_ref))
        self.assertIn('name: "Validate Catalog"', self.origin_file(".github/workflows/draft-validate.yml"))
        # While that pull request is open, a rerun neither pushes nor opens another.
        results = bt.run(self.session(validate_workflow="Validate DRAFT Workspace"))
        self.assertEqual(self.states(results)["workspace"], "waiting")
        self.assertEqual(len(self.fake.pulls), 1)
        self.assertTrue((clone / ".git").exists())

    def test_custom_names_reach_the_workflows_and_ruleset_a(self) -> None:
        bt.run(self.session(validate_workflow="Validate DRAFT Workspace", required_check="draft-validate", approvals=2))
        self.assertIn('workflows: ["Validate DRAFT Workspace"]', self.origin_file(".github/workflows/draft-sdp-sync-merge.yml"))
        a = next(r for r in self.fake.rulesets.values() if r["name"] == rs.RULESET_A)
        self.assertEqual(a["rules"][0]["parameters"]["required_status_checks"], [{"context": "draft-validate"}])
        b = next(r for r in self.fake.rulesets.values() if r["name"] == rs.RULESET_B)
        self.assertEqual(b["rules"][0]["parameters"]["required_approving_review_count"], 2)
        results = bt.run(self.session(approvals=2))  # the recorded names are kept without the flags
        self.assertEqual(self.states(results)["workspace"], "unchanged", bt.report(results))

    def test_org_actions_policy_stops_with_an_owner_note(self) -> None:
        self.fake = AppGitHub(org_policy_blocks=True)
        results = bt.run(self.session())
        self.assertEqual(self.states(results)["settings"], "owner", bt.report(results))
        self.assertNotIn("rulesets", self.states(results))
        self.assertEqual(bt.exit_code(results), 1)

    def test_preflight_blocks_before_any_change(self) -> None:
        self.fake = AppGitHub(role="member")
        self.fake.create_repo()
        self.fake.repo["permissions"]["admin"] = False
        results = bt.run(self.session())
        self.assertEqual([r.step for r in results], ["preflight"])
        self.assertEqual(results[0].state, "blocked")
        self.assertEqual(self.fake.writes(), [])

    def test_check_mode_writes_nothing(self) -> None:
        bt.run(self.session())
        self.fake.variables.pop("DRAFT_SYNC_AUTO_MERGE")  # drift after the bootstrap
        before = len(self.fake.writes())
        head = git(["rev-parse", "main"], self.origin).stdout
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = bt.main(["--owner", "example-org", "--table", "drafting-table", "--workdir", str(self.workdir), "--check"],
                           client=self.fake, git=git, remote_url=str(self.origin))
        self.assertEqual(code, 1)
        self.assertIn("DRAFT_SYNC_AUTO_MERGE is not true", out.getvalue())
        self.assertEqual(len(self.fake.writes()), before)
        self.assertEqual(git(["rev-parse", "main"], self.origin).stdout, head)

    def test_dirty_clone_is_refused(self) -> None:
        bt.run(self.session())
        (self.workdir / "drafting-table" / "stray.txt").write_text("x", encoding="utf-8")
        results = bt.run(self.session())
        self.assertEqual(self.states(results)["workspace"], "failed")
        self.assertIn("uncommitted changes", results[-1].message)

    def test_personal_account_creates_under_the_user(self) -> None:
        self.fake = AppGitHub(owner="example-admin", login="example-admin")
        self.fake.route("GET", "/users/example-admin", Response(200, {"login": "example-admin", "type": "User"}))
        options = bt.Options(owner="example-admin", table="drafting-table", workdir=self.workdir, remote_url=str(self.origin),
                             install_wait=0)
        prompter = FakePrompter(self.fake, install_on=["drafting-table"])
        results = bt.run(bt.Session(options, self.fake, git=git, prompt=prompter, code_source=manifest_codes(self.fake, self.pem)))
        self.assertEqual(self.states(results)["repository"], "done", bt.report(results))
        self.assertIn(("POST", "/user/repos"), [(m, p) for m, p, _ in self.fake.calls])
        self.assertTrue(all(u.startswith("https://github.com/settings/apps/new?state=") for _, u in self.fake.manifests))
        self.assertNotIn("org:example-admin", self.fake.secrets)
        self.assertIn("not set yet", next(r.message for r in results if r.step == "apps"))


class RulesetTests(unittest.TestCase):
    def test_only_a_without_the_receiver_app(self) -> None:
        self.assertEqual(list(rs.desired_rulesets("validate", None, 1)), [rs.RULESET_A])

    def test_existing_stricter_rules_are_kept(self) -> None:
        wanted = rs.desired_rulesets("validate", 7, 1)[rs.RULESET_B]
        stricter = dict(wanted, id=3)
        stricter["rules"] = [{"type": "pull_request", "parameters": dict(wanted["rules"][0]["parameters"], require_code_owner_review=False,
                                                                           automatic_copilot_code_review_enabled=False)}]
        self.assertTrue(rs._covers(stricter, wanted))
        weaker = dict(wanted, bypass_actors=[{"actor_id": 7, "actor_type": "Integration", "bypass_mode": "always"}])
        self.assertFalse(rs._covers(weaker, wanted), "B must never bypass with mode always")


def sync_paths():
    return [".github/workflows/draft-validate.yml", ".github/workflows/draft-sdp-receiver.yml", ".github/workflows/draft-sdp-sync-merge.yml"]


if __name__ == "__main__":
    unittest.main()
