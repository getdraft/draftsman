#!/usr/bin/env python3
"""The dispatch and receiver GitHub Apps for a drafting table (bootstrap_table.py, step "apps").

Each App is created from a manifest, so the person only reviews and clicks: GitHub shows what the
App may do, the person creates it, and GitHub hands back the App id and a private key once. The key
goes straight into Actions secrets (``gh secret set`` on standard input) and is then dropped; it is
never written to disk or printed. Then the person installs the App on the drafting table only, and
the bootstrap confirms, as the App, that the installation covers exactly that one repository.

The bootstrap stops before each GitHub screen and explains it in plain words.
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import secrets as _secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

DISPATCH = "dispatch"
RECEIVER = "receiver"
KINDS = (DISPATCH, RECEIVER)
PERMISSIONS = {DISPATCH: {"contents": "write"}, RECEIVER: {"contents": "write", "pull_requests": "write"}}
SECRET_NAMES = {DISPATCH: ("DRAFT_APP_ID", "DRAFT_APP_PRIVATE_KEY"), RECEIVER: ("DRAFT_RECEIVER_APP_ID", "DRAFT_RECEIVER_APP_PRIVATE_KEY")}
CENTRAL_REPO_SECRET = "DRAFT_CENTRAL_REPO_NAME"
MAX_APP_NAME = 34  # GitHub's limit for an App name
PURPOSE = {
    DISPATCH: "Product repositories use it to tell the drafting table that their architecture files changed, and to read "
              "the result. It can read and write repository contents, nothing else, and only on the drafting table. "
              "It must never bypass review.",
    RECEIVER: "The drafting table's own workflows use it to push sync branches, open sync pull requests and merge them "
              "after validation passes. It can read and write contents and pull requests, only on the drafting table. "
              "Its key stays on the drafting table.",
}


class AppError(RuntimeError):
    pass


def default_app_name(owner: str, kind: str) -> str:
    return f"{owner} DRAFT {kind.capitalize()}"


def check_app_name(name: str) -> str:
    name = name.strip()
    if not name or len(name) > MAX_APP_NAME:
        raise AppError(f"GitHub App names are 1 to {MAX_APP_NAME} characters; {name!r} is not. Pass --{{dispatch,receiver}}-app-name.")
    return name


def manifest(kind: str, name: str, table_url: str, redirect_url: str) -> Dict[str, Any]:
    return {
        "name": check_app_name(name),
        "url": table_url,
        "description": f"DRAFT {kind} App. {PURPOSE[kind]}",
        "hook_attributes": {"url": table_url, "active": False},
        "redirect_url": redirect_url,
        "public": False,
        "default_permissions": dict(PERMISSIONS[kind]),
        "default_events": [],
    }


def new_app_url(owner: str, owner_is_org: bool, state: str) -> str:
    base = f"https://github.com/organizations/{owner}/settings/apps/new" if owner_is_org else "https://github.com/settings/apps/new"
    return f"{base}?state={state}"


# --------------------------------------------------------------------------- RS256 for the App JWT (no files, no openssl)

def _der(buf: bytes, i: int) -> Tuple[int, bytes, int]:
    tag = buf[i]
    length = buf[i + 1]
    i += 2
    if length & 0x80:
        count = length & 0x7F
        length = int.from_bytes(buf[i:i + count], "big")
        i += count
    return tag, buf[i:i + length], i + length


def load_rsa_private_key(pem: str) -> Tuple[int, int]:
    """(n, d) from a PKCS#1 ("RSA PRIVATE KEY", what GitHub issues) or PKCS#8 ("PRIVATE KEY") PEM."""
    lines = [line.strip() for line in pem.strip().splitlines()]
    if len(lines) < 3 or not lines[0].startswith("-----BEGIN") or not lines[-1].startswith("-----END"):
        raise AppError("the App private key is not a PEM file")
    der = base64.b64decode("".join(lines[1:-1]))
    tag, body, _ = _der(der, 0)
    if tag != 0x30:
        raise AppError("the App private key is not an RSA key")
    if "BEGIN PRIVATE KEY" in lines[0]:  # PKCS#8: version, algorithm, OCTET STRING(RSAPrivateKey)
        _, _, i = _der(body, 0)
        _, _, i = _der(body, i)
        _, inner, _ = _der(body, i)
        tag, body, _ = _der(inner, 0)
    values: List[int] = []
    i = 0
    while i < len(body) and len(values) < 4:
        tag, value, i = _der(body, i)
        values.append(int.from_bytes(value, "big"))
    if len(values) < 4:
        raise AppError("the App private key is not an RSA key")
    return values[1], values[3]


_SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


def rs256_sign(pem: str, data: bytes) -> bytes:
    n, d = load_rsa_private_key(pem)
    k = (n.bit_length() + 7) // 8
    digest = _SHA256_PREFIX + hashlib.sha256(data).digest()
    encoded = b"\x00\x01" + b"\xff" * (k - len(digest) - 3) + b"\x00" + digest
    return pow(int.from_bytes(encoded, "big"), d, n).to_bytes(k, "big")


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def app_jwt(app_id: int, pem: str, now: Optional[float] = None) -> str:
    issued = int(now if now is not None else time.time()) - 60
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    claims = _b64url(json.dumps({"iat": issued, "exp": issued + 540, "iss": str(app_id)}, separators=(",", ":")).encode())
    signing_input = f"{header}.{claims}".encode("ascii")
    return f"{header}.{claims}.{_b64url(rs256_sign(pem, signing_input))}"


# --------------------------------------------------------------------------- the person in the loop

class ConsolePrompter:
    """Explains each GitHub screen in the terminal, opens it in the browser, and waits for the person."""

    def explain(self, title: str, lines: List[str]) -> None:
        print(f"\n== {title} ==")
        for line in lines:
            print(f"  {line}")

    def confirm(self, question: str) -> bool:
        try:
            return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
        except EOFError:
            return False

    def open_url(self, url: str) -> None:
        print(f"  Opening {url}")
        try:
            webbrowser.open(url)
        except webbrowser.Error:
            pass

    def wait(self, message: str) -> None:
        try:
            input(f"{message} Press Enter when done. ")
        except EOFError:
            pass


def browser_manifest_code(prompter: Any, app_manifest: Dict[str, Any], post_url: str, port: int = 0,
                          timeout: float = 900) -> str:
    """Serve a page on 127.0.0.1 that posts the manifest to GitHub, and catch the redirect's code."""
    state = post_url.rsplit("state=", 1)[1]
    found: Dict[str, str] = {}
    pages: Dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server API
            url = urlparse(self.path)
            query = parse_qs(url.query)
            if url.path == "/callback" and query.get("state", [""])[0] == state and query.get("code"):
                found["code"] = query["code"][0]
                body = "The App was created. You can close this tab and return to the terminal."
            elif url.path == "/":
                body = pages["start"]
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode("utf-8"))

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", port), Handler)
    app_manifest = dict(app_manifest, redirect_url=f"http://127.0.0.1:{server.server_port}/callback")
    pages["start"] = ("<!doctype html><title>Create the DRAFT App</title><body onload='document.forms[0].submit()'>"
                      f"<form action='{html.escape(post_url)}' method='post'>"
                      f"<input type='hidden' name='manifest' value='{html.escape(json.dumps(app_manifest))}'>"
                      "<noscript><button>Continue to GitHub</button></noscript></form></body>")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        prompter.open_url(f"http://127.0.0.1:{server.server_port}/")
        deadline = time.time() + timeout
        while "code" not in found and time.time() < deadline:
            time.sleep(0.2)
    finally:
        server.shutdown()
        server.server_close()
    if "code" not in found:
        raise AppError("GitHub did not send the App back before the timeout; run the bootstrap again")
    return found["code"]


# --------------------------------------------------------------------------- create, store, install, verify

def create_app(client: Any, prompter: Any, code_source: Callable[..., str], kind: str, name: str, owner: str,
               owner_is_org: bool, table_url: str) -> Dict[str, Any]:
    prompter.explain(f"Create the {kind} App", [
        f"GitHub will show a page to create a GitHub App named \"{name}\", owned by {owner if owner_is_org else 'your account'}.",
        PURPOSE[kind],
        "Permissions it asks for: " + ", ".join(f"{k.replace('_', ' ')}: read and write" for k in PERMISSIONS[kind])
        + ". No organization permissions, no webhooks, no events.",
        "Click \"Create GitHub App\". GitHub then sends you back here, and the App's key goes straight into Actions secrets.",
    ])
    if not prompter.confirm(f"Open GitHub to create the {kind} App?"):
        raise AppError(f"stopped before creating the {kind} App")
    state = _secrets.token_urlsafe(16)
    app_manifest = manifest(kind, name, table_url, redirect_url="")
    code = code_source(app_manifest, new_app_url(owner, owner_is_org, state))
    converted = client.api("POST", f"/app-manifests/{code}/conversions").require(f"creating the {kind} App")
    return {"id": int(converted["id"]), "slug": str(converted["slug"]), "pem": str(converted["pem"])}


def store_secrets(client: Any, kind: str, app_id: int, pem: str, table_repo: str, table: str, scope: str,
                  owner: str, visibility: str, product_repos: Tuple[str, ...]) -> str:
    id_name, key_name = SECRET_NAMES[kind]
    if kind == RECEIVER:
        client.set_secret(id_name, str(app_id), repo=table_repo)
        client.set_secret(key_name, pem, repo=table_repo)
        return f"set {id_name} and {key_name} on {table_repo}"
    if scope == "org":
        names = [full.split("/", 1)[1] for full in product_repos] if visibility == "selected" else None
        for secret, value in ((id_name, str(app_id)), (key_name, pem), (CENTRAL_REPO_SECRET, table)):
            client.set_secret(secret, value, org=owner, visibility=visibility, repos=names)
        return f"set {id_name}, {key_name} and {CENTRAL_REPO_SECRET} as {visibility} organization secrets of {owner}"
    for full in product_repos:
        for secret, value in ((id_name, str(app_id)), (key_name, pem), (CENTRAL_REPO_SECRET, table)):
            client.set_secret(secret, value, repo=full)
    if not product_repos:
        return ("no product repository was named, so the dispatch secrets are not set yet; when a team registers, "
                "generate a new private key for the App and run the bootstrap with --product-repo and --dispatch-key-file")
    return f"set {id_name}, {key_name} and {CENTRAL_REPO_SECRET} on {', '.join(product_repos)}"


def install_app(prompter: Any, kind: str, slug: str, table_repo: str) -> None:
    prompter.explain(f"Install the {kind} App", [
        f"GitHub will show the install page for {slug}.",
        f"Choose \"Only select repositories\" and pick {table_repo} only. Do not choose \"All repositories\".",
        "If your organization only lets owners install Apps, the button says \"Request\": an owner then approves it "
        "under Settings > GitHub Apps > Pending requests, and you run the bootstrap again.",
    ])
    prompter.open_url(f"https://github.com/apps/{slug}/installations/new")
    prompter.wait(f"Install {slug} on {table_repo}.")


def verify_installation(client: Any, kind: str, app_id: int, pem: str, owner: str, table: str,
                        wait_seconds: float = 0, poll: float = 5) -> Tuple[str, str]:
    """As the App: find its installation on ``owner`` and check it covers exactly the drafting table."""
    deadline = time.time() + wait_seconds
    installation = None
    while True:
        token = app_jwt(app_id, pem)
        listing = client.app_api(token, "GET", "/app/installations?per_page=100").require(f"listing the {kind} App's installations")
        installation = next((i for i in listing or [] if str((i.get("account") or {}).get("login", "")).lower() == owner.lower()), None)
        if installation is not None or time.time() >= deadline:
            break
        time.sleep(poll)
    if installation is None:
        return "waiting", (f"the {kind} App is not installed on {owner} yet (or an owner has not approved the request); "
                           "install it on the drafting table only, then run the bootstrap again")
    granted = installation.get("permissions") or {}
    extra = sorted(k for k, v in granted.items() if k != "metadata" and PERMISSIONS[kind].get(k) != v)
    if extra:
        return "failed", f"the {kind} App's installation has permissions it should not: {', '.join(extra)}"
    if installation.get("repository_selection") != "selected":
        return "failed", f"the {kind} App is installed on all repositories of {owner}; change it to only {table}"
    access = client.app_api(app_jwt(app_id, pem), "POST", f"/app/installations/{installation['id']}/access_tokens")
    repo_token = access.require(f"checking the {kind} App's repositories")["token"]
    repos = client.app_api(repo_token, "GET", "/installation/repositories?per_page=100").require("listing repositories")
    names = sorted(str(r.get("name")) for r in (repos or {}).get("repositories", []))
    if names != [table]:
        return "failed", f"the {kind} App is installed on {', '.join(names) or 'no repositories'}; it must be on {table} only"
    return "done", f"the {kind} App is installed on {owner}/{table} only, with {', '.join(sorted(PERMISSIONS[kind]))} write"
