"""The drafting table bootstrap: repository, workspace, settings, rulesets, self-check, reruns (#516)."""
from __future__ import annotations

import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from tests.bootstrap_fakes import Response, TableGitHub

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
        self.fake = TableGitHub()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def options(self, **extra) -> bt.Options:
        return bt.Options(owner="example-org", table="drafting-table", workdir=self.workdir, remote_url=str(self.origin), **extra)

    def session(self, **extra) -> bt.Session:
        return bt.Session(self.options(**extra), self.fake, git=git)

    def origin_file(self, path: str, ref: str = "main") -> str:
        proc = git(["show", f"{ref}:{path}"], self.origin)
        return proc.stdout if proc.returncode == 0 else ""

    def seed_receiver(self, app_id: int = 4242) -> None:
        """Stand in for the Apps step: record a receiver App id in the table's state file."""
        clone = self.workdir / "drafting-table"
        state = bt.load_state(clone)
        state["receiverApp"] = {"id": app_id, "slug": "example-draft-receiver"}
        bt.write_state(clone, state)
        git(["commit", "-qam", "receiver app"], clone)
        git(["push", "-q", "origin", "HEAD:refs/heads/main"], clone)

    def states(self, results) -> dict:
        return {r.step: r.state for r in results}

    def test_fresh_organization_gets_everything_but_the_app_rulesets(self) -> None:
        results = bt.run(self.session())
        got = self.states(results)
        self.assertEqual(got["preflight"], "done", bt.report(results))
        self.assertEqual(got["repository"], "done")
        self.assertEqual(got["workspace"], "done")
        self.assertEqual(got["settings"], "done")
        self.assertEqual(got["rulesets"], "waiting")
        self.assertEqual(got["self-check"], "failed")  # B and C need the receiver App
        self.assertTrue(self.origin_file(".draft/framework/tools/validate.py"))
        for relative in sync_paths():
            self.assertTrue(self.origin_file(relative), relative)
        state = yaml.safe_load(self.origin_file(".draft/bootstrap.yaml"))
        self.assertEqual(state, {"requiredCheck": "validate", "validateWorkflow": "Validate Catalog"})
        self.assertTrue(self.fake.repo["allow_auto_merge"])
        self.assertTrue(self.fake.workflow_permissions["can_approve_pull_request_reviews"])
        self.assertEqual(self.fake.variables, {"DRAFT_SYNC_AUTO_MERGE": "true"})
        self.assertEqual([r["name"] for r in self.fake.rulesets.values()], [rs.RULESET_A])
        self.assertIn(("POST", "/orgs/example-org/repos"), [(m, p) for m, p, _ in self.fake.calls])

    def test_complete_run_then_rerun_changes_nothing(self) -> None:
        bt.run(self.session())
        self.seed_receiver()
        results = bt.run(self.session())
        self.assertEqual(self.states(results)["rulesets"], "done", bt.report(results))
        self.assertEqual(self.states(results)["self-check"], "done", bt.report(results))
        b = next(r for r in self.fake.rulesets.values() if r["name"] == rs.RULESET_B)
        c = next(r for r in self.fake.rulesets.values() if r["name"] == rs.RULESET_C)
        self.assertEqual(b["bypass_actors"], [{"actor_id": 4242, "actor_type": "Integration", "bypass_mode": "pull_request"}])
        self.assertEqual(c["bypass_actors"][0]["bypass_mode"], "always")
        self.assertEqual(c["conditions"]["ref_name"]["include"], ["refs/heads/draft-sync/**"])
        head = git(["rev-parse", "main"], self.origin).stdout
        before = len(self.fake.writes())
        results = bt.run(self.session())
        self.assertTrue(all(r.state in ("done", "unchanged") for r in results), bt.report(results))
        self.assertEqual({r.step: r.state for r in results if r.step != "preflight" and r.step != "self-check"},
                         {"repository": "unchanged", "workspace": "unchanged", "settings": "unchanged", "rulesets": "unchanged"})
        self.assertEqual(len(self.fake.writes()), before, "a rerun must not write")
        self.assertEqual(git(["rev-parse", "main"], self.origin).stdout, head)

    def test_rerun_behind_rulesets_proposes_a_pull_request(self) -> None:
        bt.run(self.session())
        self.seed_receiver()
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
        self.seed_receiver()
        bt.run(self.session(approvals=2))
        b = next(r for r in self.fake.rulesets.values() if r["name"] == rs.RULESET_B)
        self.assertEqual(b["rules"][0]["parameters"]["required_approving_review_count"], 2)

    def test_org_actions_policy_stops_with_an_owner_note(self) -> None:
        self.fake = TableGitHub(org_policy_blocks=True)
        results = bt.run(self.session())
        self.assertEqual(self.states(results)["settings"], "owner", bt.report(results))
        self.assertNotIn("rulesets", self.states(results))
        self.assertEqual(bt.exit_code(results), 1)

    def test_preflight_blocks_before_any_change(self) -> None:
        self.fake = TableGitHub(role="member")
        self.fake.create_repo()
        self.fake.repo["permissions"]["admin"] = False
        results = bt.run(self.session())
        self.assertEqual([r.step for r in results], ["preflight"])
        self.assertEqual(results[0].state, "blocked")
        self.assertEqual(self.fake.writes(), [])

    def test_check_mode_writes_nothing(self) -> None:
        bt.run(self.session())
        before = len(self.fake.writes())
        head = git(["rev-parse", "main"], self.origin).stdout
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = bt.main(["--owner", "example-org", "--table", "drafting-table", "--workdir", str(self.workdir), "--check"],
                           client=self.fake, git=git)
        self.assertEqual(code, 1)  # B and C are still missing
        self.assertIn("rulesets", out.getvalue())
        self.assertEqual(len(self.fake.writes()), before)
        self.assertEqual(git(["rev-parse", "main"], self.origin).stdout, head)

    def test_dirty_clone_is_refused(self) -> None:
        bt.run(self.session())
        (self.workdir / "drafting-table" / "stray.txt").write_text("x", encoding="utf-8")
        results = bt.run(self.session())
        self.assertEqual(self.states(results)["workspace"], "failed")
        self.assertIn("uncommitted changes", results[-1].message)

    def test_personal_account_creates_under_the_user(self) -> None:
        self.fake = TableGitHub(owner="example-admin", login="example-admin")
        self.fake.route("GET", "/users/example-admin", Response(200, {"login": "example-admin", "type": "User"}))
        options = bt.Options(owner="example-admin", table="drafting-table", workdir=self.workdir, remote_url=str(self.origin))
        results = bt.run(bt.Session(options, self.fake, git=git))
        self.assertEqual(self.states(results)["repository"], "done", bt.report(results))
        self.assertIn(("POST", "/user/repos"), [(m, p) for m, p, _ in self.fake.calls])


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
