"""Permission minimums for bootstrapping a drafting table, checked before anything changes (#517)."""
from __future__ import annotations

import contextlib
import io
import json
import unittest

from tests.bootstrap_fakes import FakeGitHub, Response, organization, repository

import bootstrap_preflight as pf  # noqa: E402  (bootstrap_fakes puts framework/tools on sys.path)

ORG = "example-org"
TABLE = "drafting-table"


def levels(findings: list) -> dict:
    return {f.check: f.level for f in findings}


class PreflightTests(unittest.TestCase):
    def run_plan(self, fake: FakeGitHub, **plan: object) -> tuple:
        findings, ctx = pf.run_preflight(fake, pf.Plan(ORG, TABLE, **plan))
        self.assertEqual(fake.writes(), [], "preflight must only read")
        return levels(findings), ctx, findings

    def test_org_owner_with_no_table_is_all_clear(self) -> None:
        got, ctx, findings = self.run_plan(organization(FakeGitHub()))
        self.assertEqual(pf.worst(findings), "ok", pf.format_findings(findings))
        self.assertEqual(got["table-create"], "ok")
        self.assertEqual((ctx.app_owner, ctx.secret_scope), ("org", "org"))

    def test_repo_admin_member_is_enough_for_the_default_path(self) -> None:
        fake = repository(organization(FakeGitHub(), role="member", members_can_create=None), f"{ORG}/{TABLE}")
        got, ctx, findings = self.run_plan(fake)
        self.assertEqual(got["table-admin"], "ok")
        self.assertEqual(got["app-owner"], "warn")       # personal Apps leave with the person
        self.assertEqual(got["app-install"], "unknown")  # owner-only install policy cannot be read
        self.assertEqual(got["actions-pr-policy"], "unknown")
        self.assertEqual(got["dispatch-secrets"], "warn")
        self.assertNotIn(pf.worst(findings), ("blocked", "owner"))
        self.assertEqual((ctx.app_owner, ctx.secret_scope), ("user", "repo"))
        self.assertIn("leave with that person", next(f.message for f in findings if f.check == "app-owner"))

    def test_member_without_table_admin_is_blocked(self) -> None:
        fake = repository(organization(FakeGitHub(), role="member"), f"{ORG}/{TABLE}", admin=False)
        got, _, findings = self.run_plan(fake)
        self.assertEqual(got["table-admin"], "blocked")
        self.assertEqual(pf.worst(findings), "blocked")

    def test_member_who_cannot_create_repositories_needs_an_owner(self) -> None:
        got, _, _ = self.run_plan(organization(FakeGitHub(), role="member", members_can_create=False))
        self.assertEqual(got["table-create"], "owner")

    def test_org_owned_apps_and_org_secrets_need_an_owner(self) -> None:
        fake = repository(organization(FakeGitHub(), role="member"), f"{ORG}/{TABLE}")
        got, _, findings = self.run_plan(fake, app_owner="org", secret_scope="org")
        self.assertEqual(got["app-owner"], "owner")
        self.assertEqual(got["dispatch-secrets"], "owner")
        self.assertEqual(pf.worst(findings), "owner")

    def test_actions_policy_that_blocks_pull_requests(self) -> None:
        got, _, findings = self.run_plan(organization(FakeGitHub(), policy=False))
        self.assertEqual(got["actions-pr-policy"], "ok")  # an owner running the bootstrap can turn it on
        self.assertIn("will turn it on", next(f.message for f in findings if f.check == "actions-pr-policy"))

    def test_personal_account_warns_that_everything_leaves_with_the_person(self) -> None:
        fake = FakeGitHub(login="example-admin")
        fake.route("GET", "/users/example-admin", Response(200, {"login": "example-admin", "type": "User"}))
        findings, ctx = pf.run_preflight(fake, pf.Plan("example-admin", TABLE))
        got = levels(findings)
        self.assertEqual(got["owner"], "warn")
        self.assertEqual((ctx.app_owner, ctx.secret_scope), ("user", "repo"))
        findings, _ = pf.run_preflight(fake, pf.Plan("example-admin", TABLE, secret_scope="org"))
        self.assertEqual(levels(findings)["dispatch-secrets"], "blocked")

    def test_someone_elses_personal_account_is_blocked(self) -> None:
        fake = FakeGitHub(login="example-admin")
        fake.route("GET", "/users/someone-else", Response(200, {"login": "someone-else", "type": "User"}))
        findings, _ = pf.run_preflight(fake, pf.Plan("someone-else", TABLE))
        self.assertEqual(levels(findings)["owner"], "blocked")

    def test_not_signed_in_and_not_a_member(self) -> None:
        fake = FakeGitHub()
        fake.route("GET", "/user", Response(401, {"message": "Bad credentials"}))
        findings, _ = pf.run_preflight(fake, pf.Plan(ORG, TABLE))
        self.assertEqual(levels(findings)["signed-in"], "blocked")
        fake = FakeGitHub()
        fake.route("GET", f"/users/{ORG}", Response(200, {"login": ORG, "type": "Organization"}))
        findings, _ = pf.run_preflight(fake, pf.Plan(ORG, TABLE))
        self.assertEqual(levels(findings)["owner"], "blocked")

    def test_missing_tools_and_scopes_block(self) -> None:
        fake = organization(FakeGitHub(scopes="repo", tools=("git", "gh")))
        got, _, _ = self.run_plan(fake)
        self.assertEqual(got["tool:openssl"], "blocked")
        self.assertEqual(got["token-scopes"], "blocked")
        self.assertEqual(got["dispatch-secrets"], "blocked")  # org secrets need admin:org

    def test_unreported_scopes_are_unknown_not_blocked(self) -> None:
        got, _, _ = self.run_plan(organization(FakeGitHub(scopes=None)))
        self.assertEqual(got["token-scopes"], "unknown")

    def test_product_repositories_need_an_admin_for_repo_secrets(self) -> None:
        fake = repository(organization(FakeGitHub(), role="member"), f"{ORG}/{TABLE}")
        repository(fake, f"{ORG}/absence-service")
        repository(fake, f"{ORG}/payroll-service", admin=False)
        got, _, _ = self.run_plan(fake, product_repos=(f"{ORG}/absence-service", f"{ORG}/payroll-service", f"{ORG}/missing"))
        self.assertEqual(got[f"dispatch-secrets:{ORG}/absence-service"], "ok")
        self.assertEqual(got[f"dispatch-secrets:{ORG}/payroll-service"], "blocked")
        self.assertEqual(got[f"dispatch-secrets:{ORG}/missing"], "blocked")

    def test_cli_exit_codes_and_json(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = pf.main(["--owner", ORG, "--table", TABLE, "--json"], client=organization(FakeGitHub()))
        self.assertEqual(code, 0)
        self.assertTrue(all(item["level"] == "ok" for item in json.loads(out.getvalue())))
        fake = repository(organization(FakeGitHub(), role="member"), f"{ORG}/{TABLE}", admin=False)
        with contextlib.redirect_stdout(io.StringIO()) as text:
            self.assertEqual(pf.main(["--owner", ORG, "--table", TABLE], client=fake), 1)
        self.assertIn("BLOCKED table-admin", text.getvalue())


if __name__ == "__main__":
    unittest.main()
