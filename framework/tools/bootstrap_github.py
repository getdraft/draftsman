#!/usr/bin/env python3
"""GitHub access for the drafting table bootstrap (bootstrap_preflight.py, bootstrap_table.py).

Everything goes through one call, ``api(method, path, body)``, so tests replace GitHub with an
in-memory fake and no test ever reaches github.com. The real client runs ``gh api`` with the
signed-in user's credentials; the bootstrap never reads or stores that token.

Secrets are sent through ``gh secret set`` on standard input, which encrypts them for the
repository or organization. A secret value is never placed on a command line, logged or returned.
"""
from __future__ import annotations

import json
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def subprocess_runner(args: List[str], input: Optional[str] = None) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(args, input=input, capture_output=True, text=True, check=False)


class GitHubError(RuntimeError):
    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class Response:
    status: int
    data: Any = None
    headers: Dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def require(self, what: str) -> Any:
        if not self.ok:
            detail = self.data.get("message") if isinstance(self.data, dict) else ""
            raise GitHubError(f"{what} failed: HTTP {self.status}{': ' + detail if detail else ''}", self.status)
        return self.data


def parse_include_output(text: str) -> Response:
    """Parse ``gh api --include`` output: status line, headers, blank line, JSON body."""
    head, _, body = text.replace("\r\n", "\n").partition("\n\n")
    lines = head.split("\n")
    status = 0
    if lines and lines[0].startswith("HTTP/"):
        parts = lines[0].split()
        if len(parts) > 1 and parts[1].isdigit():
            status = int(parts[1])
    headers: Dict[str, str] = {}
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if sep:
            headers[name.strip().lower()] = value.strip()
    body = body.strip()
    data: Any = None
    if body:
        try:
            data = json.loads(body)
        except ValueError:
            data = body
    return Response(status, data, headers)


class GhClient:
    """GitHub through the ``gh`` CLI. ``run`` is injectable for tests."""

    def __init__(self, run: Runner = subprocess_runner, gh: str = "gh", api_url: str = "https://api.github.com",
                 opener: Any = None) -> None:
        self.run = run
        self.gh = gh
        self.api_url = api_url.rstrip("/")
        self.opener = opener or urllib.request.urlopen

    def api(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Response:
        args = [self.gh, "api", "--include", "--method", method, path.lstrip("/"),
                "-H", "Accept: application/vnd.github+json", "-H", "X-GitHub-Api-Version: 2022-11-28"]
        payload = None
        if body is not None:
            args += ["--input", "-"]
            payload = json.dumps(body)
        proc = self.run(args, input=payload)
        response = parse_include_output(proc.stdout or "")
        if response.status == 0:
            raise GitHubError(f"gh api {method} {path} did not return an HTTP response: {(proc.stderr or '').strip()[:200]}")
        return response

    def app_api(self, token: str, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Response:
        """Call GitHub as an App (JWT) or an installation (token). The token goes in a header, never on argv."""
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(f"{self.api_url}/{path.lstrip('/')}", data=data, method=method, headers={
            "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "draft-bootstrap"})
        try:
            with self.opener(request, timeout=30) as reply:
                raw = reply.read().decode("utf-8")
                status = reply.status
        except urllib.error.HTTPError as exc:
            raw, status = exc.read().decode("utf-8", "replace"), exc.code
        except urllib.error.URLError as exc:
            raise GitHubError(f"could not reach {self.api_url}: {exc.reason}") from None
        try:
            parsed: Any = json.loads(raw) if raw.strip() else None
        except ValueError:
            parsed = raw
        return Response(status, parsed)

    def set_secret(self, name: str, value: str, repo: Optional[str] = None, org: Optional[str] = None,
                   visibility: Optional[str] = None, repos: Optional[List[str]] = None) -> None:
        """Set an Actions secret from standard input. The value never appears in arguments or output."""
        if bool(repo) == bool(org):
            raise ValueError("set_secret needs exactly one of repo or org")
        args = [self.gh, "secret", "set", name, "--app", "actions"]
        if repo:
            args += ["--repo", repo]
        else:
            args += ["--org", str(org), "--visibility", visibility or "private"]
            if repos:
                args += ["--repos", ",".join(repos)]
        proc = self.run(args, input=value)
        if proc.returncode != 0:
            where = repo or f"organization {org}"
            raise GitHubError(f"setting secret {name} on {where} failed (gh exit {proc.returncode})")

    def tool_available(self, command: List[str]) -> bool:
        try:
            return self.run(command).returncode == 0
        except OSError:
            return False
