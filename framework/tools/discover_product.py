#!/usr/bin/env python3
"""Discover a product across its repositories and propose its ProductRegistrations (#518).

Discovery first, interview second: for every repository (a local clone or ``owner/name``) this
reads GitHub's permanent ids and default branch, and scans the files for what the product is made of
(an SDP, DRAFT catalog objects, containers, languages, infrastructure, APIs). It then proposes one
ProductRegistration per repository (Option A in ``framework/docs/proposals/product-registration-model.md``),
all with the same ``name``, and lists only the questions it could not answer itself.

    discover_product.py --repo ../absence-api --repo example-org/absence-worker            # report only
    discover_product.py --repo ... --workspace . --owner-team absence --write             # write the files
    discover_product.py --repo ... --workspace . --owner-team absence --write --open-pr   # and one pull request

Nothing is written without ``--write``. A repository that already has a registration is left as it
is, so a rerun only adds what is missing. ``--open-pr`` never force-pushes: it stops when its branch
already exists on the remote.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

TOOLS_ROOT = Path(__file__).resolve().parent
if str(TOOLS_ROOT) not in sys.path:
    sys.path.insert(0, str(TOOLS_ROOT))

import registration_policy as rp  # noqa: E402
from bootstrap_github import GhClient, Response, subprocess_runner  # noqa: E402
from uid_utils import generate_uid  # noqa: E402

REGISTRATION_DIR = Path("catalog/engineering/product-registrations")
SDP_PATH = ".draft/sdp.yaml"
SKIP_DIRS = {".git", "node_modules", "vendor", ".venv", "venv", "dist", "build", "target", "__pycache__"}
MAX_FILES = 20000

# What a file says about a repository: (glob on the repository-relative path, signal).
SIGNALS = (
    (SDP_PATH, "draft-sdp"),
    (".draft/catalog/*", "draft-catalog"),
    ("Dockerfile", "container-image"), ("*/Dockerfile", "container-image"), ("*.dockerfile", "container-image"),
    ("docker-compose*.y*ml", "compose"), ("compose.y*ml", "compose"),
    ("package.json", "node"), ("*/package.json", "node"),
    ("pyproject.toml", "python"), ("requirements*.txt", "python"), ("setup.py", "python"),
    ("go.mod", "go"), ("pom.xml", "jvm"), ("build.gradle*", "jvm"), ("*.csproj", "dotnet"), ("Cargo.toml", "rust"),
    ("*.tf", "terraform"), ("Chart.yaml", "helm"), ("*/Chart.yaml", "helm"), ("kustomization.y*ml", "kubernetes"),
    ("*/kustomization.y*ml", "kubernetes"), ("serverless.y*ml", "serverless"), ("template.y*ml", "aws-sam"),
    ("cdk.json", "aws-cdk"), ("openapi*.y*ml", "openapi"), ("*/openapi*.y*ml", "openapi"), ("openapi*.json", "openapi"),
    ("*.proto", "grpc"), (".github/workflows/*.y*ml", "github-actions"),
)

Run = Callable[..., "subprocess.CompletedProcess[str]"]


class DiscoveryError(RuntimeError):
    pass


@dataclass
class RepoFinding:
    source: str
    repository: str = ""
    url: str = ""
    id: Optional[int] = None
    owner_id: Optional[int] = None
    default_branch: str = ""
    archived: bool = False
    signals: List[str] = field(default_factory=list)
    problems: List[str] = field(default_factory=list)

    @property
    def has_sdp(self) -> bool:
        return "draft-sdp" in self.signals

    @property
    def name(self) -> str:
        return self.repository.split("/")[-1]


@dataclass
class Proposal:
    product: str
    primary: str
    repositories: List[RepoFinding]
    registrations: Dict[str, Dict[str, Any]] = field(default_factory=dict)  # relative path -> object
    existing: Dict[str, str] = field(default_factory=dict)                  # repository -> existing file
    questions: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def as_json(self) -> Dict[str, Any]:
        data = asdict(self)
        for repo, finding in zip(data["repositories"], self.repositories):
            repo["hasSdp"] = finding.has_sdp
        return data


def signals_for(paths: List[str]) -> List[str]:
    found = []
    for path in paths:
        for pattern, signal in SIGNALS:
            if signal not in found and fnmatch.fnmatch(path, pattern):
                found.append(signal)
    return sorted(found)


def local_paths(root: Path) -> List[str]:
    paths: List[str] = []
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(files):
            paths.append((Path(current) / name).relative_to(root).as_posix())
            if len(paths) >= MAX_FILES:
                return paths
    return paths


def git_remote(root: Path, run: Run) -> str:
    proc = run(["git", "-C", str(root), "config", "--get", "remote.origin.url"])
    import sdp_sync

    repository = sdp_sync.normalize_github_url(proc.stdout.strip()) if proc.returncode == 0 else None
    if not repository:
        raise DiscoveryError(f"{root} has no GitHub remote named origin; pass the repository as OWNER/NAME instead")
    return repository


def remote_paths(client: Any, repository: str, branch: str) -> List[str]:
    response: Response = client.api("GET", f"/repos/{repository}/git/trees/{branch}?recursive=1")
    if not response.ok or not isinstance(response.data, dict):
        return []
    return [item["path"] for item in response.data.get("tree", []) if item.get("type") == "blob" and "path" in item]


def inspect(source: str, client: Any, run: Run = subprocess_runner) -> RepoFinding:
    finding = RepoFinding(source=source)
    local = Path(source).expanduser()
    if local.is_dir():
        finding.repository = git_remote(local, run)
    elif source.count("/") == 1 and not source.startswith((".", "/")):
        finding.repository = source
    else:
        raise DiscoveryError(f"{source} is neither a local clone nor OWNER/NAME")
    response = client.api("GET", f"/repos/{finding.repository}")
    if not response.ok or not isinstance(response.data, dict):
        finding.problems.append(f"GitHub did not return {finding.repository} (HTTP {response.status}); its ids cannot be pinned")
        return finding
    data = response.data
    finding.repository = str(data.get("full_name") or finding.repository)
    finding.url = str(data.get("html_url") or f"https://github.com/{finding.repository}")
    finding.id = data.get("id")
    finding.owner_id = (data.get("owner") or {}).get("id")
    finding.default_branch = str(data.get("default_branch") or "main")
    finding.archived = bool(data.get("archived"))
    if finding.archived:
        finding.problems.append(f"{finding.repository} is archived; it cannot push a sync")
    paths = local_paths(local) if local.is_dir() else remote_paths(client, finding.repository, finding.default_branch)
    finding.signals = signals_for(paths)
    return finding


def humanize(name: str) -> str:
    return " ".join(part.capitalize() for part in rp.slug(name).split("-") if part)


def existing_registrations(workspace: Optional[Path]) -> Dict[str, tuple]:
    """repository (lowercase owner/name) -> (relative file, registration) already in the workspace."""
    if workspace is None:
        return {}
    import sdp_sync

    found: Dict[str, tuple] = {}
    for path, obj in sdp_sync._read_objects(workspace / "catalog"):
        if obj.get("type") != "product_registration":
            continue
        repo = obj.get("repository") if isinstance(obj.get("repository"), dict) else {}
        key = sdp_sync.normalize_github_url(repo.get("url"))
        if key:
            found[key] = (path.relative_to(workspace).as_posix(), obj)
    return found


def propose(findings: List[RepoFinding], *, product: Optional[str] = None, primary: Optional[str] = None,
            owner_team: Optional[str] = None, owner_contact: Optional[str] = None, workspace: Optional[Path] = None,
            policy: rp.Policy = rp.DEFAULT_POLICY, uid_source: Callable[[set], str] = generate_uid) -> Proposal:
    if not findings:
        raise DiscoveryError("name at least one repository")
    names = {f.repository.lower(): f for f in findings}
    if len(names) != len(findings):
        raise DiscoveryError("a repository is listed twice")
    questions: List[str] = []
    with_sdp = [f for f in findings if f.has_sdp]
    if primary:
        chosen = next((f for f in findings if primary.lower() in (f.repository.lower(), f.name.lower())), None)
        if chosen is None:
            raise DiscoveryError(f"--primary {primary} is not one of the repositories")
    elif len(with_sdp) == 1:
        chosen = with_sdp[0]
    else:
        chosen = findings[0]
        reason = "none has" if not with_sdp else f"{len(with_sdp)} have"
        questions.append(f"Which repository is the primary (holds {SDP_PATH})? {reason} one; proposing {chosen.repository}.")
    proposal = Proposal(product=product or humanize(chosen.name), primary=chosen.repository, repositories=findings)
    if not product:
        questions.append(f"Is the product called '{proposal.product}'? (from the primary repository's name)")
    if not owner_team:
        questions.append("Which team owns the product (owner.team), and how is it reached (owner.contact)?")
    existing = existing_registrations(workspace)
    used = {str(obj.get("uid")) for _, obj in existing.values() if obj.get("uid")}
    for finding in findings:
        proposal.warnings.extend(finding.problems)
        known = existing.get(finding.repository.lower())
        if known:
            proposal.existing[finding.repository] = known[0]
            if known[1].get(rp.GROUP_FIELD) != proposal.product:
                proposal.warnings.append(f"{finding.repository} is already registered in {known[0]} as "
                                         f"'{known[1].get(rp.GROUP_FIELD)}', not '{proposal.product}'; it is left unchanged")
            continue
        if finding.id is None or finding.owner_id is None:
            continue  # cannot be pinned; already reported in problems
        uid = uid_source(used)
        used.add(uid)
        registration: Dict[str, Any] = {
            "schemaVersion": "1.0", "uid": uid, "type": "product_registration", rp.GROUP_FIELD: proposal.product,
            "status": policy.new_status, "catalogStatus": "complete",
            "owner": {"team": owner_team or "TODO-team", **({"contact": owner_contact} if owner_contact else {})},
            "repository": {"provider": "github", "url": finding.url, "defaultBranch": finding.default_branch,
                           "id": finding.id, "ownerId": finding.owner_id},
        }
        if finding.repository == chosen.repository or finding.has_sdp:
            registration["sdpManifest"] = {"mode": "git", "path": SDP_PATH, "branch": finding.default_branch}
        path = REGISTRATION_DIR / rp.registration_file_name(proposal.product, finding.name, finding is chosen)
        proposal.registrations[path.as_posix()] = registration
    proposal.questions = questions
    return proposal


def write(proposal: Proposal, workspace: Path) -> List[str]:
    import yaml

    if any(q.startswith("Which team owns") for q in proposal.questions):
        raise DiscoveryError("pass --owner-team before --write: the registration's owner cannot be inferred")
    written = []
    for relative, registration in proposal.registrations.items():
        target = workspace / relative
        if target.exists():
            raise DiscoveryError(f"{relative} already exists and registers another repository; rename one of them")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(yaml.safe_dump(registration, sort_keys=False), encoding="utf-8")
        written.append(relative)
    return written


def pr_body(proposal: Proposal, policy: rp.Policy) -> str:
    lines = [f"Registers **{proposal.product}**: one ProductRegistration per repository, all with the same `name`.", "",
             "| Repository | File | repository.id | ownerId | Signals |", "|---|---|---|---|---|"]
    signals = {f.url: ", ".join(f.signals) for f in proposal.repositories}
    for relative, reg in proposal.registrations.items():
        repo = reg["repository"]
        lines.append(f"| {repo['url']} | `{relative}` | {repo['id']} | {repo['ownerId']} | {signals.get(repo['url'], '')} |")
    lines += ["", f"Primary (SDP) repository: {proposal.primary}.",
              f"Each file has `status: {policy.new_status}`. Approving this pull request registers the product; "
              "set `status: active` on each file (here or right after) to let its syncs in."]
    if proposal.existing:
        lines += ["", "Already registered, unchanged: " + ", ".join(f"{k} (`{v}`)" for k, v in proposal.existing.items())]
    if proposal.warnings:
        lines += ["", "Warnings:"] + [f"- {w}" for w in proposal.warnings]
    return "\n".join(lines) + "\n"


def open_pr(proposal: Proposal, workspace: Path, files: List[str], policy: rp.Policy, run: Run = subprocess_runner) -> str:
    branch = f"draft-register/{rp.slug(proposal.product)}"

    def git(*args: str) -> "subprocess.CompletedProcess[str]":
        proc = run(["git", "-C", str(workspace), *args])
        if proc.returncode != 0:
            raise DiscoveryError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
        return proc

    if run(["git", "-C", str(workspace), "ls-remote", "--exit-code", "--heads", "origin", branch]).returncode == 0:
        raise DiscoveryError(f"branch {branch} already exists on origin; finish or close its pull request first")
    git("switch", "-c", branch)
    git("add", "--", *files)
    git("commit", "-m", f"Register {proposal.product} ({len(files)} repositories)")
    git("push", "-u", "origin", branch)
    proc = run(["gh", "pr", "create", "--head", branch, "--title", f"Register {proposal.product}", "--body-file", "-"],
               input=pr_body(proposal, policy))
    if proc.returncode != 0:
        raise DiscoveryError(f"gh pr create failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def report(proposal: Proposal) -> str:
    lines = [f"Product: {proposal.product}  (primary repository: {proposal.primary})", ""]
    for finding in proposal.repositories:
        pins = f"id {finding.id}, ownerId {finding.owner_id}" if finding.id else "ids unknown"
        lines.append(f"- {finding.repository}: {pins}, branch {finding.default_branch or '?'}; "
                     f"signals: {', '.join(finding.signals) or 'none'}")
    lines.append("")
    lines += [f"Would add {path}" for path in proposal.registrations] or ["Nothing to add."]
    lines += [f"Already registered: {repo} ({path})" for repo, path in proposal.existing.items()]
    lines += [f"Warning: {w}" for w in proposal.warnings]
    lines += [f"Question: {q}" for q in proposal.questions]
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None, client: Any = None, run: Run = subprocess_runner) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", action="append", required=True, help="a local clone or OWNER/NAME; repeat per repository")
    parser.add_argument("--name", help="product name (default: the primary repository's name)")
    parser.add_argument("--primary", help="the repository that holds .draft/sdp.yaml when discovery cannot tell")
    parser.add_argument("--owner-team")
    parser.add_argument("--owner-contact")
    parser.add_argument("--workspace", type=Path, help="the drafting table clone (needed for --write)")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--open-pr", action="store_true", help="commit the files on a new branch and open one pull request")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    client = client or GhClient(run=run)
    workspace = args.workspace.resolve() if args.workspace else None
    policy, problems = rp.load_policy(workspace) if workspace else (rp.DEFAULT_POLICY, [])
    try:
        if problems:
            raise DiscoveryError("; ".join(problems))
        findings = [inspect(source, client, run) for source in args.repo]
        proposal = propose(findings, product=args.name, primary=args.primary, owner_team=args.owner_team,
                           owner_contact=args.owner_contact, workspace=workspace, policy=policy)
        print(json.dumps(proposal.as_json(), indent=2) if args.json else report(proposal))
        if args.write or args.open_pr:
            if workspace is None:
                raise DiscoveryError("--write needs --workspace")
            files = write(proposal, workspace)
            print("\n".join(f"Wrote {f}" for f in files) or "Nothing new to write.")
            if args.open_pr and files:
                print(f"Opened {open_pr(proposal, workspace, files, policy, run)}")
    except DiscoveryError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
