#!/usr/bin/env python3
"""ProductRegistration policy: the registration model's defaults in one place (#518).

The framework registers a product with **one ProductRegistration per repository** (Option A in
``framework/docs/proposals/product-registration-model.md``). The registrations of one product share
the same ``name``; there is no separate grouping field. Every default below is a single constant,
and a drafting table can override the tunable ones in ``.draft/workspace.yaml``::

    productRegistrations:
      requirePinnedRepository: true   # an unpinned GitHub registration fails validation
      missingStatus: active           # what a registration without `status` is treated as
      newStatus: pending              # what the Draftsman skill and discovery write for a new one

``validate.py`` (pinning and status checks), ``sdp_sync.py receive`` (only ``active`` syncs) and
``discover_product.py`` (new registrations) all read the policy from here.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

CONFIG_KEY = "productRegistrations"

# A registration's lifecycle. Only these statuses sync; the rest are refused by receive.
STATUSES = ("pending", "active", "suspended")
SYNCING_STATUSES = frozenset({"active"})

# The registrations of one product are the ones with the same value in this field.
GROUP_FIELD = "name"

# The GitHub ids a registration pins (field on `repository`, matching OIDC claim, lookup).
PINNED_FIELDS = (
    ("id", "repository_id", ".id"),
    ("ownerId", "repository_owner_id", ".owner.id"),
)

DEFAULTS: dict[str, Any] = {
    "requirePinnedRepository": True,
    "missingStatus": "active",
    "newStatus": "pending",
}


@dataclass(frozen=True)
class Policy:
    require_pinned_repository: bool = DEFAULTS["requirePinnedRepository"]
    missing_status: str = DEFAULTS["missingStatus"]
    new_status: str = DEFAULTS["newStatus"]


DEFAULT_POLICY = Policy()


def policy_from_config(config: Any) -> tuple[Policy, list[str]]:
    """The policy from a parsed workspace.yaml mapping, and any problems with its section."""
    errors: list[str] = []
    section = config.get(CONFIG_KEY) if isinstance(config, Mapping) else None
    if section is None:
        return DEFAULT_POLICY, errors
    if not isinstance(section, Mapping):
        return DEFAULT_POLICY, [f"Make {CONFIG_KEY} a mapping (requirePinnedRepository, missingStatus, newStatus)"]
    unknown = sorted(set(section) - set(DEFAULTS))
    if unknown:
        errors.append(f"Remove unknown {CONFIG_KEY} key(s): {', '.join(map(str, unknown))}")
    values = dict(DEFAULTS)
    pinned = section.get("requirePinnedRepository", DEFAULTS["requirePinnedRepository"])
    if isinstance(pinned, bool):
        values["requirePinnedRepository"] = pinned
    else:
        errors.append(f"Set {CONFIG_KEY}.requirePinnedRepository to true or false")
    for key in ("missingStatus", "newStatus"):
        value = section.get(key, DEFAULTS[key])
        if value in STATUSES:
            values[key] = value
        else:
            errors.append(f"Set {CONFIG_KEY}.{key} to one of {', '.join(STATUSES)}; got {value!r}")
    return Policy(values["requirePinnedRepository"], values["missingStatus"], values["newStatus"]), errors


def load_policy(workspace_root: Path) -> tuple[Policy, list[str]]:
    path = Path(workspace_root) / ".draft" / "workspace.yaml"
    if not path.is_file():
        return DEFAULT_POLICY, []
    import yaml

    try:
        config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001 - validate.py reports the parse error itself
        return DEFAULT_POLICY, []
    return policy_from_config(config)


def is_github(registration: Mapping[str, Any]) -> bool:
    repo = registration.get("repository")
    if not isinstance(repo, Mapping):
        return False
    return str(repo.get("provider") or "github").lower() == "github"


def unpinned_fields(registration: Mapping[str, Any]) -> list[str]:
    """The pinned-id fields a GitHub registration leaves out (value checks are validate.py's job)."""
    repo = registration.get("repository")
    if not is_github(registration) or not isinstance(repo, Mapping):
        return []
    return [name for name, _, _ in PINNED_FIELDS if repo.get(name) in (None, "")]


def pin_hint(repository: str) -> str:
    lookups = " and ".join(f"repository.{name} (`gh api repos/{repository} --jq {jq}`)" for name, _, jq in PINNED_FIELDS)
    return f"set {lookups}"


def effective_status(registration: Mapping[str, Any], policy: Policy = DEFAULT_POLICY) -> tuple[str, Optional[str]]:
    """(status, deprecation warning or None). A missing status is the policy's missingStatus."""
    status = registration.get("status")
    if status in (None, ""):
        return policy.missing_status, (
            f"ProductRegistration {registration.get('uid')} has no status; it is treated as "
            f"'{policy.missing_status}'. Add `status: {policy.missing_status}` (one of {', '.join(STATUSES)}); "
            "a registration without status is deprecated."
        )
    return str(status), None


_SLUG = re.compile(r"[^a-z0-9]+")


def slug(text: str) -> str:
    return _SLUG.sub("-", str(text).lower()).strip("-")


def registration_file_name(product: str, repository_name: str, primary: bool) -> str:
    """``product-reg-<product>.yaml`` for the primary repository, ``product-reg-<product>-<repo>.yaml`` otherwise."""
    base = f"product-reg-{slug(product)}"
    return f"{base}.yaml" if primary else f"{base}-{slug(repository_name)}.yaml"
