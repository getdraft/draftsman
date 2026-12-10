"""Multi-repository product discovery and registration proposals (#518). GitHub is faked."""
from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace

import yaml

from tests.bootstrap_fakes import FakeGitHub

import discover_product as dp  # noqa: E402
import registration_policy as rp  # noqa: E402
from bootstrap_github import Response  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "framework" / "tools"
FIXTURES = ROOT / "tests" / "fixtures" / "sdp_sync"
ENV = dict(os.environ, GIT_TERMINAL_PROMPT="0")


def repo_data(full_name: str, repo_id: int, owner_id: int = 1001, branch: str = "main", archived: bool = False) -> dict:
    return {"full_name": full_name, "html_url": f"https://github.com/{full_name}", "id": repo_id,
            "owner": {"id": owner_id}, "default_branch": branch, "archived": archived}


class World:
    """Two local clones (an API with the SDP, a worker) and one remote-only infrastructure repository."""

    def __init__(self, test: unittest.TestCase) -> None:
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.api = self.clone("leave-api", {".draft/sdp.yaml": "type: software_deployment_pattern\n", "Dockerfile": "FROM x\n",
                                            "package.json": "{}", "node_modules/x/package.json": "{}",
                                            "docs/openapi.yaml": "openapi: 3.0.0\n"})
        self.worker = self.clone("leave-worker", {"go.mod": "module x\n", ".github/workflows/ci.yml": "on: push\n"})
        self.gh = FakeGitHub()
        self.gh.route("GET", "/repos/example-org/leave-api", Response(200, repo_data("example-org/leave-api", 5001)))
        self.gh.route("GET", "/repos/example-org/leave-worker", Response(200, repo_data("example-org/leave-worker", 5002, branch="trunk")))
        self.gh.route("GET", "/repos/example-org/leave-infra", Response(200, repo_data("example-org/leave-infra", 5003)))
        self.gh.route("GET", "/repos/example-org/leave-infra/git/trees/main?recursive=1",
                      Response(200, {"tree": [{"path": "main.tf", "type": "blob"}, {"path": "modules", "type": "tree"}]}))
        self.workspace = self.tmp / "table"
        shutil.copytree(FIXTURES / "central_workspace", self.workspace)

    def clone(self, name: str, files: dict) -> Path:
        root = self.tmp / name
        for relative, text in files.items():
            (root / relative).parent.mkdir(parents=True, exist_ok=True)
            (root / relative).write_text(text, encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(root)], check=True, env=ENV)
        subprocess.run(["git", "-C", str(root), "remote", "add", "origin", f"git@github.com:example-org/{name}.git"], check=True, env=ENV)
        return root

    def sources(self) -> list:
        return [str(self.api), str(self.worker), "example-org/leave-infra"]

    def findings(self) -> list:
        return [dp.inspect(source, self.gh) for source in self.sources()]

    def propose(self, **kw):
        kw.setdefault("owner_team", "leave-team")
        return dp.propose(self.findings(), workspace=self.workspace, **kw)


class DiscoveryTests(unittest.TestCase):
    def test_each_repository_is_identified_pinned_and_scanned(self) -> None:
        api, worker, infra = World(self).findings()
        self.assertEqual((api.repository, api.id, api.owner_id, api.default_branch), ("example-org/leave-api", 5001, 1001, "main"))
        self.assertEqual(api.signals, ["container-image", "draft-sdp", "node", "openapi"])
        self.assertEqual(worker.default_branch, "trunk")
        self.assertEqual(worker.signals, ["github-actions", "go"])
        self.assertEqual(infra.signals, ["terraform"])
        self.assertTrue(api.has_sdp and not worker.has_sdp)

    def test_one_registration_per_repository_with_a_shared_name_and_the_sdp_repository_first(self) -> None:
        proposal = World(self).propose()
        self.assertEqual(proposal.product, "Leave Api")
        self.assertEqual(proposal.primary, "example-org/leave-api")
        self.assertEqual(sorted(proposal.registrations), [
            "catalog/engineering/product-registrations/product-reg-leave-api-leave-infra.yaml",
            "catalog/engineering/product-registrations/product-reg-leave-api-leave-worker.yaml",
            "catalog/engineering/product-registrations/product-reg-leave-api.yaml"])
        regs = list(proposal.registrations.values())
        self.assertEqual({r["name"] for r in regs}, {"Leave Api"})
        self.assertEqual({r["status"] for r in regs}, {"pending"})
        self.assertEqual(len({r["uid"] for r in regs}), 3)
        primary = proposal.registrations["catalog/engineering/product-registrations/product-reg-leave-api.yaml"]
        self.assertEqual(primary["repository"], {"provider": "github", "url": "https://github.com/example-org/leave-api",
                                                 "defaultBranch": "main", "id": 5001, "ownerId": 1001})
        self.assertIn("sdpManifest", primary)
        worker = proposal.registrations["catalog/engineering/product-registrations/product-reg-leave-api-leave-worker.yaml"]
        self.assertNotIn("sdpManifest", worker)
        self.assertEqual(worker["repository"]["defaultBranch"], "trunk")

    def test_it_asks_only_what_it_could_not_infer(self) -> None:
        world = World(self)
        asked = dp.propose(world.findings(), workspace=world.workspace).questions
        self.assertEqual(len(asked), 2, asked)
        self.assertIn("Is the product called 'Leave Api'?", asked[0])
        self.assertIn("Which team owns", asked[1])
        self.assertEqual(world.propose(product="Leave Management").questions, [])

    def test_an_ambiguous_primary_is_a_question_and_primary_settles_it(self) -> None:
        world = World(self)
        (world.worker / ".draft").mkdir()
        (world.worker / ".draft" / "sdp.yaml").write_text("type: software_deployment_pattern\n", encoding="utf-8")
        proposal = world.propose(product="Leave")
        self.assertIn("Which repository is the primary", proposal.questions[0])
        settled = world.propose(product="Leave", primary="leave-worker")
        self.assertEqual(settled.questions, [])
        self.assertIn("catalog/engineering/product-registrations/product-reg-leave.yaml", settled.registrations)
        self.assertEqual(settled.registrations["catalog/engineering/product-registrations/product-reg-leave.yaml"]["repository"]["id"], 5002)
        with self.assertRaises(dp.DiscoveryError):
            world.propose(primary="nope")

    def test_the_workspace_policy_sets_the_new_status(self) -> None:
        proposal = World(self).propose(policy=rp.Policy(True, "active", "active"))
        self.assertEqual({r["status"] for r in proposal.registrations.values()}, {"active"})

    def test_a_repository_github_cannot_show_is_reported_and_not_registered(self) -> None:
        world = World(self)
        finding = dp.inspect("example-org/private-thing", world.gh)
        self.assertIn("HTTP 404", finding.problems[0])
        proposal = dp.propose([finding], product="X", owner_team="t", workspace=world.workspace)
        self.assertEqual(proposal.registrations, {})
        self.assertIn("HTTP 404", proposal.warnings[0])

    def test_an_archived_repository_warns(self) -> None:
        world = World(self)
        world.gh.route("GET", "/repos/example-org/old", Response(200, repo_data("example-org/old", 7, archived=True)))
        self.assertIn("archived", dp.inspect("example-org/old", world.gh).problems[0])

    def test_a_clone_without_a_github_remote_or_a_bad_source_is_an_error(self) -> None:
        world = World(self)
        bare = world.tmp / "bare"
        bare.mkdir()
        subprocess.run(["git", "init", "-q", str(bare)], check=True, env=ENV)
        with self.assertRaises(dp.DiscoveryError):
            dp.inspect(str(bare), world.gh)
        with self.assertRaises(dp.DiscoveryError):
            dp.inspect("not a repo", world.gh)
        with self.assertRaises(dp.DiscoveryError):
            dp.propose(world.findings() * 2)


class WriteTests(unittest.TestCase):
    def validate(self, workspace: Path) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(TOOLS / "validate.py"), "--workspace", str(workspace)],
                              capture_output=True, text=True, check=False)

    def test_written_registrations_validate_and_a_rerun_adds_nothing(self) -> None:
        world = World(self)
        written = dp.write(world.propose(product="Leave"), world.workspace)
        self.assertEqual(len(written), 3)
        proc = self.validate(world.workspace)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        text = (world.workspace / written[0]).read_text(encoding="utf-8")
        self.assertEqual(yaml.safe_load(text)["status"], "pending")
        again = world.propose(product="Leave")
        self.assertEqual(again.registrations, {})
        self.assertEqual(len(again.existing), 3)
        self.assertEqual(dp.write(again, world.workspace), [])

    def test_an_existing_registration_is_left_alone_and_a_different_name_warns(self) -> None:
        world = World(self)
        reg = world.workspace / "catalog/engineering/product-registrations/product-reg-absence-service.yaml"
        reg.write_text(reg.read_text(encoding="utf-8").replace("absence-service", "leave-worker"), encoding="utf-8")
        before = reg.read_text(encoding="utf-8")
        proposal = world.propose(product="Leave")
        self.assertEqual(len(proposal.registrations), 2)
        self.assertIn("example-org/leave-worker", proposal.existing)
        self.assertTrue(any("as 'Absence Service', not 'Leave'" in w for w in proposal.warnings))
        dp.write(proposal, world.workspace)
        self.assertEqual(reg.read_text(encoding="utf-8"), before)

    def test_write_needs_an_owner(self) -> None:
        world = World(self)
        with self.assertRaises(dp.DiscoveryError):
            dp.write(dp.propose(world.findings(), workspace=world.workspace), world.workspace)


class FakeRun:
    def __init__(self, branch_exists: bool = False) -> None:
        self.calls: list = []
        self.branch_exists = branch_exists

    def __call__(self, args, input=None):
        self.calls.append((list(args), input))
        code = 0
        if "ls-remote" in args:
            code = 0 if self.branch_exists else 2
        out = "https://github.com/example-org/drafting-table/pull/9\n" if args[:3] == ["gh", "pr", "create"] else ""
        return SimpleNamespace(returncode=code, stdout=out, stderr="")


class PullRequestTests(unittest.TestCase):
    def test_one_pull_request_on_a_new_branch_without_force(self) -> None:
        world = World(self)
        proposal = world.propose(product="Leave")
        files = list(proposal.registrations)
        run = FakeRun()
        url = dp.open_pr(proposal, world.workspace, files, rp.DEFAULT_POLICY, run)
        self.assertEqual(url, "https://github.com/example-org/drafting-table/pull/9")
        commands = [" ".join(args) for args, _ in run.calls]
        self.assertTrue(any("switch -c draft-register/leave" in c for c in commands))
        self.assertTrue(any(c.endswith("push -u origin draft-register/leave") for c in commands))
        self.assertFalse(any("--force" in c or " -f " in c for c in commands))
        body = run.calls[-1][1]
        self.assertIn("| https://github.com/example-org/leave-worker |", body)
        self.assertIn("status: pending", body)
        self.assertIn("set `status: active`", body)

    def test_an_existing_branch_stops_before_anything_is_committed(self) -> None:
        world = World(self)
        proposal = world.propose(product="Leave")
        run = FakeRun(branch_exists=True)
        with self.assertRaises(dp.DiscoveryError):
            dp.open_pr(proposal, world.workspace, list(proposal.registrations), rp.DEFAULT_POLICY, run)
        self.assertEqual(len(run.calls), 1)


class CliTests(unittest.TestCase):
    def test_report_only_by_default_then_write(self) -> None:
        world = World(self)
        args = sum((["--repo", s] for s in world.sources()), []) + ["--workspace", str(world.workspace), "--name", "Leave"]
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(dp.main(args, client=world.gh), 0)
        self.assertIn("Would add catalog/engineering/product-registrations/product-reg-leave.yaml", out.getvalue())
        self.assertIn("Question: Which team owns", out.getvalue())
        self.assertFalse((world.workspace / "catalog/engineering/product-registrations/product-reg-leave.yaml").exists())
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(dp.main(args + ["--write"], client=world.gh), 1)
            self.assertEqual(dp.main(args + ["--write", "--owner-team", "leave-team"], client=world.gh), 0)
        self.assertTrue((world.workspace / "catalog/engineering/product-registrations/product-reg-leave.yaml").exists())


if __name__ == "__main__":
    unittest.main()
