"""#195 S2.4: the receiver opens or updates a pull request from draft-sync/<product> instead of pushing to main."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "framework" / "tools"))
sys.path.insert(0, str(ROOT))

import sdp_sync  # noqa: E402

REPOSITORY = "example-org/absence-service"
PRODUCT = "example-org__absence-service"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
BRANCH = "draft-sync/" + PRODUCT
RECEIVER = ROOT / "templates" / "github" / "drafting-table-receiver.yml.tmpl"
RESULT = {"status": "accepted", "message": "stored", "repository": REPOSITORY, "product": PRODUCT, "registration": "01M7SYNC03-PR01",
          "action": "upsert", "correlationId": "77-1", "commit": COMMIT, "written": [], "removed": []}


def done(stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


OUR = "c" * 40


class FakeRunner:
    """Records every command; answers git status and gh from a script, everything else succeeds."""

    def __init__(self, status: str, open_prs: list | None = None, fail: dict | None = None,
                 remote_tip: str | None = None, pr_head: str | None = None,
                 workflow_runs: list | None = None) -> None:
        self.status, self.open_prs, self.fail, self.calls, self.bodies = status, open_prs or [], fail or {}, [], []
        self.remote_tip, self.pr_head, self.workflow_runs = remote_tip, pr_head, workflow_runs or []

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(list(args))
        key = " ".join(args[:3])
        if key in self.fail:
            return done(returncode=1, stderr=self.fail[key])
        if "--body-file" in args:
            self.bodies.append(Path(args[args.index("--body-file") + 1]).read_text(encoding="utf-8"))
        if args[:2] == ["git", "status"]:
            return done(self.status)
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return done(OUR + "\n")
        if args[:2] == ["git", "ls-remote"]:
            return done(f"{OUR if self.remote_tip is None else self.remote_tip}\t{args[-1]}\n")
        if args[:3] == ["gh", "pr", "view"]:
            return done((OUR if self.pr_head is None else self.pr_head) + "\n")
        if args[:3] == ["gh", "pr", "list"]:
            return done(json.dumps(self.open_prs))
        if args[:3] == ["gh", "pr", "create"]:
            return done("https://github.com/example-org/drafting-table/pull/42\n")
        if args[:3] == ["gh", "run", "list"]:
            return done(json.dumps(self.workflow_runs))
        return done()

    def commands(self, prefix: str) -> list[list[str]]:
        return [c for c in self.calls if " ".join(c).startswith(prefix)]


def status(*entries: str) -> str:
    return "".join(e + "\0" for e in entries)


CACHE_ONLY = status(f"?? .draft/external_sdps/{PRODUCT}/sdp.yaml", f" M .draft/external_sdps/{PRODUCT}/catalog/w.yaml",
                    " M docs/assets/draft-indexes.json", " M .draft/AI_INDEX.md", "?? .draft/framework/tools/__pycache__/x.cpython-311.pyc")


class PublishTests(unittest.TestCase):
    def test_a_first_sync_commits_to_the_product_branch_and_opens_a_pull_request(self) -> None:
        run = FakeRunner(CACHE_ONLY)
        outcome = sdp_sync.publish(RESULT, "main", run)
        self.assertEqual((outcome["status"], outcome["branch"], outcome["pullRequestAction"]), ("published", BRANCH, "opened"))
        self.assertEqual(outcome["pullRequest"], {"number": 42, "url": "https://github.com/example-org/drafting-table/pull/42"})
        self.assertEqual(run.commands("git checkout"), [["git", "checkout", "-B", BRANCH]])
        (add,) = run.commands("git add")
        self.assertEqual(add[:4], ["git", "add", "-A", "--"])
        self.assertNotIn(".draft/framework/tools/__pycache__/x.cpython-311.pyc", add, "bytecode is never committed")
        self.assertEqual(run.commands("git push"), [["git", "push", "--force", "origin", f"HEAD:refs/heads/{BRANCH}"]])
        self.assertEqual(run.commands("gh pr close"), [])
        self.assertEqual(run.commands("gh run cancel"), [])
        self.assertEqual(run.commands("git rev-parse"), [["git", "rev-parse", "HEAD"]])
        self.assertTrue(run.commands("git ls-remote"))
        self.assertEqual(run.commands("gh pr view")[0][:4], ["gh", "pr", "view", "42"])
        (create,) = run.commands("gh pr create")
        self.assertEqual(create[3:7], ["--base", "main", "--head", BRANCH])
        self.assertIn(f"DRAFT sync: {REPOSITORY} at {COMMIT[:12]}", create)
        self.assertIn("77-1", run.bodies[0])
        self.assertIn(f"`.draft/external_sdps/{PRODUCT}/sdp.yaml`", run.bodies[0])

    def test_nothing_is_ever_pushed_to_the_default_branch(self) -> None:
        run = FakeRunner(CACHE_ONLY)
        sdp_sync.publish(RESULT, "main", run, auto_merge=True)
        for push in run.commands("git push"):
            self.assertEqual(push[-1], f"HEAD:refs/heads/{BRANCH}")
        self.assertFalse([c for c in run.calls if "main" in c and c[:2] == ["git", "push"]])

    def test_a_later_sync_updates_the_open_pull_request(self) -> None:
        run = FakeRunner(CACHE_ONLY, open_prs=[{"number": 7, "url": "https://github.com/example-org/drafting-table/pull/7"}])
        outcome = sdp_sync.publish(RESULT, "main", run)
        self.assertEqual((outcome["pullRequestAction"], outcome["pullRequest"]["number"]), ("updated", 7))
        self.assertEqual(run.commands("gh pr create"), [])
        (edit,) = run.commands("gh pr edit")
        self.assertEqual(edit[:4], ["gh", "pr", "edit", "7"])
        (listing,) = run.commands("gh pr list")
        self.assertEqual(listing[3:9], ["--head", BRANCH, "--base", "main", "--state", "open"])

    def test_a_tip_replaced_before_the_pull_request_is_opened_is_restored_and_rejected(self) -> None:
        attacker = "d" * 40
        other = "e" * 40
        runs = [{"databaseId": 99, "status": "in_progress", "workflowName": "Validate Catalog", "headSha": attacker},
                {"databaseId": 100, "status": "completed", "workflowName": "Validate Catalog", "headSha": attacker},
                {"databaseId": 101, "status": "queued", "workflowName": "Other", "headSha": attacker}]
        cases = (
            {"remote_tip": attacker},
            {"pr_head": attacker},
            {"remote_tip": attacker, "pr_head": attacker},
            {"remote_tip": attacker, "pr_head": other},
        )
        for kwargs in cases:
            with self.subTest(kwargs):
                run = FakeRunner(CACHE_ONLY, workflow_runs=runs, **kwargs)
                with self.assertRaises(sdp_sync.SyncError) as caught:
                    sdp_sync.publish(RESULT, "main", run)
                message = str(caught.exception)
                self.assertIn("moved during publish", message)
                self.assertIn(OUR, message)
                self.assertIn(attacker, message)
                self.assertIn("closed pull request 42", message)
                self.assertIn("cancelled Validate Catalog run 99", message)
                self.assertNotIn("run 100", message)
                self.assertNotIn("run 101", message)
                pushes = run.commands("git push")
                self.assertEqual(len(pushes), 2, "the receiver's commit is force-pushed again after the mismatch")
                self.assertTrue(all(push[-1] == f"HEAD:refs/heads/{BRANCH}" for push in pushes))
                close_at = next(i for i, call in enumerate(run.calls) if call[:3] == ["gh", "pr", "close"])
                second_push = next(i for i, call in enumerate(run.calls) if call[:2] == ["git", "push"] and i > close_at)
                self.assertLess(close_at, second_push)
                comment = next(call for call in run.calls if call[:3] == ["gh", "pr", "comment"])
                self.assertIn(attacker, comment[comment.index("--body") + 1])
                self.assertIn("Ruleset C", comment[comment.index("--body") + 1])
                listed = [call for call in run.calls if call[:3] == ["gh", "run", "list"]]
                self.assertTrue(listed)
                self.assertIn("Validate Catalog", listed[0])
                self.assertEqual(run.commands("gh run cancel"), [["gh", "run", "cancel", "99"]])
                self.assertEqual(run.commands("gh pr close"), [["gh", "pr", "close", "42"]])

    def test_a_refused_cancel_still_closes_the_pull_request_and_restores_the_commit(self) -> None:
        attacker = "d" * 40
        run = FakeRunner(CACHE_ONLY, remote_tip=attacker, fail={"gh run list": "HTTP 403"})
        with self.assertRaises(sdp_sync.SyncError) as caught:
            sdp_sync.publish(RESULT, "main", run)
        self.assertIn("closed pull request 42", str(caught.exception))
        self.assertIn("could not list Validate Catalog runs", str(caught.exception))
        self.assertEqual(len(run.commands("git push")), 2)
        self.assertEqual(run.commands("gh run cancel"), [])

    def test_a_failed_close_is_reported_and_the_receiver_commit_is_still_restored(self) -> None:
        attacker = "d" * 40
        run = FakeRunner(CACHE_ONLY, pr_head=attacker, fail={"gh pr close": "HTTP 403"})
        with self.assertRaises(sdp_sync.SyncError) as caught:
            sdp_sync.publish(RESULT, "main", run)
        self.assertIn("stayed open", str(caught.exception))
        self.assertIn("the close failed", str(caught.exception))
        self.assertEqual(len(run.commands("git push")), 2)

    def test_a_failed_comment_does_not_say_the_pull_request_stayed_open(self) -> None:
        attacker = "d" * 40
        run = FakeRunner(CACHE_ONLY, pr_head=attacker, fail={"gh pr comment": "HTTP 403"})
        with self.assertRaises(sdp_sync.SyncError) as caught:
            sdp_sync.publish(RESULT, "main", run)
        message = str(caught.exception)
        self.assertIn("closed pull request 42", message)
        self.assertIn("the comment failed", message)
        self.assertNotIn("stayed open", message)
        self.assertEqual(run.commands("gh pr close"), [["gh", "pr", "close", "42"]])
        self.assertEqual(len(run.commands("git push")), 2)

    def test_cancel_includes_action_required_runs_of_the_named_workflow(self) -> None:
        sha = "ab" * 20
        runs = [
            {"databaseId": 7, "status": "action_required", "workflowName": "Check Catalog", "headSha": sha},
            {"databaseId": 8, "status": "completed", "workflowName": "Check Catalog", "headSha": sha},
        ]

        class Runner:
            def __init__(self) -> None:
                self.calls: list[list[str]] = []

            def __call__(self, args: list[str]) -> subprocess.CompletedProcess:
                self.calls.append(list(args))
                if args[:3] == ["gh", "run", "list"]:
                    return done(json.dumps(runs))
                return done()

        runner = Runner()
        note = sdp_sync._cancel_validate_runs(runner, [sha], "Check Catalog")
        self.assertIn("cancelled Check Catalog run 7", note)
        self.assertNotIn("run 8", note)
        self.assertIn("Check Catalog", runner.calls[0])
        self.assertEqual(runner.calls[1], ["gh", "run", "cancel", "7"])

    def test_cancel_includes_completed_runs_concluded_action_required(self) -> None:
        sha = "ab" * 20
        runs = [
            {"databaseId": 7, "status": "completed", "conclusion": "action_required", "workflowName": "Validate Catalog", "headSha": sha},
            {"databaseId": 8, "status": "completed", "conclusion": "success", "workflowName": "Validate Catalog", "headSha": sha},
        ]
        calls: list[list[str]] = []

        def runner(args: list[str]) -> subprocess.CompletedProcess:
            calls.append(list(args))
            return done(json.dumps(runs)) if args[:3] == ["gh", "run", "list"] else done()

        note = sdp_sync._cancel_validate_runs(runner, [sha])
        self.assertIn("cancelled Validate Catalog run 7", note)
        self.assertNotIn("run 8", note)
        self.assertIn("conclusion", calls[0][calls[0].index("--json") + 1])

    def test_an_invalid_workflow_name_still_closes_the_pull_request_and_restores_the_commit(self) -> None:
        sha = "ab" * 20
        pushes: list[list[str]] = []

        def runner(args: list[str]) -> subprocess.CompletedProcess:
            if args[:2] == ["git", "ls-remote"]:
                return done(f"{'cd' * 20}\trefs/heads/b\n")
            if args[:3] == ["gh", "pr", "view"]:
                return done(sha + "\n")
            if args[:2] == ["git", "push"]:
                pushes.append(args)
            return done()

        with self.assertRaisesRegex(sdp_sync.SyncError, "moved during publish") as ctx:
            sdp_sync._require_published_head(runner, "b", 5, sha, "bad\nname")
        self.assertIn("did not cancel", str(ctx.exception))
        self.assertEqual(len(pushes), 1)

    def test_the_validation_workflow_name_comes_from_the_argument_or_the_environment(self) -> None:
        with unittest.mock.patch.dict(os.environ, {"DRAFT_VALIDATE_WORKFLOW": ""}):
            self.assertEqual(sdp_sync._validation_workflow_name(None), "Validate Catalog")
        self.assertEqual(sdp_sync._validation_workflow_name("Check Catalog"), "Check Catalog")
        with unittest.mock.patch.dict(os.environ, {"DRAFT_VALIDATE_WORKFLOW": "Nightly Validate"}):
            self.assertEqual(sdp_sync._validation_workflow_name(None), "Nightly Validate")
            self.assertEqual(sdp_sync._validation_workflow_name("Check Catalog"), "Check Catalog")
        with self.assertRaises(sdp_sync.SyncError):
            sdp_sync._validation_workflow_name("bad\nname")

    def test_no_changes_publishes_nothing(self) -> None:
        run = FakeRunner(status("?? .draft/framework/tools/__pycache__/sdp_sync.cpython-311.pyc"))
        outcome = sdp_sync.publish(RESULT, "main", run)
        self.assertEqual(outcome["status"], "unchanged")
        self.assertEqual([c[:2] for c in run.calls], [["git", "status"]])


class AutoMergeTests(unittest.TestCase):
    def test_auto_merge_is_requested_only_when_asked_and_confined(self) -> None:
        run = FakeRunner(CACHE_ONLY)
        outcome = sdp_sync.publish(RESULT, "main", run, auto_merge=True)
        self.assertEqual((outcome["confined"], outcome["autoMerge"]), (True, "enabled"))
        self.assertEqual(run.commands("gh pr merge"), [["gh", "pr", "merge", "42", "--auto", "--squash"]])

    def test_auto_merge_is_off_by_default(self) -> None:
        run = FakeRunner(CACHE_ONLY)
        self.assertEqual(sdp_sync.publish(RESULT, "main", run)["autoMerge"], "off")
        self.assertEqual(run.commands("gh pr merge"), [])

    def test_a_change_outside_the_product_cache_is_never_auto_merged(self) -> None:
        for extra in (" M catalog/engineering/systems/x.yaml", "?? .draft/external_sdps/example-org__payroll-service/sdp.yaml",
                      " M .draft/workspace.yaml", " M .github/workflows/x.yml"):
            with self.subTest(extra):
                run = FakeRunner(CACHE_ONLY + status(extra))
                outcome = sdp_sync.publish(RESULT, "main", run, auto_merge=True)
                self.assertFalse(outcome["confined"])
                self.assertIn("outside the product's cache folder", outcome["autoMerge"])
                self.assertEqual(run.commands("gh pr merge"), [])
                self.assertIn("Confined to the product's cache folder: no", run.bodies[0])

    def test_an_update_that_leaves_the_cache_turns_earlier_auto_merge_off(self) -> None:
        run = FakeRunner(CACHE_ONLY + status(" M catalog/x.yaml"), open_prs=[{"number": 7, "url": "https://github.com/o/r/pull/7"}])
        sdp_sync.publish(RESULT, "main", run, auto_merge=True)
        self.assertEqual(run.commands("gh pr merge"), [["gh", "pr", "merge", "7", "--disable-auto"]])

    def test_only_regenerated_indexes_do_not_count_as_confined(self) -> None:
        self.assertFalse(sdp_sync.is_confined(["docs/assets/draft-indexes.json"], PRODUCT, REPOSITORY))
        self.assertTrue(sdp_sync.is_confined([".draft/external_sdps/example-org_absence-service.yaml"], PRODUCT, REPOSITORY))
        self.assertFalse(sdp_sync.is_confined([f".draft/external_sdps/{PRODUCT}-evil/x.yaml"], PRODUCT, REPOSITORY))

    def test_a_failed_auto_merge_request_leaves_the_pull_request_open(self) -> None:
        run = FakeRunner(CACHE_ONLY, fail={"gh pr merge": "auto-merge is not allowed for this repository"})
        outcome = sdp_sync.publish(RESULT, "main", run, auto_merge=True)
        self.assertEqual((outcome["status"], outcome["autoMerge"]), ("published", "failed"))


class SafetyTests(unittest.TestCase):
    def test_only_accepted_valid_results_are_published(self) -> None:
        cases = [({**RESULT, "status": "rejected"}, "only an accepted sync"),
                 ({**RESULT, "product": "../../etc"}, "invalid product"),
                 ({**RESULT, "product": "example-org__payroll-service"}, "invalid product"),
                 ({**RESULT, "repository": "a/b; rm -rf /"}, "not a GitHub repository name"),
                 ({**RESULT, "commit": "$(id)"}, "not a git commit SHA")]
        for result, expected in cases:
            with self.subTest(expected):
                run = FakeRunner(CACHE_ONLY)
                with self.assertRaisesRegex(sdp_sync.SyncError, expected):
                    sdp_sync.publish(result, "main", run)
                self.assertEqual(run.calls, [])

    def test_the_base_branch_cannot_be_an_option_or_a_bad_ref(self) -> None:
        for base in ("--force", "-x", "a..b", "main/", "x.lock", "", "a b"):
            with self.subTest(base):
                with self.assertRaisesRegex(sdp_sync.SyncError, "not a branch name"):
                    sdp_sync.publish(RESULT, base, FakeRunner(CACHE_ONLY))

    def test_a_failing_git_or_gh_step_stops_with_its_reason(self) -> None:
        for key, expected in (("git push --force", "git push failed"), ("gh pr create", "gh pr create failed")):
            with self.subTest(key):
                run = FakeRunner(CACHE_ONLY, fail={key: "remote: denied"})
                with self.assertRaisesRegex(sdp_sync.SyncError, f"{expected} \\(exit 1\\): remote: denied"):
                    sdp_sync.publish(RESULT, "main", run)

    def test_renames_report_both_paths(self) -> None:
        run = FakeRunner(status(f"R  .draft/external_sdps/{PRODUCT}/new.yaml", f".draft/external_sdps/{PRODUCT}/old.yaml"))
        self.assertEqual(sdp_sync.changed_paths(run), [f".draft/external_sdps/{PRODUCT}/new.yaml", f".draft/external_sdps/{PRODUCT}/old.yaml"])

    def test_derived_paths_match_where_the_generators_write_in_a_workspace(self) -> None:
        # Run from <workspace>/.draft/framework/tools: generate_browser's WORKSPACE_ROOT is <workspace> (indexes go to
        # <workspace>/docs/assets/) and generate_ai_index writes to FRAMEWORK_ROOT.parent, i.e. <workspace>/.draft/.
        browser = (ROOT / "framework" / "tools" / "generate_browser.py").read_text(encoding="utf-8")
        ai_index = (ROOT / "framework" / "tools" / "generate_ai_index.py").read_text(encoding="utf-8")
        indexes = (ROOT / "framework" / "tools" / "generate_indexes.py").read_text(encoding="utf-8")
        self.assertIn('WORKSPACE_ROOT = REPO_ROOT.parent if REPO_ROOT.name == ".draft" else REPO_ROOT', browser)
        self.assertIn('OUTPUT_PATH = WORKSPACE_ROOT / "docs" / "index.html"', browser)
        self.assertIn('return OUTPUT_PATH.parent / "assets" / INDEX_OUTPUT_NAME', indexes)
        self.assertIn('OUTPUT_PATH = REPO_ROOT / "AI_INDEX.md"', ai_index)
        self.assertEqual(sdp_sync.DERIVED_PATHS, ("docs/assets/draft-indexes.json", ".draft/AI_INDEX.md"))


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class RealGitTests(unittest.TestCase):
    """The template's publish script against a real git repository and a fake gh on PATH."""

    def git(self, *args: str, cwd: Path) -> str:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.origin, self.ws = self.tmp / "origin.git", self.tmp / "central"
        self.git("init", "--bare", "-q", "-b", "main", str(self.origin), cwd=self.tmp)
        self.ws.mkdir()
        self.git("init", "-q", "-b", "main", cwd=self.ws)
        for key, value in (("user.name", "t"), ("user.email", "t@example.com"), ("commit.gpgsign", "false")):
            self.git("config", key, value, cwd=self.ws)
        (self.ws / "catalog").mkdir()
        (self.ws / "catalog" / "keep.yaml").write_text("type: x\n", encoding="utf-8")
        (self.ws / ".draft").mkdir()
        (self.ws / ".draft" / "framework").symlink_to(ROOT / "framework")
        (self.ws / ".gitignore").write_text(".draft/framework\n", encoding="utf-8")
        self.git("add", "-A", cwd=self.ws)
        self.git("commit", "-q", "-m", "init", cwd=self.ws)
        self.git("remote", "add", "origin", str(self.origin), cwd=self.ws)
        self.git("push", "-q", "origin", "main", cwd=self.ws)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        self.gh_log = self.tmp / "gh.log"
        (bin_dir / "gh").write_text(
            "#!/usr/bin/env bash\n"
            f'printf "%s\\n" "$*" >> "{self.gh_log}"\n'
            'case "$1 $2" in\n'
            '  "pr list") echo "[]" ;;\n'
            '  "pr create") echo "https://github.com/example-org/drafting-table/pull/5" ;;\n'
            '  "pr view") git rev-parse HEAD ;;\n'
            "esac\n", encoding="utf-8")
        (bin_dir / "gh").chmod(0o755)
        self.env = {**os.environ, "PATH": f"{bin_dir}:{Path(sys.executable).parent}:{os.environ.get('PATH', '')}",
                    "RUNNER_TEMP": str(self.tmp), "BASE_BRANCH": "main", "AUTO_MERGE": "TRUE", "GH_TOKEN": "x"}
        (self.tmp / "sdp-sync-result.json").write_text(json.dumps(RESULT), encoding="utf-8")

    def publish_script(self) -> str:
        workflow = yaml.safe_load(RECEIVER.read_text(encoding="utf-8"))
        (step,) = [s for s in workflow["jobs"]["sync_sdp"]["steps"] if s.get("name") == "Publish Sync Pull Request"]
        return step["run"]

    def test_the_template_script_pushes_the_product_branch_and_leaves_main_alone(self) -> None:
        cache = self.ws / ".draft" / "external_sdps" / PRODUCT
        cache.mkdir(parents=True)
        (cache / "sdp.yaml").write_text("type: software_deployment_pattern\n", encoding="utf-8")
        proc = subprocess.run(["bash", "-e", "-c", self.publish_script()], cwd=self.ws, env=self.env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("opened https://github.com/example-org/drafting-table/pull/5 (auto-merge enabled)", proc.stdout)
        heads = self.git("for-each-ref", "--format=%(refname)", "refs/heads", cwd=self.origin).split()
        self.assertEqual(sorted(heads), ["refs/heads/draft-sync/" + PRODUCT, "refs/heads/main"])
        self.assertEqual(self.git("log", "--format=%s", "main", cwd=self.origin).split("\n")[0], "init")
        files = self.git("show", "--name-only", "--format=", f"refs/heads/{BRANCH}", cwd=self.origin).split()
        self.assertEqual(files, [f".draft/external_sdps/{PRODUCT}/sdp.yaml"])
        self.assertIn(f"DRAFT sync: {REPOSITORY} at {COMMIT[:12]}", self.git("log", "-1", "--format=%s", f"refs/heads/{BRANCH}", cwd=self.origin))
        gh_calls = self.gh_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual([c.split()[:3] for c in gh_calls], [["pr", "list", "--head"], ["pr", "create", "--base"], ["pr", "view", "5"], ["pr", "merge", "5"]])
        result = json.loads((self.tmp / "sdp-sync-result.json").read_text())
        self.assertEqual((result["status"], result["publish"]["status"], result["publish"]["pullRequest"]["number"]), ("accepted", "published", 5))

    def test_a_resync_force_updates_the_branch_with_a_fresh_snapshot(self) -> None:
        cache = self.ws / ".draft" / "external_sdps" / PRODUCT
        cache.mkdir(parents=True)
        (cache / "sdp.yaml").write_text("type: software_deployment_pattern\nname: one\n", encoding="utf-8")
        script = self.publish_script()
        self.assertEqual(subprocess.run(["bash", "-e", "-c", script], cwd=self.ws, env=self.env, capture_output=True).returncode, 0)
        self.git("checkout", "-q", "main", cwd=self.ws)  # the next workflow run starts from a fresh default-branch checkout
        cache.mkdir(parents=True, exist_ok=True)
        (cache / "sdp.yaml").write_text("type: software_deployment_pattern\nname: two\n", encoding="utf-8")
        self.assertEqual(subprocess.run(["bash", "-e", "-c", script], cwd=self.ws, env=self.env, capture_output=True).returncode, 0)
        log = self.git("log", "--format=%s", f"refs/heads/{BRANCH}", cwd=self.origin).strip().splitlines()
        self.assertEqual(len(log), 2, "one sync commit on top of main, not a growing history")
        self.assertIn("name: two", self.git("show", f"refs/heads/{BRANCH}:.draft/external_sdps/{PRODUCT}/sdp.yaml", cwd=self.origin))

    def test_a_rejected_result_fails_the_step_without_touching_git(self) -> None:
        (self.tmp / "sdp-sync-result.json").write_text(json.dumps({**RESULT, "status": "rejected"}), encoding="utf-8")
        proc = subprocess.run(["bash", "-e", "-c", self.publish_script()], cwd=self.ws, env=self.env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("only an accepted sync can be published", proc.stderr)
        self.assertEqual(self.git("branch", "--show-current", cwd=self.ws).strip(), "main")
        self.assertFalse(self.gh_log.exists())


SHA = "a" * 40
HEAD = "draft-sync/" + PRODUCT
CENTRAL = "example-org/drafting-table"


APP = "draft-receiver"
BOT = "draft-receiver[bot]"


def pull(number: int, sha: str = SHA, head: str = HEAD, repo: str = CENTRAL, base: str = "main", state: str = "open",
         author: str = BOT) -> dict:
    return {"number": number, "state": state, "html_url": f"https://github.com/{CENTRAL}/pull/{number}",
            "user": {"login": author}, "head": {"ref": head, "sha": sha, "repo": {"full_name": repo}}, "base": {"ref": base}}


class ScriptedRunner:
    def __init__(self, replies: list[tuple[str, str, int, str]]) -> None:
        self.replies, self.calls = replies, []

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(list(args))
        text = " ".join(args)
        matches = [item for item in self.replies if text.startswith(item[0])]
        if not matches:
            return done()
        _, stdout, code, stderr = max(matches, key=lambda item: len(item[0]))
        return done(stdout, code, stderr)


def confined_replies(pulls: list | None = None, diff: str = f"M\t.draft/external_sdps/{PRODUCT}/sdp.yaml\n",
                     sha: str = SHA, merge_code: int = 0, merge_stderr: str = "",
                     behind: int = 0, update_code: int = 0, update_stderr: str = "") -> list[tuple[str, str, int, str]]:
    return [
        ("git fetch", "", 0, ""),
        ("git rev-parse", sha + "\n", 0, ""),
        ("git diff", diff, 0, ""),
        (f"gh api -i repos/{CENTRAL}/commits/", json.dumps(pulls if pulls is not None else [pull(9)]), 0, ""),
        (f"gh api -i repos/{CENTRAL}/compare/", json.dumps({"behind_by": behind, "status": "behind" if behind else "ahead"}), 0, ""),
        (f"gh api -i --method PUT repos/{CENTRAL}/pulls/9/update-branch", "", update_code, update_stderr),
        (f"gh api -i --method PUT repos/{CENTRAL}/pulls/9/merge", "{\"merged\":true}\n", merge_code, merge_stderr),
    ]


def company_workspace(path: Path) -> Path:
    tools = path / ".draft" / "framework" / "tools"
    tools.mkdir(parents=True)
    (tools / "generate_indexes.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    (tools / "generate_ai_index.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    return path


class RememberingRunner:
    """Scripted git and API replies, plus one stored pull-request comment."""

    def __init__(self, replies: list[tuple[str, str, int, str]]) -> None:
        self.inner = ScriptedRunner(replies)
        self.calls: list[list[str]] = []
        self.bodies: list[str] = []
        self.foreign: list[tuple[str, str]] = []  # (author, body) comments by other accounts

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(list(args))
        if args[:3] == ["gh", "pr", "comment"] and "--repo" in args:
            self.bodies.append(args[args.index("--body") + 1])
            return done()
        if args[:2] == ["gh", "api"] and any(str(arg).endswith("/comments") for arg in args):
            lines = [json.dumps([author, body]) for author, body in self.foreign]
            lines += [json.dumps([BOT, body]) for body in self.bodies]
            return done("\n".join(lines))
        return self.inner(args)


def merge(run: ScriptedRunner, **kwargs: object) -> dict:
    values = {"auto_merge": True, "pusher": BOT, "app_slug": APP, "workspace": ROOT}
    values.update(kwargs)
    return sdp_sync.merge_sync_pull_request(CENTRAL, "main", SHA, HEAD, run, **values)  # type: ignore[arg-type]


class MergeTests(unittest.TestCase):
    def test_a_confined_same_repository_pull_request_is_squash_merged_at_that_sha(self) -> None:
        run = ScriptedRunner(confined_replies())
        outcome = merge(run)
        self.assertEqual(outcome["status"], "merged")
        self.assertEqual(outcome["pullRequest"]["number"], 9)
        self.assertIn(["gh", "api", "-i", "--method", "PUT", f"repos/{CENTRAL}/pulls/9/merge", "-f", "merge_method=squash", "-f", f"sha={SHA}"], run.calls)
        fetch = run.calls[0]
        self.assertEqual(fetch[:4], ["git", "fetch", "--no-tags", "origin"])
        self.assertIn(f"+refs/heads/{HEAD}:refs/remotes/origin/{HEAD}", fetch)

    def test_auto_merge_off_does_not_touch_git_or_the_api(self) -> None:
        run = ScriptedRunner([])
        outcome = merge(run, auto_merge=False)
        self.assertEqual(outcome["status"], "skipped")
        self.assertEqual(run.calls, [])

    def test_a_change_outside_the_cache_is_left_open(self) -> None:
        diff = f"M\t.draft/external_sdps/{PRODUCT}/sdp.yaml\nM\tcatalog/x.yaml\n"
        run = ScriptedRunner(confined_replies(diff=diff))
        outcome = merge(run)
        self.assertEqual(outcome["status"], "left-open")
        self.assertFalse([c for c in run.calls if "merge" in c and "--method" in c])

    def test_a_rename_out_of_the_cache_is_left_open(self) -> None:
        diff = f"R100\t.draft/external_sdps/{PRODUCT}/sdp.yaml\tcatalog/stolen.yaml\n"
        self.assertEqual(sdp_sync.paths_from_name_status(diff),
                         [f".draft/external_sdps/{PRODUCT}/sdp.yaml", "catalog/stolen.yaml"])
        run = ScriptedRunner(confined_replies(diff=diff))
        self.assertEqual(merge(run)["status"], "left-open")

    def test_a_fork_and_a_moved_head_are_not_merged(self) -> None:
        fork = ScriptedRunner(confined_replies(pulls=[pull(9, repo="attacker/drafting-table")]))
        self.assertEqual(merge(fork)["status"], "skipped")
        moved = ScriptedRunner(confined_replies(sha="b" * 40))
        self.assertEqual(merge(moved)["status"], "skipped")
        self.assertFalse([c for c in moved.calls if c[0] == "gh"])

    def test_only_a_409_head_move_is_skipped(self) -> None:
        raced = ScriptedRunner(confined_replies(merge_code=1, merge_stderr="HTTP/2.0 409 Conflict\nHead branch was modified. Review and try the merge again."))
        self.assertEqual(merge(raced)["status"], "skipped")
        sha_mismatch = ScriptedRunner(confined_replies(merge_code=1, merge_stderr="HTTP/2.0 409 Conflict\nSHA of the pull request's head must match"))
        self.assertEqual(merge(sha_mismatch)["status"], "skipped")
        ruleset = ScriptedRunner(confined_replies(merge_code=1, merge_stderr="HTTP/2.0 409 Conflict\nCommit message must match a given regex pattern."))
        with self.assertRaisesRegex(sdp_sync.SyncError, "must match"):
            merge(ruleset)
        blocked = ScriptedRunner(confined_replies(merge_code=1, merge_stderr="HTTP/2.0 405 Method Not Allowed\nAt least 1 approving review is required"))
        with self.assertRaisesRegex(sdp_sync.SyncError, "approving review"):
            merge(blocked)
        self.assertFalse(sdp_sync._head_moved(405, "SHA of the pull request's head must match"))
        self.assertTrue(sdp_sync._head_moved(409, "Head branch was modified"))
        self.assertFalse(sdp_sync._head_moved(422, "Validation Failed"))

    def test_update_branch_422_for_a_moved_head_is_skipped(self) -> None:
        self.assertTrue(sdp_sync._head_moved(422, "expected_head_sha did not match the current head"))
        moved = ScriptedRunner(confined_replies(
            behind=2, update_code=1,
            update_stderr="HTTP/2.0 422 Unprocessable Entity\nexpected_head_sha did not match the current head"))
        self.assertEqual(merge(moved)["status"], "skipped")
        other = ScriptedRunner(confined_replies(behind=2, update_code=1, update_stderr="HTTP/2.0 422 Unprocessable Entity\nValidation Failed"))
        with self.assertRaisesRegex(sdp_sync.SyncError, "Validation Failed"):
            merge(other)

    def test_a_bad_sha_or_two_pull_requests_are_refused(self) -> None:
        with self.assertRaisesRegex(sdp_sync.SyncError, "not a full git commit SHA"):
            sdp_sync.merge_sync_pull_request(CENTRAL, "main", "abc", HEAD, ScriptedRunner([]), auto_merge=True, pusher=BOT, app_slug=APP)
        both = ScriptedRunner(confined_replies(pulls=[pull(9), pull(10)]))
        with self.assertRaisesRegex(sdp_sync.SyncError, "more than one"):
            merge(both)

    def test_the_pusher_must_be_the_receiver_app(self) -> None:
        quiet = ScriptedRunner([])
        with self.assertRaisesRegex(sdp_sync.SyncError, "not draft-receiver\\[bot\\]"):
            merge(quiet, pusher="dispatch-app[bot]")
        self.assertEqual(quiet.calls, [])

    def test_a_pull_request_opened_by_someone_else_is_skipped(self) -> None:
        for author in ("octocat", "github-actions[bot]"):
            with self.subTest(author=author):
                stranger = ScriptedRunner(confined_replies(pulls=[pull(9, author=author)]))
                outcome = merge(stranger)
                self.assertEqual(outcome["status"], "skipped")
                self.assertIn(f"opened by {author}", outcome["message"])
                self.assertIn("close it once", outcome["message"])
                self.assertIn("commented that this head was not auto-merged", outcome["message"])
                comment = next(call for call in stranger.calls if call[:3] == ["gh", "pr", "comment"])
                body = comment[comment.index("--body") + 1]
                self.assertIn("was not auto-merged", body)
                self.assertIn("must not be merged by hand without a new sync", body)
                self.assertIn(sdp_sync._NOT_MERGED_MARKER, body)
                self.assertFalse([c for c in stranger.calls if "--method" in c])
                self.assertFalse(any(call[:2] == ["git", "rev-parse"] and call[-1].endswith("^@") for call in stranger.calls))

    def test_a_pull_request_behind_its_base_is_updated_instead_of_merged(self) -> None:
        run = ScriptedRunner(confined_replies(behind=3))
        outcome = merge(run)
        self.assertEqual(outcome["status"], "updated")
        self.assertIn(["gh", "api", "-i", "--method", "PUT", f"repos/{CENTRAL}/pulls/9/update-branch",
                       "-f", f"expected_head_sha={SHA}", "-f", "update_method=merge"], run.calls)
        self.assertFalse([c for c in run.calls if c[-4:] == ["-f", "merge_method=squash", "-f", f"sha={SHA}"]])

    def test_the_legacy_flat_file_may_only_be_deleted_on_the_merge_path(self) -> None:
        legacy = f".draft/external_sdps/{REPOSITORY.replace('/', '_')}.yaml"
        cache = f".draft/external_sdps/{PRODUCT}/sdp.yaml"
        self.assertEqual(f".draft/external_sdps/{'foo/bar_baz'.replace('/', '_')}.yaml",
                         f".draft/external_sdps/{'foo_bar/baz'.replace('/', '_')}.yaml")
        self.assertTrue(sdp_sync.is_confined([legacy], PRODUCT, REPOSITORY), "publish still treats the legacy file as confined")
        self.assertTrue(sdp_sync.merge_confined([("M", cache), ("D", legacy)], PRODUCT, REPOSITORY))
        self.assertFalse(sdp_sync.merge_confined([("M", cache), ("A", legacy)], PRODUCT, REPOSITORY))
        self.assertFalse(sdp_sync.merge_confined([("M", cache), ("M", legacy)], PRODUCT, REPOSITORY))
        deleted = ScriptedRunner(confined_replies(diff=f"M\t{cache}\nD\t{legacy}\n"))
        self.assertEqual(merge(deleted)["status"], "merged")
        added = ScriptedRunner(confined_replies(diff=f"M\t{cache}\nA\t{legacy}\n"))
        self.assertEqual(merge(added)["status"], "left-open")

    def _company(self) -> Path:
        path = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(path, ignore_errors=True))
        return company_workspace(path)

    def test_an_updated_head_with_blended_indexes_is_not_merged(self) -> None:
        replies = confined_replies() + [
            (f"git rev-parse {SHA}^@", f"{'b' * 40}\n{'c' * 40}\n", 0, ""),
            ("git -C", " M docs/assets/draft-indexes.json\n", 0, ""),
        ]
        run = RememberingRunner(replies)
        outcome = merge(run, workspace=self._company())
        again = merge(run, workspace=self._company())
        self.assertEqual(outcome["status"], "skipped")
        self.assertEqual(again["status"], "skipped")
        self.assertIn("not what the trusted generators write", outcome["message"])
        self.assertIn("docs/assets/draft-indexes.json", outcome["message"])
        self.assertIn(".draft/AI_INDEX.md", outcome["message"])
        self.assertIn("commented that this head was not auto-merged", outcome["message"])
        self.assertIn("already notes", again["message"])
        self.assertEqual(len(run.bodies), 1)
        self.assertIn("must not be merged by hand without a new sync", run.bodies[0])
        self.assertFalse(any("merge_method=squash" in " ".join(call) for call in run.calls))
        self.assertTrue(any("generate_indexes.py" in " ".join(call) for call in run.calls))

    def test_a_preseeded_marker_from_another_account_does_not_suppress_the_warning(self) -> None:
        replies = confined_replies() + [
            (f"git rev-parse {SHA}^@", f"{'b' * 40}\n{'c' * 40}\n", 0, ""),
            ("git -C", " M docs/assets/draft-indexes.json\n", 0, ""),
        ]
        run = RememberingRunner(replies)
        run.foreign.append(("octocat", f"{sdp_sync._NOT_MERGED_MARKER}<!-- head:{SHA} -->"))
        outcome = merge(run, workspace=self._company())
        self.assertIn("commented that this head was not auto-merged", outcome["message"])
        self.assertEqual(len(run.bodies), 1)

    def test_a_new_head_is_warned_about_again(self) -> None:
        run = RememberingRunner([])
        run.bodies.append(sdp_sync._NOT_MERGED_MARKER + f"<!-- head:{'d' * 40} -->\nold")
        self.assertIn("commented", sdp_sync._note_not_auto_merged(run, CENTRAL, 9, APP, SHA))
        self.assertIn("already notes", sdp_sync._note_not_auto_merged(run, CENTRAL, 9, APP, SHA))

    def test_an_updated_head_whose_indexes_match_is_merged(self) -> None:
        run = ScriptedRunner(confined_replies() + [
            (f"git rev-parse {SHA}^@", f"{'b' * 40}\n{'c' * 40}\n", 0, ""),
        ])
        self.assertEqual(merge(run, workspace=self._company())["status"], "merged")
        self.assertTrue(any(call[:3] == ["git", "worktree", "add"] for call in run.calls))
        self.assertTrue(any("generate_ai_index.py" in " ".join(call) for call in run.calls))

    def test_an_updated_head_is_skipped_when_the_generators_fail(self) -> None:
        run = ScriptedRunner(confined_replies() + [
            (f"git rev-parse {SHA}^@", f"{'b' * 40}\n{'c' * 40}\n", 0, ""),
            (sys.executable, "", 1, "boom"),
        ])
        outcome = merge(run, workspace=self._company())
        self.assertEqual(outcome["status"], "skipped")
        self.assertIn("generators failed", outcome["message"])
        self.assertFalse(any("merge_method=squash" in " ".join(call) for call in run.calls))

    def test_a_framework_checkout_does_not_make_a_blended_ai_index_look_clean(self) -> None:
        run = ScriptedRunner(confined_replies() + [
            (f"git rev-parse {SHA}^@", f"{'b' * 40}\n{'c' * 40}\n", 0, ""),
        ])
        outcome = merge(run, workspace=ROOT)
        self.assertEqual(outcome["status"], "skipped")
        self.assertIn("do not write the shared index files", outcome["message"])
        self.assertIn(".draft/AI_INDEX.md", outcome["message"])
        self.assertFalse(any("generate_indexes.py" in " ".join(call) for call in run.calls))
        self.assertFalse(any("merge_method=squash" in " ".join(call) for call in run.calls))
        self.assertFalse(sdp_sync._writes_derived_indexes(Path("/tmp/sdp-head"), (ROOT / "framework" / "tools")))

    def test_an_updated_head_is_skipped_when_the_generators_are_missing(self) -> None:
        empty = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(empty, ignore_errors=True))
        run = ScriptedRunner(confined_replies() + [
            (f"git rev-parse {SHA}^@", f"{'b' * 40}\n{'c' * 40}\n", 0, ""),
        ])
        outcome = merge(run, workspace=empty)
        self.assertEqual(outcome["status"], "skipped")
        self.assertIn("generators failed", outcome["message"])
        self.assertFalse(any(sys.executable in " ".join(call) for call in run.calls))

    def test_publish_cancels_the_workflow_the_merge_template_listens_for(self) -> None:
        merge_template = yaml.safe_load((ROOT / "templates" / "github" / "drafting-table-sync-merge.yml.tmpl").read_text(encoding="utf-8"))
        trigger = merge_template.get("on", merge_template.get(True))
        self.assertEqual(trigger["workflow_run"]["workflows"], [sdp_sync.VALIDATE_WORKFLOW_NAME])

    def test_a_one_parent_head_is_merged_without_regenerating_indexes(self) -> None:
        run = ScriptedRunner(confined_replies())
        self.assertEqual(merge(run)["status"], "merged")
        self.assertFalse(any("generate_indexes.py" in " ".join(call) for call in run.calls))
        self.assertTrue(any(call[-1] == f"{SHA}^@" for call in run.calls))


class SharedIndexRegenerationTests(unittest.TestCase):
    def test_company_layout_retargets_the_ai_index_into_the_worktree(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        tools = tmp / ".draft" / "framework" / "tools"
        tools.mkdir(parents=True)
        (tools / "generate_indexes.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
        (tools / "generate_ai_index.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
        worktree = tmp / "head"
        recorded: list[list[str]] = []

        def run(args: list[str]) -> subprocess.CompletedProcess:
            recorded.append(args)
            return done()

        self.assertTrue(sdp_sync._regenerate_shared_indexes(run, tmp, worktree))
        indexes, retarget = recorded
        self.assertEqual(indexes[:2], [sys.executable, str(tools / "generate_indexes.py")])
        self.assertEqual(indexes[indexes.index("--workspace") + 1], str(worktree))
        self.assertEqual(indexes[indexes.index("--output") + 1], str(worktree / "docs" / "assets" / "draft-indexes.json"))
        self.assertEqual(retarget[:2], [sys.executable, "-c"])
        self.assertEqual(retarget[3:], [str(tools / "generate_ai_index.py"), str(worktree / ".draft"), str(worktree / ".draft" / "AI_INDEX.md")])

    def test_the_framework_tools_fallback_refuses_to_regenerate(self) -> None:
        worktree = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(worktree, ignore_errors=True))
        calls: list[list[str]] = []

        def run(args: list[str]) -> subprocess.CompletedProcess:
            calls.append(args)
            return done()

        self.assertFalse(sdp_sync._regenerate_shared_indexes(run, ROOT, worktree))
        self.assertEqual(calls, [])

    def test_retarget_writes_the_worktree_copy_and_leaves_this_repo_alone(self) -> None:
        original = (ROOT / "AI_INDEX.md").read_bytes()
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        root = tmp / ".draft"
        (root / "framework" / "docs").mkdir(parents=True)
        output = root / "AI_INDEX.md"
        proc = subprocess.run([sys.executable, "-c", sdp_sync._RETARGET_AI_INDEX,
                                str(ROOT / "framework" / "tools" / "generate_ai_index.py"), str(root), str(output)],
                               capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(output.is_file())
        self.assertIn("AI Framework Index", output.read_text(encoding="utf-8"))
        self.assertEqual((ROOT / "AI_INDEX.md").read_bytes(), original)


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class UpdatedHeadIndexTests(unittest.TestCase):
    def git(self, *args: str, cwd: Path) -> str:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main", cwd=self.repo)
        for key, value in (("user.name", "t"), ("user.email", "t@example.com"), ("commit.gpgsign", "false")):
            self.git("config", key, value, cwd=self.repo)
        indexes = self.repo / "docs" / "assets"
        indexes.mkdir(parents=True)
        (indexes / "draft-indexes.json").write_text("{}\n", encoding="utf-8")
        (self.repo / ".draft").mkdir()
        (self.repo / ".draft" / "AI_INDEX.md").write_text("base\n", encoding="utf-8")
        (self.repo / "left.txt").write_text("l\n", encoding="utf-8")
        (self.repo / "right.txt").write_text("r\n", encoding="utf-8")
        self.git("add", "-A", cwd=self.repo)
        self.git("commit", "-q", "-m", "base", cwd=self.repo)
        self.base = self.git("rev-parse", "HEAD", cwd=self.repo).strip()
        self.git("checkout", "-q", "-b", "other", cwd=self.repo)
        (self.repo / "left.txt").write_text("L\n", encoding="utf-8")
        self.git("commit", "-q", "-am", "left", cwd=self.repo)
        self.git("checkout", "-q", "main", cwd=self.repo)
        (self.repo / "right.txt").write_text("R\n", encoding="utf-8")
        self.git("commit", "-q", "-am", "right", cwd=self.repo)
        self.git("merge", "-q", "--no-ff", "other", "-m", "merge", cwd=self.repo)
        self.merge_sha = self.git("rev-parse", "HEAD", cwd=self.repo).strip()

    def test_a_merge_commit_with_rewritten_indexes_is_drift(self) -> None:
        def rewrite(run: sdp_sync.Runner, workspace: Path, worktree: Path) -> bool:
            (worktree / "docs" / "assets" / "draft-indexes.json").write_text('{"blended": true}\n', encoding="utf-8")
            return True

        with unittest.mock.patch.object(sdp_sync, "_regenerate_shared_indexes", side_effect=rewrite):
            message = sdp_sync._updated_head_index_drift(sdp_sync.subprocess_runner(self.repo), self.repo, self.merge_sha)
        self.assertIsNotNone(message)
        self.assertIn("not what the trusted generators write", message or "")

    def test_a_merge_commit_whose_indexes_match_is_clean(self) -> None:
        def keep(run: sdp_sync.Runner, workspace: Path, worktree: Path) -> bool:
            return True

        with unittest.mock.patch.object(sdp_sync, "_regenerate_shared_indexes", side_effect=keep):
            self.assertIsNone(sdp_sync._updated_head_index_drift(sdp_sync.subprocess_runner(self.repo), self.repo, self.merge_sha))

    def test_a_single_parent_commit_does_not_regenerate(self) -> None:
        called: list[str] = []

        def boom(run: sdp_sync.Runner, workspace: Path, worktree: Path) -> bool:
            called.append("called")
            return False

        with unittest.mock.patch.object(sdp_sync, "_regenerate_shared_indexes", side_effect=boom):
            self.assertIsNone(sdp_sync._updated_head_index_drift(sdp_sync.subprocess_runner(self.repo), self.repo, self.base))
        self.assertEqual(called, [])


if __name__ == "__main__":
    unittest.main()
