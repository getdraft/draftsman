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
                 tools: Tuple[str, ...] = ("git", "gh")) -> None:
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


class AppGitHub(TableGitHub):
    """TableGitHub plus App endpoints: manifest conversion and calls made as an App or installation."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.apps: Dict[str, Dict[str, Any]] = {}        # code -> conversion
        self.installations: Dict[int, Dict[str, Any]] = {}  # app id -> installation
        self.app_calls: List[Tuple[str, str]] = []
        self.manifests: List[Tuple[Dict[str, Any], str]] = []
        self.next_app = 9000

    def offer_app(self, code: str, slug: str, pem: str) -> None:
        self.next_app += 1
        self.apps[code] = {"id": self.next_app, "slug": slug, "pem": pem, "client_secret": "not-for-storage",
                           "webhook_secret": None, "owner": {"login": self.owner}}

    def install(self, app_id: int, repos: List[str], selection: str = "selected", permissions: Optional[Dict[str, str]] = None) -> None:
        self.installations[app_id] = {"id": app_id * 10, "account": {"login": self.owner}, "repository_selection": selection,
                                      "permissions": permissions or {}, "repos": repos}

    def api(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Response:
        if method.upper() == "POST" and path.startswith("/app-manifests/") and path.endswith("/conversions"):
            self.calls.append(("POST", path, None))
            code = path.split("/")[2]
            return Response(201, copy.deepcopy(self.apps[code])) if code in self.apps else Response(404, {"message": "Not Found"})
        if method.upper() == "GET" and path.startswith("/apps/"):
            self.calls.append(("GET", path, None))
            slug = path.split("/")[2]
            found = next((a for a in self.apps.values() if a["slug"] == slug), None)
            return Response(200, {"id": found["id"], "slug": slug}) if found else Response(404, {"message": "Not Found"})
        if method.upper() == "GET" and "/actions/secrets/" in path:
            self.calls.append(("GET", path, None))
            where, name = path.split("/actions/secrets/")
            key = where.replace("/repos/", "").replace("/orgs/", "org:")
            return Response(200, {"name": name}) if name in self.secrets.get(key, {}) else Response(404, {})
        return super().api(method, path, body)

    def app_api(self, token: str, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Response:
        self.app_calls.append((method, path))
        if path.startswith("/app/installations?"):
            app_id = self._jwt_app(token)
            found = self.installations.get(app_id)
            return Response(200, [found] if found else [])
        if path.startswith("/app/installations/") and path.endswith("/access_tokens"):
            install_id = int(path.split("/")[3])
            return Response(201, {"token": f"installation-{install_id}"})
        if path.startswith("/installation/repositories"):
            install_id = int(token.split("-")[1])
            found = next(i for i in self.installations.values() if i["id"] == install_id)
            return Response(200, {"repositories": [{"name": r} for r in found["repos"]]})
        return Response(404, {"message": "Not Found"})

    @staticmethod
    def _jwt_app(token: str) -> int:
        import base64
        import json as _json
        claims = token.split(".")[1]
        claims += "=" * (-len(claims) % 4)
        return int(_json.loads(base64.urlsafe_b64decode(claims))["iss"])


def _der_int(value: int) -> bytes:
    raw = value.to_bytes(max(1, (value.bit_length() + 8) // 8), "big")
    return b"\x02" + _der_len(len(raw)) + raw


def _der_len(length: int) -> bytes:
    if length < 0x80:
        return bytes([length])
    raw = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def _test_key() -> Tuple[int, int, int]:
    import json as _json

    key = _json.loads((Path(__file__).resolve().parent / "fixtures" / "sdp_sync" / "oidc_test_key.json").read_text(encoding="utf-8"))
    return int(key["n"], 16), int(key["e"], 16), int(key["d"], 16)


def test_private_key_pem() -> str:
    """A PKCS#1 PEM built from the repository's OIDC test key. Test-only; trusted by nothing real."""
    import base64

    n, e, d = _test_key()
    body = b"".join(_der_int(v) for v in (0, n, e, d, 1, 1, 1, 1, 1))
    der = b"\x30" + _der_len(len(body)) + body
    text = base64.b64encode(der).decode("ascii")
    lines = [text[i:i + 64] for i in range(0, len(text), 64)]
    return "-----BEGIN RSA PRIVATE KEY-----\n" + "\n".join(lines) + "\n-----END RSA PRIVATE KEY-----\n"


def test_public_key() -> Tuple[int, int]:
    n, e, _ = _test_key()
    return n, e


class FakePrompter:
    """Says yes at every consent point and, when asked to wait for an install, installs the App as told."""

    def __init__(self, fake: "AppGitHub", install_on: Optional[List[str]] = None, selection: str = "selected",
                 decline: bool = False) -> None:
        self.fake, self.install_on, self.selection, self.decline = fake, install_on, selection, decline
        self.explained: List[Tuple[str, List[str]]] = []
        self.opened: List[str] = []

    def explain(self, title: str, lines: List[str]) -> None:
        self.explained.append((title, lines))

    def confirm(self, question: str) -> bool:
        return not self.decline

    def open_url(self, url: str) -> None:
        self.opened.append(url)

    def wait(self, message: str) -> None:
        if self.install_on is None:
            return
        slug = self.opened[-1].split("/apps/")[1].split("/")[0]
        app = next(a for a in self.fake.apps.values() if a["slug"] == slug)
        kind = "receiver" if slug.endswith("receiver") else "dispatch"
        perms = {"contents": "write", "metadata": "read"}
        if kind == "receiver":
            perms["pull_requests"] = "write"
        self.fake.install(app["id"], self.install_on or [self.fake.table], self.selection, perms)


def manifest_codes(fake: "AppGitHub", pem: str) -> Callable[[Dict[str, Any], str], str]:
    """A code source that 'creates' the App on the fake GitHub, the way the browser round trip would."""
    def source(manifest: Dict[str, Any], post_url: str) -> str:
        kind = "receiver" if "Receiver" in manifest["name"] else "dispatch"
        code = f"code-{kind}"
        fake.offer_app(code, f"example-draft-{kind}", pem)
        fake.manifests.append((manifest, post_url))
        return code
    return source
