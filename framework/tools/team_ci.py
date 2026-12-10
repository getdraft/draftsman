#!/usr/bin/env python3
"""Team repository CI for DRAFT (#519): drift check, preview validation and the YAML pull request.

Runs in a product team's repository from ``templates/github/product-repo-draft-ci.yml.tmpl``:

* ``drift``: does this change touch the product's components without touching its DRAFT YAML
  (``.draft/sdp.yaml``, ``.draft/catalog/``)? On a pull request it flags that (a warning, or a failure
  in ``fail`` mode) unless the acknowledge label is on the pull request.
* ``preview``: what the drafting table's receiver would do with this commit. It packs the product's
  YAML, applies it to a scratch checkout of the drafting table the way ``sdp_sync.py receive`` stores a
  sync (registration and status, ownership, references), then runs the table's full ``validate.py``.
  The OIDC identity check is the receiver's alone and is not simulated.
* ``yaml-pr``: after a push to the default branch that changed components without YAML and without
  the acknowledge label, open the YAML pull request for team review: one branch ``draft-yaml/<sha>``
  that records the unreviewed change in ``.draft/review.yaml`` and asks the team to update the YAML on
  that branch (or merge it as is to record that the architecture did not change). While that pull
  request is open, later pushes add to it with a new commit; nothing is force-pushed.

Every tunable has a default here and can be set in the team repository's ``.draft/ci.yaml``.
Commits are authored as ``github-actions[bot]``, the same identity ``sdp_sync.py`` uses.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

TOOLS_ROOT = Path(__file__).resolve().parent
if str(TOOLS_ROOT) not in sys.path:
    sys.path.insert(0, str(TOOLS_ROOT))

import sdp_sync  # noqa: E402

CONFIG_PATH = ".draft/ci.yaml"
DEFAULTS: Dict[str, Any] = {
    # Paths whose change means the product's architecture may have changed.
    "componentPaths": [
        "src/**", "app/**", "apps/**", "lib/**", "services/**", "cmd/**", "internal/**", "api/**",
        "**/Dockerfile", "**/*.dockerfile", "**/docker-compose*.y*ml", "**/*.tf", "helm/**", "charts/**",
        "k8s/**", "deploy/**", "infra/**", "**/openapi*.y*ml", "**/openapi*.json", "**/*.proto",
        "**/package.json", "**/pyproject.toml", "**/go.mod", "**/pom.xml", "**/build.gradle*", "**/*.csproj",
    ],
    # Paths that never count, even inside a component path.
    "ignorePaths": ["**/*.md", "docs/**", "test/**", "tests/**", "**/__tests__/**", "**/*_test.*", "**/*.test.*", "**/*.spec.*"],
    # The product's DRAFT YAML: a change here is the matching update.
    "draftPaths": [".draft/sdp.yaml", ".draft/catalog/**"],
    "mode": "warn",                       # warn | fail (pull requests only; a push is never failed)
    "acknowledgeLabel": "draft-no-change",
    "reviewFile": ".draft/review.yaml",
    "yamlBranchPrefix": "draft-yaml/",
}
MODES = ("warn", "fail")
BOT_NAME, BOT_EMAIL = sdp_sync.BOT_NAME, sdp_sync.BOT_EMAIL
ZERO_SHA = "0" * 40

Run = Callable[..., "subprocess.CompletedProcess[str]"]


def default_run(args: List[str], input: Optional[str] = None, cwd: Optional[Path] = None) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(args, input=input, cwd=cwd, capture_output=True, text=True, check=False)


class CiError(RuntimeError):
    pass


def load_config(repo_root: Path) -> Dict[str, Any]:
    import yaml

    config = dict(DEFAULTS)
    path = repo_root / CONFIG_PATH
    if not path.is_file():
        return config
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise CiError(f"{CONFIG_PATH} must be a mapping")
    unknown = sorted(set(data) - set(DEFAULTS))
    if unknown:
        raise CiError(f"{CONFIG_PATH}: unknown key(s) {', '.join(unknown)}; known: {', '.join(DEFAULTS)}")
    for key, value in data.items():
        if isinstance(DEFAULTS[key], list) != isinstance(value, list) or (isinstance(value, list) and not all(isinstance(v, str) for v in value)):
            raise CiError(f"{CONFIG_PATH}: {key} must be {'a list of globs' if isinstance(DEFAULTS[key], list) else 'a string'}")
        config[key] = value
    if config["mode"] not in MODES:
        raise CiError(f"{CONFIG_PATH}: mode must be one of {', '.join(MODES)}")
    if not str(config["yamlBranchPrefix"]).endswith("/"):
        raise CiError(f"{CONFIG_PATH}: yamlBranchPrefix must end with '/'")
    return config


def glob_regex(pattern: str) -> "re.Pattern[str]":
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(f"^{out}$")


def matches(path: str, patterns: List[str]) -> bool:
    return any(glob_regex(p).match(path) for p in patterns)


@dataclass
class Drift:
    components: List[str] = field(default_factory=list)
    draft: List[str] = field(default_factory=list)
    acknowledged: bool = False

    @property
    def flagged(self) -> bool:
        return bool(self.components) and not self.draft and not self.acknowledged


def classify(paths: List[str], config: Dict[str, Any], labels: List[str] = ()) -> Drift:
    drift = Drift(acknowledged=config["acknowledgeLabel"] in labels)
    for path in sorted(set(paths)):
        if matches(path, config["draftPaths"]):
            drift.draft.append(path)
        elif matches(path, config["componentPaths"]) and not matches(path, config["ignorePaths"]):
            drift.components.append(path)
    return drift


def changed_paths(repo_root: Path, base: str, head: str, run: Run = default_run) -> List[str]:
    if not base or base == ZERO_SHA:
        args = ["git", "-C", str(repo_root), "diff-tree", "--root", "--no-commit-id", "-r", "--name-only", head]
    else:
        args = ["git", "-C", str(repo_root), "diff", "--name-only", f"{base}...{head}"]
    proc = run(args)
    if proc.returncode != 0 and args[3] == "diff":
        # The previous tip is gone (a force-push upstream): compare the head commit alone.
        return changed_paths(repo_root, "", head, run)
    if proc.returncode != 0:
        raise CiError(f"could not list the changed files ({' '.join(args[3:])}): {proc.stderr.strip()}")
    return [line for line in proc.stdout.splitlines() if line]


def drift_message(drift: Drift, config: Dict[str, Any]) -> str:
    if not drift.components:
        return "No component changes; DRAFT YAML is not affected."
    if drift.draft:
        return f"{len(drift.components)} component file(s) changed with DRAFT YAML updates ({', '.join(drift.draft)})."
    if drift.acknowledged:
        return f"{len(drift.components)} component file(s) changed; the '{config['acknowledgeLabel']}' label records that the architecture did not change."
    shown = ", ".join(drift.components[:10]) + (" …" if len(drift.components) > 10 else "")
    return (f"{len(drift.components)} component file(s) changed without a DRAFT YAML update: {shown}. "
            f"Update .draft/sdp.yaml or .draft/catalog/ in this pull request, or add the '{config['acknowledgeLabel']}' "
            "label if the architecture did not change.")


# --------------------------------------------------------------------------- preview


def preview(repo_root: Path, repository: str, table: Path, commit: str = "0" * 40, run: Run = default_run) -> Dict[str, Any]:
    """Apply this commit's YAML to a scratch copy of the drafting table as receive would, then validate it."""
    payload = sdp_sync.pack(repo_root, repository, commit, "refs/heads/preview", correlation_id="preview")
    with tempfile.TemporaryDirectory() as tmp:
        workspace = Path(tmp) / "table"
        shutil.copytree(table, workspace, ignore=shutil.ignore_patterns(".git"))
        try:
            registration = sdp_sync.find_registration(workspace, repository)
            warnings = sdp_sync.check_registration_status(workspace, registration)
            objects = {path: sdp_sync.parse_object(path, text) for path, text in sorted(payload["files"].items())}
            sdp_sync.check_ownership(workspace, repository, objects)
            sdp_sync.check_references(workspace, repository, objects)
        except sdp_sync.SyncError as exc:
            return {"status": "rejected", "message": str(exc), "validation": ""}
        folder = workspace / sdp_sync.CACHE_ROOT / sdp_sync.product_slug(repository)
        if folder.exists():
            shutil.rmtree(folder)
        for path, text in payload["files"].items():
            target = folder / Path(*sdp_sync.cache_path(path).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        validator = workspace / ".draft" / "framework" / "tools" / "validate.py"
        if not validator.is_file():
            validator = TOOLS_ROOT / "validate.py"
        proc = run([sys.executable, str(validator), "--workspace", str(workspace)])
        output = (proc.stdout + proc.stderr).strip()
        status = "valid" if proc.returncode == 0 else "invalid"
        message = ("the drafting table validates with this commit's YAML" if status == "valid"
                   else "the drafting table does not validate with this commit's YAML")
        return {"status": status, "message": message, "warnings": warnings, "validation": output,
                "action": payload["action"], "files": sorted(payload["files"])}


# --------------------------------------------------------------------------- yaml pull request


def review_entry(commit: str, drift: Drift) -> Dict[str, Any]:
    return {"commit": commit, "paths": drift.components}


def updated_review_file(text: Optional[str], entry: Dict[str, Any]) -> str:
    import yaml

    data = yaml.safe_load(text) if text else None
    if not isinstance(data, dict):
        data = {"unreviewed": []}
    entries = data.setdefault("unreviewed", [])
    if not any(isinstance(e, dict) and e.get("commit") == entry["commit"] for e in entries):
        entries.append(entry)
    header = ("# Component changes merged without a DRAFT YAML update (team_ci.py yaml-pr).\n"
              "# Update .draft/sdp.yaml or .draft/catalog/ on this branch, then clear this list.\n")
    return header + yaml.safe_dump(data, sort_keys=False)


def yaml_pr_body(config: Dict[str, Any], entry: Dict[str, Any]) -> str:
    paths = "\n".join(f"- `{p}`" for p in entry["paths"][:50])
    return (f"Component changes reached the default branch at {entry['commit'][:12]} without a DRAFT YAML update:\n\n{paths}\n\n"
            "Please review the product's architecture:\n\n"
            "1. Update `.draft/sdp.yaml` or `.draft/catalog/` on this branch to match the change, and remove the entry "
            f"from `{config['reviewFile']}`.\n"
            "2. Or, if the architecture did not change, merge this pull request as it is; the entry records that it was reviewed.\n\n"
            "Merging a YAML change syncs it to the drafting table.\n")


def open_yaml_pr(repo_root: Path, repository: str, base_branch: str, commit: str, drift: Drift, config: Dict[str, Any],
                 run: Run = default_run) -> str:
    """Open the YAML pull request, or add to the one already open. Returns its URL."""
    def call(args: List[str], input: Optional[str] = None) -> str:
        proc = run(args, input=input, cwd=repo_root)
        if proc.returncode != 0:
            raise CiError(f"{' '.join(args[:3])} failed: {proc.stderr.strip()}")
        return proc.stdout

    git = ["git", "-c", f"user.name={BOT_NAME}", "-c", f"user.email={BOT_EMAIL}"]
    prefix = config["yamlBranchPrefix"]
    listed = json.loads(call(["gh", "pr", "list", "--repo", repository, "--state", "open", "--base", base_branch,
                              "--json", "number,url,headRefName,author", "--limit", "100"]) or "[]")
    open_prs = [pr for pr in listed if str(pr.get("headRefName", "")).startswith(prefix)]
    entry = review_entry(commit, drift)
    if open_prs:
        branch, url = open_prs[0]["headRefName"], open_prs[0]["url"]
        call(git + ["fetch", "origin", branch])
        call(git + ["switch", "-C", branch, f"origin/{branch}"])
    else:
        branch, url = f"{prefix}{commit[:12]}", ""
        call(git + ["switch", "-c", branch, commit])
    review = repo_root / config["reviewFile"]
    before = review.read_text(encoding="utf-8") if review.is_file() else None
    after = updated_review_file(before, entry)
    if after == before:
        return url
    review.parent.mkdir(parents=True, exist_ok=True)
    review.write_text(after, encoding="utf-8")
    call(git + ["add", "--", config["reviewFile"]])
    call(git + ["commit", "-m", f"DRAFT: review component changes at {commit[:12]}"])
    call(git + ["push", "origin", f"HEAD:refs/heads/{branch}"])
    if not url:
        url = call(["gh", "pr", "create", "--repo", repository, "--base", base_branch, "--head", branch,
                    "--title", f"DRAFT YAML review: component changes at {commit[:12]}", "--body-file", "-"],
                   input=yaml_pr_body(config, entry)).strip()
    return url


def merged_pr_labels(repository: str, commit: str, run: Run = default_run) -> List[str]:
    proc = run(["gh", "api", f"repos/{repository}/commits/{commit}/pulls", "--jq", "[.[].labels[].name]"])
    if proc.returncode != 0:
        return []
    try:
        labels = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        return []
    return [str(label) for label in labels] if isinstance(labels, list) else []


# --------------------------------------------------------------------------- cli


def _append(path: Optional[str], text: str) -> None:
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text)


def main(argv: Optional[List[str]] = None, run: Run = default_run) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    d = sub.add_parser("drift", help="flag component changes without DRAFT YAML updates")
    y = sub.add_parser("yaml-pr", help="after a push, open or extend the YAML pull request when drift was flagged")
    for p in (d, y):
        p.add_argument("--repo-root", type=Path, default=Path("."))
        p.add_argument("--base", default="")
        p.add_argument("--head", required=True)
        p.add_argument("--summary")
        p.add_argument("--output", help="GITHUB_OUTPUT file: flagged=, draft_changed=, components=")
    d.add_argument("--labels", default="", help="comma-separated pull request labels")
    d.add_argument("--event", default="pull_request", choices=("pull_request", "push"))
    y.add_argument("--repository", required=True)
    y.add_argument("--base-branch", required=True)
    v = sub.add_parser("preview", help="validate the drafting table with this commit's YAML applied")
    v.add_argument("--repo-root", type=Path, default=Path("."))
    v.add_argument("--repository", required=True)
    v.add_argument("--table", type=Path, required=True, help="a checkout of the drafting table (only copied)")
    v.add_argument("--commit", default="0" * 40)
    v.add_argument("--summary")
    args = parser.parse_args(argv)
    try:
        if args.command == "preview":
            result = preview(args.repo_root, args.repository, args.table, args.commit, run)
            print(result["message"])
            for warning in result.get("warnings") or []:
                print(f"::warning title=DRAFT preview::{warning}")
            if result["validation"] and result["status"] != "valid":
                print(result["validation"])
            _append(args.summary, f"## DRAFT preview: {result['status']}\n\n{result['message']}\n\n"
                    + (f"```\n{result['validation'][-6000:]}\n```\n" if result["status"] != "valid" and result["validation"] else ""))
            if result["status"] != "valid":
                print(f"::error title=DRAFT preview::{result['message']}")
                return 1
            return 0
        config = load_config(args.repo_root)
        paths = changed_paths(args.repo_root, args.base, args.head, run)
        labels = [x for x in getattr(args, "labels", "").split(",") if x] if args.command == "drift" else \
            merged_pr_labels(args.repository, args.head, run)
        drift = classify(paths, config, labels)
        message = drift_message(drift, config)
        _append(args.output, f"flagged={str(drift.flagged).lower()}\ndraft_changed={str(bool(drift.draft)).lower()}\n"
                f"components={len(drift.components)}\n")
        _append(args.summary, f"## DRAFT drift check\n\n{message}\n")
        if args.command == "drift":
            print(message)
            if drift.flagged:
                level = "error" if config["mode"] == "fail" and args.event == "pull_request" else "warning"
                print(f"::{level} title=DRAFT YAML::{message}")
                return 1 if level == "error" else 0
            return 0
        if not drift.flagged:
            print(f"No YAML pull request needed. {message}")
            return 0
        url = open_yaml_pr(args.repo_root, args.repository, args.base_branch, args.head, drift, config, run)
        print(f"YAML pull request: {url}")
        _append(args.summary, f"\nYAML pull request: {url}\n")
        return 0
    except (CiError, sdp_sync.SyncError) as exc:
        print(f"::error title=DRAFT team CI::{exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
