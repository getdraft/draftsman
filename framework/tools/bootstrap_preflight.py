#!/usr/bin/env python3
"""Check, before anything is changed, whether the signed-in person can bootstrap a drafting table.

The minimums (framework/docs/drafting-table-bootstrap.md, Permission minimums):

* A repository admin on the drafting table is enough for the default path. Neither App needs
  organization permissions or Repository administration.
* An organization that only lets owners install Apps turns the install into a request an owner
  approves. An organization Actions policy that stops Actions from creating pull requests needs an
  owner to change it.
* An organization owner (or App manager) is needed only for organization-owned Apps and
  organization-level secrets.
* Apps registered under a personal account belong to that person and leave with them.

Every check reads; nothing here writes. Each finding is one of:

``ok``       met
``owner``    needs an organization owner (or App manager) to act or approve
``blocked``  cannot continue as this person
``warn``     can continue, read the note
``unknown``  GitHub does not let this person read it; the note says what to watch for
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional

try:
    from bootstrap_github import GhClient, GitHubError
except ImportError:  # pragma: no cover - package import path for tests
    from framework.tools.bootstrap_github import GhClient, GitHubError

LEVELS = ("ok", "warn", "unknown", "owner", "blocked")
# Token scopes the bootstrap uses: repo (repository, settings, rulesets, secrets), workflow (push
# files under .github/workflows/), and admin:org only when secrets are set at organization level.
REQUIRED_SCOPES = ("repo", "workflow")
ORG_SECRET_SCOPE = "admin:org"
REQUIRED_TOOLS = (("git", ["git", "--version"]), ("gh", ["gh", "--version"]), ("openssl", ["openssl", "version"]))


@dataclass
class Finding:
    check: str
    level: str
    message: str


@dataclass
class Plan:
    """What the bootstrap is asked to do; preflight checks the person against it."""

    owner: str
    table: str
    app_owner: str = "auto"          # auto | org | user
    secret_scope: str = "auto"       # auto | org | repo
    product_repos: tuple = ()


@dataclass
class Context:
    login: str = ""
    owner_type: str = ""             # Organization | User
    org_role: str = ""               # admin | member | "" (not a member or a personal account)
    table_exists: bool = False
    table_admin: bool = False
    app_owner: str = ""              # resolved: org | user
    secret_scope: str = ""           # resolved: org | repo


def _scopes(headers: Dict[str, str]) -> Optional[set]:
    raw = headers.get("x-oauth-scopes")
    if raw is None:
        return None  # fine-grained or App token: GitHub does not report scopes
    return {item.strip() for item in raw.split(",") if item.strip()}


def run_preflight(client: Any, plan: Plan) -> tuple:
    """Return (findings, context). Reads only."""
    findings: List[Finding] = []
    ctx = Context()

    def add(check: str, level: str, message: str) -> None:
        findings.append(Finding(check, level, message))

    for name, command in REQUIRED_TOOLS:
        if client.tool_available(command):
            add(f"tool:{name}", "ok", f"{name} is installed")
        else:
            add(f"tool:{name}", "blocked", f"{name} is not installed or not on PATH")

    user = client.api("GET", "/user")
    if not user.ok:
        add("signed-in", "blocked", "gh is not signed in to GitHub; run `gh auth login` and try again")
        return findings, ctx
    ctx.login = str(user.data.get("login") or "")
    add("signed-in", "ok", f"signed in as {ctx.login}")
    scopes = _scopes(user.headers)

    owner = client.api("GET", f"/users/{plan.owner}")
    if not owner.ok:
        add("owner", "blocked", f"GitHub account or organization {plan.owner} was not found")
        return findings, ctx
    ctx.owner_type = str(owner.data.get("type") or "")
    personal = ctx.owner_type != "Organization"

    if personal:
        if plan.owner.lower() != ctx.login.lower():
            add("owner", "blocked", f"{plan.owner} is another person's account; a drafting table there must be set up by that person")
            return findings, ctx
        add("owner", "warn", f"{plan.owner} is a personal account. The drafting table, both Apps and their secrets belong to "
            f"{ctx.login} and leave with that person. Use an organization for a company table.")
    else:
        membership = client.api("GET", f"/user/memberships/orgs/{plan.owner}")
        if not membership.ok or membership.data.get("state") != "active":
            add("owner", "blocked", f"{ctx.login} is not an active member of {plan.owner}")
            return findings, ctx
        ctx.org_role = str(membership.data.get("role") or "")
        add("owner", "ok", f"{ctx.login} is an organization {'owner' if ctx.org_role == 'admin' else 'member'} of {plan.owner}")

    _check_table(client, plan, ctx, add, personal)
    _check_apps(plan, ctx, add, personal)
    _check_actions_policy(client, plan, ctx, add, personal)
    _check_secrets(client, plan, ctx, add, personal, scopes)

    if scopes is None:
        add("token-scopes", "unknown", "GitHub does not report scopes for this token; it needs repository administration, "
            "contents and workflows write on the drafting table")
    else:
        missing = [scope for scope in REQUIRED_SCOPES if scope not in scopes]
        if missing:
            add("token-scopes", "blocked", f"the gh token is missing scope(s) {', '.join(missing)}; run "
                f"`gh auth refresh -s {','.join(missing)}`")
        else:
            add("token-scopes", "ok", "the gh token has the repo and workflow scopes")
    return findings, ctx


def _check_table(client: Any, plan: Plan, ctx: Context, add: Any, personal: bool) -> None:
    repo = client.api("GET", f"/repos/{plan.owner}/{plan.table}")
    if repo.ok:
        ctx.table_exists = True
        ctx.table_admin = bool((repo.data.get("permissions") or {}).get("admin"))
        if ctx.table_admin:
            add("table-admin", "ok", f"{ctx.login} is an admin of {plan.owner}/{plan.table}")
        else:
            add("table-admin", "blocked", f"{ctx.login} is not an admin of {plan.owner}/{plan.table}; repository admin on the "
                "drafting table is the minimum. Ask an owner to grant it.")
        return
    if repo.status != 404:
        add("table-admin", "unknown", f"could not read {plan.owner}/{plan.table} (HTTP {repo.status})")
        return
    if personal or ctx.org_role == "admin":
        add("table-create", "ok", f"{plan.owner}/{plan.table} does not exist yet; it will be created (private)")
        return
    org = client.api("GET", f"/orgs/{plan.owner}")
    allowed = org.data.get("members_can_create_private_repositories") if org.ok and isinstance(org.data, dict) else None
    if allowed is True:
        add("table-create", "ok", f"{plan.owner}/{plan.table} does not exist yet; members may create private repositories, "
            "and the creator becomes its admin")
    elif allowed is False:
        add("table-create", "owner", f"{plan.owner} does not let members create private repositories. Ask an owner to create "
            f"{plan.table} and make {ctx.login} an admin of it, then run the bootstrap again.")
    else:
        add("table-create", "unknown", f"{plan.owner}/{plan.table} does not exist and members may not be allowed to create "
            "repositories. If creating fails, ask an owner to create it and make you an admin.")


def _check_apps(plan: Plan, ctx: Context, add: Any, personal: bool) -> None:
    choice = plan.app_owner
    if choice == "auto":
        choice = "org" if (not personal and ctx.org_role == "admin") else "user"
    ctx.app_owner = choice
    if choice == "org":
        if personal:
            add("app-owner", "blocked", "organization-owned Apps need an organization; use --app-owner user")
        elif ctx.org_role == "admin":
            add("app-owner", "ok", f"both Apps will be registered by {plan.owner} (organization-owned)")
        else:
            add("app-owner", "owner", f"organization-owned Apps need an owner or App manager of {plan.owner}. GitHub does not "
                "say whether you are an App manager; if registering fails, ask an owner, or use --app-owner user.")
    else:
        add("app-owner", "warn", f"both Apps will be registered under {ctx.login}'s personal account. They belong to "
            f"{ctx.login} and leave with that person; transfer them to {plan.owner} later from each App's settings.")
    if not personal and ctx.org_role != "admin":
        add("app-install", "unknown", f"if {plan.owner} only lets owners install Apps, the install screen sends a request "
            "instead; an owner approves it under Settings > GitHub Apps > Pending requests. Neither App asks for "
            "organization permissions or Repository administration.")
    else:
        add("app-install", "ok", "you can install both Apps on the drafting table")


def _check_actions_policy(client: Any, plan: Plan, ctx: Context, add: Any, personal: bool) -> None:
    if personal:
        add("actions-pr-policy", "ok", "a personal account has no organization Actions policy")
        return
    policy = client.api("GET", f"/orgs/{plan.owner}/actions/permissions/workflow")
    if policy.ok and isinstance(policy.data, dict):
        if policy.data.get("can_approve_pull_request_reviews"):
            add("actions-pr-policy", "ok", f"{plan.owner} allows GitHub Actions to create and approve pull requests")
        else:
            level = "ok" if ctx.org_role == "admin" else "owner"
            add("actions-pr-policy", level, f"{plan.owner} does not allow GitHub Actions to create and approve pull requests. "
                + ("The bootstrap will turn it on for the organization." if level == "ok" else
                   "An owner must allow it (Settings > Actions > General > Workflow permissions) before the repository setting can be turned on."))
    else:
        add("actions-pr-policy", "unknown", f"only an owner can read {plan.owner}'s Actions policy. If turning on \"Allow GitHub "
            "Actions to create and approve pull requests\" on the drafting table fails, an owner must allow it for the organization.")


def _check_secrets(client: Any, plan: Plan, ctx: Context, add: Any, personal: bool, scopes: Optional[set]) -> None:
    choice = plan.secret_scope
    if choice == "auto":
        choice = "org" if (not personal and ctx.org_role == "admin") else "repo"
    ctx.secret_scope = choice
    if choice == "org":
        if personal:
            add("dispatch-secrets", "blocked", "a personal account has no organization secrets; use --secret-scope repo")
        elif ctx.org_role != "admin":
            add("dispatch-secrets", "owner", f"organization-level secrets need an owner of {plan.owner}; use --secret-scope repo "
                "to set them on each product repository instead")
        elif scopes is not None and ORG_SECRET_SCOPE not in scopes:
            add("dispatch-secrets", "blocked", f"organization secrets need the {ORG_SECRET_SCOPE} scope; run "
                f"`gh auth refresh -s {ORG_SECRET_SCOPE}`")
        else:
            add("dispatch-secrets", "ok", f"DRAFT_APP_ID, DRAFT_APP_PRIVATE_KEY and DRAFT_CENTRAL_REPO_NAME will be organization secrets of {plan.owner}")
        return
    if not plan.product_repos:
        add("dispatch-secrets", "warn", "the dispatch secrets go on each product repository; none were named, so they are set "
            "when each team registers (or rerun with --product-repo)")
        return
    for full in plan.product_repos:
        repo = client.api("GET", f"/repos/{full}")
        if repo.ok and (repo.data.get("permissions") or {}).get("admin"):
            add(f"dispatch-secrets:{full}", "ok", f"{ctx.login} can set secrets on {full}")
        elif repo.ok:
            add(f"dispatch-secrets:{full}", "blocked", f"{ctx.login} is not an admin of {full}; an admin of that repository sets its secrets")
        else:
            add(f"dispatch-secrets:{full}", "blocked", f"{full} was not found")


def worst(findings: List[Finding]) -> str:
    return max((f.level for f in findings), key=LEVELS.index, default="ok")


def format_findings(findings: List[Finding]) -> str:
    marks = {"ok": "OK     ", "warn": "WARN   ", "unknown": "CHECK  ", "owner": "OWNER  ", "blocked": "BLOCKED"}
    return "\n".join(f"{marks[f.level]} {f.check}: {f.message}" for f in findings)


def main(argv: Optional[List[str]] = None, client: Any = None) -> int:
    parser = argparse.ArgumentParser(description="Check permissions for bootstrapping a DRAFT drafting table. Reads only.")
    parser.add_argument("--owner", required=True, help="organization (or personal account) that owns the drafting table")
    parser.add_argument("--table", required=True, help="drafting table repository name")
    parser.add_argument("--app-owner", choices=("auto", "org", "user"), default="auto")
    parser.add_argument("--secret-scope", choices=("auto", "org", "repo"), default="auto")
    parser.add_argument("--product-repo", action="append", default=[], help="owner/name of a product repository (repeatable)")
    parser.add_argument("--json", action="store_true", help="print findings as JSON")
    args = parser.parse_args(argv)
    plan = Plan(args.owner, args.table, args.app_owner, args.secret_scope, tuple(args.product_repo))
    try:
        findings, _ = run_preflight(client or GhClient(), plan)
    except GitHubError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps([asdict(f) for f in findings], indent=2))
    else:
        print(format_findings(findings))
    level = worst(findings)
    return 1 if level in ("blocked", "owner") else 0


if __name__ == "__main__":
    raise SystemExit(main())
