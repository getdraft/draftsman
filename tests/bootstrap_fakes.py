"""An in-memory GitHub for the drafting table bootstrap tests. Nothing here reaches github.com."""
from __future__ import annotations

import copy
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "framework" / "tools"))

from bootstrap_github import Response  # noqa: E402

Handler = Callable[[Optional[Dict[str, Any]]], Response]


class FakeGitHub:
    """Answers ``api(method, path, body)`` from a route table and records every call.

    A route value is a Response, or a callable taking the body and returning one. Unrouted calls
    answer 404, the way GitHub answers for something that is not there or not visible.
    """

    def __init__(self, login: str = "example-admin", scopes: Optional[str] = "repo, workflow, admin:org",
                 tools: Tuple[str, ...] = ("git", "gh", "openssl")) -> None:
        self.routes: Dict[Tuple[str, str], Any] = {}
        self.calls: List[Tuple[str, str, Any]] = []
        self.secrets: Dict[str, Dict[str, str]] = {}
        self.tools = set(tools)
        headers = {} if scopes is None else {"x-oauth-scopes": scopes}
        self.route("GET", "/user", Response(200, {"login": login}, headers))

    def route(self, method: str, path: str, value: Any) -> "FakeGitHub":
        self.routes[(method.upper(), path)] = value
        return self

    def api(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Response:
        method = method.upper()
        self.calls.append((method, path, copy.deepcopy(body)))
        value = self.routes.get((method, path))
        if value is None:
            return Response(404, {"message": "Not Found"})
        if callable(value):
            return value(body)
        return copy.deepcopy(value)

    def set_secret(self, name: str, value: str, repo: Optional[str] = None, org: Optional[str] = None,
                   visibility: Optional[str] = None, repos: Optional[List[str]] = None) -> None:
        where = repo or f"org:{org}"
        self.secrets.setdefault(where, {})[name] = value
        self.calls.append(("SECRET", f"{where}/{name}", {"visibility": visibility, "repos": repos}))

    def tool_available(self, command: List[str]) -> bool:
        return command[0] in self.tools

    def writes(self) -> List[Tuple[str, str, Any]]:
        return [call for call in self.calls if call[0] != "GET"]


def organization(fake: FakeGitHub, org: str = "example-org", role: str = "admin",
                 policy: Optional[bool] = True, members_can_create: Optional[bool] = True) -> FakeGitHub:
    fake.route("GET", f"/users/{org}", Response(200, {"login": org, "type": "Organization"}))
    fake.route("GET", f"/user/memberships/orgs/{org}", Response(200, {"state": "active", "role": role}))
    org_data: Dict[str, Any] = {"login": org}
    if role == "admin" or members_can_create is not None:
        org_data["members_can_create_private_repositories"] = members_can_create
    fake.route("GET", f"/orgs/{org}", Response(200, org_data))
    if role == "admin" and policy is not None:
        fake.route("GET", f"/orgs/{org}/actions/permissions/workflow",
                   Response(200, {"default_workflow_permissions": "read", "can_approve_pull_request_reviews": policy}))
    elif policy is not None:
        fake.route("GET", f"/orgs/{org}/actions/permissions/workflow", Response(403, {"message": "Must have admin rights"}))
    return fake


def repository(fake: FakeGitHub, full: str, admin: bool = True, **extra: Any) -> FakeGitHub:
    data = {"full_name": full, "name": full.split("/")[1], "private": True, "default_branch": "main",
            "permissions": {"admin": admin, "push": True, "pull": True}}
    data.update(extra)
    fake.route("GET", f"/repos/{full}", Response(200, data))
    return fake


class TableGitHub(FakeGitHub):
    """A stateful drafting table: repository, settings, variables, rulesets and pull requests."""

    def __init__(self, owner: str = "example-org", table: str = "drafting-table", role: str = "admin",
                 org_policy_blocks: bool = False, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.owner, self.table, self.full = owner, table, f"{owner}/{table}"
        organization(self, owner, role=role)
        self.repo: Optional[Dict[str, Any]] = None
        self.workflow_permissions = {"default_workflow_permissions": "read", "can_approve_pull_request_reviews": False}
        self.org_policy_blocks = org_policy_blocks
        self.variables: Dict[str, str] = {}
        self.rulesets: Dict[int, Dict[str, Any]] = {}
        self.pulls: List[Dict[str, Any]] = []

    def create_repo(self) -> None:
        self.repo = {"full_name": self.full, "name": self.table, "private": True, "default_branch": "main",
                     "allow_auto_merge": False, "permissions": {"admin": True, "push": True, "pull": True}}

    def api(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Response:
        method = method.upper()
        base = f"/repos/{self.full}"
        route = path.split("?", 1)[0]
        if (method, route) in self.routes or not (route.startswith(base) or route in (f"/orgs/{self.owner}/repos", "/user/repos")):
            return super().api(method, path, body)
        self.calls.append((method, path, copy.deepcopy(body)))
        if route in (f"/orgs/{self.owner}/repos", "/user/repos") and method == "POST":
            self.create_repo()
            return Response(201, copy.deepcopy(self.repo))
        if self.repo is None:
            return Response(404, {"message": "Not Found"})
        rest = route[len(base):]
        if rest == "" and method == "GET":
            return Response(200, copy.deepcopy(self.repo))
        if rest == "" and method == "PATCH":
            self.repo.update(body or {})
            return Response(200, copy.deepcopy(self.repo))
        if rest == "/actions/permissions/workflow":
            if method == "GET":
                return Response(200, dict(self.workflow_permissions))
            if self.org_policy_blocks and (body or {}).get("can_approve_pull_request_reviews"):
                return Response(409, {"message": "organization policy"})
            self.workflow_permissions.update(body or {})
            return Response(204)
        if rest.startswith("/actions/variables"):
            name = rest[len("/actions/variables/"):] if rest.startswith("/actions/variables/") else (body or {}).get("name")
            if method == "GET":
                return Response(200, {"name": name, "value": self.variables[name]}) if name in self.variables else Response(404, {})
            self.variables[str(name)] = str((body or {}).get("value"))
            return Response(201 if method == "POST" else 204)
        if rest == "/rulesets" and method == "GET":
            return Response(200, [{"id": i, "name": r["name"]} for i, r in self.rulesets.items()])
        if rest == "/rulesets" and method == "POST":
            new_id = len(self.rulesets) + 1
            self.rulesets[new_id] = dict(copy.deepcopy(body), id=new_id)
            return Response(201, self.rulesets[new_id])
        if rest.startswith("/rulesets/"):
            rid = int(rest.rsplit("/", 1)[1])
            if method == "GET":
                return Response(200, copy.deepcopy(self.rulesets[rid]))
            self.rulesets[rid] = dict(copy.deepcopy(body), id=rid)
            return Response(200, self.rulesets[rid])
        if rest == "/pulls" and method == "GET":
            return Response(200, [p for p in self.pulls if p["state"] == "open"])
        if rest == "/pulls" and method == "POST":
            pull = {"number": 100 + len(self.pulls), "state": "open", "head": {"ref": (body or {}).get("head")},
                    "base": {"ref": (body or {}).get("base")}}
            self.pulls.append(pull)
            return Response(201, pull)
        return Response(404, {"message": f"unrouted {method} {route}"})
