#!/usr/bin/env python3
"""Rulesets A, B and C for a drafting table (decentralized-sdp-setup.md, Fully Automatic Merge).

* **A** requires the validation check on the default branch, strict (up to date). No bypass.
* **B** requires a pull request with approvals on the default branch. Bypass: the receiver App only,
  mode ``pull_request`` (never ``always``).
* **C** restricts creating, updating and deleting ``draft-sync/**`` branches. Bypass: the receiver
  App only, mode ``always`` (its force-push and update-branch are branch updates, not merges).

Rulesets are found by name, compared with what is wanted, and created or updated only when they
differ, so running this twice changes nothing the second time.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

RULESET_A = "DRAFT A: required validation"
RULESET_B = "DRAFT B: reviewed pull requests"
RULESET_C = "DRAFT C: sync branches"
SYNC_BRANCHES = "refs/heads/draft-sync/**"


def _receiver(app_id: int, mode: str) -> List[Dict[str, Any]]:
    return [{"actor_id": int(app_id), "actor_type": "Integration", "bypass_mode": mode}]


def desired_rulesets(required_check: str, receiver_app_id: Optional[int], approvals: int) -> Dict[str, Dict[str, Any]]:
    """The three rulesets. B and C need the receiver App id; without it only A is returned."""
    default_branch = {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}}
    wanted: Dict[str, Dict[str, Any]] = {
        RULESET_A: {
            "name": RULESET_A, "target": "branch", "enforcement": "active", "conditions": default_branch,
            "bypass_actors": [],
            "rules": [{"type": "required_status_checks", "parameters": {
                "strict_required_status_checks_policy": True,
                "do_not_enforce_on_create": False,
                "required_status_checks": [{"context": required_check}],
            }}],
        },
    }
    if receiver_app_id is None:
        return wanted
    wanted[RULESET_B] = {
        "name": RULESET_B, "target": "branch", "enforcement": "active", "conditions": default_branch,
        "bypass_actors": _receiver(receiver_app_id, "pull_request"),
        "rules": [{"type": "pull_request", "parameters": {
            "required_approving_review_count": int(approvals),
            "dismiss_stale_reviews_on_push": True,
            "require_code_owner_review": False,
            "require_last_push_approval": False,
            "required_review_thread_resolution": False,
        }}],
    }
    wanted[RULESET_C] = {
        "name": RULESET_C, "target": "branch", "enforcement": "active",
        "conditions": {"ref_name": {"include": [SYNC_BRANCHES], "exclude": []}},
        "bypass_actors": _receiver(receiver_app_id, "always"),
        "rules": [{"type": "creation"}, {"type": "update"}, {"type": "deletion"}],
    }
    return wanted


def _normal(ruleset: Dict[str, Any]) -> Dict[str, Any]:
    """The fields this module owns, in a comparable form. GitHub adds ids, links and timestamps."""
    rules = []
    for rule in ruleset.get("rules") or []:
        params = rule.get("parameters") or {}
        if rule.get("type") == "required_status_checks":
            params = dict(params)
            params["required_status_checks"] = sorted(
                ({"context": c.get("context")} for c in params.get("required_status_checks") or []),
                key=lambda c: str(c["context"]))
        rules.append({"type": rule.get("type"), "parameters": params} if params else {"type": rule.get("type")})
    actors = sorted(
        ({"actor_id": a.get("actor_id"), "actor_type": a.get("actor_type"), "bypass_mode": a.get("bypass_mode")}
         for a in ruleset.get("bypass_actors") or []), key=lambda a: (str(a["actor_type"]), str(a["actor_id"])))
    ref = (ruleset.get("conditions") or {}).get("ref_name") or {}
    return {
        "target": ruleset.get("target"), "enforcement": ruleset.get("enforcement"),
        "include": sorted(ref.get("include") or []), "exclude": sorted(ref.get("exclude") or []),
        "bypass_actors": actors, "rules": sorted(rules, key=lambda r: str(r["type"])),
    }


def _covers(current: Dict[str, Any], wanted: Dict[str, Any]) -> bool:
    """True when the current ruleset enforces at least what is wanted (extra rule parameters are kept)."""
    have, want = _normal(current), _normal(wanted)
    if {k: have[k] for k in ("target", "enforcement", "include", "exclude", "bypass_actors")} != \
            {k: want[k] for k in ("target", "enforcement", "include", "exclude", "bypass_actors")}:
        return False
    by_type = {r["type"]: r.get("parameters") or {} for r in have["rules"]}
    for rule in want["rules"]:
        params = by_type.get(rule["type"])
        if params is None:
            return False
        for key, value in (rule.get("parameters") or {}).items():
            if params.get(key) != value:
                return False
    return True


def existing_rulesets(client: Any, repo: str) -> Dict[str, Dict[str, Any]]:
    listing = client.api("GET", f"/repos/{repo}/rulesets?includes_parents=false&per_page=100").require("listing rulesets")
    found: Dict[str, Dict[str, Any]] = {}
    for summary in listing or []:
        name = summary.get("name")
        if name in (RULESET_A, RULESET_B, RULESET_C):
            found[name] = client.api("GET", f"/repos/{repo}/rulesets/{summary['id']}").require(f"reading ruleset {name}")
    return found


def apply_rulesets(client: Any, repo: str, wanted: Dict[str, Dict[str, Any]], check: bool = False) -> Dict[str, str]:
    """Create or update each wanted ruleset. Returns {name: created|updated|unchanged|missing|differs}."""
    current = existing_rulesets(client, repo)
    results: Dict[str, str] = {}
    for name, body in wanted.items():
        have = current.get(name)
        if have is not None and _covers(have, body):
            results[name] = "unchanged"
        elif check:
            results[name] = "missing" if have is None else "differs"
        elif have is None:
            client.api("POST", f"/repos/{repo}/rulesets", body).require(f"creating ruleset {name}")
            results[name] = "created"
        else:
            client.api("PUT", f"/repos/{repo}/rulesets/{have['id']}", body).require(f"updating ruleset {name}")
            results[name] = "updated"
    return results
