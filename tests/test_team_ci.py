"""Team repository CI (#519): drift check, preview validation and the YAML pull request."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "framework" / "tools"))

import team_ci  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "sdp_sync"
REPOSITORY = "example-org/absence-service"
ENV = dict(os.environ, GIT_AUTHOR_NAME="Dev", GIT_AUTHOR_EMAIL="dev@example.com", GIT_COMMITTER_NAME="Dev",
           GIT_COMMITTER_EMAIL="dev@example.com", GIT_TERMINAL_PROMPT="0")
REG = "catalog/engineering/product-registrations/product-reg-absence-service.yaml"


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False, env=ENV)
    if proc.returncode != 0:
        raise AssertionError(proc.stderr)
    return proc.stdout.strip()


class Repo:
    """A product repository (from the sdp_sync fixture) with a bare origin, and a drafting table checkout."""

    def __init__(self, test: unittest.TestCase) -> None:
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.origin = self.tmp / "origin.git"
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.root = self.tmp / "product"
        shutil.copytree(FIXTURES / "product_repo", self.root)
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "remote", "add", "origin", str(self.origin))
        self.commit("initial", {"src/app.py": "print(1)\n"})
        git(self.root, "push", "-q", "origin", "main")
        self.table = self.tmp / "table"
        shutil.copytree(FIXTURES / "central_workspace", self.table)

    def commit(self, message: str, files: dict) -> str:
        for relative, text in files.items():
            (self.root / relative).parent.mkdir(parents=True, exist_ok=True)
            (self.root / relative).write_text(text, encoding="utf-8")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", message)
        return git(self.root, "rev-parse", "HEAD")


class FakeGh:
    """Real git (with the test identity); ``gh`` answered here."""

    def __init__(self, open_prs: list = (), labels: list = ()) -> None:
        self.open_prs = list(open_prs)
        self.labels = list(labels)
        self.calls: list = []

    def __call__(self, args, input=None, cwd=None):
        self.calls.append((list(args), input))
        if args[0] == "gh":
            if args[1:3] == ["pr", "list"]:
                return SimpleNamespace(returncode=0, stdout=json.dumps(self.open_prs), stderr="")
            if args[1:3] == ["pr", "create"]:
                head = args[args.index("--head") + 1]
                url = f"https://github.com/{REPOSITORY}/pull/{len(self.open_prs) + 7}"
                self.open_prs.append({"number": 7, "url": url, "headRefName": head})
                return SimpleNamespace(returncode=0, stdout=url + "\n", stderr="")
            if args[1] == "api":
                return SimpleNamespace(returncode=0, stdout=json.dumps(self.labels), stderr="")
            raise AssertionError(args)
        env = {k: v for k, v in ENV.items() if not k.startswith(("GIT_AUTHOR", "GIT_COMMITTER"))}
        return subprocess.run(args, input=input, cwd=cwd, capture_output=True, text=True, check=False, env=env)


class GlobAndConfigTests(unittest.TestCase):
    def test_globs(self) -> None:
        self.assertTrue(team_ci.matches("Dockerfile", ["**/Dockerfile"]))
        self.assertTrue(team_ci.matches("svc/a/Dockerfile", ["**/Dockerfile"]))
        self.assertTrue(team_ci.matches("src/a/b.py", ["src/**"]))
        self.assertFalse(team_ci.matches("srcx/b.py", ["src/**"]))
        self.assertTrue(team_ci.matches(".draft/catalog/x/y.yaml", [".draft/catalog/**"]))
        self.assertFalse(team_ci.matches("main.tfvars", ["**/*.tf"]))

    def test_classify(self) -> None:
        config = team_ci.DEFAULTS
        drift = team_ci.classify(["src/a.py", "README.md", "tests/test_a.py", "docs/x.md"], config)
        self.assertEqual(drift.components, ["src/a.py"])
        self.assertTrue(drift.flagged)
        self.assertFalse(team_ci.classify(["src/a.py", ".draft/sdp.yaml"], config).flagged)
        self.assertFalse(team_ci.classify(["src/a.py"], config, ["draft-no-change"]).flagged)
        self.assertFalse(team_ci.classify(["README.md", "src/a.test.ts"], config).flagged)

    def test_config_overrides_and_errors(self) -> None:
        repo = Repo(self)
        (repo.root / ".draft" / "ci.yaml").write_text("mode: fail\ncomponentPaths: ['server/**']\nacknowledgeLabel: arch-ok\n")
        config = team_ci.load_config(repo.root)
        self.assertEqual((config["mode"], config["componentPaths"], config["acknowledgeLabel"]), ("fail", ["server/**"], "arch-ok"))
        self.assertEqual(config["ignorePaths"], team_ci.DEFAULTS["ignorePaths"])
        for text in ("mode: block\n", "colour: red\n", "componentPaths: src/**\n", "yamlBranchPrefix: x\n", "- a\n"):
            with self.subTest(text):
                (repo.root / ".draft" / "ci.yaml").write_text(text)
                with self.assertRaises(team_ci.CiError):
                    team_ci.load_config(repo.root)


class DriftCliTests(unittest.TestCase):
    def drift(self, repo: Repo, base: str, head: str, *extra: str) -> tuple:
        output = repo.tmp / "out.txt"
        output.write_text("")
        out = io.StringIO()
        with redirect_stdout(out):
            code = team_ci.main(["drift", "--repo-root", str(repo.root), "--base", base, "--head", head,
                                 "--output", str(output), *extra])
        return code, out.getvalue(), output.read_text()

    def test_a_component_change_without_yaml_warns_by_default_and_fails_in_fail_mode(self) -> None:
        repo = Repo(self)
        base = git(repo.root, "rev-parse", "HEAD")
        head = repo.commit("code", {"src/app.py": "print(2)\n", "docs/notes.md": "x"})
        code, out, output = self.drift(repo, base, head)
        self.assertEqual(code, 0)
        self.assertIn("::warning title=DRAFT YAML::1 component file(s) changed without a DRAFT YAML update: src/app.py", out)
        self.assertIn("flagged=true", output)
        (repo.root / ".draft" / "ci.yaml").write_text("mode: fail\n")
        code, out, _ = self.drift(repo, base, head)
        self.assertEqual(code, 1)
        self.assertIn("::error", out)
        self.assertEqual(self.drift(repo, base, head, "--event", "push")[0], 0, "a push is never failed")
        self.assertEqual(self.drift(repo, base, head, "--labels", "x,draft-no-change")[0], 0)

    def test_a_matching_yaml_update_passes(self) -> None:
        repo = Repo(self)
        base = git(repo.root, "rev-parse", "HEAD")
        sdp = (repo.root / ".draft" / "sdp.yaml").read_text() + "# touched\n"
        head = repo.commit("code+yaml", {"src/app.py": "print(3)\n", ".draft/sdp.yaml": sdp})
        code, out, output = self.drift(repo, base, head)
        self.assertEqual(code, 0)
        self.assertIn("with DRAFT YAML updates (.draft/sdp.yaml)", out)
        self.assertIn("draft_changed=true", output)

    def test_a_first_push_lists_the_whole_commit(self) -> None:
        repo = Repo(self)
        head = git(repo.root, "rev-parse", "HEAD")
        self.assertIn("draft_changed=true", self.drift(repo, team_ci.ZERO_SHA, head, "--event", "push")[2])


class PreviewTests(unittest.TestCase):
    def preview(self, repo: Repo) -> dict:
        return team_ci.preview(repo.root, REPOSITORY, repo.table)

    def test_the_table_validates_with_the_product_yaml_and_is_not_changed(self) -> None:
        repo = Repo(self)
        before = sorted(p.relative_to(repo.table).as_posix() for p in repo.table.rglob("*"))
        result = self.preview(repo)
        self.assertEqual(result["status"], "valid", result["validation"])
        self.assertEqual(result["files"], [".draft/sdp.yaml"])
        self.assertEqual(sorted(p.relative_to(repo.table).as_posix() for p in repo.table.rglob("*")), before)

    def test_what_receive_would_refuse_is_reported(self) -> None:
        repo = Repo(self)
        reg = repo.table / REG
        reg.write_text(reg.read_text().replace("status: active", "status: pending"))
        self.assertIn("is pending", self.preview(repo)["message"])
        repo = Repo(self)
        result = team_ci.preview(repo.root, "example-org/unregistered", repo.table)
        self.assertEqual(result["status"], "rejected")
        self.assertIn("no ProductRegistration", result["message"])
        repo = Repo(self)
        sdp = repo.root / ".draft" / "sdp.yaml"
        sdp.write_text(sdp.read_text().replace("01M7SYNC02-PC01", "01M7NOPE00-PC01"))
        self.assertNotEqual(self.preview(repo)["status"], "valid")

    def test_yaml_the_table_rejects_is_invalid_and_the_cli_fails(self) -> None:
        repo = Repo(self)
        sdp = repo.root / ".draft" / "sdp.yaml"
        sdp.write_text(sdp.read_text().replace("catalogStatus: incomplete", "catalogStatus: sideways"))
        result = self.preview(repo)
        self.assertEqual(result["status"], "invalid")
        self.assertIn("sideways", result["validation"])
        with redirect_stdout(io.StringIO()):
            code = team_ci.main(["preview", "--repo-root", str(repo.root), "--repository", REPOSITORY, "--table", str(repo.table)])
        self.assertEqual(code, 1)


class YamlPullRequestTests(unittest.TestCase):
    def yaml_pr(self, repo: Repo, gh: FakeGh, base: str, head: str) -> tuple:
        out = io.StringIO()
        with redirect_stdout(out):
            code = team_ci.main(["yaml-pr", "--repo-root", str(repo.root), "--base", base, "--head", head,
                                 "--repository", REPOSITORY, "--base-branch", "main"], run=gh)
        return code, out.getvalue()

    def test_drift_on_the_default_branch_opens_one_pull_request_and_later_pushes_extend_it(self) -> None:
        repo = Repo(self)
        gh = FakeGh()
        base = git(repo.root, "rev-parse", "HEAD")
        first = repo.commit("code", {"src/app.py": "print(2)\n"})
        git(repo.root, "push", "-q", "origin", "main")
        code, out = self.yaml_pr(repo, gh, base, first)
        self.assertEqual(code, 0, out)
        branch = f"draft-yaml/{first[:12]}"
        self.assertIn(f"YAML pull request: https://github.com/{REPOSITORY}/pull/7", out)
        review = subprocess.run(["git", "--git-dir", str(repo.origin), "show", f"{branch}:.draft/review.yaml"],
                                                   capture_output=True, text=True, check=True).stdout
        self.assertIn(f"commit: {first}", review)
        self.assertIn("- src/app.py", review)
        author = subprocess.run(["git", "--git-dir", str(repo.origin), "log", "-1", "--format=%an <%ae>", branch],
                                capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(author, f"{team_ci.BOT_NAME} <{team_ci.BOT_EMAIL}>")
        create = next((a, i) for a, i in gh.calls if a[:3] == ["gh", "pr", "create"])
        self.assertIn("without a DRAFT YAML update", create[1])
        self.assertIn("merge this pull request as it is", create[1])

        git(repo.root, "switch", "-q", "main")
        second = repo.commit("more code", {"src/other.py": "x\n"})
        git(repo.root, "push", "-q", "origin", "main")
        code, out = self.yaml_pr(repo, gh, first, second)
        self.assertEqual(code, 0, out)
        self.assertEqual(sum(1 for a, _ in gh.calls if a[:3] == ["gh", "pr", "create"]), 1)
        log = subprocess.run(["git", "--git-dir", str(repo.origin), "log", "--format=%s", branch],
                             capture_output=True, text=True, check=True).stdout
        self.assertIn(f"at {second[:12]}", log)
        self.assertIn(f"at {first[:12]}", log, "the second commit is on top of the first: no history rewritten")
        self.assertFalse(any("--force" in a or "-f" == a or a.startswith("+") for args, _ in gh.calls for a in args))

    def test_no_pull_request_without_drift_or_with_the_label(self) -> None:
        repo = Repo(self)
        base = git(repo.root, "rev-parse", "HEAD")
        sdp = (repo.root / ".draft" / "sdp.yaml").read_text() + "# x\n"
        head = repo.commit("code+yaml", {"src/app.py": "print(2)\n", ".draft/sdp.yaml": sdp})
        gh = FakeGh()
        self.assertIn("No YAML pull request needed", self.yaml_pr(repo, gh, base, head)[1])
        head2 = repo.commit("code", {"src/app.py": "print(3)\n"})
        gh = FakeGh(labels=["draft-no-change"])
        self.assertIn("No YAML pull request needed", self.yaml_pr(repo, gh, head, head2)[1])
        self.assertFalse(any(a[:3] == ["gh", "pr", "create"] for a, _ in gh.calls))


if __name__ == "__main__":
    unittest.main()
