#!/usr/bin/env python3
"""Bootstrap an adopting company's drafting table for decentralized SDP sync.

Run from a DRAFT framework checkout (``install-draft-table.sh`` makes one). Each step reads what is
already there and changes only what differs, so the bootstrap is safe to run again at any point:

1. **preflight**   permission minimums (bootstrap_preflight.py); stops on OWNER or BLOCKED
2. **repository**  create the drafting table repository (private) if it does not exist
3. **workspace**   vendor ``.draft/framework``, the workspace layout and the validation, receiver and
                   merge workflows (sync_templates.py); commit and push only when something changed
4. **apps**        the dispatch and receiver GitHub Apps from manifests (bootstrap_apps.py), their secrets,
                   installation on the drafting table only, verified as each App
5. **settings**    Allow auto-merge, Allow GitHub Actions to create and approve pull requests, and the
                   ``DRAFT_SYNC_AUTO_MERGE`` variable
6. **rulesets**    A, B and C (bootstrap_rulesets.py); B and C wait for the receiver App
7. **self-check**  read everything back and report what is still missing

Non-secret choices (the validation workflow and check names) are kept in the table as
``.draft/bootstrap.yaml``; the Apps' ids and slugs are kept in the repository variable
``DRAFT_BOOTSTRAP_APPS`` the moment each App exists, so a rerun from any machine finds them and never
creates a second App. Secrets are never written to
disk by this tool, never printed, and never passed on a command line.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import yaml

TOOLS_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS_ROOT))

import bootstrap_apps as apps  # noqa: E402
import bootstrap_preflight as preflight  # noqa: E402
import bootstrap_rulesets as rulesets  # noqa: E402
import sync_templates  # noqa: E402
from bootstrap_github import GhClient, GitHubError  # noqa: E402

STATE_PATH = Path(".draft") / "bootstrap.yaml"
APPS_VARIABLE = "DRAFT_BOOTSTRAP_APPS"
BOOTSTRAP_BRANCH_PREFIX = "draft-bootstrap/"
DEFAULT_REQUIRED_CHECK = "validate"
DEFAULT_APPROVALS = 1
COMMIT_MESSAGE = "chore(draft): bootstrap the drafting table for SDP sync"

GitRunner = Callable[[List[str], Path], "subprocess.CompletedProcess[str]"]


def git_runner(args: List[str], cwd: Path) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)


class BootstrapError(RuntimeError):
    pass


@dataclass
class Options:
    owner: str
    table: str
    workdir: Path
    # None means "what the table already records, else the default", so a rerun keeps earlier choices.
    validate_workflow: Optional[str] = None
    required_check: Optional[str] = None
    approvals: int = DEFAULT_APPROVALS
    app_owner: str = "auto"
    secret_scope: str = "auto"
    secret_visibility: str = "private"
    product_repos: tuple = ()
    remote_url: Optional[str] = None
    framework_repo: Path = TOOLS_ROOT.parents[1]
    check_only: bool = False
    dispatch_app_name: Optional[str] = None
    receiver_app_name: Optional[str] = None
    dispatch_key_file: Optional[Path] = None
    receiver_key_file: Optional[Path] = None
    install_wait: float = 120
    callback_port: int = 0

    @property
    def repo(self) -> str:
        return f"{self.owner}/{self.table}"

    @property
    def clone(self) -> Path:
        return self.workdir / self.table


@dataclass
class StepResult:
    step: str
    state: str          # done | unchanged | waiting | owner | blocked | failed
    message: str


@dataclass
class Session:
    options: Options
    client: Any
    git: GitRunner = git_runner
    prompt: Any = None
    code_source: Any = None  # (manifest, post_url) -> code; defaults to the browser round trip
    results: List[StepResult] = field(default_factory=list)
    context: Any = None
    default_branch: str = "main"
    state: Dict[str, Any] = field(default_factory=dict)
    apps: Dict[str, Any] = field(default_factory=dict)

    def record(self, step: str, state: str, message: str) -> StepResult:
        result = StepResult(step, state, message)
        self.results.append(result)
        return result


# --------------------------------------------------------------------------- state file

def load_state(clone: Path) -> Dict[str, Any]:
    path = clone / STATE_PATH
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data if isinstance(data, dict) else {}


def write_state(clone: Path, state: Dict[str, Any]) -> bool:
    """Write .draft/bootstrap.yaml. Returns True when the file changed. Only non-secret values."""
    path = clone / STATE_PATH
    text = "# Written by bootstrap_table.py. Non-secret values only: App ids and slugs, settings.\n" + \
        yaml.safe_dump(state, sort_keys=True)
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return True


def load_apps(client: Any, repo: str) -> Dict[str, Any]:
    import json

    found = client.api("GET", f"/repos/{repo}/actions/variables/{APPS_VARIABLE}")
    if not found.ok:
        return {}
    try:
        data = json.loads(str(found.data.get("value") or "{}"))
    except ValueError:
        raise BootstrapError(f"the repository variable {APPS_VARIABLE} is not JSON; fix or delete it, then run again") from None
    return data if isinstance(data, dict) else {}


def save_apps(client: Any, repo: str, records: Dict[str, Any]) -> None:
    import json

    body = {"name": APPS_VARIABLE, "value": json.dumps(records, sort_keys=True)}
    if client.api("GET", f"/repos/{repo}/actions/variables/{APPS_VARIABLE}").ok:
        client.api("PATCH", f"/repos/{repo}/actions/variables/{APPS_VARIABLE}", body).require(f"recording the Apps in {APPS_VARIABLE}")
    else:
        client.api("POST", f"/repos/{repo}/actions/variables", body).require(f"recording the Apps in {APPS_VARIABLE}")


def receiver_app_id(records: Dict[str, Any]) -> Optional[int]:
    value = (records.get("receiver") or {}).get("id")
    return int(value) if value not in (None, "") else None


# --------------------------------------------------------------------------- steps

def step_preflight(session: Session) -> bool:
    o = session.options
    findings, ctx = preflight.run_preflight(session.client, preflight.Plan(o.owner, o.table, o.app_owner, o.secret_scope, o.product_repos))
    session.context = ctx
    level = preflight.worst(findings)
    text = preflight.format_findings(findings)
    if level in ("blocked", "owner"):
        session.record("preflight", level, "stopped before changing anything:\n" + text)
        return False
    session.record("preflight", "done", text)
    return True


def step_repository(session: Session) -> bool:
    o = session.options
    repo = session.client.api("GET", f"/repos/{o.repo}")
    if repo.ok:
        session.default_branch = str(repo.data.get("default_branch") or "main")
        session.record("repository", "unchanged", f"{o.repo} exists (default branch {session.default_branch})")
        return True
    if o.check_only:
        session.record("repository", "failed", f"{o.repo} does not exist")
        return False
    body = {"name": o.table, "private": True, "auto_init": True,
            "description": "DRAFT drafting table: the company architecture catalog"}
    personal = session.context is not None and session.context.owner_type != "Organization"
    path = "/user/repos" if personal else f"/orgs/{o.owner}/repos"
    created = session.client.api("POST", path, body).require(f"creating {o.repo}")
    session.default_branch = str(created.get("default_branch") or "main")
    session.record("repository", "done", f"created {o.repo} (private)")
    return True


def _git(session: Session, args: List[str], cwd: Path, what: str) -> str:
    proc = session.git(args, cwd)
    if proc.returncode != 0:
        raise BootstrapError(f"git {what} failed: {(proc.stderr or proc.stdout or '').strip()[:300]}")
    return proc.stdout or ""


def _prepare_clone(session: Session) -> Path:
    o = session.options
    url = o.remote_url or f"https://github.com/{o.repo}.git"
    clone = o.clone
    if (clone / ".git").exists():
        if _git(session, ["status", "--porcelain"], clone, "status").strip():
            raise BootstrapError(f"{clone} has uncommitted changes; commit or remove them, then run again")
        _git(session, ["fetch", "origin"], clone, "fetch")
    else:
        o.workdir.mkdir(parents=True, exist_ok=True)
        _git(session, ["clone", url, str(clone)], o.workdir, "clone")
    heads = _git(session, ["ls-remote", "--heads", "origin", session.default_branch], clone, "ls-remote")
    if heads.strip():
        _git(session, ["checkout", "-B", session.default_branch, f"origin/{session.default_branch}"], clone, "checkout")
    else:
        _git(session, ["checkout", "-B", session.default_branch], clone, "checkout")
    return clone


def resolve_names(options: Options, state: Dict[str, Any]) -> None:
    """Settle the validation workflow and check names: the option, else the recorded value, else the default."""
    state["validateWorkflow"] = sync_templates.check_workflow_name(
        options.validate_workflow or state.get("validateWorkflow") or sync_templates.DEFAULT_VALIDATE_WORKFLOW)
    state["requiredCheck"] = options.required_check or state.get("requiredCheck") or DEFAULT_REQUIRED_CHECK


def write_workspace(clone: Path, options: Options, state: Dict[str, Any]) -> List[str]:
    """Lay out the workspace and the sync workflows in ``clone``. Never overwrites company content."""
    sys.path.insert(0, str(options.framework_repo))
    from draft_table.repo import WORKSPACE_DIRS, ensure_workspace_layout  # noqa: E402

    ensure_workspace_layout(clone, options.framework_repo)
    for relative in WORKSPACE_DIRS:
        folder = clone / relative
        if folder.is_dir() and not any(folder.iterdir()):
            (folder / ".gitkeep").write_text("", encoding="utf-8")
    sync_templates.render_central_workflows(clone, state["validateWorkflow"], options.framework_repo / "templates" / "github")
    write_state(clone, state)
    return []


def _rulesets_present(session: Session) -> bool:
    listing = session.client.api("GET", f"/repos/{session.options.repo}/rulesets?includes_parents=false&per_page=100")
    names = {item.get("name") for item in (listing.data or [])} if listing.ok else set()
    return bool(names & {rulesets.RULESET_A, rulesets.RULESET_B, rulesets.RULESET_C})


def step_workspace(session: Session) -> bool:
    o = session.options
    clone = _prepare_clone(session)
    session.state = load_state(clone)
    resolve_names(o, session.state)
    if o.check_only:
        drift = sync_templates.render_central_workflows(clone, session.state["validateWorkflow"],
                                                        o.framework_repo / "templates" / "github", check=True)
        bad = {k: v for k, v in drift.items() if v != "unchanged"}
        vendored = (clone / ".draft" / "framework" / "tools" / "validate.py").exists()
        if bad or not vendored:
            session.record("workspace", "failed", f"vendored framework {'present' if vendored else 'missing'}; workflows {bad or 'match'}")
            return False
        session.record("workspace", "unchanged", "vendored framework present; validation, receiver and merge workflows match")
        return True
    write_workspace(clone, o, session.state)
    return _commit_and_push(session, clone, "workspace")


def _commit_and_push(session: Session, clone: Path, step: str) -> bool:
    _git(session, ["add", "-A"], clone, "add")
    if not _git(session, ["status", "--porcelain"], clone, "status").strip():
        session.record(step, "unchanged", "the drafting table already has the framework, layout and sync workflows")
        return True
    _git(session, ["commit", "-q", "-m", COMMIT_MESSAGE], clone, "commit")
    branch = session.default_branch
    if not _rulesets_present(session):
        _git(session, ["push", "origin", f"HEAD:refs/heads/{branch}"], clone, "push")
        session.record(step, "done", f"pushed the framework, layout and sync workflows to {branch}")
        return True
    # Rulesets already protect the default branch: propose the change instead of pushing to it.
    # One open bootstrap pull request at a time; each change gets its own branch, so nothing is force-pushed.
    o = session.options
    pulls = session.client.api("GET", f"/repos/{o.repo}/pulls?state=open&per_page=100")
    for pull in (pulls.data or []) if pulls.ok else []:
        if str((pull.get("head") or {}).get("ref") or "").startswith(BOOTSTRAP_BRANCH_PREFIX):
            session.record(step, "waiting", f"pull request #{pull.get('number')} already proposes bootstrap changes; "
                           "merge or close it, then run the bootstrap again")
            return False
    head = _git(session, ["rev-parse", "--short=12", "HEAD"], clone, "rev-parse").strip()
    proposal = f"{BOOTSTRAP_BRANCH_PREFIX}{head}"
    _git(session, ["push", "origin", f"HEAD:refs/heads/{proposal}"], clone, "push")
    pr = session.client.api("POST", f"/repos/{o.repo}/pulls", {
        "title": "Bootstrap: framework, layout and sync workflows", "head": proposal, "base": branch,
        "body": "Opened by bootstrap_table.py because rulesets protect the default branch. Review and merge it, then run the bootstrap again.",
    }).require("opening the bootstrap pull request")
    session.record(step, "waiting", f"opened pull request #{pr.get('number')} with the bootstrap changes; merge it, then run again")
    return False


def _read_key(path: Optional[Path]) -> Optional[str]:
    return path.read_text(encoding="utf-8") if path else None


def _secret_present(session: Session, kind: str, scope: str) -> Optional[bool]:
    o = session.options
    key_name = apps.SECRET_NAMES[kind][1]
    if kind == apps.RECEIVER:
        return session.client.api("GET", f"/repos/{o.repo}/actions/secrets/{key_name}").ok
    if scope == "org":
        return session.client.api("GET", f"/orgs/{o.owner}/actions/secrets/{key_name}").ok
    if not o.product_repos:
        return None
    return all(session.client.api("GET", f"/repos/{full}/actions/secrets/{key_name}").ok for full in o.product_repos)


def step_apps(session: Session) -> bool:
    """Create (once), store the key of, install and verify the dispatch and receiver Apps."""
    o = session.options
    ctx = session.context
    app_owner = (ctx.app_owner if ctx and ctx.app_owner else o.app_owner)
    scope = (ctx.secret_scope if ctx and ctx.secret_scope else o.secret_scope)
    scope = "repo" if scope == "auto" else scope
    owner_is_org = app_owner == "org"
    prompter = session.prompt or apps.ConsolePrompter()
    code_source = session.code_source or (lambda manifest, url: apps.browser_manifest_code(prompter, manifest, url, o.callback_port))
    messages: List[str] = []
    states: List[str] = []
    records = load_apps(session.client, o.repo)
    session.apps = records
    for kind in apps.KINDS:
        record = records.get(kind) or {}
        key = _read_key(o.dispatch_key_file if kind == apps.DISPATCH else o.receiver_key_file)
        try:
            if not record.get("id"):
                if o.check_only:
                    states.append("failed")
                    messages.append(f"the {kind} App has not been created")
                    continue
                name = (o.dispatch_app_name if kind == apps.DISPATCH else o.receiver_app_name) or apps.default_app_name(o.owner, kind)
                created = apps.create_app(session.client, prompter, code_source, kind, name, o.owner, owner_is_org,
                                          f"https://github.com/{o.repo}")
                record = {"id": created["id"], "slug": created["slug"], "owner": o.owner if owner_is_org else "user"}
                key = created["pem"]
                records[kind] = record
                save_apps(session.client, o.repo, records)  # recorded before anything else can fail
                messages.append(apps.store_secrets(session.client, kind, record["id"], key, o.repo, o.table, scope, o.owner,
                                                   o.secret_visibility, o.product_repos))
                apps.install_app(prompter, kind, record["slug"], o.repo)
            elif key and not o.check_only:
                messages.append(apps.store_secrets(session.client, kind, int(record["id"]), key, o.repo, o.table, scope,
                                                   o.owner, o.secret_visibility, o.product_repos))
            elif _secret_present(session, kind, scope) is False:
                states.append("waiting")
                messages.append(f"the {kind} App's secrets are missing. In the App's settings generate a new private key, "
                                f"then run again with --{kind}-key-file <file>")
                continue
            if key:
                state, message = apps.verify_installation(session.client, kind, int(record["id"]), key, o.owner, o.table,
                                                          wait_seconds=o.install_wait)
            else:
                state, message = "done", (f"the {kind} App {record.get('slug')} is recorded and its secrets are set; pass "
                                          f"--{kind}-key-file to re-check its installation")
            states.append(state)
            messages.append(message)
        except apps.AppError as exc:
            states.append("failed")
            messages.append(str(exc))
        finally:
            key = None  # the private key is not kept
    worst_state = next((s for s in ("failed", "waiting") if s in states), "done")
    session.record("apps", worst_state, "; ".join(messages))
    return worst_state == "done"


def step_settings(session: Session) -> bool:
    o = session.options
    client = session.client
    notes: List[str] = []
    changed = False
    repo = client.api("GET", f"/repos/{o.repo}").require(f"reading {o.repo}")
    if not repo.get("allow_auto_merge"):
        if o.check_only:
            notes.append("Allow auto-merge is off")
        else:
            client.api("PATCH", f"/repos/{o.repo}", {"allow_auto_merge": True}).require("turning on auto-merge")
            changed = True
    workflow = client.api("GET", f"/repos/{o.repo}/actions/permissions/workflow").require("reading Actions workflow permissions")
    if not workflow.get("can_approve_pull_request_reviews"):
        if o.check_only:
            notes.append("Allow GitHub Actions to create and approve pull requests is off")
        else:
            body = {"default_workflow_permissions": workflow.get("default_workflow_permissions") or "read",
                    "can_approve_pull_request_reviews": True}
            put = client.api("PUT", f"/repos/{o.repo}/actions/permissions/workflow", body)
            if put.status == 409:
                session.record("settings", "owner", f"{o.owner}'s Actions policy does not allow Actions to create pull requests. "
                               "An owner must allow it (Settings > Actions > General > Workflow permissions); then run again.")
                return False
            put.require("allowing Actions to create and approve pull requests")
            changed = True
    variable = client.api("GET", f"/repos/{o.repo}/actions/variables/DRAFT_SYNC_AUTO_MERGE")
    if not (variable.ok and str(variable.data.get("value")).lower() == "true"):
        if o.check_only:
            notes.append("DRAFT_SYNC_AUTO_MERGE is not true")
        elif variable.ok:
            client.api("PATCH", f"/repos/{o.repo}/actions/variables/DRAFT_SYNC_AUTO_MERGE",
                       {"name": "DRAFT_SYNC_AUTO_MERGE", "value": "true"}).require("setting DRAFT_SYNC_AUTO_MERGE")
            changed = True
        else:
            client.api("POST", f"/repos/{o.repo}/actions/variables",
                       {"name": "DRAFT_SYNC_AUTO_MERGE", "value": "true"}).require("setting DRAFT_SYNC_AUTO_MERGE")
            changed = True
    if notes:
        session.record("settings", "failed", "; ".join(notes))
        return False
    session.record("settings", "done" if changed else "unchanged",
                   "auto-merge on, Actions may create and approve pull requests, DRAFT_SYNC_AUTO_MERGE=true")
    return True


def step_rulesets(session: Session) -> bool:
    o = session.options
    app_id = receiver_app_id(load_apps(session.client, o.repo))
    wanted = rulesets.desired_rulesets(session.state.get("requiredCheck") or DEFAULT_REQUIRED_CHECK, app_id, o.approvals)
    results = rulesets.apply_rulesets(session.client, o.repo, wanted, check=o.check_only)
    summary = ", ".join(f"{name}: {state}" for name, state in results.items())
    if o.check_only and any(state != "unchanged" for state in results.values()):
        session.record("rulesets", "failed", summary)
        return False
    if app_id is None:
        session.record("rulesets", "waiting", f"{summary}. Rulesets B and C wait for the receiver App (its id is their bypass actor).")
        return True
    session.record("rulesets", "unchanged" if all(s == "unchanged" for s in results.values()) else "done", summary)
    return True


CHECKS: List[Callable[[Session], bool]] = []  # extra self-checks registered by later steps (Apps)


def step_self_check(session: Session) -> bool:
    """Read everything back in check mode and report what is still missing. Changes nothing."""
    from dataclasses import replace

    checker = Session(replace(session.options, check_only=True), session.client, git=session.git, prompt=session.prompt,
                      context=session.context, default_branch=session.default_branch)
    for step in [step_repository, step_workspace, step_apps, step_settings, step_rulesets, *CHECKS]:
        try:
            step(checker)
        except (BootstrapError, GitHubError) as exc:
            checker.record(step.__name__.replace("step_", ""), "failed", str(exc))
    bad = [r for r in checker.results if r.state not in ("done", "unchanged")]
    if bad:
        session.record("self-check", "failed", "; ".join(f"{r.step}: {r.message}" for r in bad))
        return False
    session.record("self-check", "done", "the repository, workspace, workflows, Apps, settings and rulesets all match")
    return True


STEPS: List[Callable[[Session], bool]] = [step_preflight, step_repository, step_workspace, step_apps, step_settings,
                                          step_rulesets, step_self_check]


def run(session: Session, steps: Optional[List[Callable[[Session], bool]]] = None) -> List[StepResult]:
    for step in steps if steps is not None else STEPS:
        try:
            if not step(session):
                break
        except (BootstrapError, GitHubError) as exc:
            session.record(step.__name__.replace("step_", ""), "failed", str(exc))
            break
    return session.results


def report(results: List[StepResult]) -> str:
    marks = {"done": "DONE", "unchanged": "OK", "waiting": "WAIT", "owner": "OWNER", "blocked": "STOP", "failed": "FAIL"}
    return "\n".join(f"[{marks.get(r.state, r.state.upper())}] {r.step}: {r.message}" for r in results)


def exit_code(results: List[StepResult]) -> int:
    if any(r.state in ("failed", "blocked", "owner") for r in results):
        return 1
    return 0


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Bootstrap a DRAFT drafting table for decentralized SDP sync. Safe to rerun.")
    parser.add_argument("--owner", required=True, help="organization (or personal account) that owns the drafting table")
    parser.add_argument("--table", required=True, help="drafting table repository name")
    parser.add_argument("--workdir", type=Path, default=Path.cwd(), help="folder the table is cloned into (default: .)")
    parser.add_argument("--validate-workflow", default=None,
                        help=f"name: of the table's validation workflow (default: the recorded name, else {sync_templates.DEFAULT_VALIDATE_WORKFLOW})")
    parser.add_argument("--required-check", default=None,
                        help=f"status check ruleset A requires (default: the recorded name, else {DEFAULT_REQUIRED_CHECK})")
    parser.add_argument("--approvals", type=int, default=DEFAULT_APPROVALS, help="approvals ruleset B requires (default: %(default)s)")
    parser.add_argument("--app-owner", choices=("auto", "org", "user"), default="auto")
    parser.add_argument("--secret-scope", choices=("auto", "org", "repo"), default="auto")
    parser.add_argument("--secret-visibility", choices=("all", "private", "selected"), default="private",
                        help="visibility of organization dispatch secrets (default: %(default)s)")
    parser.add_argument("--product-repo", action="append", default=[], help="owner/name of a product repository (repeatable)")
    parser.add_argument("--dispatch-app-name", help="name for the dispatch App (default: '<owner> DRAFT Dispatch')")
    parser.add_argument("--receiver-app-name", help="name for the receiver App (default: '<owner> DRAFT Receiver')")
    parser.add_argument("--dispatch-key-file", type=Path, help="a private key generated for the dispatch App, to set its secrets again")
    parser.add_argument("--receiver-key-file", type=Path, help="a private key generated for the receiver App, to set its secrets again")
    parser.add_argument("--install-wait", type=float, default=120, help="seconds to wait for an App installation (default: %(default)s)")
    parser.add_argument("--callback-port", type=int, default=0, help="local port for GitHub's redirect after creating an App (default: any free port)")
    parser.add_argument("--check", action="store_true", help="self-check only: read everything and report; change nothing")
    return parser.parse_args(argv)


def options_from_args(args: argparse.Namespace) -> Options:
    if args.approvals < 1:
        raise SystemExit("--approvals must be at least 1")
    return Options(owner=args.owner, table=args.table, workdir=args.workdir.resolve(),
                   validate_workflow=sync_templates.check_workflow_name(args.validate_workflow) if args.validate_workflow else None,
                   required_check=args.required_check, approvals=args.approvals, app_owner=args.app_owner,
                   secret_scope=args.secret_scope, secret_visibility=args.secret_visibility,
                   product_repos=tuple(args.product_repo), check_only=args.check,
                   dispatch_app_name=args.dispatch_app_name, receiver_app_name=args.receiver_app_name,
                   dispatch_key_file=args.dispatch_key_file, receiver_key_file=args.receiver_key_file,
                   install_wait=args.install_wait, callback_port=args.callback_port)


def main(argv: Optional[List[str]] = None, client: Any = None, git: GitRunner = git_runner, prompt: Any = None,
         code_source: Any = None, remote_url: Optional[str] = None) -> int:
    options = options_from_args(parse_args(argv))
    options.remote_url = remote_url
    session = Session(options, client or GhClient(), git=git, prompt=prompt, code_source=code_source)
    results = run(session, [step_preflight, step_self_check] if options.check_only else None)
    print(report(results))
    return exit_code(results)


if __name__ == "__main__":
    raise SystemExit(main())
