"""Bootstrap reruns after an interruption: a declined screen, an unfinished install, a lost key (#516)."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.bootstrap_fakes import AppGitHub, FakePrompter, manifest_codes, test_private_key_pem

import bootstrap_table as bt  # noqa: E402

ENV = dict(os.environ, GIT_AUTHOR_NAME="Example Admin", GIT_AUTHOR_EMAIL="admin@example.com",
           GIT_COMMITTER_NAME="Example Admin", GIT_COMMITTER_EMAIL="admin@example.com", GIT_TERMINAL_PROMPT="0")
PEM = test_private_key_pem()


def git(args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False, env=ENV)


class RecoveryTests(unittest.TestCase):
    """Reruns after an interrupted bootstrap: a key that was lost, a declined screen."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.origin = root / "origin.git"
        seed = root / "seed"
        git(["init", "-q", "--bare", "-b", "main", str(self.origin)], root)
        git(["init", "-q", "-b", "main", str(seed)], root)
        (seed / "README.md").write_text("x\n", encoding="utf-8")
        git(["add", "-A"], seed)
        git(["commit", "-q", "-m", "init"], seed)
        git(["push", "-q", str(self.origin), "HEAD:refs/heads/main"], seed)
        self.root = root
        self.fake = AppGitHub()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_bootstrap(self, prompter=None, **extra):
        options = bt.Options(owner="example-org", table="drafting-table", workdir=self.root / "work", remote_url=str(self.origin),
                             install_wait=0, **extra)
        prompter = prompter or FakePrompter(self.fake, install_on=["drafting-table"])
        return bt.run(bt.Session(options, self.fake, git=git, prompt=prompter, code_source=manifest_codes(self.fake, PEM)))

    def test_declining_a_screen_creates_nothing(self) -> None:
        results = self.run_bootstrap(FakePrompter(self.fake, decline=True))
        apps_result = next(r for r in results if r.step == "apps")
        self.assertEqual(apps_result.state, "failed")
        self.assertIn("stopped before creating", apps_result.message)
        self.assertEqual(self.fake.apps, {})
        self.assertNotIn("rulesets", [r.step for r in results])

    def test_lost_receiver_key_asks_for_a_new_one_then_recovers(self) -> None:
        self.run_bootstrap()
        del self.fake.secrets["example-org/drafting-table"]["DRAFT_RECEIVER_APP_PRIVATE_KEY"]
        results = self.run_bootstrap()
        message = next(r.message for r in results if r.step == "apps")
        self.assertIn("--receiver-key-file", message)
        self.assertEqual(len(self.fake.apps), 2, "no second App is created")
        key_file = self.root / "receiver.pem"
        key_file.write_text(PEM, encoding="utf-8")
        results = self.run_bootstrap(receiver_key_file=key_file)
        self.assertEqual({r.step: r.state for r in results}["self-check"], "done", bt.report(results))
        self.assertEqual(self.fake.secrets["example-org/drafting-table"]["DRAFT_RECEIVER_APP_PRIVATE_KEY"], PEM)

    def test_install_not_finished_waits_and_stops_before_rulesets(self) -> None:
        results = self.run_bootstrap(FakePrompter(self.fake, install_on=None))
        got = {r.step: r.state for r in results}
        self.assertEqual(got["apps"], "waiting", bt.report(results))
        self.assertNotIn("rulesets", got)


if __name__ == "__main__":
    unittest.main()
