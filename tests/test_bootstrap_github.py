"""The gh-backed GitHub client used by the drafting table bootstrap (#516, #517)."""
from __future__ import annotations

import json
import subprocess
import unittest

from tests import bootstrap_fakes  # noqa: F401  (puts framework/tools on sys.path)

import bootstrap_github as bg  # noqa: E402

SECRET = "-----BEGIN RSA PRIVATE KEY-----\nexample-only\n-----END RSA PRIVATE KEY-----\n"


class Recorder:
    def __init__(self, stdout: str = "", returncode: int = 0) -> None:
        self.stdout, self.returncode, self.calls = stdout, returncode, []

    def __call__(self, args, input=None):
        self.calls.append((list(args), input))
        return subprocess.CompletedProcess(args, self.returncode, self.stdout, "")


class GhClientTests(unittest.TestCase):
    def test_parses_status_headers_and_json(self) -> None:
        text = "HTTP/2.0 200 OK\r\nX-Oauth-Scopes: repo, workflow\r\nContent-Type: application/json\r\n\r\n{\"login\": \"x\"}"
        response = bg.parse_include_output(text)
        self.assertEqual((response.status, response.data["login"]), (200, "x"))
        self.assertEqual(response.headers["x-oauth-scopes"], "repo, workflow")
        self.assertEqual(bg.parse_include_output("HTTP/2.0 204 No Content\n\n").data, None)

    def test_api_sends_the_body_on_stdin(self) -> None:
        run = Recorder("HTTP/2.0 404 Not Found\n\n{\"message\": \"Not Found\"}")
        response = bg.GhClient(run).api("PUT", "/repos/o/r/rulesets/1", {"name": "A"})
        self.assertEqual(response.status, 404)
        self.assertFalse(response.ok)
        args, stdin = run.calls[0]
        self.assertEqual(args[:6], ["gh", "api", "--include", "--method", "PUT", "repos/o/r/rulesets/1"])
        self.assertIn("--input", args)
        self.assertEqual(json.loads(stdin), {"name": "A"})
        with self.assertRaises(bg.GitHubError):
            response.require("reading the ruleset")

    def test_no_http_response_is_an_error(self) -> None:
        with self.assertRaises(bg.GitHubError):
            bg.GhClient(Recorder("", 1)).api("GET", "/user")

    def test_secret_value_only_travels_on_stdin(self) -> None:
        run = Recorder()
        client = bg.GhClient(run)
        client.set_secret("DRAFT_RECEIVER_APP_PRIVATE_KEY", SECRET, repo="example-org/drafting-table")
        client.set_secret("DRAFT_APP_ID", "123", org="example-org", visibility="selected", repos=["absence-service"])
        for args, stdin in run.calls:
            self.assertNotIn(SECRET, " ".join(args))
            self.assertNotIn("--body", args)
        self.assertEqual(run.calls[0][1], SECRET)
        self.assertIn("--repos", run.calls[1][0])
        with self.assertRaises(ValueError):
            client.set_secret("X", "v")

    def test_failed_secret_does_not_echo_the_value(self) -> None:
        with self.assertRaises(bg.GitHubError) as caught:
            bg.GhClient(Recorder("", 1)).set_secret("DRAFT_APP_PRIVATE_KEY", SECRET, repo="o/r")
        self.assertNotIn("example-only", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
