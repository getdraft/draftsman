#!/usr/bin/env python3
from __future__ import annotations

import argparse
import copy
import hashlib
import os
import sys
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Iterable

import yaml

TOOLS_ROOT = Path(__file__).resolve().parent
if str(TOOLS_ROOT) not in sys.path:
    sys.path.insert(0, str(TOOLS_ROOT))

from uid_utils import UID_PATTERN_TEXT, generate_uid
from protocol_families import family
from exposure import EDGE_SLOTS as EXPOSURE_EDGE_SLOTS
import registration_policy


FRAMEWORK_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = FRAMEWORK_ROOT.parent
SCHEMA_ROOT = FRAMEWORK_ROOT / "schemas"
BASE_CONFIGURATION_ROOT = FRAMEWORK_ROOT / "configurations"
DEFAULT_WORKSPACE_ROOT = REPO_ROOT / "examples"
SKIP_DIRS = {"tools", "schemas", "docs", "adrs", ".github", ".git", ".draft"}
VALID_DIAGRAM_TIERS = {"presentation", "application", "data", "utility"}
VALID_TECHNOLOGY_COMPONENT_CLASSIFICATIONS = {"operating-system", "compute-platform", "software", "agent"}
VALID_DEPLOYMENT_QUALITIES = {"availability", "scalability", "recoverability"}
DECISION_ENUMS = {
    "autoscaling": {"required", "optional", "none"},
    "loadBalancer": {"required", "optional", "none"},
}

TYPE_CHECKERS = {
    "bool": bool,
    "list": list,
    "dict": dict,
    "str": str,
    "int": int,
}

VALID_REQUIREMENT_SCOPES = {
    "host",
    "runtime_service",
    "data_store_service",
    "network_service",
    "ai_gateway",
    "product_component",
    "data_component",
    "reference_architecture",
    "software_deployment_pattern",
    "product_registration",
    "listener",
}

VALID_REQUIREMENT_ANSWER_TYPES = {
    "technologyComponent",
    "technologyComponentConfiguration",
    "deploymentConfiguration",
    "relationship",
    "internalComponent",
    "decisionRecord",
    "field",
}
VALID_REQUIREMENT_MODES = {"mandatory", "conditional"}
# DecisionRecord statuses that count as a committed decision. An open record is still a draft.
COMMITTED_DECISION_STATUSES = {"accepted", "mitigated", "resolved"}
VALID_REQUIREMENT_ACTIVATIONS = {"always", "workspace"}
VALID_IMPLEMENTATION_STATUSES = {"candidate", "preferred", "existing-only", "deprecated", "retired"}
STANDARD_TYPES = {
    "host",
    "runtime_service",
    "data_store_service",
    "network_service",
    "ai_gateway",
    "product_component",
    "data_component",
}
SERVICE_TYPES = {"runtime_service", "data_store_service", "network_service", "ai_gateway"}
BUSINESS_PILLAR_ID_PATTERN = re.compile(r"^business-pillar\.[a-z0-9-]+$")
UID_PATTERN = re.compile(UID_PATTERN_TEXT)
WORKSPACE_DOCUMENT_TYPES = {"vocabulary", "vocabulary_proposal"}
VALID_VOCABULARY_MODES = {"advisory", "gated"}
VALID_VOCABULARY_VALUE_STATUSES = {"approved", "proposed", "deprecated", "retired"}
DRAFTING_INTERVIEW_REQUIRED = "drafting-interview-required"
VOCABULARY_DEFINITIONS = {
    "deploymentTargets": {
        "label": "deployment target",
        "default_file": "deployment-targets.yaml",
        "sentinels": {"owner-interview-required", DRAFTING_INTERVIEW_REQUIRED},
    },
    "dataClassificationLevels": {
        "label": "data classification",
        "default_file": "data-classification-levels.yaml",
        "sentinels": {DRAFTING_INTERVIEW_REQUIRED},
    },
    "teams": {
        "label": "team",
        "default_file": "teams.yaml",
        "sentinels": {DRAFTING_INTERVIEW_REQUIRED},
    },
    "availabilityTiers": {
        "label": "availability tier",
        "default_file": "availability-tiers.yaml",
        "sentinels": {DRAFTING_INTERVIEW_REQUIRED},
    },
    "failureDomains": {
        "label": "failure domain",
        "default_file": "failure-domains.yaml",
        "sentinels": {DRAFTING_INTERVIEW_REQUIRED},
    },
    "connectionProtocols": {
        "label": "connection protocol",
        "default_file": "connection-protocols.yaml",
        "sentinels": {DRAFTING_INTERVIEW_REQUIRED},
    },
    "networkZones": {
        "label": "network zone",
        "default_file": "network-zones.yaml",
        "sentinels": {DRAFTING_INTERVIEW_REQUIRED},
    },
    "networkZonePatterns": {
        "label": "network zone pattern",
        "default_file": "network-zone-patterns.yaml",
    },
}


def discover_yaml_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(root.rglob("*.yaml")):
        if any(part in SKIP_DIRS for part in path.relative_to(root).parts):
            continue
        files.append(path)
    return files


def workspace_yaml_roots(workspace_root: Path) -> list[Path]:
    roots = [BASE_CONFIGURATION_ROOT]
    provider_root = workspace_root / ".draft" / "providers"
    if provider_root.exists():
        roots.extend(
            provider_config
            for provider_config in sorted(provider_root.glob("*/configurations"))
            if provider_config.exists()
        )
    for community_path in (REPO_ROOT / "community", workspace_root / "community", workspace_root / ".draft" / "framework" / "community"):
        if community_path.exists() and community_path not in roots:
            roots.append(community_path)
    workspace_config = workspace_root / "configurations"
    workspace_catalog = workspace_root / "catalog"
    external_sdps = workspace_root / ".draft" / "external_sdps"
    if workspace_config.exists():
        roots.append(workspace_config)
    if workspace_catalog.exists():
        roots.append(workspace_catalog)
    elif workspace_root.exists() and workspace_root.name == "catalog":
        roots.append(workspace_root)
    if external_sdps.exists():
        roots.append(external_sdps)
    return roots


def discover_workspace_yaml_files(workspace_root: Path) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for root in workspace_yaml_roots(workspace_root):
        for path in discover_yaml_files(root):
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            files.append(path)
    return sorted(files)


def display_path(path: Path) -> str:
    for root in (REPO_ROOT, Path.cwd()):
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            continue
    return path.as_posix()


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Validate DRAFT framework and workspace YAML. Primarily run via the `/draft validate` command.")
    parser.add_argument(
        "--workspace",
        type=Path,
        default=DEFAULT_WORKSPACE_ROOT,
        help="Workspace root containing catalog/ and configurations/. Defaults to examples/.",
    )
    parser.add_argument(
        "--quiet", "-q",
        action="store_true",
        help="Run quietly, suppressing PASS files and validation warnings.",
    )
    parser.add_argument(
        "--summary-only",
        action="store_true",
        help="Only output the high-level summary at the end.",
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Print verbose tracing of requirements validation.",
    )
    parser.add_argument(
        "--deployment-ready",
        nargs=2,
        metavar=("SDP_UID", "TARGET_UID"),
        help="Check if a SoftwareDeploymentPattern is deployment-ready for a DeploymentTarget.",
    )
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help="Write .draft/validation-baseline.yaml from the current ratcheted violations, dropping stale entries, then report as a normal run (exit 1 if other errors remain).",
    )
    parser.add_argument(
        "--no-baseline",
        action="store_true",
        help="Ignore .draft/validation-baseline.yaml: every ratcheted violation is an error.",
    )
    return parser.parse_args(argv)


# ---------------------------------------------------------------------------
# Validation ratchet (D49)
#
# A ratcheted rule binds an object only when the object changes. Each rule has a
# stable id. `--write-baseline` records every object that violates a ratcheted
# rule in `.draft/validation-baseline.yaml` as {rule, uid, hash}. On a normal run
# a violation whose (rule, uid) is in the baseline with the same content hash is
# a warning prefixed `baseline:`; any other ratcheted violation is an error.
#
# Registering a rule (the API later rules use):
#
#     def _check(obj: dict, catalog_by_id: dict, context: dict) -> Iterable[str]:
#         ...yield one message per problem found on this object...
#
#     register_ratchet_rule("my-rule-id", _check)
#
# A rule is called once per authored object that has a uid. The runner turns the
# messages into (rule_id, uid, message) violations.
#
# A rule whose verdict depends on other objects can pass digest=. The digest
# function returns the content hash recorded in the baseline, so a change to any
# object it covers makes the violation an error again. Without one, the hash is
# the object's own content.
# ---------------------------------------------------------------------------
BASELINE_RELATIVE_PATH = Path(".draft") / "validation-baseline.yaml"
BASELINE_SCHEMA_VERSION = "1.0"
RatchetCheck = Callable[[dict, dict, dict], Iterable[str]]
RatchetDigest = Callable[[dict, dict], str]
RATCHET_RULES: dict[str, RatchetCheck] = {}
RATCHET_DIGESTS: dict[str, RatchetDigest] = {}


def register_ratchet_rule(rule_id: str, check: RatchetCheck, digest: RatchetDigest | None = None) -> None:
    if rule_id in RATCHET_RULES:
        raise ValueError(f"ratcheted rule '{rule_id}' is already registered")
    RATCHET_RULES[rule_id] = check
    if digest is not None:
        RATCHET_DIGESTS[rule_id] = digest


def _check_ratchet_test_marker(obj: dict, catalog_by_id: dict, context: dict) -> Iterable[str]:
    # TEST-ONLY rule: exists so tests/test_validate_ratchet.py can exercise the
    # ratchet plumbing end to end. It fires only on an object carrying the
    # top-level field `xRatchetTest: fail`. A later story may remove it.
    if obj.get("xRatchetTest") == "fail":
        return ["xRatchetTest is set to 'fail' (test-only ratcheted rule)"]
    return []


register_ratchet_rule("ratchet-test-marker", _check_ratchet_test_marker)


# ---------------------------------------------------------------------------
# Pattern ownership rules (D50, D51)
# ---------------------------------------------------------------------------
INFRASTRUCTURE_TYPES = ("runtime_service", "data_store_service", "network_service", "host", "ai_gateway")
SERVICE_DEFINITIONS_FOLDER_NAME = "shared-services"
# Every check receives a context dict built by collect_ratchet_violations:
# {"workspace_root": Path | None, "workspace_config": dict, "paths": {uid: Path}}.
# Rules need the file location of an object (D51).


def service_definition_folders(workspace_config: dict[str, Any] | None) -> list[str]:
    """Folders (relative to the workspace root or its catalog/) that hold service definitions."""
    paths = (workspace_config or {}).get("paths")
    if not isinstance(paths, dict):
        return []
    explicit = paths.get("serviceDefinitionsFolder")
    if isinstance(explicit, str) and explicit.strip():
        return [explicit.strip().strip("/")]
    folders = paths.get("catalogFolders")
    if isinstance(folders, list):
        return [
            str(folder).strip().strip("/")
            for folder in folders
            if str(folder).strip().strip("/").split("/")[-1] == SERVICE_DEFINITIONS_FOLDER_NAME
        ]
    return []


def _path_in_folder(path: Path, folder: str, workspace_root: Path | None) -> bool:
    parts = Path(folder).parts
    if not parts:
        return False
    if workspace_root is not None:
        try:
            rel = path.resolve().relative_to(workspace_root.resolve()).parts
        except ValueError:
            return False
        return rel[: len(parts)] == parts or (rel[:1] == ("catalog",) and rel[1 : 1 + len(parts)] == parts)
    return any(path.parts[i : i + len(parts)] == parts for i in range(len(path.parts)))


def service_role(
    obj: dict[str, Any],
    path: Path | None,
    workspace_config: dict[str, Any] | None,
    workspace_root: Path | None = None,
) -> str:
    """Return 'definition' or 'instance' for an infrastructure object (D51)."""
    declared = obj.get("serviceRole")
    if declared in ("definition", "instance"):
        return str(declared)
    if path is None:
        return "instance"
    for folder in service_definition_folders(workspace_config):
        if _path_in_folder(Path(path), folder, workspace_root):
            return "definition"
    return "instance"


def _object_role(obj: dict[str, Any], context: dict[str, Any]) -> str | None:
    if obj.get("type") not in INFRASTRUCTURE_TYPES:
        return None
    return service_role(
        obj,
        context.get("paths", {}).get(str(obj.get("uid"))),
        context.get("workspace_config") or {},
        context.get("workspace_root"),
    )


def _describe(obj: dict[str, Any], uid: str) -> str:
    return f"'{obj.get('name') or uid}' (type: {obj.get('type')}, uid: {uid})"


PLACEMENT_FIELD_HINT = {
    "runtime_service": "runtime or host belongs in the service group's substrate",
    "host": "runtime or host belongs in the service group's substrate",
    "data_store_service": "data store belongs in a data component's runsOn",
    "network_service": "edge or external service: record a relationship from the consuming component, or rely on the reference architecture",
    "ai_gateway": "edge or external service: record a relationship from the consuming component, or rely on the reference architecture",
}


def _check_sdp_placement_types(obj: dict, catalog_by_id: dict, context: dict) -> Iterable[str]:
    if obj.get("type") != "software_deployment_pattern":
        return []
    groups = obj.get("serviceGroups")
    if not isinstance(groups, list):
        return []
    messages: list[str] = []
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("deployableObjects"), list):
            continue
        for entry in group["deployableObjects"]:
            ref = entry.get("ref") if isinstance(entry, dict) else None
            target = catalog_by_id.get(ref) if isinstance(ref, str) else None
            if not isinstance(target, dict) or target.get("type") in ("product_component", "data_component"):
                continue
            hint = PLACEMENT_FIELD_HINT.get(
                str(target.get("type")),
                "a pattern places only product components and data components; use the field that fits the object",
            )
            messages.append(
                f"deployableObjects ref {_describe(target, ref)} in service group '{group.get('name')}' is not a "
                f"product_component or data_component: {hint}"
            )
    return messages


def _check_relationship_definition_endpoint(obj: dict, catalog_by_id: dict, context: dict) -> Iterable[str]:
    if obj.get("type") != "relationship":
        return []
    messages: list[str] = []
    for end in ("source", "target"):
        ref = obj.get(end)
        endpoint = catalog_by_id.get(ref) if isinstance(ref, str) else None
        if not isinstance(endpoint, dict) or _object_role(endpoint, context) != "definition":
            continue
        message = (
            f"{end} {_describe(endpoint, ref)} is a service definition, and a definition carries no flows: "
            f"record the relationship on the component or instance that uses it"
        )
        message += (
            "; if it is an external service that lives in the service definitions folder, "
            "set serviceRole: instance on that object"
        )
        messages.append(message)
    return messages


register_ratchet_rule("sdp-placement-types", _check_sdp_placement_types)

# A substrate is the RuntimeService or Host for the product components in a group.
# Data components attach their store through runsOn, so a data-only group has no
# substrate to record. networkZone stays optional in the schema and is checked
# here only so a missing zone on a placed object is visible without failing a
# workspace that already shipped the gap (both rules are ratcheted).
SUBSTRATE_HOST_TYPES = {"runtime_service", "host"}


def _sdp_first_placements(obj: dict, catalog_by_id: dict) -> list[tuple[dict, dict, str, dict]]:
    """(group, entry, ref, target) for each resolvable ref the first time a pattern places it."""
    if obj.get("type") != "software_deployment_pattern" or not isinstance(obj.get("serviceGroups"), list):
        return []
    found: list[tuple[dict, dict, str, dict]] = []
    seen: set[str] = set()
    for group in obj["serviceGroups"]:
        if not isinstance(group, dict) or not isinstance(group.get("deployableObjects"), list):
            continue
        for entry in group["deployableObjects"]:
            if not isinstance(entry, dict):
                continue
            ref = entry.get("ref")
            if not isinstance(ref, str) or not ref.strip() or ref in seen:
                continue
            target = catalog_by_id.get(ref)
            if not isinstance(target, dict):
                continue
            seen.add(ref)
            found.append((group, entry, ref, target))
    return found


def _component_runs_on(obj: dict) -> str:
    runs_on = obj.get("runsOn")
    return runs_on.strip() if isinstance(runs_on, str) else ""


def _component_on_store(obj: dict, catalog_by_id: dict) -> bool:
    """A data component whose runsOn is a data store, absent or unresolved is not a substrate target."""
    if obj.get("type") != "data_component":
        return False
    runs_on = _component_runs_on(obj)
    if runs_on not in catalog_by_id:
        return True
    return catalog_by_id[runs_on].get("type") == "data_store_service"


def _agreed_runtime_host(members: list[tuple[str, dict]], catalog_by_id: dict) -> str:
    """The single RuntimeService or Host every non-store component runsOn agrees on, else ''."""
    targets: set[str] = set()
    for _ref, target in members:
        if target.get("type") not in ("product_component", "data_component") or _component_on_store(target, catalog_by_id):
            continue
        runs_on = _component_runs_on(target)
        if runs_on:
            targets.add(runs_on)
    if len(targets) != 1:
        return ""
    uid = next(iter(targets))
    host = catalog_by_id.get(uid)
    if isinstance(host, dict) and host.get("type") in SUBSTRATE_HOST_TYPES:
        return uid
    return ""


def _check_sdp_product_substrate(obj: dict, catalog_by_id: dict, context: dict) -> Iterable[str]:
    # Ratcheted: a group that places product components needs a recorded substrate or one
    # derivable runtime/host runsOn. Data-only groups are complete without a substrate.
    placements = _sdp_first_placements(obj, catalog_by_id)
    if not placements:
        return []
    by_group: dict[int, tuple[dict, list[tuple[str, dict]]]] = {}
    order: list[int] = []
    for group, _entry, ref, target in placements:
        key = id(group)
        if key not in by_group:
            by_group[key] = (group, [])
            order.append(key)
        by_group[key][1].append((ref, target))
    messages: list[str] = []
    for key in order:
        group, members = by_group[key]
        if is_non_empty(group.get("substrate")):
            continue
        if not any(target.get("type") == "product_component" for _ref, target in members):
            continue
        if _agreed_runtime_host(members, catalog_by_id):
            continue
        name = group.get("name") or "unnamed"
        messages.append(
            f"service group '{name}' places product components but has no substrate, and its components "
            "do not agree on a RuntimeService or Host runsOn"
        )
    return messages


def _digest_sdp_product_substrate(obj: dict, catalog_by_id: dict) -> str:
    # The verdict reads runsOn on the placed components and the type of those targets, so a
    # change to any of them re-arms the rule. The pattern itself is included.
    components: list[dict] = []
    hosts: list[dict] = []
    seen_hosts: set[str] = set()
    for _group, _entry, _ref, target in _sdp_first_placements(obj, catalog_by_id):
        if target.get("type") not in ("product_component", "data_component"):
            continue
        components.append(target)
        runs_on = _component_runs_on(target)
        host = catalog_by_id.get(runs_on) if runs_on else None
        if isinstance(host, dict) and runs_on not in seen_hosts:
            seen_hosts.add(runs_on)
            hosts.append(host)
    dumped = yaml.safe_dump(
        {"object": obj, "components": components, "runsOn": hosts},
        sort_keys=True,
        allow_unicode=True,
    )
    return hashlib.sha256(dumped.encode("utf-8")).hexdigest()


def _check_sdp_network_zone(obj: dict, catalog_by_id: dict, context: dict) -> Iterable[str]:
    # Ratcheted: networkZone is optional in the schema and required for a zone lane.
    # An absent zone is a warning once the pattern is baselined, and an error when it changes.
    messages: list[str] = []
    for group, entry, ref, target in _sdp_first_placements(obj, catalog_by_id):
        if is_non_empty(entry.get("networkZone")):
            continue
        name = group.get("name") or "unnamed"
        label = target.get("name") or ref
        messages.append(f"deployable object '{label}' ({ref}) in service group '{name}' has no networkZone")
    return messages


register_ratchet_rule("sdp-product-substrate", _check_sdp_product_substrate, digest=_digest_sdp_product_substrate)
register_ratchet_rule("sdp-network-zone", _check_sdp_network_zone)
OWNER_KIND_TYPES = {
    "product_component": "product_component",
    "data_component": "data_component",
    "external_system": "system",
}


def _check_listener_owner(obj: dict, catalog_by_id: dict, context: dict) -> Iterable[str]:
    # A listener's owner.ref must name an existing catalog object whose type matches owner.kind.
    if obj.get("type") != "listener" or not isinstance(obj.get("owner"), dict):
        return []
    owner = obj["owner"]
    kind = owner.get("kind")
    ref = owner.get("ref")
    label = obj.get("name") or obj.get("uid")
    if not isinstance(kind, str) or kind not in OWNER_KIND_TYPES:
        return [f"listener '{label}' owner.kind must be one of {', '.join(OWNER_KIND_TYPES)}; '{kind}' is not valid"]
    target = catalog_by_id.get(ref) if isinstance(ref, str) else None
    if not isinstance(target, dict):
        return [f"listener '{label}' owner.ref '{ref}' names no catalog object"]
    expected = OWNER_KIND_TYPES[kind]
    if target.get("type") != expected:
        return [
            f"listener '{label}' owner.ref '{ref}' is a {target.get('type')} object, not a {expected} "
            f"as owner.kind '{kind}' requires"
        ]
    return []


register_ratchet_rule("listener-owner", _check_listener_owner)


LISTENER_DEFAULT_PORTS = {"http": 80, "https": 443}
_LISTENER_TEMPLATED_SEGMENT = re.compile(r"^(\{[^{}/]+\}|:[A-Za-z_][A-Za-z0-9_]*)$")


def normalize_listener_endpoint(endpoint: Any) -> str:
    """Path of a listener endpoint: a leading scheme and host are dropped (the host is never persisted or keyed),
    query strings and fragments are dropped, templated path parameters ({name} or :name) become {}, and trailing
    or repeated slashes are removed. A :// that appears after a leading slash is part of the path, not a scheme."""
    text = str(endpoint or "").strip()
    leading = re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", text)
    if leading:
        text = text[leading.end():]
        starts = [i for i in (text.find(sep) for sep in ("/", "?", "#")) if i >= 0]
        start = min(starts, default=len(text))
        text = text[start:] if text[start:start + 1] == "/" else ""
    cut = len(text)
    for sep in ("?", "#"):
        i = text.find(sep)
        if i >= 0:
            cut = min(cut, i)
    text = text[:cut]
    segments = ["{}" if _LISTENER_TEMPLATED_SEGMENT.match(seg) else seg for seg in text.split("/") if seg]
    return "/" + "/".join(segments)


def listener_identity(obj: dict[str, Any]) -> tuple[str, str, str, int, str] | None:
    """Exact identity of a listener: (owner kind, owner ref, protocol, port, normalized endpoint).
    A missing port takes the protocol's default port; None is returned when the identity cannot be formed."""
    if obj.get("type") != "listener" or not isinstance(obj.get("owner"), dict):
        return None
    kind = obj["owner"].get("kind")
    ref = obj["owner"].get("ref")
    protocol = str(obj.get("protocol") or "").strip().lower()
    if not isinstance(kind, str) or not isinstance(ref, str) or not protocol:
        return None
    port = obj.get("port")
    if port is None:
        port = LISTENER_DEFAULT_PORTS.get(protocol)
    if not isinstance(port, int) or isinstance(port, bool):
        return None
    return (kind, ref, protocol, port, normalize_listener_endpoint(obj.get("endpoint")))


register_ratchet_rule("relationship-definition-endpoint", _check_relationship_definition_endpoint)


def _is_listener(obj: Any) -> bool:
    return isinstance(obj, dict) and obj.get("type") == "listener"


def _listener_owner_ref(listener: dict) -> Any:
    owner = listener.get("owner")
    return owner.get("ref") if isinstance(owner, dict) else None


def _listener_dependency_messages(obj: dict, catalog_by_id: dict) -> list[str]:
    # A product component's runtimeSpec.dependencies[].interface may be a listener UID; that listener must be owned by ref.
    runtime_spec = obj.get("runtimeSpec")
    dependencies = runtime_spec.get("dependencies") if isinstance(runtime_spec, dict) else None
    if not isinstance(dependencies, list):
        return []
    messages: list[str] = []
    for index, dependency in enumerate(dependencies):
        if not isinstance(dependency, dict) or not isinstance(dependency.get("interface"), str):
            continue
        interface = dependency["interface"].strip()
        listener = catalog_by_id.get(interface) if re.match(UID_PATTERN_TEXT, interface) else None
        if not _is_listener(listener):
            continue
        ref = dependency.get("ref")
        if _listener_owner_ref(listener) != str(ref or "").strip():
            messages.append(
                f"runtimeSpec.dependencies[{index}].interface '{interface}' is a listener owned by "
                f"'{_listener_owner_ref(listener)}', not by its ref '{ref}'"
            )
    return messages


def _check_relationship_target_listener(obj: dict, catalog_by_id: dict, context: dict) -> Iterable[str]:
    # Ratcheted: a relationship names the exact listener it calls (targetListener). For a catalog target the listener
    # must be owned by that target; an externalTarget has no owner to compare, so any real listener serves.
    if obj.get("_derived"):
        return []
    if obj.get("type") == "product_component":
        return _listener_dependency_messages(obj, catalog_by_id)
    if obj.get("type") != "relationship":
        return []
    rel = obj.get("name") or obj.get("uid")
    ref = obj.get("targetListener")
    if not is_non_empty(ref):
        return [f"relationship '{rel}' names no targetListener: reference the listener the call uses"]
    listener = catalog_by_id.get(str(ref).strip())
    if not _is_listener(listener):
        return [f"relationship '{rel}' targetListener '{ref}' names no listener object"]
    target_ref = obj.get("target")
    if is_non_empty(target_ref) and _listener_owner_ref(listener) != str(target_ref).strip():
        return [
            f"relationship '{rel}' targetListener '{ref}' is owned by '{_listener_owner_ref(listener)}', "
            f"not by its target '{target_ref}'"
        ]
    return []


register_ratchet_rule("relationship-target-listener", _check_relationship_target_listener)


# ---------------------------------------------------------------------------
# Deprecated relationship fields (#368)
#
# flow: inbound, flow: bidirectional and free-text externalTarget are deprecated but still valid. These ratcheted
# rules make existing uses `baseline:` warnings after --write-baseline and fail only new or edited relationships.
# Derived relationships (runtimeSpec.dependencies) are exempt: they are not authored as relationship objects.
# ---------------------------------------------------------------------------
DEPRECATED_FLOWS = ("inbound", "bidirectional")


def _authored_relationship(obj: dict) -> bool:
    return obj.get("type") == "relationship" and not obj.get("_derived")


def _relationship_flow(obj: dict) -> str:
    flow = obj.get("flow")
    return flow.strip().lower() if isinstance(flow, str) else ""


def _check_relationship_flow_deprecated(obj: dict, catalog_by_id: dict, context: dict) -> Iterable[str]:
    if not _authored_relationship(obj):
        return []
    flow = _relationship_flow(obj)
    if flow not in DEPRECATED_FLOWS:
        return []
    rel = obj.get("name") or obj.get("uid")
    if flow == "bidirectional":
        fix = "a request/response call is flow outbound (or no flow) with direction synchronous"
    else:
        fix = "make the caller the source and the called object the target, then drop flow (outbound is the default)"
    return [f"relationship '{rel}' uses deprecated flow '{flow}': {fix}"]


register_ratchet_rule("relationship-flow-deprecated", _check_relationship_flow_deprecated)


def _check_relationship_external_target_freetext(obj: dict, catalog_by_id: dict, context: dict) -> Iterable[str]:
    if not _authored_relationship(obj) or not is_non_empty(obj.get("externalTarget")):
        return []
    rel = obj.get("name") or obj.get("uid")
    text = str(obj["externalTarget"]).strip()
    return [
        f"relationship '{rel}' uses deprecated free-text externalTarget '{text}': record the external party as a "
        f"system object with a listener (Listener Lookup Before Create), then set target and targetListener"
    ]


register_ratchet_rule("relationship-external-target-freetext", _check_relationship_external_target_freetext)


def _owns_listener(catalog_by_id: dict, uid: str) -> bool:
    return any(_is_listener(item) and _listener_owner_ref(item) == uid for item in catalog_by_id.values())


def _check_relationship_source_is_listener_side(obj: dict, catalog_by_id: dict, context: dict) -> Iterable[str]:
    # Heuristic, and only ever on flow: inbound (already flagged by relationship-flow-deprecated): the source looks
    # like the side being called (it owns a listener, or the other end is an outside party), so the caller is
    # probably recorded as the target.
    if not _authored_relationship(obj) or _relationship_flow(obj) != "inbound":
        return []
    source = str(obj.get("source") or "").strip()
    target_ref = str(obj.get("target") or "").strip()
    target = catalog_by_id.get(target_ref) if target_ref else None
    reasons = []
    if source and _owns_listener(catalog_by_id, source):
        reasons.append("its source owns a listener")
    if not target_ref and is_non_empty(obj.get("externalTarget")):
        reasons.append("its target is the free-text outside party")
    elif isinstance(target, dict) and target.get("type") == "system":
        reasons.append("its target is an external system")
    if not reasons:
        return []
    rel = obj.get("name") or obj.get("uid")
    return [
        f"relationship '{rel}' looks like it records the listener side as source ({' and '.join(reasons)}): the caller "
        f"is the source; swap source and target, or, for an unknown outside caller, record the protection on the "
        f"listener's authenticationModel or description instead"
    ]


register_ratchet_rule("relationship-source-is-listener-side", _check_relationship_source_is_listener_side)


# ---------------------------------------------------------------------------
# SDP completeness gate (#341 E2)
#
# A software deployment pattern cannot be complete while a call in it targets a
# stub listener owned by an internal component (owner.kind product_component or
# data_component). Stubs owned by an external_system (a vendor) do not block.
# The calls of a pattern are traversed from its service groups' deployableObjects
# (and the pattern itself): every relationship from one of them that names a
# targetListener, and every runtimeSpec.dependencies[].interface listener UID.
# ---------------------------------------------------------------------------
LISTENER_INTERNAL_OWNER_KINDS = ("product_component", "data_component")


def sdp_listener_calls(sdp: dict[str, Any], catalog_by_id: dict[str, dict[str, Any]]) -> list[tuple[str, str, str]]:
    """Return (caller uid, how the call is recorded, listener uid) for every listener call in an SDP, in order."""
    callers: list[str] = []
    sdp_uid = str(sdp.get("uid") or "")
    if sdp_uid:
        callers.append(sdp_uid)
    for group in sdp.get("serviceGroups") or []:
        if not isinstance(group, dict):
            continue
        for entry in group.get("deployableObjects") or []:
            ref = entry.get("ref") if isinstance(entry, dict) else None
            if is_non_empty(ref) and str(ref).strip() not in callers:
                callers.append(str(ref).strip())
    caller_set = set(callers)
    calls: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str, str]] = set()

    def add(caller: str, via: str, listener_uid: Any) -> None:
        if not isinstance(listener_uid, str) or not listener_uid.strip():
            return
        key = (caller, via, listener_uid.strip())
        if key not in seen:
            seen.add(key)
            calls.append(key)

    relationships = sorted(
        (
            rel for rel in catalog_by_id.values()
            if isinstance(rel, dict) and rel.get("type") == "relationship"
            and str(rel.get("source") or "").strip() in caller_set
        ),
        key=lambda rel: str(rel.get("uid") or ""),
    )
    for caller in callers:
        for rel in relationships:
            if str(rel.get("source") or "").strip() == caller:
                add(caller, f"relationship '{rel.get('name') or rel.get('uid')}'", rel.get("targetListener"))
        obj = catalog_by_id.get(caller)
        runtime_spec = obj.get("runtimeSpec") if isinstance(obj, dict) else None
        dependencies = runtime_spec.get("dependencies") if isinstance(runtime_spec, dict) else None
        for index, dependency in enumerate(dependencies if isinstance(dependencies, list) else []):
            if isinstance(dependency, dict):
                add(caller, f"runtimeSpec.dependencies[{index}].interface", dependency.get("interface"))
    return calls


def sdp_blocking_stub_listeners(
    sdp: dict[str, Any], catalog_by_id: dict[str, dict[str, Any]]
) -> list[tuple[str, str, dict[str, Any]]]:
    """Return (caller uid, via, listener) for each call in the SDP that targets an internally owned stub listener."""
    blocking: list[tuple[str, str, dict[str, Any]]] = []
    for caller, via, listener_uid in sdp_listener_calls(sdp, catalog_by_id):
        listener = catalog_by_id.get(listener_uid)
        if not _is_listener(listener) or listener.get("catalogStatus") != "stub":
            continue
        owner = listener.get("owner") if isinstance(listener.get("owner"), dict) else {}
        if owner.get("kind") in LISTENER_INTERNAL_OWNER_KINDS:
            blocking.append((caller, via, listener))
    return blocking


def _check_sdp_internal_stub_listeners(obj: dict, catalog_by_id: dict, context: dict) -> Iterable[str]:
    # Ratcheted: a complete SDP names every internally owned stub listener its calls target.
    if obj.get("type") != "software_deployment_pattern" or obj.get("catalogStatus") != "complete":
        return []
    messages: list[str] = []
    for caller, via, listener in sdp_blocking_stub_listeners(obj, catalog_by_id):
        caller_obj = catalog_by_id.get(caller) or {}
        caller_name = caller_obj.get("name") or caller
        owner = listener.get("owner") if isinstance(listener.get("owner"), dict) else {}
        messages.append(
            f"pattern cannot be complete: {caller_name} ({caller}) calls stub listener "
            f"'{listener.get('name') or listener.get('uid')}' ({listener.get('uid')}) owned by internal "
            f"{owner.get('kind')} '{owner.get('ref')}' through {via}; finish the listener or set the pattern's "
            "catalogStatus to incomplete"
        )
    return messages


def sdp_dependent_objects(sdp: dict[str, Any], catalog_by_id: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Objects the SDP completeness gate depends on: the pattern's deployable objects, every relationship
    from the pattern or one of them, and every listener those calls target. Sorted by uid."""
    sdp_uid = str(sdp.get("uid") or "")
    callers = {sdp_uid}
    for group in sdp.get("serviceGroups") or []:
        if not isinstance(group, dict):
            continue
        for entry in group.get("deployableObjects") or []:
            ref = entry.get("ref") if isinstance(entry, dict) else None
            if is_non_empty(ref):
                callers.add(str(ref).strip())
    dependents: dict[str, dict[str, Any]] = {}
    for uid in callers:
        obj = catalog_by_id.get(uid)
        if isinstance(obj, dict) and uid != sdp_uid:
            dependents[uid] = obj
    for rel in catalog_by_id.values():
        if (
            isinstance(rel, dict)
            and rel.get("type") == "relationship"
            and str(rel.get("source") or "").strip() in callers
            and is_non_empty(rel.get("uid"))
        ):
            dependents[str(rel["uid"])] = rel
    for _caller, _via, listener_uid in sdp_listener_calls(sdp, catalog_by_id):
        listener = catalog_by_id.get(listener_uid)
        if isinstance(listener, dict):
            dependents[listener_uid] = listener
    return [dependents[uid] for uid in sorted(dependents)]


def _digest_sdp_with_dependents(obj: dict, catalog_by_id: dict) -> str:
    # The gate is ratcheted on the pattern and the objects it depends on: a change to any of them re-arms it.
    dumped = yaml.safe_dump(
        {"object": obj, "dependents": sdp_dependent_objects(obj, catalog_by_id)},
        sort_keys=True,
        allow_unicode=True,
    )
    return hashlib.sha256(dumped.encode("utf-8")).hexdigest()


register_ratchet_rule(
    "sdp-internal-stub-listener", _check_sdp_internal_stub_listeners, digest=_digest_sdp_with_dependents
)


def object_hash(obj: dict[str, Any]) -> str:
    dumped = yaml.safe_dump(obj, sort_keys=True, allow_unicode=True)
    return hashlib.sha256(dumped.encode("utf-8")).hexdigest()


def collect_ratchet_violations(
    objects: dict[Path, dict[str, Any]],
    catalog_by_id: dict[str, dict[str, Any]],
    workspace_root: Path | None = None,
    workspace_config: dict[str, Any] | None = None,
) -> list[tuple[str, str, str, Path, str]]:
    """Return (rule_id, uid, message, path, hash) for every ratcheted violation."""
    context: dict[str, Any] = {
        "workspace_root": workspace_root,
        "workspace_config": workspace_config or {},
        "paths": {
            str(o["uid"]): p
            for p, o in sorted(objects.items())
            if isinstance(o, dict) and is_non_empty(o.get("uid"))
        },
    }
    found: list[tuple[str, str, str, Path, str]] = []
    for path, obj in objects.items():
        if not isinstance(obj, dict) or not is_non_empty(obj.get("uid")):
            continue
        uid = str(obj["uid"])
        for rule_id in sorted(RATCHET_RULES):
            messages = list(RATCHET_RULES[rule_id](obj, catalog_by_id, context))
            if messages:
                digest = RATCHET_DIGESTS.get(rule_id)
                content_hash = digest(obj, catalog_by_id) if digest else object_hash(obj)
                found.append((rule_id, uid, "; ".join(messages), path, content_hash))
    found.sort(key=lambda item: (item[0], item[1]))
    return found


def framework_version_text(workspace_root: Path) -> str:
    candidates = [REPO_ROOT / "draft-framework.yaml", FRAMEWORK_ROOT / "draft-framework.yaml"]
    for candidate in candidates:
        if candidate.is_file():
            try:
                data = yaml.safe_load(candidate.read_text(encoding="utf-8")) or {}
            except Exception:  # noqa: BLE001
                continue
            if isinstance(data, dict) and data.get("version"):
                return str(data["version"])
    lock = workspace_root / ".draft" / "framework.lock"
    if lock.is_file():
        try:
            data = yaml.safe_load(lock.read_text(encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001
            data = {}
        framework = data.get("framework") if isinstance(data, dict) else None
        if isinstance(framework, dict) and framework.get("version"):
            return str(framework["version"])
    return "unknown"


def load_baseline(workspace_root: Path, failures: list[str]) -> dict[tuple[str, str], str]:
    path = workspace_root / BASELINE_RELATIVE_PATH
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    try:
        data = yaml.safe_load(text) or {}
    except Exception as exc:  # noqa: BLE001
        failures.append(f"{path}: Fix validation baseline YAML; parser reported {exc}")
        return {}
    entries = data.get("entries") if isinstance(data, dict) else None
    if entries is None and isinstance(data, dict) and not data:
        return {}
    if not isinstance(entries, list):
        failures.append(f"{path}: Make the validation baseline a mapping with an 'entries' list")
        return {}
    baseline: dict[tuple[str, str], str] = {}
    for entry in entries:
        if isinstance(entry, dict) and entry.get("rule") and entry.get("uid"):
            key = (str(entry["rule"]), str(entry["uid"]))
            if key in baseline:
                failures.append(
                    f"{path}: Remove the duplicate baseline entry for rule '{key[0]}' uid '{key[1]}'"
                )
                continue
            baseline[key] = str(entry.get("hash", ""))
    return baseline


def write_baseline(workspace_root: Path, violations: list[tuple[str, str, str, Path, str]]) -> int:
    entries = sorted(
        ({"rule": rule, "uid": uid, "hash": digest} for rule, uid, _msg, _path, digest in violations),
        key=lambda entry: (entry["rule"], entry["uid"]),
    )
    document = {
        "schemaVersion": BASELINE_SCHEMA_VERSION,
        "frameworkVersion": framework_version_text(workspace_root),
        "entries": entries,
    }
    path = workspace_root / BASELINE_RELATIVE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return len(entries)


def apply_ratchet(
    violations: list[tuple[str, str, str, Path, str]],
    baseline: dict[tuple[str, str], str],
    use_baseline: bool,
    failures: list[str],
    warnings: list[str],
) -> None:
    current = set()
    for rule, uid, message, path, digest in violations:
        current.add((rule, uid))
        text = f"{path}: [{rule}] {uid}: {message}"
        if use_baseline and baseline.get((rule, uid)) == digest:
            warnings.append(f"baseline: {text}")
        else:
            failures.append(text)
    if use_baseline:
        for rule, uid in sorted(baseline):
            if (rule, uid) not in current:
                warnings.append(
                    f"stale baseline entry: rule '{rule}' uid '{uid}' no longer violates or no longer exists; "
                    f"run validate.py --write-baseline to drop it"
                )


def load_workspace_requirements(workspace_root: Path, failures: list[str]) -> dict[str, Any]:
    config_path = workspace_root / ".draft" / "workspace.yaml"
    if not config_path.exists():
        return {"active_groups": set(), "require_active_group_disposition": False}
    try:
        data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001
        failures.append(f"{config_path}: Fix workspace configuration YAML; parser reported {exc}")
        return {"active_groups": set(), "require_active_group_disposition": False}
    if not isinstance(data, dict):
        failures.append(f"{config_path}: Make workspace configuration a mapping at the top level")
        return {"active_groups": set(), "require_active_group_disposition": False}

    requirements = data.get("requirements") or {}
    if not isinstance(requirements, dict):
        failures.append(f"{config_path}: Make requirements a mapping with activeRequirementGroups")
        return {"active_groups": set(), "require_active_group_disposition": False}

    active = requirements.get("activeRequirementGroups") or []
    if not isinstance(active, list):
        failures.append(f"{config_path}: Set requirements.activeRequirementGroups to a list of requirement_group UIDs")
        active = []
    active_groups = {str(group_id) for group_id in active if is_non_empty(group_id)}
    return {
        "active_groups": active_groups,
        "require_active_group_disposition": requirements.get("requireActiveRequirementGroupDisposition") is True,
    }


def load_workspace_decision_record_approval_policy(workspace_root: Path, failures: list[str]) -> dict[str, Any]:
    config_path = workspace_root / ".draft" / "workspace.yaml"
    if not config_path.exists():
        return {"enforcement": "none"}
    try:
        data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001
        failures.append(f"{config_path}: Fix workspace configuration YAML; parser reported {exc}")
        return {"enforcement": "none"}
    if not isinstance(data, dict):
        failures.append(f"{config_path}: Make workspace configuration a mapping at the top level")
        return {"enforcement": "none"}

    policy = data.get("decisionRecordApproval")
    if policy is None:
        return {"enforcement": "none"}
    if not isinstance(policy, dict):
        failures.append(f"{config_path}: Make decisionRecordApproval a mapping")
        return {"enforcement": "none"}
    if not policy:
        return {"enforcement": "none"}

    return policy


def load_workspace_business_taxonomy(workspace_root: Path, failures: list[str]) -> dict[str, Any]:
    config_path = workspace_root / ".draft" / "workspace.yaml"
    if not config_path.exists():
        return {"pillars": {}, "hierarchy_nodes": {}, "require_sdp_pillar": False}
    try:
        data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001
        failures.append(f"{config_path}: Fix workspace configuration YAML; parser reported {exc}")
        return {"pillars": {}, "hierarchy_nodes": {}, "require_sdp_pillar": False}
    if not isinstance(data, dict):
        failures.append(f"{config_path}: Make workspace configuration a mapping at the top level")
        return {"pillars": {}, "hierarchy_nodes": {}, "require_sdp_pillar": False}

    taxonomy = data.get("businessTaxonomy") or {}
    if not taxonomy:
        return {"pillars": {}, "hierarchy_nodes": {}, "require_sdp_pillar": False}
    if not isinstance(taxonomy, dict):
        failures.append(f"{config_path}: Make businessTaxonomy a mapping with pillars")
        return {"pillars": {}, "hierarchy_nodes": {}, "require_sdp_pillar": False}

    pillars = taxonomy.get("pillars") or []
    if not isinstance(pillars, list):
        failures.append(f"{config_path}: Set businessTaxonomy.pillars to a list of company pillar mappings")
        pillars = []

    pillar_by_id: dict[str, dict[str, Any]] = {}
    for index, pillar in enumerate(pillars):
        context = f"{config_path}: businessTaxonomy.pillars[{index}]"
        if not isinstance(pillar, dict):
            failures.append(f"{context}: Change pillar entry to a mapping with id and name")
            continue
        pillar_id = str(pillar.get("id") or "").strip()
        if not pillar_id:
            failures.append(f"{context}: Add id using business-pillar.<slug>")
            continue
        if not BUSINESS_PILLAR_ID_PATTERN.match(pillar_id):
            failures.append(f"{context}: Rename id '{pillar_id}' so it matches business-pillar.<slug>")
        if pillar_id in pillar_by_id:
            failures.append(f"{context}: Remove duplicate business pillar id '{pillar_id}'")
        if not is_non_empty(pillar.get("name")):
            failures.append(f"{context}: Add name so the browser can show the business pillar clearly")
        owner = pillar.get("owner")
        if owner is not None and not isinstance(owner, dict):
            failures.append(f"{context}: Change owner to a mapping with team and optional contact")
        pillar_by_id[pillar_id] = pillar

    hierarchy_nodes_by_id: dict[str, dict[str, Any]] = {}

    def parse_hierarchy_node(node: Any, parent_lineage: list[dict[str, Any]], context_path: str):
        if not isinstance(node, dict):
            failures.append(f"{context_path}: Change hierarchy node entry to a mapping with id, name, type, and optional children")
            return
        node_id = str(node.get("id") or "").strip()
        if not node_id:
            failures.append(f"{context_path}: Add id to hierarchy node")
            return
        if node_id in hierarchy_nodes_by_id:
            failures.append(f"{context_path}: Remove duplicate hierarchy node id '{node_id}'")
        
        name = str(node.get("name") or "").strip()
        if not name:
            failures.append(f"{context_path}: Add name to hierarchy node '{node_id}'")

        node_type = str(node.get("type") or "").strip()
        if not node_type:
            failures.append(f"{context_path}: Add type to hierarchy node '{node_id}'")

        node_entry = {
            "id": node_id,
            "name": name,
            "type": node_type,
            "lineage": parent_lineage,
        }
        hierarchy_nodes_by_id[node_id] = node_entry

        children = node.get("children") or []
        if not isinstance(children, list):
            failures.append(f"{context_path} (node '{node_id}'): Set children to a list of hierarchy node mappings")
            children = []

        current_lineage = parent_lineage + [{"id": node_id, "name": name, "type": node_type}]
        for idx, child in enumerate(children):
            parse_hierarchy_node(child, current_lineage, f"{context_path}.children[{idx}]")

    if "businessUnits" in taxonomy:
        business_units = taxonomy.get("businessUnits") or []
        if not isinstance(business_units, list):
            failures.append(f"{config_path}: Set businessTaxonomy.businessUnits to a list of business unit mappings")
            business_units = []

        business_units_by_id: dict[str, dict[str, Any]] = {}
        for index, bu in enumerate(business_units):
            context = f"{config_path}: businessTaxonomy.businessUnits[{index}]"
            if not isinstance(bu, dict):
                failures.append(f"{context}: Change business unit entry to a mapping with id and name")
                continue
            bu_id = str(bu.get("id") or "").strip()
            if not bu_id:
                failures.append(f"{context}: Add id to business unit")
                continue
            if bu_id in business_units_by_id:
                failures.append(f"{context}: Remove duplicate business unit id '{bu_id}'")
            
            name = str(bu.get("name") or "").strip()
            if not name:
                failures.append(f"{context}: Add name to business unit '{bu_id}'")
            
            owner = bu.get("owner")
            if owner is not None and not isinstance(owner, dict):
                failures.append(f"{context}: Change owner to a mapping with team and optional contact")

            bu_entry = {
                "id": bu_id,
                "name": name,
                "type": "business_unit",
                "lineage": [],
            }
            business_units_by_id[bu_id] = bu_entry
            hierarchy_nodes_by_id[bu_id] = bu_entry

        catalog_path = workspace_root / "catalog"
        if catalog_path.exists():
            for path in sorted(catalog_path.rglob("*.yaml")):
                if any(part in SKIP_DIRS for part in path.relative_to(workspace_root).parts):
                    continue
                try:
                    yaml_data = load_yaml(path)
                except Exception:
                    continue
                if not isinstance(yaml_data, dict) or yaml_data.get("type") != "business_unit_hierarchy":
                    continue

                bu_id = yaml_data.get("businessUnit")
                if not bu_id:
                    failures.append(f"{display_path(path)}: Add businessUnit referencing a business unit in .draft/workspace.yaml")
                    continue
                bu_id = str(bu_id).strip()
                if bu_id not in business_units_by_id:
                    failures.append(f"{display_path(path)}: Replace businessUnit '{bu_id}' with a business unit declared in .draft/workspace.yaml")
                    continue

                hierarchy = yaml_data.get("hierarchy") or []
                if not isinstance(hierarchy, list):
                    failures.append(f"{display_path(path)}: Set hierarchy to a list of hierarchy node mappings")
                    continue

                parent_bu = business_units_by_id[bu_id]
                bu_lineage = [{"id": parent_bu["id"], "name": parent_bu["name"], "type": parent_bu["type"]}]

                for idx, root_node in enumerate(hierarchy):
                    parse_hierarchy_node(root_node, bu_lineage, f"{display_path(path)}: hierarchy[{idx}]")

    else:
        hierarchy = taxonomy.get("hierarchy") or []
        if not isinstance(hierarchy, list):
            failures.append(f"{config_path}: Set businessTaxonomy.hierarchy to a list of hierarchy node mappings")
        else:
            for index, root_node in enumerate(hierarchy):
                parse_hierarchy_node(root_node, [], f"{config_path}: businessTaxonomy.hierarchy[{index}]")

    return {
        "pillars": pillar_by_id,
        "hierarchy_nodes": hierarchy_nodes_by_id,
        "require_sdp_pillar": taxonomy.get("requireSoftwareDeploymentPatternPillar") is True,
    }


def load_workspace_config(workspace_root: Path, failures: list[str]) -> dict[str, Any]:
    config_path = workspace_root / ".draft" / "workspace.yaml"
    if not config_path.exists():
        return {}
    try:
        data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001
        failures.append(f"{config_path}: Fix workspace configuration YAML; parser reported {exc}")
        return {}
    if not isinstance(data, dict):
        failures.append(f"{config_path}: Make workspace configuration a mapping at the top level")
        return {}
    return data


def vocabulary_source_paths(workspace_root: Path, config: dict[str, Any], definition: dict[str, Any]) -> list[Path]:
    sources: list[Path] = []
    raw_sources = config.get("sources")
    raw_source = config.get("source")
    if is_non_empty(raw_source):
        raw_sources = [raw_source, *(raw_sources if isinstance(raw_sources, list) else [])]
    if isinstance(raw_sources, list):
        for source in raw_sources:
            if not is_non_empty(source):
                continue
            path = Path(str(source))
            sources.append(path if path.is_absolute() else workspace_root / path)

    default_path = workspace_root / "configurations" / "vocabulary" / str(definition["default_file"])
    if default_path.exists() and default_path not in sources:
        sources.append(default_path)
    return sources


def collect_vocabulary_values(
    values: Any,
    context: str,
    vocabulary_key: str,
    values_by_id: dict[str, dict[str, Any]],
    failures: list[str],
    warnings: list[str],
) -> None:
    if values is None:
        return
    if not isinstance(values, list):
        failures.append(f"{context}: Change values to a list of {vocabulary_key} mappings")
        return

    for index, entry in enumerate(values):
        entry_context = f"{context}.values[{index}]"
        if not isinstance(entry, dict):
            failures.append(f"{entry_context}: Change vocabulary entry to a mapping")
            continue
        entry_id = str(entry.get("id") or "").strip()
        if not entry_id:
            failures.append(f"{entry_context}: Add id for this vocabulary value")
            continue
        if entry_id in values_by_id:
            failures.append(f"{entry_context}: Remove duplicate vocabulary id '{entry_id}'")
            continue
        if not is_non_empty(entry.get("name")):
            warnings.append(f"{entry_context}: Add name so the vocabulary value is clear in interviews and browser views")
        status = str(entry.get("status") or "approved").strip()
        if status not in VALID_VOCABULARY_VALUE_STATUSES:
            failures.append(
                f"{entry_context}: Set status to one of {sorted(VALID_VOCABULARY_VALUE_STATUSES)}; '{status}' is not valid"
            )
        values_by_id[entry_id] = {**entry, "id": entry_id, "status": status}


def load_vocabulary_source(
    path: Path,
    vocabulary_key: str,
    values_by_id: dict[str, dict[str, Any]],
    failures: list[str],
    warnings: list[str],
) -> None:
    if not path.exists():
        failures.append(f"{path}: Vocabulary source file does not exist")
        return
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001
        failures.append(f"{path}: Fix vocabulary source YAML; parser reported {exc}")
        return
    if not isinstance(data, dict):
        failures.append(f"{path}: Make vocabulary source a mapping at the top level")
        return
    declared_key = data.get("vocabulary")
    if is_non_empty(declared_key) and str(declared_key) != vocabulary_key:
        failures.append(f"{path}: Set vocabulary to '{vocabulary_key}' or remove this source from workspace.yaml")
    collect_vocabulary_values(data.get("values"), f"{path}", vocabulary_key, values_by_id, failures, warnings)


def load_workspace_vocabulary(
    workspace_root: Path,
    failures: list[str],
    warnings: list[str],
) -> dict[str, dict[str, Any]]:
    workspace_config = load_workspace_config(workspace_root, failures)
    raw_vocabulary = workspace_config.get("vocabulary")
    if raw_vocabulary is None:
        return {}
    config_path = workspace_root / ".draft" / "workspace.yaml"
    if not isinstance(raw_vocabulary, dict):
        failures.append(f"{config_path}: Change vocabulary to a mapping of declared company vocabulary lists")
        return {}
    if not raw_vocabulary:
        return {}

    loaded: dict[str, dict[str, Any]] = {}
    for vocabulary_key, definition in VOCABULARY_DEFINITIONS.items():
        raw_config = raw_vocabulary.get(vocabulary_key)
        if raw_config is None:
            continue
        context = f"{config_path}: vocabulary.{vocabulary_key}"
        if isinstance(raw_config, list):
            config = {"values": raw_config}
        elif isinstance(raw_config, dict):
            config = raw_config
        else:
            failures.append(f"{context}: Change vocabulary list declaration to a mapping with mode, source, and values")
            continue

        mode = str(config.get("mode") or "advisory").strip()
        if mode not in VALID_VOCABULARY_MODES:
            failures.append(f"{context}: Set mode to advisory or gated; '{mode}' is not valid")
            mode = "advisory"

        review_by = config.get("reviewBy")
        review_date = parse_lifecycle_date(review_by) if review_by else None
        if review_date and review_date < validation_date():
            warnings.append(
                f"{context}: reviewBy {review_date.isoformat()} has passed; review advisory vocabulary before it becomes permanent"
            )

        values_by_id: dict[str, dict[str, Any]] = {}
        collect_vocabulary_values(config.get("values"), context, vocabulary_key, values_by_id, failures, warnings)
        for source_path in vocabulary_source_paths(workspace_root, config, definition):
            load_vocabulary_source(source_path, vocabulary_key, values_by_id, failures, warnings)

        approved_ids = {
            value_id
            for value_id, value in values_by_id.items()
            if str(value.get("status") or "approved") == "approved"
        }
        loaded[vocabulary_key] = {
            "key": vocabulary_key,
            "label": definition["label"],
            "mode": mode,
            "values": values_by_id,
            "approved_ids": approved_ids,
            "sentinels": set(definition.get("sentinels", set())),
        }
    return loaded


def validate_workspace_requirements(
    workspace_root: Path,
    active_group_ids: set[str],
    catalog_by_id: dict[str, dict[str, Any]],
    failures: list[str],
    warnings: list[str],
) -> None:
    config_path = workspace_root / ".draft" / "workspace.yaml"
    for group_id in sorted(active_group_ids):
        group = catalog_by_id.get(group_id)
        if not group or group.get("type") != "requirement_group":
            failures.append(
                f"{config_path}: Activate only existing workspace-mode requirement groups; '{group_id}' was not found"
            )
        elif group.get("activation") != "workspace":
            warnings.append(
                f"{config_path}: Remove '{group_id}' from requirements.activeRequirementGroups; always-on requirement groups do not need workspace activation"
            )


def validate_software_deployment_business_context(
    obj: dict[str, Any],
    path: Path,
    business_taxonomy: dict[str, Any],
    failures: list[str],
) -> None:
    pillars = business_taxonomy.get("pillars", {})
    hierarchy_nodes = business_taxonomy.get("hierarchy_nodes", {})
    require_pillar = business_taxonomy.get("require_sdp_pillar") is True
    context = obj.get("businessContext")
    if context is None:
        if require_pillar:
            failures.append(
                f"{path}: Add businessContext.pillar or businessContext.ownerNode because .draft/workspace.yaml requires SoftwareDeploymentPatterns to declare a business pillar"
            )
        return
    if not isinstance(context, dict):
        failures.append(f"{path}: Change businessContext to a mapping with pillar, optional additionalPillars, productFamily, ownerNode, and notes")
        return

    owner_node_id = context.get("ownerNode")
    if owner_node_id is not None:
        owner_node_id = str(owner_node_id).strip()
        if not owner_node_id:
            failures.append(f"{path}: Add value to businessContext.ownerNode")
        elif owner_node_id not in hierarchy_nodes:
            failures.append(f"{path}: Replace businessContext.ownerNode '{owner_node_id}' with a declared hierarchy node id")

    pillar = str(context.get("pillar") or "").strip()
    if require_pillar:
        has_valid_pillar = bool(pillar and (pillar in pillars or (hierarchy_nodes and pillar in hierarchy_nodes and hierarchy_nodes[pillar]["type"] == "pillar")))
        has_valid_owner_node = False
        if owner_node_id and owner_node_id in hierarchy_nodes:
            node = hierarchy_nodes[owner_node_id]
            if node["type"] == "pillar" or any(p["type"] == "pillar" for p in node["lineage"]):
                has_valid_owner_node = True
        
        if not (has_valid_pillar or has_valid_owner_node):
            failures.append(
                f"{path}: Add businessContext.pillar or businessContext.ownerNode (pointing to a node with a pillar in its lineage) to satisfy the required business pillar policy"
            )

    if pillar:
        if pillars and pillar not in pillars:
            if not (hierarchy_nodes and pillar in hierarchy_nodes and hierarchy_nodes[pillar]["type"] == "pillar"):
                failures.append(f"{path}: Replace businessContext.pillar '{pillar}' with a declared businessTaxonomy.pillars id or hierarchy pillar node id")
        elif not pillars:
            if not (hierarchy_nodes and pillar in hierarchy_nodes and hierarchy_nodes[pillar]["type"] == "pillar"):
                failures.append(f"{path}: Declare businessTaxonomy.pillars or hierarchy pillars in .draft/workspace.yaml before using businessContext.pillar '{pillar}'")

    additional = context.get("additionalPillars") or []
    if additional and not isinstance(additional, list):
        failures.append(f"{path}: Change businessContext.additionalPillars to a list of business pillar IDs")
        return
    if isinstance(additional, list):
        for index, additional_pillar in enumerate(additional):
            additional_id = str(additional_pillar or "").strip()
            if not additional_id:
                failures.append(f"{path}: Remove empty businessContext.additionalPillars[{index}]")
            elif pillars and additional_id not in pillars:
                if not (hierarchy_nodes and additional_id in hierarchy_nodes and hierarchy_nodes[additional_id]["type"] == "pillar"):
                    failures.append(
                        f"{path}: Replace businessContext.additionalPillars[{index}] '{additional_id}' with a declared businessTaxonomy.pillars id or hierarchy pillar node id"
                    )


def deep_merge(base: Any, patch: Any) -> Any:
    if isinstance(base, dict) and isinstance(patch, dict):
        merged = copy.deepcopy(base)
        for key, value in patch.items():
            if key in {"uid", "id", "type"}:
                continue
            merged[key] = deep_merge(merged.get(key), value)
        return merged
    return copy.deepcopy(patch)


def apply_object_patches(objects: dict[Path, dict[str, Any]], failures: list[str]) -> dict[Path, dict[str, Any]]:
    objects_by_uid = {
        str(obj["uid"]): obj
        for obj in objects.values()
        if isinstance(obj, dict) and is_non_empty(obj.get("uid"))
    }
    patched_by_uid: dict[str, dict[str, Any]] = {}
    for path, obj in objects.items():
        if obj.get("type") != "object_patch":
            continue
        target_uid = obj.get("target")
        patch = obj.get("patch")
        if not is_non_empty(target_uid):
            failures.append(f"{path}: object_patch must declare target uid")
            continue
        if not isinstance(patch, dict):
            failures.append(f"{path}: object_patch patch must be a mapping")
            continue
        target = patched_by_uid.get(str(target_uid)) or objects_by_uid.get(str(target_uid))
        if not target:
            failures.append(f"{path}: object_patch target uid '{target_uid}' does not exist")
            continue
        patched_by_uid[str(target_uid)] = deep_merge(target, patch)

    if not patched_by_uid:
        return objects

    patched_objects = dict(objects)
    for path, obj in objects.items():
        uid = obj.get("uid")
        if uid in patched_by_uid:
            patched_objects[path] = patched_by_uid[str(uid)]
    return patched_objects


def load_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError("top-level YAML document must be a mapping")
    return data


def load_schemas(root: Path) -> list[dict[str, Any]]:
    schemas: list[dict[str, Any]] = []
    for path in sorted(root.glob("*.yaml")):
        data = load_yaml(path)
        data["_schema_path"] = path
        schemas.append(data)
    return schemas


def is_non_empty(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict, tuple, set)):
        return len(value) > 0
    return True


def has_required_value(node: dict[str, Any], field: str) -> bool:
    if field not in node or node.get(field) is None:
        return False
    value = node.get(field)
    if isinstance(value, str):
        return bool(value.strip())
    return True


def object_uid(obj: dict[str, Any]) -> str:
    return str(obj.get("uid") or "")


def object_label(obj: dict[str, Any]) -> str:
    return str(obj.get("name") or obj.get("uid") or obj.get("id") or "unknown")


def normalized_name(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip()).casefold()


def normalized_aliases(obj: dict[str, Any]) -> set[str]:
    aliases = obj.get("aliases") or []
    if not isinstance(aliases, list):
        return set()
    return {normalized_name(alias) for alias in aliases if is_non_empty(alias)}


def object_source(path: Path, workspace_root: Path) -> str:
    resolved = path.resolve()
    try:
        resolved.relative_to(BASE_CONFIGURATION_ROOT.resolve())
        return "native"
    except ValueError:
        pass
    provider_root = (workspace_root / ".draft" / "providers").resolve()
    try:
        resolved.relative_to(provider_root)
        return "provider"
    except ValueError:
        pass
    return "workspace"


def validate_duplicate_capability_domain_names(
    objects: dict[Path, dict[str, Any]],
    workspace_root: Path,
    warnings: list[str],
) -> None:
    by_type_and_name: dict[tuple[str, str], list[tuple[Path, dict[str, Any], str]]] = {}
    for path, obj in objects.items():
        object_type = obj.get("type")
        if object_type not in {"capability", "domain"}:
            continue
        name_key = normalized_name(obj.get("name"))
        if not name_key:
            continue
        by_type_and_name.setdefault((str(object_type), name_key), []).append(
            (path, obj, object_source(path, workspace_root))
        )

    for (object_type, name_key), entries in sorted(by_type_and_name.items(), key=lambda item: item[0]):
        if len(entries) < 2:
            continue
        for left_index, (left_path, left_obj, left_source) in enumerate(entries):
            for right_path, right_obj, right_source in entries[left_index + 1:]:
                if name_key in normalized_aliases(left_obj) or name_key in normalized_aliases(right_obj):
                    continue
                if left_source == "native" and right_source == "workspace":
                    native_obj = left_obj
                    workspace_path, workspace_obj = right_path, right_obj
                elif left_source == "workspace" and right_source == "native":
                    native_obj = right_obj
                    workspace_path, workspace_obj = left_path, left_obj
                else:
                    warnings.append(
                        f"{right_path}: {right_source} {object_type} '{object_label(right_obj)}' ({object_uid(right_obj)}) "
                        f"duplicates {left_source} {object_type} '{object_label(left_obj)}' ({object_uid(left_obj)}). "
                        "Reconcile by retiring or renaming one object, or use aliases/object_patch when they intentionally refer to the same concept."
                    )
                    continue
                warnings.append(
                    f"{workspace_path}: workspace {object_type} '{object_label(workspace_obj)}' ({object_uid(workspace_obj)}) "
                    f"duplicates native {object_type} '{object_label(native_obj)}' ({object_uid(native_obj)}). "
                    "Reconcile by retiring the local object and overlaying the native one via an object_patch, or rename."
                )


def validate_capability_ownership_patches(
    objects: dict[Path, dict[str, Any]],
    catalog_by_id: dict[str, dict[str, Any]],
    capability_ids: set[str],
    warnings: list[str],
) -> None:
    # Check if there are any active capability-ownership patches in the workspace configurations
    has_patches = False
    for obj in objects.values():
        if isinstance(obj, dict) and obj.get("type") == "object_patch":
            target_uid = obj.get("target")
            if target_uid in capability_ids:
                has_patches = True
                break

    if not has_patches:
        # Check if there is any capability with zero implementations
        has_zero_impl_caps = False
        for cap_uid in capability_ids:
            cap = catalog_by_id.get(cap_uid)
            if isinstance(cap, dict):
                impls = cap.get("implementations")
                if not impls or not isinstance(impls, list) or len(impls) == 0:
                    has_zero_impl_caps = True
                    break
        if has_zero_impl_caps:
            warnings.append(
                "No active capability-ownership object patches found in workspace configurations. "
                "Capabilities have zero implementations, which will result in empty Acceptable Use grids. "
                "Ensure capability-ownership patches are configured under configurations/object-patches/"
            )


def requirement_group_name(group: dict[str, Any], fallback: str = "RequirementGroup") -> str:
    name = str(group.get("name") or fallback)
    return re.sub(r"\s+RequirementGroup$", "", name).strip() or fallback


def requirement_authority_prefix(group: dict[str, Any]) -> str:
    authority = group.get("authority")
    if isinstance(authority, dict):
        for key in ("shortName", "name"):
            value = authority.get(key)
            if is_non_empty(value):
                return str(value).strip()
    provider = group.get("provider")
    if isinstance(provider, dict):
        for key in ("shortName", "name", "id"):
            value = provider.get(key)
            if is_non_empty(value):
                return str(value).strip()
    return ""


def requirement_display_label(group: dict[str, Any], requirement: dict[str, Any]) -> str:
    requirement_id = str(requirement.get("id") or requirement.get("externalControlId") or "unknown")
    if requirement.get("externalControlId"):
        prefix = requirement_authority_prefix(group)
        return f"{prefix}.{requirement_id}" if prefix else requirement_id
    prefix = requirement_authority_prefix(group)
    group_name = requirement_group_name(group)
    return f"{prefix} {group_name} / {requirement_id}" if prefix else f"{group_name} / {requirement_id}"


def uid_repair_command(workspace_root: Path, path: Path, suggested_uid: str) -> str:
    try:
        file_arg = path.resolve().relative_to(workspace_root).as_posix()
    except ValueError:
        file_arg = display_path(path)
    repair_script = display_path(Path(__file__).with_name("repair_uids.py"))
    return f"python3 {repair_script} --workspace {workspace_root.as_posix()} --file {file_arg} --uid {suggested_uid}"


def repair_file_command(workspace_root: Path, path: Path) -> str:
    try:
        file_arg = path.resolve().relative_to(workspace_root).as_posix()
    except ValueError:
        file_arg = display_path(path)
    repair_script = display_path(Path(__file__).with_name("repair_uids.py"))
    return f"python3 {repair_script} --workspace {workspace_root.as_posix()} --file {file_arg}"


def validate_object_uids(
    objects: dict[Path, dict[str, Any]],
    workspace_root: Path,
    failures: list[str],
) -> None:
    seen: dict[str, Path] = {}
    existing = {
        str(obj.get("uid"))
        for obj in objects.values()
        if isinstance(obj, dict) and is_non_empty(obj.get("uid"))
    }
    for path, obj in objects.items():
        if not isinstance(obj, dict) or not is_non_empty(obj.get("type")):
            continue
        if obj.get("type") in WORKSPACE_DOCUMENT_TYPES:
            continue
        if "id" in obj:
            suggested = generate_uid(existing)
            existing.add(suggested)
            command = uid_repair_command(workspace_root, path, suggested)
            failures.append(
                f"{path}: Remove legacy field 'id' and use generated uid '{suggested}' for object identity. "
                f"Repair command: {command}"
            )
        uid = object_uid(obj)
        if not uid:
            suggested = generate_uid(existing)
            existing.add(suggested)
            command = uid_repair_command(workspace_root, path, suggested)
            failures.append(
                f"{path}: Add required field 'uid' with generated value '{suggested}'. "
                f"Repair command: {command}"
            )
            continue
        if not UID_PATTERN.match(uid):
            suggested = generate_uid(existing)
            existing.add(suggested)
            command = uid_repair_command(workspace_root, path, suggested)
            failures.append(
                f"{path}: Replace malformed uid '{uid}' with generated value '{suggested}'. "
                f"Repair command: {command}"
            )
        if uid in seen:
            suggested = generate_uid(existing)
            existing.add(suggested)
            command = uid_repair_command(workspace_root, path, suggested)
            failures.append(
                f"{path}: Replace duplicate uid '{uid}' with generated value '{suggested}' because it already appears in {seen[uid]}. "
                f"Repair command: {command}"
            )
        else:
            seen[uid] = path


def get_nested_value(node: Any, dotted_key: str) -> Any:
    current = node
    for part in dotted_key.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def schema_specificity(schema: dict[str, Any]) -> int:
    return sum(1 for key in ("subtype", "category", "serviceCategory") if is_non_empty(schema.get(key)))


def select_schema(obj: dict[str, Any], schemas: list[dict[str, Any]]) -> dict[str, Any] | None:
    candidates: list[dict[str, Any]] = []
    for schema in schemas:
        if schema.get("type") != obj.get("type"):
            continue
        if is_non_empty(schema.get("subtype")) and schema.get("subtype") != obj.get("subtype"):
            continue
        if is_non_empty(schema.get("category")) and schema.get("category") != obj.get("category"):
            continue
        if is_non_empty(schema.get("serviceCategory")) and schema.get("serviceCategory") != obj.get("serviceCategory"):
            continue
        candidates.append(schema)
    if not candidates:
        return None
    return sorted(candidates, key=schema_specificity, reverse=True)[0]


def matches_conditions(obj: dict[str, Any], conditions: dict[str, Any]) -> bool:
    for key, expected in conditions.items():
        value = obj.get(key)
        if isinstance(expected, list):
            if value not in expected:
                return False
        elif value != expected:
            return False
    return True


def validate_schema_section(
    node: dict[str, Any],
    schema: dict[str, Any],
    context: str,
    failures: list[str],
    root_schema: dict[str, Any] | None = None,
    warnings: list[str] | None = None,
) -> None:
    root_schema = root_schema or schema
    field_descriptions = schema.get("fieldDescriptions") if isinstance(schema.get("fieldDescriptions"), dict) else {}
    for field in schema.get("requiredFields", []):
        if not has_required_value(node, field):
            hint = field_descriptions.get(field, "Populate this field with a valid value for the selected schema.")
            failures.append(f"{context}: Add required field '{field}' — {hint}")

    uid_pattern = schema.get("uidPattern")
    if uid_pattern and is_non_empty(node.get("uid")) and not re.match(str(uid_pattern), str(node.get("uid"))):
        failures.append(f"{context}: Replace uid '{node.get('uid')}' so it matches pattern {uid_pattern}")

    for field, allowed_values in (schema.get("enumFields") or {}).items():
        value = node.get(field)
        if value is None or value == "":
            continue
        if isinstance(value, list):
            invalid = [item for item in value if item not in allowed_values]
            if invalid:
                failures.append(f"{context}: Set elements in list {field} to one of {allowed_values}; invalid values: {invalid}")
        else:
            if value not in allowed_values:
                failures.append(f"{context}: Set {field} to one of {allowed_values}; '{value}' is not valid")

    for field, expected_type in (schema.get("fieldTypes") or {}).items():
        if field not in node or node.get(field) is None:
            continue
        val = node.get(field)
        if expected_type == "str" and isinstance(val, list):
            if all(isinstance(item, str) for item in val):
                continue
        checker = TYPE_CHECKERS.get(str(expected_type))
        if checker and not isinstance(val, checker):
            failures.append(f"{context}: Change field '{field}' to type {expected_type}")

    for field, allowed_values in (schema.get("enumListFields") or {}).items():
        value = node.get(field)
        if value is None:
            continue
        if not isinstance(value, list):
            failures.append(f"{context}: Change field '{field}' to a list")
            continue
        invalid = [item for item in value if item not in allowed_values]
        if invalid:
            failures.append(f"{context}: Replace invalid {field} values {invalid} with one of {allowed_values}")

    for conditional in schema.get("conditionalRequired", []) or []:
        when = conditional.get("when", {})
        required = conditional.get("require", [])
        if isinstance(when, dict) and matches_conditions(node, when):
            for field in required:
                if not has_required_value(node, field):
                    hint = field_descriptions.get(field, "Populate this conditional field because the matching condition is present.")
                    failures.append(f"{context}: Add required field '{field}' — {hint}")

    if warnings is not None:
        for field in schema.get("deprecatedFields", []) or []:
            if is_non_empty(node.get(field)):
                warnings.append(
                    f"{context}: Remove deprecated field '{field}' — use relationship objects to model dependencies"
                )

    for field, section_name in (schema.get("collectionSchemas") or {}).items():
        if field not in node or node.get(field) is None:
            continue
        value = node.get(field)
        if not isinstance(value, list):
            failures.append(f"{context}: Change field '{field}' to a list")
            continue
        child_schema = schema.get(section_name) or root_schema.get(section_name)
        if not isinstance(child_schema, dict):
            continue
        for index, item in enumerate(value):
            if not isinstance(item, dict):
                failures.append(f"{context}: Change '{field}[{index}]' to a mapping")
                continue
            validate_schema_section(item, child_schema, f"{context}: {field}[{index}]", failures, root_schema, warnings)

    for field, section_name in (schema.get("dictSubSchemas") or {}).items():
        value = node.get(field)
        if value is None:
            continue
        if not isinstance(value, dict):
            failures.append(f"{context}: Change field '{field}' to a mapping")
            continue
        child_schema = schema.get(section_name) or root_schema.get(section_name)
        if not isinstance(child_schema, dict):
            continue
        validate_schema_section(value, child_schema, f"{context}.{field}", failures, root_schema, warnings)


def requirement_group_parent_ids(group: dict[str, Any]) -> list[str]:
    """Return normalized parent RequirementGroup IDs from scalar or list syntax."""
    raw_inherits = group.get("inherits")
    if raw_inherits is None:
        return []
    if isinstance(raw_inherits, list):
        return [str(parent_id) for parent_id in raw_inherits if is_non_empty(parent_id)]
    if is_non_empty(raw_inherits):
        return [str(raw_inherits)]
    return []


def resolve_requirement_group_requirements(
    group_id: str,
    requirement_groups: dict[str, dict[str, Any]],
    stack: set[str] | None = None,
) -> list[dict[str, Any]]:
    group_id = str(group_id)
    if group_id not in requirement_groups:
        raise KeyError(f"unknown RequirementGroup '{group_id}'")
    stack = stack or set()
    if group_id in stack:
        raise ValueError(f"cyclic RequirementGroup inheritance detected at '{group_id}'")
    stack.add(group_id)
    group = requirement_groups[group_id]
    requirements: list[dict[str, Any]] = []
    for parent_id in requirement_group_parent_ids(group):
        requirements.extend(resolve_requirement_group_requirements(parent_id, requirement_groups, stack))
    requirements.extend(group.get("requirements", []))
    stack.remove(group_id)
    return requirements


def requirement_group_applies_to_object(group: dict[str, Any], obj: dict[str, Any]) -> bool:
    object_type = str(obj.get("type") or "")
    applies_to = group.get("appliesTo") or []
    if not isinstance(applies_to, list) or object_type not in applies_to:
        return False
    qualifiers = group.get("appliesToQualifiers") or {}
    if isinstance(qualifiers, dict):
        for key, expected in qualifiers.items():
            if obj.get(key) != expected:
                return False
    if object_type == "host" and group.get("name") == "Host RequirementGroup":
        tags = obj.get("tags") or []
        if isinstance(tags, list) and any(tag in {"serverless", "container"} for tag in tags):
            return False
    return True


def requirement_applies_to_object(requirement: dict[str, Any], obj: dict[str, Any]) -> bool:
    scoped_to = requirement.get("appliesTo")
    if isinstance(scoped_to, list) and scoped_to and obj.get("type") not in scoped_to:
        return False
    applicability = requirement.get("applicability")
    if isinstance(applicability, dict) and applicability:
        if "allOf" in applicability:
            clauses = applicability.get("allOf")
            return isinstance(clauses, list) and all(applicability_clause_matches(obj, clause) for clause in clauses)
        if "anyOf" in applicability:
            clauses = applicability.get("anyOf")
            return isinstance(clauses, list) and any(applicability_clause_matches(obj, clause) for clause in clauses)
    return True


def applicability_clause_matches(obj: dict[str, Any], clause: Any) -> bool:
    if not isinstance(clause, dict) or not is_non_empty(clause.get("field")):
        return False
    value = get_nested_value(obj, str(clause["field"]))
    if "equals" in clause:
        return value == clause.get("equals")
    if "in" in clause and isinstance(clause.get("in"), list):
        return value in clause.get("in")
    if "contains" in clause:
        return isinstance(value, list) and clause.get("contains") in value
    if "truthy" in clause:
        return bool(value) is bool(clause.get("truthy"))
    return False


def applicable_requirement_group_ids(
    obj: dict[str, Any],
    requirement_groups: dict[str, dict[str, Any]],
    active_group_ids: set[str] | None = None,
    require_active_group_disposition: bool = False,
) -> list[str]:
    active_group_ids = active_group_ids or set()
    declared = obj.get("requirementGroups", [])
    declared_ids = {str(group_id) for group_id in declared} if isinstance(declared, list) else set()
    applicable: set[str] = set()
    for group_id, group in requirement_groups.items():
        if not requirement_group_applies_to_object(group, obj):
            continue
        if group.get("activation") == "always":
            applicable.add(group_id)
        elif group_id in declared_ids:
            applicable.add(group_id)
        elif require_active_group_disposition and group_id in active_group_ids:
            applicable.add(group_id)
    return sorted(applicable)


def mechanism_description(mechanism: dict[str, Any]) -> str:
    mechanism_type = mechanism.get("mechanism")
    if mechanism_type == "field":
        field = mechanism.get("key", "unknown")
        equals = mechanism.get("equals")
        if equals is not None:
            return f"field({field}={equals})"
        excluded = mechanism.get("notIn")
        if isinstance(excluded, list) and excluded:
            return f"field({field} set, not {' or '.join(str(value) for value in excluded)})"
        return f"field({field})"
    if mechanism_type == "relationship":
        capability = mechanism.get("criteria", {}).get("capability", "unknown")
        return f"relationship(capability={capability})"
    if mechanism_type == "internalComponent":
        criteria = mechanism.get("criteria", {})
        concern = criteria.get("concern")
        role = criteria.get("role")
        if concern:
            return f"internalComponent(concern={concern})"
        return f"internalComponent(role={role or 'unknown'})"
    if mechanism_type == "technologyComponentConfiguration":
        capability = mechanism.get("criteria", {}).get("capability") or mechanism.get("criteria", {}).get("concern", "unknown")
        return f"technologyComponentConfiguration(capability={capability})"
    if mechanism_type == "deploymentConfiguration":
        quality = mechanism.get("criteria", {}).get("quality", "unknown")
        return f"deploymentConfiguration(quality={quality})"
    if mechanism_type == "note":
        return f"note({mechanism.get('key', 'unknown')})"
    if mechanism_type == "decisionRecord":
        key = mechanism.get("key")
        prefix = "committed " if mechanism.get("committedOnly") is True else ""
        if key:
            return f"{prefix}decisionRecord(key={key})"
        capability = mechanism.get("criteria", {}).get("capability", "any")
        return f"{prefix}decisionRecord(capability={capability})"
    return str(mechanism_type)


def referenced_technology_components(obj: dict[str, Any], catalog_by_id: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    refs: list[str] = []
    for field in ("operatingSystemComponent", "computePlatformComponent", "primaryTechnologyComponent"):
        ref = obj.get(field)
        if is_non_empty(ref):
            refs.append(str(ref))
    for component in obj.get("internalComponents", []) or []:
        if isinstance(component, dict) and is_non_empty(component.get("ref")):
            refs.append(str(component["ref"]))

    resolved: list[dict[str, Any]] = []
    seen: set[str] = set()
    if obj.get("type") == "technology_component" and is_non_empty(obj.get("uid")):
        resolved.append(obj)
        seen.add(str(obj["uid"]))
    for ref in refs:
        if ref in seen:
            continue
        seen.add(ref)
        target = catalog_by_id.get(ref)
        if target and target.get("type") == "technology_component":
            resolved.append(target)
    return resolved


def parse_lifecycle_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def validation_date() -> date:
    configured = os.environ.get("DRAFT_VALIDATION_DATE")
    if configured:
        parsed = parse_lifecycle_date(configured)
        if parsed:
            return parsed
    return date.today()


def collect_technology_component_refs(
    ref: str,
    catalog_by_id: dict[str, dict[str, Any]],
    seen: set[str] | None = None,
) -> set[str]:
    if seen is None:
        seen = set()
    if ref in seen:
        return set()
    seen.add(ref)

    target = catalog_by_id.get(ref)
    if not isinstance(target, dict):
        return set()
    if target.get("type") == "technology_component":
        return {ref}

    refs: list[str] = []
    for field in ("operatingSystemComponent", "computePlatformComponent", "primaryTechnologyComponent", "host", "runsOn"):
        value = target.get(field)
        if is_non_empty(value):
            refs.append(str(value))
    for component in target.get("internalComponents", []) or []:
        if isinstance(component, dict) and is_non_empty(component.get("ref")):
            refs.append(str(component["ref"]))

    technology_refs: set[str] = set()
    for nested_ref in refs:
        technology_refs.update(collect_technology_component_refs(nested_ref, catalog_by_id, seen))
    return technology_refs


def reference_architecture_technology_refs(
    obj: dict[str, Any],
    catalog_by_id: dict[str, dict[str, Any]],
) -> set[str]:
    technology_refs: set[str] = set()
    for group in obj.get("serviceGroups", []) or []:
        if not isinstance(group, dict):
            continue
        for entry in group.get("deployableObjects", []) or []:
            if isinstance(entry, dict) and is_non_empty(entry.get("ref")):
                technology_refs.update(collect_technology_component_refs(str(entry["ref"]), catalog_by_id))
    return technology_refs


def vendor_lifecycle_risk_technologies(
    obj: dict[str, Any],
    catalog_by_id: dict[str, dict[str, Any]],
) -> tuple[list[tuple[str, date]], list[tuple[str, date, date | None]]]:
    today = validation_date()
    expired: list[tuple[str, date]] = []
    extended_support: list[tuple[str, date, date | None]] = []
    for ref in sorted(reference_architecture_technology_refs(obj, catalog_by_id)):
        target = catalog_by_id.get(ref)
        if not isinstance(target, dict):
            continue
        vendor_lifecycle = target.get("vendorLifecycle") or {}
        if not isinstance(vendor_lifecycle, dict):
            continue
        mainstream_end = parse_lifecycle_date(vendor_lifecycle.get("mainstreamSupportEnd"))
        support_end = parse_lifecycle_date(vendor_lifecycle.get("extendedSupportEnd"))
        if support_end and support_end <= today:
            expired.append((ref, support_end))
        elif mainstream_end and mainstream_end <= today:
            extended_support.append((ref, mainstream_end, support_end))
    return expired, extended_support


def resolve_field_path(node: Any, path: str) -> Any:
    """Resolve a possibly dotted or list-probe path against a node.

    Supported path forms:
    - ``"field"`` — simple key lookup in a dict.
    - ``"parent.child"`` — dotted nested dict lookup.
    - ``"someList[].field"`` — list-probe: returns True when any list entry
      at ``someList`` has a non-empty ``field`` value.  Any other value
      (including the sentinel ``True``) means the list probe matched.

    Returns the resolved value, or ``None`` when the path cannot be followed.
    When a list-probe pattern is used, returns ``True`` on match and ``None``
    on no-match so that callers can use ``is_non_empty()`` uniformly.
    """
    if "[]." in path:
        list_key, remainder = path.split("[].", 1)
        list_val = get_nested_value(node, list_key) if "." in list_key else (node.get(list_key) if isinstance(node, dict) else None)
        if not isinstance(list_val, list):
            return None
        for item in list_val:
            resolved = resolve_field_path(item, remainder)
            if is_non_empty(resolved):
                return True
        return None
    if "." in path:
        return get_nested_value(node, path)
    if isinstance(node, dict):
        return node.get(path)
    return None


def field_value_excluded(value: Any, mechanism: dict[str, Any]) -> bool:
    """True when a field mechanism lists the value under notIn (for example TBD), so it never satisfies."""
    excluded = mechanism.get("notIn")
    if not isinstance(excluded, list):
        return False
    return isinstance(value, (str, int, float, bool)) and value in excluded


def field_implementation_excluded(
    obj: dict[str, Any], implementation: dict[str, Any], requirement: dict[str, Any]
) -> bool:
    """True when a field implementation points at a value the requirement's own field mechanism excludes."""
    if implementation.get("mechanism") != "field":
        return False
    key = implementation.get("key")
    for mechanism in requirement.get("canBeSatisfiedBy", []) or []:
        if not isinstance(mechanism, dict) or mechanism.get("mechanism") != "field" or mechanism.get("key") != key:
            continue
        if field_value_excluded(get_nested_value(obj, str(key)), mechanism):
            return True
    return False


def is_committed_decision_record(target: Any) -> bool:
    return (
        isinstance(target, dict)
        and target.get("type") == "decision_record"
        and target.get("status") in COMMITTED_DECISION_STATUSES
    )


def committed_only_decision_mechanisms(requirement: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        mechanism
        for mechanism in requirement.get("canBeSatisfiedBy", []) or []
        if isinstance(mechanism, dict)
        and mechanism.get("mechanism") == "decisionRecord"
        and mechanism.get("committedOnly") is True
    ]


def decision_implementation_uncommitted(
    obj: dict[str, Any],
    implementation: dict[str, Any],
    requirement: dict[str, Any],
    catalog_by_id: dict[str, dict[str, Any]],
) -> bool:
    """True when a decisionRecord implementation answers a committed-only requirement with no committed record."""
    if implementation.get("mechanism") != "decisionRecord" or not committed_only_decision_mechanisms(requirement):
        return False
    direct_ref = implementation.get("ref")
    if is_non_empty(direct_ref):
        return not is_committed_decision_record(catalog_by_id.get(str(direct_ref)))
    key = implementation.get("key")
    for entry in obj.get("decisionRecords", []) or []:
        if not isinstance(entry, dict) or not is_non_empty(entry.get("ref")):
            continue
        if key and (entry.get("key") or entry.get("concern")) != key:
            continue
        if is_committed_decision_record(catalog_by_id.get(str(entry.get("ref")))):
            return False
    return True


def mechanism_satisfied(obj: dict[str, Any], mechanism: dict[str, Any], catalog_by_id: dict[str, dict[str, Any]]) -> bool:
    mechanism_type = mechanism.get("mechanism")
    if mechanism_type == "field":
        key = mechanism.get("key", "")
        if "." in key or "[]" in key:
            value = resolve_field_path(obj, key)
            if field_value_excluded(value, mechanism):
                return False
            if "equals" in mechanism:
                return value == mechanism.get("equals")
            if mechanism.get("allowEmpty") is True:
                return value is not None
            return is_non_empty(value)
        if key not in obj:
            return False
        value = obj.get(key)
        if field_value_excluded(value, mechanism):
            return False
        if "equals" in mechanism:
            return value == mechanism.get("equals")
        if mechanism.get("allowEmpty") is True:
            return value is not None
        return is_non_empty(value)
    if mechanism_type == "relationship":
        capability = mechanism.get("criteria", {}).get("capability")
        obj_uid = obj.get("uid")
        outbound_rels = [
            v for v in catalog_by_id.values()
            if isinstance(v, dict) and v.get("type") == "relationship"
            and is_non_empty(obj_uid) and v.get("source") == obj_uid
        ]
        if capability == "any":
            return bool(outbound_rels)
        for rel in outbound_rels:
            caps = rel.get("capabilities", [])
            if isinstance(caps, list) and capability in caps:
                return True
        return False
    if mechanism_type == "technologyComponent":
        criteria = mechanism.get("criteria", {})
        capability = criteria.get("capability") or criteria.get("concern")
        classification = criteria.get("classification")
        ref = mechanism.get("ref")
        for component in referenced_technology_components(obj, catalog_by_id):
            if ref and component.get("uid") != ref:
                continue
            if classification and component.get("classification") != classification:
                continue
            caps = component.get("capabilities", [])
            if not capability or (isinstance(caps, list) and capability in caps):
                return True
        return False
    if mechanism_type == "internalComponent":
        criteria = mechanism.get("criteria", {})
        capability = criteria.get("capability") or criteria.get("concern")
        role = criteria.get("role")
        classification = criteria.get("classification")
        if capability:
            for abb in referenced_technology_components(obj, catalog_by_id):
                if classification and abb.get("classification") != classification:
                    continue
                caps = abb.get("capabilities", [])
                if isinstance(caps, list) and capability in caps:
                    return True
            return False
        return any(
            isinstance(component, dict) and component.get("role") == role
            for component in obj.get("internalComponents", [])
        )
    if mechanism_type == "technologyComponentConfiguration":
        capability = mechanism.get("criteria", {}).get("capability") or mechanism.get("criteria", {}).get("concern")
        classification = mechanism.get("criteria", {}).get("classification")
        for abb in referenced_technology_components(obj, catalog_by_id):
            if classification and abb.get("classification") != classification:
                continue
            configurations = abb.get("configurations", [])
            if not isinstance(configurations, list):
                continue
            for configuration in configurations:
                if not isinstance(configuration, dict):
                    continue
                caps = configuration.get("capabilities", [])
                if isinstance(caps, list) and capability in caps:
                    return True
        return False
    if mechanism_type == "note":
        # A note is a drafting placeholder, not a satisfaction. It lets a
        # DraftingSession continue when information or the right decision-maker is not yet
        # available, but it never resolves a requirement — the decision must be committed
        # as a DecisionRecord (or the requirement satisfied by concrete implementation).
        return False
    if mechanism_type == "deploymentConfiguration":
        quality = mechanism.get("criteria", {}).get("quality")
        configurations = obj.get("deploymentConfigurations", [])
        if not isinstance(configurations, list):
            return False
        for configuration in configurations:
            if not isinstance(configuration, dict):
                continue
            qualities = configuration.get("addressesQualities", [])
            if isinstance(qualities, list) and quality in qualities:
                return True
        return False
    if mechanism_type == "decisionRecord":
        criteria = mechanism.get("criteria", {}) if isinstance(mechanism.get("criteria"), dict) else {}
        capability = criteria.get("capability")
        key = mechanism.get("key")
        records = obj.get("decisionRecords", [])
        if not isinstance(records, list):
            return False
        for entry in records:
            if not isinstance(entry, dict):
                continue
            ref = entry.get("ref")
            target = catalog_by_id.get(str(ref)) if is_non_empty(ref) else None
            if not target or target.get("type") != "decision_record":
                continue
            if mechanism.get("committedOnly") is True and not is_committed_decision_record(target):
                continue
            # capability-scoped decision (service capability requirements)
            if capability and capability != "any":
                if (entry.get("capability") or entry.get("concern")) == capability:
                    return True
                continue
            # key-scoped decision (topic requirements that previously used a note key)
            if key:
                if (entry.get("key") or entry.get("concern")) == key:
                    return True
                continue
            # no discriminator — any committed DecisionRecord satisfies
            return True
        return False
    return False


def validate_requirement(
    obj: dict[str, Any],
    requirement: dict[str, Any],
    group_id: str,
    catalog_by_id: dict[str, dict[str, Any]],
) -> tuple[bool, str]:
    requirement_id = requirement.get("id", "unknown")
    valid_answer_types = requirement.get("validAnswerTypes", [])
    for implementation in obj.get("requirementImplementations", []) or []:
        if not isinstance(implementation, dict):
            continue
        if implementation.get("requirementGroup") != group_id or implementation.get("requirementId") != requirement_id:
            continue
        status = implementation.get("status")
        if status == "not-applicable" and requirement.get("naAllowed") is True:
            return True, ""
        mechanism = implementation.get("mechanism")
        if (
            status == "satisfied"
            and mechanism in valid_answer_types
            and implementation_resolves(obj, implementation, catalog_by_id)
            and not field_implementation_excluded(obj, implementation, requirement)
            and not decision_implementation_uncommitted(obj, implementation, requirement, catalog_by_id)
        ):
            return True, ""

    mechanisms = requirement.get("canBeSatisfiedBy", [])
    minimum = int(requirement.get("minimumSatisfactions", 1))
    satisfied = [mechanism for mechanism in mechanisms if mechanism_satisfied(obj, mechanism, catalog_by_id)]
    if len(satisfied) >= minimum:
        return True, ""

    related = requirement.get("relatedCapability")
    mechanism_text = " or ".join(mechanism_description(mechanism) for mechanism in mechanisms)
    if minimum > 1:
        mechanism_text = f"at least {minimum} of {mechanism_text}"
    related_text = f" — see capability {related} for approved implementations" if related else ""
    group = catalog_by_id.get(group_id, {})
    label = requirement_display_label(group, requirement)
    source = str(group.get("name") or group_id)
    return (
        False,
        f"[{object_label(obj)}] Requirement not satisfied: {label} from {source}; satisfy using {mechanism_text}{related_text}",
    )


def applicable_requirements_for_object(
    obj: dict[str, Any],
    requirement_groups: dict[str, dict[str, Any]],
    active_group_ids: set[str] | None = None,
    require_active_group_disposition: bool = False,
) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    requirements: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    for group_id in applicable_requirement_group_ids(
        obj,
        requirement_groups,
        active_group_ids,
        require_active_group_disposition,
    ):
        group = requirement_groups[group_id]
        try:
            resolved_requirements = resolve_requirement_group_requirements(group_id, requirement_groups)
        except (KeyError, ValueError):
            continue
        for requirement in resolved_requirements:
            if isinstance(requirement, dict) and requirement_applies_to_object(requirement, obj):
                requirements.append((group_id, group, requirement))
    return requirements


def technology_ref_satisfies_criteria(
    ref: str,
    criteria: dict[str, Any],
    catalog_by_id: dict[str, dict[str, Any]],
) -> bool:
    target = catalog_by_id.get(ref)
    if not target or target.get("type") != "technology_component":
        return False
    classification = criteria.get("classification")
    if classification and target.get("classification") != classification:
        return False
    capability = criteria.get("capability") or criteria.get("concern")
    if capability:
        caps = target.get("capabilities", [])
        return isinstance(caps, list) and capability in caps
    return True


def technology_ref_configuration_satisfies_criteria(
    ref: str,
    criteria: dict[str, Any],
    catalog_by_id: dict[str, dict[str, Any]],
) -> bool:
    target = catalog_by_id.get(ref)
    if not target or target.get("type") != "technology_component":
        return False
    classification = criteria.get("classification")
    if classification and target.get("classification") != classification:
        return False
    capability = criteria.get("capability") or criteria.get("concern")
    configurations = target.get("configurations", [])
    if not isinstance(configurations, list):
        return False
    for configuration in configurations:
        if not isinstance(configuration, dict):
            continue
        caps = configuration.get("capabilities", [])
        if isinstance(caps, list) and capability in caps:
            return True
    return False


def internal_component_satisfies_mechanism(
    obj: dict[str, Any],
    component: dict[str, Any],
    mechanism: dict[str, Any],
    catalog_by_id: dict[str, dict[str, Any]],
) -> bool:
    ref = component.get("ref")
    if not is_non_empty(ref):
        return False
    ref = str(ref)
    mechanism_type = mechanism.get("mechanism")
    if mechanism_type == "field":
        key = mechanism.get("key")
        return is_non_empty(key) and obj.get(str(key)) == ref
    if mechanism_type == "technologyComponent":
        expected_ref = mechanism.get("ref")
        if expected_ref and expected_ref != ref:
            return False
        criteria = mechanism.get("criteria", {}) if isinstance(mechanism.get("criteria"), dict) else {}
        return technology_ref_satisfies_criteria(ref, criteria, catalog_by_id)
    if mechanism_type == "internalComponent":
        criteria = mechanism.get("criteria", {}) if isinstance(mechanism.get("criteria"), dict) else {}
        role = criteria.get("role")
        if role and component.get("role") == role:
            return True
        return technology_ref_satisfies_criteria(ref, criteria, catalog_by_id)
    if mechanism_type == "technologyComponentConfiguration":
        criteria = mechanism.get("criteria", {}) if isinstance(mechanism.get("criteria"), dict) else {}
        return technology_ref_configuration_satisfies_criteria(ref, criteria, catalog_by_id)
    return False


def internal_component_satisfies_implementation(
    obj: dict[str, Any],
    component: dict[str, Any],
    implementation: dict[str, Any],
    catalog_by_id: dict[str, dict[str, Any]],
) -> bool:
    if implementation.get("status") != "satisfied":
        return False
    ref = component.get("ref")
    if not is_non_empty(ref):
        return False
    ref = str(ref)
    mechanism = implementation.get("mechanism")
    if mechanism == "field":
        key = implementation.get("key")
        return is_non_empty(key) and obj.get(str(key)) == ref
    if mechanism in {"technologyComponent", "internalComponent"}:
        if implementation.get("ref") == ref:
            return True
        criteria = implementation.get("criteria", {}) if isinstance(implementation.get("criteria"), dict) else {}
        return technology_ref_satisfies_criteria(ref, criteria, catalog_by_id)
    if mechanism == "technologyComponentConfiguration":
        if implementation.get("ref") and implementation.get("ref") != ref:
            return False
        criteria = implementation.get("criteria", {}) if isinstance(implementation.get("criteria"), dict) else {}
        return technology_ref_configuration_satisfies_criteria(ref, criteria, catalog_by_id)
    return False


def entry_rationale_candidates(entry: dict[str, Any], context: str) -> list[str]:
    candidates = [context]
    for key in ("id", "name", "ref", "enabledBy", "role"):
        value = entry.get(key)
        if is_non_empty(value):
            candidates.append(str(value))
    return list(dict.fromkeys(candidates))


def rationale_bucket_matches(value: Any, candidates: list[str]) -> bool:
    if isinstance(value, dict):
        for candidate in candidates:
            entry = value.get(candidate)
            if entry is True or is_non_empty(entry):
                return True
        return False
    if isinstance(value, list):
        for item in value:
            if not isinstance(item, dict):
                continue
            reason = item.get("reason") or item.get("rationale") or item.get("decision") or item.get("notes")
            if not is_non_empty(reason):
                continue
            item_candidates = {
                str(item_value)
                for item_value in (
                    item.get("id"),
                    item.get("name"),
                    item.get("ref"),
                    item.get("enabledBy"),
                    item.get("role"),
                    item.get("capability"),
                )
                if is_non_empty(item_value)
            }
            capabilities = item.get("capabilities")
            if isinstance(capabilities, list):
                item_candidates.update(str(capability) for capability in capabilities if is_non_empty(capability))
            if item_candidates & set(candidates):
                return True
        return False
    return False


def dependency_rationale_present(obj: dict[str, Any], entry: dict[str, Any], context: str) -> bool:
    decisions = obj.get("notes", {})
    if not isinstance(decisions, dict):
        return False
    candidates = entry_rationale_candidates(entry, context)
    bucket_names = ("internalComponentRationales", "dependencyRationales")
    return any(rationale_bucket_matches(decisions.get(bucket_name), candidates) for bucket_name in bucket_names)


def dependency_rationale_guidance(entry: dict[str, Any], context: str) -> str:
    key = entry.get("name") or entry.get("ref") or entry.get("enabledBy") or entry.get("role") or context
    return f"notes.internalComponentRationales[{key!r}]"


def validate_unrequired_dependency_rationales(
    obj: dict[str, Any],
    path: Path,
    requirement_groups: dict[str, dict[str, Any]],
    catalog_by_id: dict[str, dict[str, Any]],
    failures: list[str],
    warnings: list[str],
    active_group_ids: set[str] | None = None,
    require_active_group_disposition: bool = False,
) -> None:
    applicable_requirements = applicable_requirements_for_object(
        obj,
        requirement_groups,
        active_group_ids,
        require_active_group_disposition,
    )
    implementations = [
        implementation
        for implementation in obj.get("requirementImplementations", []) or []
        if isinstance(implementation, dict)
    ]

    components = obj.get("internalComponents", [])
    if isinstance(components, list):
        for index, component in enumerate(components):
            if not isinstance(component, dict):
                continue
            context = f"internalComponents[{index}]"
            # Gap 5: skip rationale demand when a runtime_service hosts a product_component
            # or when a data_store_service hosts a data_component — these are natural
            # engineering-object containment relationships that need no architectural rationale.
            ref = component.get("ref")
            host_type = obj.get("type")
            if is_non_empty(ref):
                ref_target = catalog_by_id.get(str(ref))
                if ref_target:
                    component_type = ref_target.get("type")
                    if (host_type == "runtime_service" and component_type == "product_component") or \
                       (host_type == "data_store_service" and component_type == "data_component"):
                        continue
            satisfies_requirement = any(
                internal_component_satisfies_mechanism(obj, component, mechanism, catalog_by_id)
                for _, _, requirement in applicable_requirements
                for mechanism in requirement.get("canBeSatisfiedBy", []) or []
                if isinstance(mechanism, dict)
            ) or any(internal_component_satisfies_implementation(obj, component, implementation, catalog_by_id) for implementation in implementations)
            if satisfies_requirement or dependency_rationale_present(obj, component, context):
                continue
            record_requirement_gap(
                obj,
                path,
                f"[{object_label(obj)}] Add {dependency_rationale_guidance(component, context)} "
                f"to explain why {context} is modeled, or update it to satisfy a specific applicable requirement; "
                "it does not directly satisfy any applicable requirement",
                failures,
                warnings,
            )


def validate_against_schema(
    obj: dict[str, Any],
    path: Path,
    schemas: list[dict[str, Any]],
    failures: list[str],
    warnings: list[str] | None = None,
) -> None:
    schema = select_schema(obj, schemas)
    if schema is None:
        failures.append(f"{path}: no schema found for type '{obj.get('type')}'")
        return
    validate_schema_section(obj, schema, str(path), failures, warnings=warnings)


def record_requirement_gap(
    obj: dict[str, Any],
    path: Path,
    message: str,
    failures: list[str],
    warnings: list[str],
) -> None:
    entry = f"{path}: {message}"
    if obj.get("catalogStatus") == "complete":
        failures.append(entry)
    else:
        warnings.append(entry)


def complete_or_preferred_object(obj: dict[str, Any]) -> bool:
    return obj.get("catalogStatus") == "complete" or obj.get("lifecycleStatus") == "preferred"


def valid_values_text(vocabulary: dict[str, Any]) -> str:
    approved_ids = sorted(vocabulary.get("approved_ids") or [])
    if not approved_ids:
        return "no approved values are declared"
    return ", ".join(approved_ids)


def record_vocabulary_issue(
    vocabulary: dict[str, Any],
    obj: dict[str, Any],
    path: Path,
    field_path: str,
    value: str,
    message: str,
    failures: list[str],
    warnings: list[str],
    fail_when_gated: bool = True,
) -> None:
    entry = f"{path}: [{object_label(obj)}] {field_path} {message}; found '{value}'. Approved values: {valid_values_text(vocabulary)}"
    if vocabulary.get("mode") == "gated" and fail_when_gated:
        failures.append(entry)
    else:
        warnings.append(entry)


def validate_vocabulary_value(
    obj: dict[str, Any],
    path: Path,
    field_path: str,
    raw_value: Any,
    vocabulary: dict[str, Any] | None,
    failures: list[str],
    warnings: list[str],
) -> None:
    if not vocabulary or raw_value is None:
        return
    value = str(raw_value).strip()
    if not value:
        return
    if value in vocabulary.get("sentinels", set()):
        record_vocabulary_issue(
            vocabulary,
            obj,
            path,
            field_path,
            value,
            "is an interview-required value that must be revisited before approval",
            failures,
            warnings,
            fail_when_gated=complete_or_preferred_object(obj),
        )
        return

    values = vocabulary.get("values") or {}
    if value in vocabulary.get("approved_ids", set()):
        return
    if value in values:
        status = str(values[value].get("status") or "approved")
        record_vocabulary_issue(
            vocabulary,
            obj,
            path,
            field_path,
            value,
            f"uses a {status} standard value, not an approved standard value",
            failures,
            warnings,
        )
        return

    record_vocabulary_issue(
        vocabulary,
        obj,
        path,
        field_path,
        value,
        "uses a non-standard value",
        failures,
        warnings,
    )


def team_vocabulary_contact(team_id: Any, team_vocabulary: dict[str, Any] | None) -> str | None:
    if not team_vocabulary or team_id is None:
        return None
    normalized_team_id = str(team_id).strip()
    if not normalized_team_id:
        return None
    team_entry = (team_vocabulary.get("values") or {}).get(normalized_team_id)
    if not isinstance(team_entry, dict):
        return None
    contact = team_entry.get("contact")
    if contact is None:
        return None
    normalized_contact = str(contact).strip()
    return normalized_contact or None


def warn_on_owner_contact_drift(
    path: Path,
    owner: dict[str, Any],
    team_vocabulary: dict[str, Any] | None,
    warnings: list[str],
) -> None:
    owner_team = owner.get("team")
    vocabulary_contact = team_vocabulary_contact(owner_team, team_vocabulary)
    if not vocabulary_contact or owner.get("contact") is None:
        return
    inline_contact = str(owner.get("contact") or "").strip()
    if inline_contact and inline_contact != vocabulary_contact:
        warnings.append(
            f"{path}: owner.contact '{inline_contact}' differs from teams vocabulary contact "
            f"'{vocabulary_contact}' for owner.team '{str(owner_team).strip()}'; update the team vocabulary or remove inline owner.contact"
        )


def validate_workspace_vocabulary_references(
    objects: dict[Path, dict[str, Any]],
    workspace_vocabulary: dict[str, dict[str, Any]],
    failures: list[str],
    warnings: list[str],
) -> None:
    team_vocabulary = workspace_vocabulary.get("teams")
    deployment_vocabulary = workspace_vocabulary.get("deploymentTargets")
    data_vocabulary = workspace_vocabulary.get("dataClassificationLevels")
    availability_vocabulary = workspace_vocabulary.get("availabilityTiers")
    failure_vocabulary = workspace_vocabulary.get("failureDomains")
    connection_protocol_vocabulary = workspace_vocabulary.get("connectionProtocols")
    network_zone_vocabulary = workspace_vocabulary.get("networkZones")
    deployable_or_pattern_types = STANDARD_TYPES | {"software_deployment_pattern"}

    for path, obj in objects.items():
        if not isinstance(obj, dict) or obj.get("type") in WORKSPACE_DOCUMENT_TYPES:
            continue

        # Validate owner.team presence based on catalog status
        obj_type = obj.get("type")
        is_framework_file = (
            "framework/configurations/" in path.as_posix()
            or "framework/schemas/" in path.as_posix()
            or "community/" in path.as_posix()
        )
        import tempfile
        is_test_file = Path(tempfile.gettempdir()).resolve().as_posix() in Path(path).resolve().as_posix()
        if not is_framework_file and not is_test_file and obj_type in (STANDARD_TYPES | {"software_deployment_pattern", "reference_architecture", "decision_record"}):
            catalog_status = obj.get("catalogStatus")
            owner = obj.get("owner")
            owner_team = None
            if isinstance(owner, dict):
                owner_team = owner.get("team")
            
            if not owner_team:
                if catalog_status in {"stub", "incomplete"}:
                    warnings.append(f"{path}: Add owner.team (ownership needed)")
                elif catalog_status == "complete":
                    failures.append(f"{path}: Add owner.team to complete catalog object")

        owner = obj.get("owner")
        if isinstance(owner, dict):
            validate_vocabulary_value(
                obj,
                path,
                "owner.team",
                owner.get("team"),
                team_vocabulary,
                failures,
                warnings,
            )
            warn_on_owner_contact_drift(path, owner, team_vocabulary, warnings)

        if obj.get("type") == "software_deployment_pattern":
            network_zones = obj.get("networkZones") or []
            if isinstance(network_zones, list):
                for index, network_zone in enumerate(network_zones):
                    if not isinstance(network_zone, dict):
                        continue
                    validate_vocabulary_value(
                        obj,
                        path,
                        f"networkZones[{index}].id",
                        network_zone.get("id"),
                        network_zone_vocabulary,
                        failures,
                        warnings,
                    )
            service_groups = obj.get("serviceGroups") or []
            if isinstance(service_groups, list):
                for index, service_group in enumerate(service_groups):
                    if not isinstance(service_group, dict):
                        continue
                    validate_vocabulary_value(
                        obj,
                        path,
                        f"serviceGroups[{index}].deploymentTarget",
                        service_group.get("deploymentTarget"),
                        deployment_vocabulary,
                        failures,
                        warnings,
                    )
                    deployable_objects = service_group.get("deployableObjects") or []
                    if isinstance(deployable_objects, list):
                        for object_index, deployable_object in enumerate(deployable_objects):
                            if not isinstance(deployable_object, dict):
                                continue
                            validate_vocabulary_value(
                                obj,
                                path,
                                f"serviceGroups[{index}].deployableObjects[{object_index}].networkZone",
                                deployable_object.get("networkZone"),
                                network_zone_vocabulary,
                                failures,
                                warnings,
                            )

        if obj.get("type") not in deployable_or_pattern_types:
            continue
        decisions = obj.get("notes") or {}
        if not isinstance(decisions, dict):
            continue
        validate_vocabulary_value(
            obj,
            path,
            "notes.dataClassification",
            decisions.get("dataClassification"),
            data_vocabulary,
            failures,
            warnings,
        )
        validate_vocabulary_value(
            obj,
            path,
            "notes.availabilityRequirement",
            decisions.get("availabilityRequirement"),
            availability_vocabulary,
            failures,
            warnings,
        )
        validate_vocabulary_value(
            obj,
            path,
            "notes.failureDomain",
            decisions.get("failureDomain"),
            failure_vocabulary,
            failures,
            warnings,
        )


def validate_vocabulary_document(obj: dict[str, Any], path: Path, failures: list[str], warnings: list[str]) -> None:
    vocabulary_key = str(obj.get("vocabulary") or "").strip()
    if vocabulary_key not in VOCABULARY_DEFINITIONS:
        failures.append(f"{path}: Set vocabulary to one of {sorted(VOCABULARY_DEFINITIONS)}")
        return
    values_by_id: dict[str, dict[str, Any]] = {}
    collect_vocabulary_values(obj.get("values"), f"{path}", vocabulary_key, values_by_id, failures, warnings)


def validate_vocabulary_proposal(
    obj: dict[str, Any],
    path: Path,
    workspace_vocabulary: dict[str, dict[str, Any]],
    failures: list[str],
    warnings: list[str],
) -> None:
    vocabulary_key = str(obj.get("vocabulary") or "").strip()
    if vocabulary_key not in VOCABULARY_DEFINITIONS:
        failures.append(f"{path}: Set vocabulary to one of {sorted(VOCABULARY_DEFINITIONS)}")
        return
    proposed_id = str(obj.get("proposedId") or "").strip()
    if not proposed_id:
        failures.append(f"{path}: Add proposedId for the proposed standard value")
    if not is_non_empty(obj.get("proposedName")):
        failures.append(f"{path}: Add proposedName for the proposed standard value")
    status = str(obj.get("status") or "proposed").strip()
    if status not in {"draft", "proposed", "submitted", "accepted", "rejected"}:
        failures.append(f"{path}: Set status to draft, proposed, submitted, accepted, or rejected")
    field_refs = obj.get("fieldRefs") or []
    if field_refs and not isinstance(field_refs, list):
        failures.append(f"{path}: Change fieldRefs to a list")
    if proposed_id:
        vocabulary = workspace_vocabulary.get(vocabulary_key)
        values = vocabulary.get("values", {}) if vocabulary else {}
        if proposed_id in values and str(values[proposed_id].get("status") or "approved") == "approved":
            warnings.append(f"{path}: proposedId '{proposed_id}' is already an approved {vocabulary_key} value")


def validate_architectural_decisions(
    obj: dict[str, Any], path: Path, failures: list[str], warnings: list[str] | None = None
) -> None:
    decision_sets: list[dict[str, Any]] = []
    direct_decisions = obj.get("notes", {})
    if isinstance(direct_decisions, dict) and direct_decisions:
        decision_sets.append(direct_decisions)

    has_decision_records = bool(obj.get("decisionRecords"))
    if (warnings is not None and isinstance(direct_decisions, dict) and direct_decisions
            and obj.get("catalogStatus") == "complete"
            and not has_decision_records):
        warnings.append(
            f"{path}: [{object_label(obj)}] notes are inline — promote each decision to a "
            "decision_record object and reference it via decisionRecords for complete catalog objects"
        )

    for decisions in decision_sets:
        for key, allowed_values in DECISION_ENUMS.items():
            if key in decisions and decisions[key] not in allowed_values:
                allowed_text = ", ".join(sorted(allowed_values))
                failures.append(
                    f'{path}: [{object_label(obj)}] notes.{key} must be one of: '
                    f'{allowed_text} — got "{decisions[key]}"'
                )

        if "minNodes" in decisions and not isinstance(decisions["minNodes"], int):
            failures.append(
                f'{path}: [{object_label(obj)}] notes.minNodes must be an integer — '
                f'got "{decisions["minNodes"]}"'
            )


def technology_configuration_ids(obj: dict[str, Any]) -> set[str]:
    configurations = obj.get("configurations", [])
    if not isinstance(configurations, list):
        return set()
    return {
        str(configuration.get("id"))
        for configuration in configurations
        if isinstance(configuration, dict) and is_non_empty(configuration.get("id"))
    }


def validate_internal_component_configuration_refs(
    obj: dict[str, Any],
    path: Path,
    catalog_by_id: dict[str, dict[str, Any]],
    failures: list[str],
) -> None:
    components = obj.get("internalComponents", [])
    if not isinstance(components, list):
        return
    for index, component in enumerate(components):
        if not isinstance(component, dict):
            continue
        configuration = component.get("configuration")
        if not is_non_empty(configuration):
            continue
        ref = component.get("ref")
        target = catalog_by_id.get(str(ref)) if is_non_empty(ref) else None
        if not target or target.get("type") != "technology_component":
            failures.append(
                f"{path}: internalComponents[{index}].configuration requires ref to an existing TechnologyComponent; "
                f"'{ref or 'missing'}' was not found as a TechnologyComponent"
            )
            continue
        if str(configuration) not in technology_configuration_ids(target):
            failures.append(
                f"{path}: internalComponents[{index}].configuration references unknown configuration "
                f"'{configuration}' on TechnologyComponent '{ref}'"
            )


def validate_product_service_architecture_refs(
    obj: dict[str, Any],
    path: Path,
    failures: list[str],
) -> None:
    # product_service type has been retired; this function is a no-op for historical compatibility
    pass


def validate_component(
    obj: dict[str, Any],
    path: Path,
    requirement_groups: dict[str, dict[str, Any]],
    catalog_by_id: dict[str, dict[str, Any]],
    capability_ids: set[str],
    failures: list[str],
    warnings: list[str],
    active_group_ids: set[str] | None = None,
    require_active_group_disposition: bool = False,
) -> None:
    classification = obj.get("classification")
    if classification not in VALID_TECHNOLOGY_COMPONENT_CLASSIFICATIONS:
        failures.append(
            f"{path}: Set TechnologyComponent classification to one of {sorted(VALID_TECHNOLOGY_COMPONENT_CLASSIFICATIONS)}"
        )
    capabilities = obj.get("capabilities", [])
    if capabilities is not None:
        if not isinstance(capabilities, list):
            failures.append(f"{path}: Change capabilities to a list of capability IDs")
        else:
            invalid = [cap for cap in capabilities if cap not in capability_ids]
            if invalid:
                failures.append(
                    f"{path}: Replace invalid capability references {invalid} with capability object UIDs from configurations/capabilities"
                )
    configurations = obj.get("configurations", [])
    if configurations is not None:
        if not isinstance(configurations, list):
            failures.append(f"{path}: Change configurations to a list")
        else:
            for index, configuration in enumerate(configurations):
                if not isinstance(configuration, dict):
                    failures.append(f"{path}: Change configurations[{index}] to a mapping")
                    continue
                config_caps = configuration.get("capabilities", [])
                if not isinstance(config_caps, list):
                    failures.append(f"{path}: Change configurations[{index}].capabilities to a list of capability IDs")
                    continue
                invalid = [cap for cap in config_caps if cap not in capability_ids]
                if invalid:
                    failures.append(
                        f"{path}: Replace invalid configuration capability references {invalid} with capability object UIDs from configurations/capabilities"
                    )

    validate_applicable_requirements(
        obj,
        path,
        requirement_groups,
        catalog_by_id,
        capability_ids,
        failures,
        warnings,
        active_group_ids,
        require_active_group_disposition,
    )


def agent_interaction_exception(obj: dict[str, Any], abb_id: str) -> bool:
    decisions = obj.get("notes", {})
    if not isinstance(decisions, dict):
        return False
    exceptions = decisions.get("agentInteractionExceptions")
    if isinstance(exceptions, list):
        return abb_id in exceptions
    if isinstance(exceptions, dict):
        value = exceptions.get(abb_id)
        return is_non_empty(value) or value is True
    return False


def validate_classified_component_refs(
    obj: dict[str, Any],
    path: Path,
    catalog_by_id: dict[str, dict[str, Any]],
    failures: list[str],
) -> None:
    def validate_ref(field: str, expected_classification: str | None = None) -> None:
        ref = obj.get(field)
        if not ref:
            return
        target = catalog_by_id.get(ref)
        if not target or target.get("type") != "technology_component":
            return
        target_classification = target.get("classification")
        if expected_classification and target_classification != expected_classification:
            failures.append(
                f"{path}: {field} must reference a TechnologyComponent classified as '{expected_classification}' — got '{target_classification or 'unknown'}'"
            )

    validate_ref("operatingSystemComponent", "operating-system")
    validate_ref("computePlatformComponent", "compute-platform")

    function_ref = obj.get("primaryTechnologyComponent")
    if function_ref:
        target = catalog_by_id.get(function_ref)
        if target and target.get("type") == "technology_component":
            classification = target.get("classification")
            if classification not in {"software", "agent"}:
                failures.append(
                    f"{path}: primaryTechnologyComponent must reference a TechnologyComponent classified as 'software' or 'agent' — got '{classification or 'unknown'}'"
                )

    components = obj.get("internalComponents", [])
    if not isinstance(components, list):
        return
    for component in components:
        if not isinstance(component, dict):
            continue
        ref = component.get("ref")
        if not ref:
            continue
        target = catalog_by_id.get(ref)
        if not target or target.get("type") != "technology_component":
            continue
        if target.get("classification") == "agent":
            obj_uid = obj.get("uid")
            has_outbound_rel = (
                is_non_empty(obj_uid)
                and any(
                    v.get("type") == "relationship" and v.get("source") == obj_uid
                    for v in catalog_by_id.values()
                    if isinstance(v, dict)
                )
            )
            if not has_outbound_rel and not agent_interaction_exception(obj, ref):
                failures.append(
                    f"{path}: agent TechnologyComponent '{ref}' requires a relationship object with source == this object or notes.agentInteractionExceptions"
                )


def validate_standard(
    obj: dict[str, Any],
    path: Path,
    requirement_groups: dict[str, dict[str, Any]],
    catalog_by_id: dict[str, dict[str, Any]],
    catalog_ids: set[str],
    capability_ids: set[str],
    failures: list[str],
    warnings: list[str],
    active_group_ids: set[str] | None = None,
    require_active_group_disposition: bool = False,
) -> None:
    validate_applicable_requirements(
        obj,
        path,
        requirement_groups,
        catalog_by_id,
        capability_ids,
        failures,
        warnings,
        active_group_ids,
        require_active_group_disposition,
    )

    object_type = obj.get("type")
    if object_type == "host":
        tags = obj.get("tags") or []
        is_managed_host = isinstance(tags, list) and any(tag in {"serverless", "container"} for tag in tags)
        required_host_fields = () if is_managed_host else ("operatingSystemComponent", "computePlatformComponent")
        for field in required_host_fields:
            ref = obj.get(field)
            if ref and ref not in catalog_ids:
                failures.append(f"{path}: {field} references unknown object '{ref}'")
    if object_type in SERVICE_TYPES:
        if obj.get("deliveryModel") == "self-managed":
            for field in ("host", "primaryTechnologyComponent"):
                if not is_non_empty(obj.get(field)):
                    failures.append(f"{path}: {object_type} with deliveryModel self-managed must declare {field}")
        for field in ("host", "primaryTechnologyComponent"):
            ref = obj.get(field)
            if ref and ref not in catalog_ids:
                failures.append(f"{path}: {field} references unknown object '{ref}'")
        host_ref = obj.get("host")
        host_target = catalog_by_id.get(str(host_ref)) if is_non_empty(host_ref) else None
        if host_ref and (not host_target or host_target.get("type") != "host"):
            failures.append(f"{path}: host references unknown Host '{host_ref}'")
    if object_type == "product_component":
        runs_on = obj.get("runsOn")
        target = catalog_by_id.get(runs_on) if runs_on else None
        allowed = {"host", "runtime_service"}
        if runs_on and (not target or target.get("type") not in allowed):
            failures.append(f"{path}: runsOn must reference a Host or RuntimeService (got '{runs_on}')")
        runtime_spec = obj.get("runtimeSpec") or {}
        if isinstance(runtime_spec, dict):
            dependencies = runtime_spec.get("dependencies") or []
            if isinstance(dependencies, list):
                for index, dependency in enumerate(dependencies):
                    if not isinstance(dependency, dict):
                        continue
                    ref = dependency.get("ref")
                    if is_non_empty(ref) and str(ref) not in catalog_by_id:
                        failures.append(
                            f"{path}: runtimeSpec.dependencies[{index}].ref references unknown object '{ref}'"
                        )
                    if is_non_empty(ref) and str(ref) == str(obj.get("uid")):
                        failures.append(f"{path}: runtimeSpec.dependencies[{index}].ref must not reference itself")
    if object_type == "data_component":
        runs_on = obj.get("runsOn")
        target = catalog_by_id.get(runs_on) if runs_on else None
        if runs_on and (not target or target.get("type") != "data_store_service"):
            failures.append(f"{path}: runsOn must reference a DataStoreService (got '{runs_on}')")
    if object_type in SERVICE_TYPES and obj.get("deliveryModel") in {"saas", "paas", "appliance"}:
        vendor_gov = obj.get("vendorGovernance") or {}
        if not isinstance(vendor_gov, dict):
            vendor_gov = {}
        data_leaves = vendor_gov.get("dataLeavesInfrastructure")
        if data_leaves is True and not is_non_empty(vendor_gov.get("dataResidencyCommitment")) and not is_non_empty(vendor_gov.get("dpaNotes")):
            warnings.append(
                f"{path}: vendorGovernance.dataLeavesInfrastructure=true — document dataResidencyCommitment or dpaNotes"
            )
        for old_field in ("dataLeavesInfrastructure", "dataResidencyCommitment", "dpaNotes", "vendorSLA", "incidentNotificationProcess"):
            if old_field in obj:
                warnings.append(
                    f"{path}: Move top-level field '{old_field}' into vendorGovernance sub-object"
                )

    validate_classified_component_refs(obj, path, catalog_by_id, failures)
    deployment_configurations = obj.get("deploymentConfigurations", [])
    if deployment_configurations is not None:
        if not isinstance(deployment_configurations, list):
            failures.append(f"{path}: deploymentConfigurations must be a list")
        else:
            for index, configuration in enumerate(deployment_configurations):
                if not isinstance(configuration, dict):
                    failures.append(f"{path}: deploymentConfigurations[{index}] must be a mapping")
                    continue
                qualities = configuration.get("addressesQualities", [])
                if qualities is not None:
                    if not isinstance(qualities, list):
                        failures.append(f"{path}: deploymentConfigurations[{index}].addressesQualities must be a list")
                    else:
                        invalid = [quality for quality in qualities if quality not in VALID_DEPLOYMENT_QUALITIES]
                        if invalid:
                            failures.append(
                                f"{path}: deploymentConfigurations[{index}].addressesQualities contains invalid values {invalid}"
                            )
    validate_architectural_decisions(obj, path, failures, warnings)


def sdp_requirement_satisfied(
    obj: dict[str, Any],
    key: str,
    catalog_by_id: dict[str, dict[str, Any]]
) -> bool:
    """
    Checks if a SoftwareDeploymentPattern requirement is satisfied by a referenced decisionRecord
    or by a direct field on the SDP (structural satisfaction path).
    Note: Inline notes are never considered appropriate for requirement satisfaction.
    """
    if mechanism_satisfied(obj, {"mechanism": "decisionRecord", "key": key}, catalog_by_id):
        return True
    if key in obj and is_non_empty(obj.get(key)):
        return True
    return False


def _capability_implementation_refs(
    capability_uid: str, catalog_by_id: dict[str, dict[str, Any]]
) -> set[str]:
    capability = catalog_by_id.get(capability_uid)
    if not isinstance(capability, dict) or capability.get("type") != "capability":
        return set()
    refs: set[str] = set()
    for implementation in capability.get("implementations") or []:
        if not isinstance(implementation, dict):
            continue
        ref = implementation.get("ref")
        if is_non_empty(ref):
            refs.add(str(ref))
    return refs



def _object_capabilities(obj: dict[str, Any] | None) -> set[str]:
    if not isinstance(obj, dict):
        return set()
    capabilities: set[str] = set()
    direct = obj.get("capabilities")
    if isinstance(direct, list):
        capabilities.update(str(capability) for capability in direct if is_non_empty(capability))
    for configuration in obj.get("configurations") or []:
        if not isinstance(configuration, dict):
            continue
        config_caps = configuration.get("capabilities")
        if isinstance(config_caps, list):
            capabilities.update(str(capability) for capability in config_caps if is_non_empty(capability))
    return capabilities



def _target_satisfies_capability(
    target_ref: str | None,
    target: dict[str, Any] | None,
    capability_uid: str,
    catalog_by_id: dict[str, dict[str, Any]],
) -> bool:
    if not is_non_empty(capability_uid):
        return True
    implementation_refs = _capability_implementation_refs(str(capability_uid), catalog_by_id)
    if target_ref and str(target_ref) in implementation_refs:
        return True
    if capability_uid in _object_capabilities(target):
        return True
    if not isinstance(target, dict):
        return False
    for field in ("primaryTechnologyComponent", "technologyComponent", "technologyComponents", "enabledBy", "underlyingTechnology"):
        value = target.get(field)
        values = value if isinstance(value, list) else [value]
        for candidate in values:
            if not is_non_empty(candidate):
                continue
            candidate_ref = str(candidate)
            candidate_obj = catalog_by_id.get(candidate_ref)
            if candidate_ref in implementation_refs or capability_uid in _object_capabilities(candidate_obj):
                return True
    return False



def _sdp_deployable_objects(
    sdp: dict[str, Any], catalog_by_id: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """Return object metadata for every deployable object in an SDP's service groups."""
    objects: list[dict[str, Any]] = []
    for group in sdp.get("serviceGroups") or []:
        if not isinstance(group, dict):
            continue
        for entry in group.get("deployableObjects") or []:
            if not isinstance(entry, dict):
                continue
            ref = entry.get("ref")
            target = catalog_by_id.get(str(ref)) if ref else None
            obj_type: str | None = None
            if target:
                obj_type = target.get("type")
            if not obj_type:
                obj_type = entry.get("objectType")
            objects.append(
                {
                    "ref": str(ref) if ref else None,
                    "target": target,
                    "objectType": obj_type,
                    "diagramTier": entry.get("diagramTier"),
                }
            )
    return objects



def _matches_object_condition(obj: dict[str, Any], condition: dict[str, Any], catalog_by_id: dict[str, dict[str, Any]]) -> bool:
    for key, value in condition.items():
        if key in ("diagramTier", "objectType") and obj.get(key) != value:
            return False
        if key == "capability" and not _target_satisfies_capability(
            obj.get("ref"), obj.get("target"), str(value), catalog_by_id
        ):
            return False
    return True

def _sdp_deployable_entries(
    sdp: dict[str, Any], catalog_by_id: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """Return entry metadata for every deployable object in an SDP's service groups."""
    entries: list[dict[str, Any]] = []
    for group in sdp.get("serviceGroups") or []:
        if not isinstance(group, dict):
            continue
        for entry in group.get("deployableObjects") or []:
            if not isinstance(entry, dict):
                continue
            ref = entry.get("ref")
            target = catalog_by_id.get(str(ref)) if ref else None
            obj_type: str | None = None
            if target:
                obj_type = target.get("type")
            if not obj_type:
                obj_type = entry.get("objectType")
            entries.append(
                {
                    "ref": str(ref) if ref else None,
                    "target": target,
                    "objectType": obj_type,
                    "diagramTier": entry.get("diagramTier"),
                    "slot": entry.get("slot"),
                }
            )
    return entries


def _matches_endpoint_filter(
    entry: dict[str, Any], filter_dict: dict[str, Any], catalog_by_id: dict[str, dict[str, Any]]
) -> bool:
    if not isinstance(filter_dict, dict) or not filter_dict:
        return True
    
    req_tier = filter_dict.get("diagramTier")
    if req_tier and entry.get("diagramTier") != req_tier:
        return False
        
    req_slot = filter_dict.get("slot")
    if req_slot and entry.get("slot") != req_slot:
        return False
        
    req_type = filter_dict.get("objectType")
    if req_type and entry.get("objectType") != req_type:
        return False
        
    req_cap = filter_dict.get("capability")
    if req_cap and not _target_satisfies_capability(
        entry.get("ref"), entry.get("target"), str(req_cap), catalog_by_id
    ):
        return False
        
    return True


def evaluate_ra_constraints(
    sdp: dict[str, Any],
    path: Path,
    ra: dict[str, Any],
    catalog_by_id: dict[str, dict[str, Any]],
    failures: list[str],
) -> None:
    constraints = ra.get("constraints")
    if not constraints or not isinstance(constraints, list):
        return

    sdp_objects = _sdp_deployable_objects(sdp, catalog_by_id)
    sdp_entries = _sdp_deployable_entries(sdp, catalog_by_id)
    ra_name = ra.get("name") or ra.get("uid") or "unknown"

    catalog_relationships = [
        v for v in catalog_by_id.values()
        if isinstance(v, dict) and v.get("type") == "relationship"
    ]

    for constraint in constraints:
        if not isinstance(constraint, dict):
            continue
        constraint_id = constraint.get("id", "unnamed")

        # Evaluate the `when` condition — if absent the constraint fires unconditionally
        when = constraint.get("when")
        if isinstance(when, dict) and when:
            any_sg_cond = when.get("anyServiceGroup")
            if isinstance(any_sg_cond, dict) and any_sg_cond:
                if not any(_matches_object_condition(o, any_sg_cond, catalog_by_id) for o in sdp_objects):
                    continue  # condition not met; constraint does not apply to this SDP

        require = constraint.get("require")
        if isinstance(require, list):
            for req in require:
                if not isinstance(req, dict):
                    continue
                req_type = req.get("objectType")
                req_tier = req.get("diagramTier")
                req_capability = req.get("capability")
                satisfied = any(
                    (not req_type or o.get("objectType") == req_type)
                    and (not req_tier or o.get("diagramTier") == req_tier)
                    and (not req_capability or _target_satisfies_capability(
                        o.get("ref"), o.get("target"), str(req_capability), catalog_by_id
                    ))
                    for o in sdp_objects
                )
                if not satisfied:
                    sdp_id = object_label(sdp)
                    parts = []
                    if req_tier:
                        parts.append(f"diagramTier '{req_tier}'")
                    if req_type:
                        parts.append(f"objectType '{req_type}'")
                    if req_capability:
                        parts.append(f"capability '{req_capability}'")
                    req_desc = " and ".join(parts) if parts else "a required object"
                    failures.append(
                        f"{path}: [{sdp_id}] RA constraint '{constraint_id}' violated — "
                        f"no service group entry satisfies {req_desc}. "
                        f"Required by ReferenceArchitecture '{ra_name}'. "
                        f"See constraint description: {constraint.get('description') or constraint_id}"
                    )

        req_rels = constraint.get("requireRelationships")
        if isinstance(req_rels, list):
            for req_rel in req_rels:
                if not isinstance(req_rel, dict):
                    continue
                source_filter = req_rel.get("source", {})
                target_filter = req_rel.get("target", {})
                allowed = req_rel.get("allowed")
                if allowed is None:
                    allowed = True

                if allowed:
                    satisfied = False
                    for rel in catalog_relationships:
                        rel_source = rel.get("source")
                        rel_target = rel.get("target")
                        src_entry = next((e for e in sdp_entries if e.get("ref") == rel_source), None)
                        tgt_entry = next((e for e in sdp_entries if e.get("ref") == rel_target), None)
                        if src_entry and tgt_entry:
                            if _matches_endpoint_filter(src_entry, source_filter, catalog_by_id) and \
                               _matches_endpoint_filter(tgt_entry, target_filter, catalog_by_id):
                                satisfied = True
                                break
                    if not satisfied:
                        sdp_id = object_label(sdp)
                        failures.append(
                            f"{path}: [{sdp_id}] RA constraint '{constraint_id}' violated — "
                            f"required relationship from source '{source_filter}' to target '{target_filter}' is missing. "
                            f"Required by ReferenceArchitecture '{ra_name}'."
                        )
                else:
                    for rel in catalog_relationships:
                        rel_source = rel.get("source")
                        rel_target = rel.get("target")
                        src_entry = next((e for e in sdp_entries if e.get("ref") == rel_source), None)
                        tgt_entry = next((e for e in sdp_entries if e.get("ref") == rel_target), None)
                        if src_entry and tgt_entry:
                            if _matches_endpoint_filter(src_entry, source_filter, catalog_by_id) and \
                               _matches_endpoint_filter(tgt_entry, target_filter, catalog_by_id):
                                sdp_id = object_label(sdp)
                                failures.append(
                                    f"{path}: [{sdp_id}] RA constraint '{constraint_id}' violated — "
                                    f"forbidden relationship from source '{source_filter}' to target '{target_filter}' was found. "
                                    f"Forbidden by ReferenceArchitecture '{ra_name}'."
                                )


def validate_sdp_reference_architecture_slots(
    sdp: dict[str, Any],
    path: Path,
    ra: dict[str, Any],
    catalog_by_id: dict[str, dict[str, Any]],
    failures: list[str],
) -> None:
    ra_service_groups = ra.get("serviceGroups")
    if not isinstance(ra_service_groups, list):
        return

    sdp_objects = _sdp_deployable_objects(sdp, catalog_by_id)
    ra_name = ra.get("name") or ra.get("uid") or "unknown"
    sdp_id = object_label(sdp)

    for group in ra_service_groups:
        if not isinstance(group, dict):
            continue
        deployable_objects = group.get("deployableObjects")
        if not isinstance(deployable_objects, list):
            continue
        for entry in deployable_objects:
            if not isinstance(entry, dict):
                continue
            cap_uid = entry.get("capability")
            if not is_non_empty(cap_uid):
                continue

            slot_name = entry.get("slot") or "unnamed-slot"
            req_type = entry.get("objectType")
            req_tier = entry.get("diagramTier")

            satisfied = False
            for o in sdp_objects:
                if req_type and o.get("objectType") != req_type:
                    continue
                if req_tier and o.get("diagramTier") != req_tier:
                    continue
                if _target_satisfies_capability(o.get("ref"), o.get("target"), str(cap_uid), catalog_by_id):
                    satisfied = True
                    break

            if not satisfied:
                # Check if bypassed/satisfied by a DecisionRecord referenced on the SDP
                sdp_decision_records = sdp.get("decisionRecords") or []
                if isinstance(sdp_decision_records, list):
                    for dr_entry in sdp_decision_records:
                        if not isinstance(dr_entry, dict):
                            continue
                        entry_key = dr_entry.get("key")
                        entry_cap = dr_entry.get("capability") or dr_entry.get("concern")
                        if (entry_key and entry_key == slot_name) or (entry_cap and entry_cap in (cap_uid, slot_name)):
                            dr_ref = dr_entry.get("ref")
                            dr_obj = catalog_by_id.get(str(dr_ref)) if is_non_empty(dr_ref) else None
                            if dr_obj and dr_obj.get("type") == "decision_record":
                                satisfied = True
                                break

            if not satisfied:
                parts = [f"capability '{cap_uid}'"]
                if req_type:
                    parts.append(f"objectType '{req_type}'")
                if req_tier:
                    parts.append(f"diagramTier '{req_tier}'")
                slot_desc = " and ".join(parts)
                failures.append(
                    f"{path}: [{sdp_id}] RA capability slot '{slot_name}' unsatisfied — "
                    f"no deployable object satisfies {slot_desc}. "
                    f"Required by ReferenceArchitecture '{ra_name}'."
                )


def validate_ra(
    obj: dict[str, Any],
    path: Path,
    requirement_groups: dict[str, dict[str, Any]],
    catalog_by_id: dict[str, dict[str, Any]],
    capability_ids: set[str],
    failures: list[str],
    warnings: list[str],
    active_group_ids: set[str] | None = None,
    require_active_group_disposition: bool = False,
) -> None:
    validate_applicable_requirements(
        obj,
        path,
        requirement_groups,
        catalog_by_id,
        capability_ids,
        failures,
        warnings,
        active_group_ids,
        require_active_group_disposition,
    )

    object_id = object_label(obj)
    expired_technologies, extended_support_technologies = vendor_lifecycle_risk_technologies(obj, catalog_by_id)
    if expired_technologies and obj.get("lifecycleStatus") != "deprecated":
        details = ", ".join(f"{ref} extendedSupportEnd {support_end.isoformat()}" for ref, support_end in expired_technologies)
        failures.append(
            f"{path}: Set lifecycleStatus: deprecated on ReferenceArchitecture '{object_id}' because it includes end-of-support TechnologyComponents: {details}"
        )
    if extended_support_technologies and obj.get("lifecycleStatus") == "preferred":
        details = ", ".join(
            f"{ref} mainstreamSupportEnd {mainstream_end.isoformat()}"
            + (f", extendedSupportEnd {support_end.isoformat()}" if support_end else ", extendedSupportEnd not declared")
            for ref, mainstream_end, support_end in extended_support_technologies
        )
        failures.append(
            f"{path}: Set lifecycleStatus: deprecated by default, or existing-only with notes.lifecycleRationale, on ReferenceArchitecture '{object_id}' because it includes TechnologyComponents in extended support: {details}"
        )
    if extended_support_technologies and obj.get("lifecycleStatus") == "existing-only":
        decisions = obj.get("notes") or {}
        if not isinstance(decisions, dict) or not is_non_empty(decisions.get("lifecycleRationale")):
            details = ", ".join(f"{ref} mainstreamSupportEnd {mainstream_end.isoformat()}" for ref, mainstream_end, _ in extended_support_technologies)
            failures.append(
                f"{path}: Add notes.lifecycleRationale to explain why ReferenceArchitecture '{object_id}' remains existing-only while these TechnologyComponents are in extended support: {details}"
            )

    if not is_non_empty(obj.get("patternType")):
        record_requirement_gap(
            obj,
            path,
            f"[{object_id}] Add patternType to satisfy requirement-group.reference-architecture requirement 'pattern-type'",
            failures,
            warnings,
        )

    service_groups = obj.get("serviceGroups", [])
    if not isinstance(service_groups, list) or not service_groups:
        record_requirement_gap(
            obj,
            path,
            f"[{object_id}] Add serviceGroups with tiered deployableObjects entries to satisfy requirement-group.reference-architecture requirement 'service-groups'",
            failures,
            warnings,
        )
    else:
        groups_without_deployables = [
            group.get("name", "unknown")
            for group in service_groups
            if isinstance(group, dict) and not isinstance(group.get("deployableObjects"), list)
        ]
        if groups_without_deployables:
            record_requirement_gap(
                obj,
                path,
                f"[{object_id}] Add deployableObjects to every service group to satisfy requirement-group.reference-architecture requirement 'service-groups' (missing on: {', '.join(groups_without_deployables)})",
                failures,
                warnings,
            )
        for group_index, group in enumerate(service_groups):
            if not isinstance(group, dict):
                continue
            for entry_index, entry in enumerate(group.get("deployableObjects") or []):
                if not isinstance(entry, dict):
                    continue
                if not any(is_non_empty(entry.get(key)) for key in ("ref", "objectType", "capability")):
                    failures.append(
                        f"{path}: serviceGroups[{group_index}].deployableObjects[{entry_index}] must declare at least one of ref, objectType, or capability"
                    )
                capability = entry.get("capability")
                if capability is not None and capability not in capability_ids:
                    failures.append(
                        f"{path}: serviceGroups[{group_index}].deployableObjects[{entry_index}].capability "
                        f"'{capability}' must reference a capability object UID from configurations/capabilities"
                    )

    if not is_non_empty(obj.get("notes")):
        record_requirement_gap(
            obj,
            path,
            f"[{object_id}] Add notes to satisfy requirement-group.reference-architecture requirement 'deployment-qualities'",
            failures,
            warnings,
        )

    constraints = obj.get("constraints")
    if constraints is not None:
        if not isinstance(constraints, list):
            failures.append(f"{path}: 'constraints' must be a list")
        else:
            for idx, constraint in enumerate(constraints):
                if not isinstance(constraint, dict):
                    failures.append(f"{path}: constraints[{idx}] must be a mapping")
                    continue
                if not is_non_empty(constraint.get("id")):
                    failures.append(f"{path}: constraints[{idx}] missing required field 'id'")
                if not constraint.get("require") and not constraint.get("requireRelationships"):
                    failures.append(f"{path}: constraints[{idx}] missing required field 'require' or 'requireRelationships'")
                when = constraint.get("when")
                if when is not None:
                    if not isinstance(when, dict):
                        failures.append(f"{path}: constraints[{idx}].when must be a mapping")
                    else:
                        any_sg = when.get("anyServiceGroup")
                        if any_sg is not None:
                            if not isinstance(any_sg, dict):
                                failures.append(f"{path}: constraints[{idx}].when.anyServiceGroup must be a mapping")
                            else:
                                for ckey, cval in any_sg.items():
                                    if ckey == "diagramTier" and cval not in VALID_DIAGRAM_TIERS:
                                        failures.append(
                                            f"{path}: constraints[{idx}].when.anyServiceGroup.diagramTier "
                                            f"'{cval}' must be one of {sorted(VALID_DIAGRAM_TIERS)}"
                                        )
                                    elif ckey == "objectType" and cval not in STANDARD_TYPES:
                                        failures.append(
                                            f"{path}: constraints[{idx}].when.anyServiceGroup.objectType "
                                            f"'{cval}' must be one of {sorted(STANDARD_TYPES)}"
                                        )
                                    elif ckey == "capability" and cval not in capability_ids:
                                        failures.append(
                                            f"{path}: constraints[{idx}].when.anyServiceGroup.capability "
                                            f"'{cval}' must reference a capability object UID from configurations/capabilities"
                                        )
                require = constraint.get("require")
                if require is not None:
                    if not isinstance(require, list):
                        failures.append(f"{path}: constraints[{idx}].require must be a list")
                    else:
                        for ridx, req in enumerate(require):
                            if not isinstance(req, dict):
                                failures.append(f"{path}: constraints[{idx}].require[{ridx}] must be a mapping")
                                continue
                            req_type = req.get("objectType")
                            if req_type is not None and req_type not in STANDARD_TYPES:
                                failures.append(
                                    f"{path}: constraints[{idx}].require[{ridx}].objectType "
                                    f"'{req_type}' must be one of {sorted(STANDARD_TYPES)}"
                                )
                            req_tier = req.get("diagramTier")
                            if req_tier is not None and req_tier not in VALID_DIAGRAM_TIERS:
                                failures.append(
                                    f"{path}: constraints[{idx}].require[{ridx}].diagramTier "
                                    f"'{req_tier}' must be one of {sorted(VALID_DIAGRAM_TIERS)}"
                                )
                            req_capability = req.get("capability")
                            if req_capability is not None and req_capability not in capability_ids:
                                failures.append(
                                    f"{path}: constraints[{idx}].require[{ridx}].capability "
                                    f"'{req_capability}' must reference a capability object UID from configurations/capabilities"
                                )


# Keep this in step with sdp_sync.parse_github_id (#455). GitHub's repository and owner ids
# are positive integers. The OIDC claims are decimal strings; `gh api` prints integers.
# A leading zero is rejected so the pinned form is the decimal GitHub publishes.
_MAX_GITHUB_ID = 2**63 - 1


def _parse_github_id(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 < value <= _MAX_GITHUB_ID else None
    if isinstance(value, str):
        text = value.strip()
        if not text.isascii() or not text.isdigit() or (len(text) > 1 and text[0] == "0"):
            return None
        try:
            number = int(text)
        except ValueError:
            return None
        if 0 < number <= _MAX_GITHUB_ID:
            return number
    return None


def validate_registration_pinning_and_status(
    obj: dict[str, Any],
    path: Path,
    policy: registration_policy.Policy,
    failures: list[str],
    warnings: list[str],
) -> None:
    """#518: a GitHub registration pins repository.id and ownerId; status is pending, active or suspended."""
    missing = registration_policy.unpinned_fields(obj)
    if missing:
        repo = obj.get("repository") or {}
        name = str(repo.get("url") or "OWNER/NAME").rstrip("/").removesuffix(".git")
        name = "/".join(name.split("/")[-2:]) if "/" in name else "OWNER/NAME"
        message = (
            f"{path}: ProductRegistration does not pin repository.{' or repository.'.join(missing)}; "
            f"{registration_policy.pin_hint(name)} so a deleted and recreated repository cannot sync as this product"
        )
        if policy.require_pinned_repository:
            failures.append(message)
        else:
            warnings.append(message + f" (allowed because {registration_policy.CONFIG_KEY}.requirePinnedRepository is false)")
    status, deprecation = registration_policy.effective_status(obj, policy)
    if deprecation:
        warnings.append(f"{path}: {deprecation}")
    elif status not in registration_policy.STATUSES:
        failures.append(f"{path}: Set status to one of {', '.join(registration_policy.STATUSES)}; got {status!r}")


def validate_product_registration(
    obj: dict[str, Any],
    path: Path,
    business_taxonomy: dict[str, Any],
    failures: list[str],
    warnings: list[str],
    policy: registration_policy.Policy = registration_policy.DEFAULT_POLICY,
) -> None:
    validate_software_deployment_business_context(obj, path, business_taxonomy, failures)
    validate_registration_pinning_and_status(obj, path, policy, failures, warnings)
    repo = obj.get("repository")
    if not isinstance(repo, dict) or not is_non_empty(repo.get("url")):
        failures.append(f"{path}: ProductRegistration must declare repository.url")
    if isinstance(repo, dict):
        for field, claim in (("id", "repository_id"), ("ownerId", "repository_owner_id")):
            if field not in repo or repo.get(field) is None:
                continue
            if _parse_github_id(repo.get(field)) is None:
                failures.append(
                    f"{path}: repository.{field} must be GitHub's permanent numeric id "
                    f"(a positive integer, or a decimal digit string with no leading zeros, "
                    f"matching the OIDC {claim} claim); got {repo.get(field)!r}"
                )
    sdp_manifest = obj.get("sdpManifest")
    if isinstance(sdp_manifest, dict):
        mode = sdp_manifest.get("mode")
        if mode and mode not in {"git", "local_path", "inline"}:
            failures.append(f"{path}: sdpManifest.mode must be one of git, local_path, or inline")


def validate_software_deployment_pattern(
    obj: dict[str, Any],
    path: Path,
    requirement_groups: dict[str, dict[str, Any]],
    catalog_by_id: dict[str, dict[str, Any]],
    capability_ids: set[str],
    business_taxonomy: dict[str, Any],
    failures: list[str],
    warnings: list[str],
    active_group_ids: set[str] | None = None,
    require_active_group_disposition: bool = False,
) -> None:
    validate_applicable_requirements(
        obj,
        path,
        requirement_groups,
        catalog_by_id,
        capability_ids,
        failures,
        warnings,
        active_group_ids,
        require_active_group_disposition,
    )
    validate_software_deployment_business_context(obj, path, business_taxonomy, failures)

    object_id = object_label(obj)
    ra_val = obj.get("followsReferenceArchitecture")
    has_ra = False
    ra_uids = []
    if isinstance(ra_val, str):
        if ra_val.strip():
            ra_uids = [ra_val]
            has_ra = True
    elif isinstance(ra_val, list):
        ra_uids = [str(x) for x in ra_val if x]
        if ra_uids:
            has_ra = True

    if not has_ra and not sdp_requirement_satisfied(obj, "noApplicablePattern", catalog_by_id):
        record_requirement_gap(
            obj,
            path,
            f"[{object_id}] Add followsReferenceArchitecture or a decisionRecord reference for key 'noApplicablePattern' to satisfy requirement-group.software-deployment-pattern requirement 'reference-architecture-conformance'",
            failures,
            warnings,
        )

    for ra_uid in ra_uids:
        ra_obj = catalog_by_id.get(ra_uid)
        if ra_obj and ra_obj.get("type") == "reference_architecture":
            evaluate_ra_constraints(obj, path, ra_obj, catalog_by_id, failures)
            validate_sdp_reference_architecture_slots(obj, path, ra_obj, catalog_by_id, failures)

    service_groups = obj.get("serviceGroups", [])
    if not isinstance(service_groups, list):
        service_groups = []

    if not service_groups:
        record_requirement_gap(
            obj,
            path,
            f"[{object_id}] Add serviceGroups to satisfy requirement-group.software-deployment-pattern requirement 'service-groups'",
            failures,
            warnings,
        )

    if not sdp_requirement_satisfied(obj, "deploymentTargets", catalog_by_id):
        record_requirement_gap(
            obj,
            path,
            f"[{object_id}] Declare deploymentTargets on the SDP or add a decisionRecord reference for key 'deploymentTargets' to satisfy requirement-group.software-deployment-pattern requirement 'deployment-targets'",
            failures,
            warnings,
        )

    if not sdp_requirement_satisfied(obj, "availabilityRequirement", catalog_by_id):
        record_requirement_gap(
            obj,
            path,
            f"[{object_id}] Declare availabilityRequirement on the SDP or add a decisionRecord reference for key 'availabilityRequirement' to satisfy requirement-group.software-deployment-pattern requirement 'availability-requirement'",
            failures,
            warnings,
        )

    obj_uid = obj.get("uid")
    has_additional_interactions = (
        sdp_requirement_satisfied(obj, "externalDependencies", catalog_by_id)
        or (
            is_non_empty(obj_uid)
            and any(
                isinstance(v, dict) and v.get("type") == "relationship" and v.get("source") == obj_uid
                for v in catalog_by_id.values()
            )
        )
    )
    if not has_additional_interactions and not sdp_requirement_satisfied(obj, "noAdditionalInteractions", catalog_by_id):
        record_requirement_gap(
            obj,
            path,
            f"[{object_id}] Add a decisionRecord reference for key 'externalDependencies' or 'noAdditionalInteractions' to satisfy requirement-group.software-deployment-pattern requirement 'additional-interactions'",
            failures,
            warnings,
        )

    if not sdp_requirement_satisfied(obj, "dataClassification", catalog_by_id):
        record_requirement_gap(
            obj,
            path,
            f"[{object_id}] Add a decisionRecord reference for key 'dataClassification' to satisfy requirement-group.software-deployment-pattern requirement 'data-classification'",
            failures,
            warnings,
        )

    if not sdp_requirement_satisfied(obj, "failureDomain", catalog_by_id):
        record_requirement_gap(
            obj,
            path,
            f"[{object_id}] Declare failureDomain on the SDP or add a decisionRecord reference for key 'failureDomain' to satisfy requirement-group.software-deployment-pattern requirement 'failure-domain'",
            failures,
            warnings,
        )

    if not sdp_requirement_satisfied(obj, "patternDeviations", catalog_by_id) and not sdp_requirement_satisfied(obj, "noPatternDeviations", catalog_by_id):
        record_requirement_gap(
            obj,
            path,
            f"[{object_id}] Declare patternDeviations on the SDP or add a decisionRecord reference for key 'patternDeviations' or 'noPatternDeviations' to satisfy requirement-group.software-deployment-pattern requirement 'pattern-deviations'",
            failures,
            warnings,
        )

    tier_variants = obj.get("tierVariants", [])
    if tier_variants is not None:
        if not isinstance(tier_variants, list):
            failures.append(f"{path}: tierVariants must be a list")
        else:
            seen_tiers: set[str] = set()
            service_group_names = {
                g.get("name")
                for g in (obj.get("serviceGroups") or [])
                if isinstance(g, dict) and g.get("name")
            }
            for idx, variant in enumerate(tier_variants):
                if not isinstance(variant, dict):
                    failures.append(f"{path}: tierVariants[{idx}] must be a mapping")
                    continue
                tier_ref = variant.get("tier")
                if not tier_ref:
                    failures.append(f"{path}: tierVariants[{idx}] missing required field 'tier'")
                else:
                    tier_obj = catalog_by_id.get(str(tier_ref))
                    if not tier_obj:
                        failures.append(f"{path}: tierVariants[{idx}].tier '{tier_ref}' does not reference a known object")
                    elif tier_obj.get("type") != "environment_tier":
                        failures.append(f"{path}: tierVariants[{idx}].tier '{tier_ref}' must reference an environment_tier object (got '{tier_obj.get('type')}')")
                    else:
                        tier_id = tier_obj.get("uid")
                        if tier_id in seen_tiers:
                            failures.append(f"{path}: tierVariants contains duplicate entry for tier '{tier_ref}'")
                        seen_tiers.add(tier_id)
                dt = variant.get("deploymentTarget")
                if dt is not None:
                    if not isinstance(dt, dict):
                        failures.append(f"{path}: tierVariants[{idx}].deploymentTarget must be a mapping")
                    elif not dt.get("provider"):
                        failures.append(f"{path}: tierVariants[{idx}].deploymentTarget missing required field 'provider'")
                sgv_list = variant.get("serviceGroupVariants", [])
                if sgv_list is not None:
                    if not isinstance(sgv_list, list):
                        failures.append(f"{path}: tierVariants[{idx}].serviceGroupVariants must be a list")
                    else:
                        for sgv_idx, sgv in enumerate(sgv_list):
                            if not isinstance(sgv, dict):
                                failures.append(f"{path}: tierVariants[{idx}].serviceGroupVariants[{sgv_idx}] must be a mapping")
                                continue
                            sg_name = sgv.get("serviceGroup")
                            if not sg_name:
                                failures.append(f"{path}: tierVariants[{idx}].serviceGroupVariants[{sgv_idx}] missing required field 'serviceGroup'")
                            elif service_group_names and sg_name not in service_group_names:
                                failures.append(f"{path}: tierVariants[{idx}].serviceGroupVariants[{sgv_idx}].serviceGroup '{sg_name}' does not match any declared serviceGroup name")
                            auto = sgv.get("autoscaling")
                            if auto is not None:
                                if not isinstance(auto, dict):
                                    failures.append(f"{path}: tierVariants[{idx}].serviceGroupVariants[{sgv_idx}].autoscaling must be a mapping")
                                elif "enabled" not in auto:
                                    failures.append(f"{path}: tierVariants[{idx}].serviceGroupVariants[{sgv_idx}].autoscaling missing required field 'enabled'")

    # Check for reference-only shared service dependencies
    if obj.get("catalogStatus") == "complete":
        referenced_uids = set()
        extract_referenced_uids(obj, referenced_uids)
        ref_only_deps = []
        shared_types = {"host", "runtime_service", "data_store_service", "network_service", "ai_gateway"}
        for ref_uid in sorted(referenced_uids):
            ref_obj = catalog_by_id.get(ref_uid)
            if ref_obj and ref_obj.get("type") in shared_types:
                prov_model = ref_obj.get("provisioningModel", "reference-only")
                if prov_model != "deployable":
                    ref_only_deps.append(f"'{ref_obj.get('name') or ref_uid}' ({ref_uid})")
        if ref_only_deps:
            failures.append(
                f"[{object_id}] SoftwareDeploymentPattern cannot be marked catalogStatus: complete because it depends on reference-only shared services: {', '.join(ref_only_deps)}. "
                "SDPs with reference-only dependencies are capped at catalogStatus: documentation (or incomplete/stub) and cannot be marked complete or deployment-ready."
            )


def validate_environment_tier(obj: dict[str, Any], path: Path, failures: list[str], warnings: list[str]) -> None:
    tier_id = obj.get("tierId")
    if not is_non_empty(tier_id):
        failures.append(f"{path}: environment_tier missing required field 'tierId'")
    elif not str(tier_id).islower() or " " in str(tier_id):
        warnings.append(f"{path}: tierId '{tier_id}' should be lowercase with no spaces (e.g. 'prod', 'staging')")
    param_surface = obj.get("parameterSurface", [])
    if param_surface is not None:
        if not isinstance(param_surface, list):
            failures.append(f"{path}: parameterSurface must be a list")
        else:
            for idx, param in enumerate(param_surface):
                if not isinstance(param, dict):
                    failures.append(f"{path}: parameterSurface[{idx}] must be a mapping")
                    continue
                if not is_non_empty(param.get("name")):
                    failures.append(f"{path}: parameterSurface[{idx}] missing required field 'name'")
                for bool_field in ("required", "sensitive"):
                    val = param.get(bool_field)
                    if val is not None and not isinstance(val, bool):
                        failures.append(f"{path}: parameterSurface[{idx}].{bool_field} must be true or false")


def get_decision_record_instantiations(dr_uid: str, catalog_by_id: dict[str, dict[str, Any]]) -> set[tuple[str, str]]:
    instantiations = set()
    for cat_obj in catalog_by_id.values():
        obj_uid = cat_obj.get("uid") or ""
        req_impls = cat_obj.get("requirementImplementations") or []
        for impl in req_impls:
            if not isinstance(impl, dict):
                continue
            req_id = impl.get("requirementId") or ""
            if impl.get("mechanism") == "decisionRecord" and str(impl.get("ref")) == dr_uid:
                instantiations.add((str(obj_uid), str(req_id)))
    return instantiations


def dr_matches_requirement(
    obj: dict[str, Any],
    req_id: str,
    catalog_by_id: dict[str, dict[str, Any]],
) -> bool:
    control_refs = obj.get("controlReferences") or []
    for ref in control_refs:
        if str(ref) == req_id:
            return True

    dr_uid = obj.get("uid")
    if not dr_uid:
        return False

    for cat_obj in catalog_by_id.values():
        req_impls = cat_obj.get("requirementImplementations") or []
        for impl in req_impls:
            if not isinstance(impl, dict):
                continue
            if str(impl.get("requirementId")) == req_id:
                if impl.get("mechanism") == "decisionRecord" and str(impl.get("ref")) == dr_uid:
                    return True
    return False


def dr_matches_domain(
    obj: dict[str, Any],
    domain_id: str,
    catalog_by_id: dict[str, dict[str, Any]],
    requirement_groups: dict[str, dict[str, Any]],
) -> bool:
    tags = obj.get("tags") or []
    if domain_id in tags:
        return True

    linked_uid = obj.get("linkedObject") or obj.get("affectedComponent")
    if linked_uid:
        linked_obj = catalog_by_id.get(str(linked_uid))
        if linked_obj:
            if linked_obj.get("type") == "capability" and linked_obj.get("domain") == domain_id:
                return True
            if linked_obj.get("type") == "domain" and linked_obj.get("uid") == domain_id:
                return True

    dr_uid = obj.get("uid")
    if not dr_uid:
        return False

    for cat_obj in catalog_by_id.values():
        req_impls = cat_obj.get("requirementImplementations") or []
        for impl in req_impls:
            if not isinstance(impl, dict):
                continue
            is_ref = False
            if impl.get("mechanism") == "decisionRecord" and str(impl.get("ref")) == dr_uid:
                is_ref = True

            if is_ref:
                req_group_uid = impl.get("requirementGroup")
                req_id = impl.get("requirementId")
                group = requirement_groups.get(str(req_group_uid))
                if group:
                    for req in group.get("requirements", []) or []:
                        if isinstance(req, dict) and str(req.get("uid")) == str(req_id):
                            related_cap = req.get("relatedCapability")
                            if related_cap:
                                cap_obj = catalog_by_id.get(str(related_cap))
                                if cap_obj and cap_obj.get("domain") == domain_id:
                                    return True
    return False


def get_expected_approver(
    obj: dict[str, Any],
    policy: dict[str, Any],
    catalog_by_id: dict[str, dict[str, Any]],
    requirement_groups: dict[str, dict[str, Any]],
    path: Path,
    failures: list[str],
) -> str | None:
    if policy.get("enforcement") == "none":
        return None

    rules = policy.get("rules") or []
    for rule_idx, rule in enumerate(rules):
        if not isinstance(rule, dict):
            continue
        match_criteria = rule.get("match")
        if not isinstance(match_criteria, dict):
            continue

        matched = True
        if "category" in match_criteria:
            if obj.get("category") != match_criteria["category"]:
                matched = False

        if matched and "domain" in match_criteria:
            target_domain = match_criteria["domain"]
            if not dr_matches_domain(obj, target_domain, catalog_by_id, requirement_groups):
                matched = False

        if matched and "requirement" in match_criteria:
            target_req = match_criteria["requirement"]
            if not dr_matches_requirement(obj, target_req, catalog_by_id):
                matched = False

        if matched and match_criteria.get("affectedComponentOwner") is True:
            affected_uid = obj.get("affectedComponent") or obj.get("linkedObject")
            if not affected_uid:
                matched = False
            else:
                affected_obj = catalog_by_id.get(str(affected_uid))
                if not affected_obj or not affected_obj.get("owner", {}).get("team"):
                    matched = False

        if matched:
            approver = rule.get("approver")
            if approver == "ownerTeam":
                affected_uid = obj.get("affectedComponent") or obj.get("linkedObject")
                affected_obj = catalog_by_id.get(str(affected_uid))
                owner_team = affected_obj.get("owner", {}).get("team") if affected_obj else None
                if owner_team:
                    return f"team:{owner_team}"
                else:
                    failures.append(f"{path}: Could not resolve ownerTeam for matching rule {rule_idx} (no owner team on linked/affected component)")
                    return None
            return approver

    # Fallback to default
    default_config = policy.get("default")
    if isinstance(default_config, dict):
        approver = default_config.get("approver")
        if approver == "ownerTeam":
            affected_uid = obj.get("affectedComponent") or obj.get("linkedObject")
            affected_obj = catalog_by_id.get(str(affected_uid))
            owner_team = affected_obj.get("owner", {}).get("team") if affected_obj else None
            if owner_team:
                return f"team:{owner_team}"
            else:
                failures.append(f"{path}: Could not resolve ownerTeam for default approval policy (no owner team on linked/affected component)")
                return None
        return approver

    return None


def validate_decision_record(
    obj: dict[str, Any],
    path: Path,
    catalog_by_id: dict[str, dict[str, Any]],
    requirement_groups: dict[str, dict[str, Any]],
    policy: dict[str, Any],
    failures: list[str],
    warnings: list[str],
) -> None:
    if obj.get("category") == "decision" and not is_non_empty(obj.get("decisionRationale")):
        warnings.append(f"{path}: decision DecisionRecords should include decisionRationale")

    dr_uid = obj.get("uid")
    if not dr_uid:
        return

    # Check 1: Scoping (1:1 with affected component + requirement)
    if obj.get("status") == "accepted":
        instantiations = get_decision_record_instantiations(dr_uid, catalog_by_id)
        if len(instantiations) > 1:
            failures.append(
                f"{path}: DecisionRecord '{dr_uid}' is reused across multiple requirement implementations: "
                f"{sorted(list(instantiations))}. It must be 1:1 with its affectedComponent and requirement."
            )

        # Check that it defines either affectedComponent or linkedObject
        if policy.get("enforcement") != "none":
            if not is_non_empty(obj.get("affectedComponent")) and not is_non_empty(obj.get("linkedObject")):
                failures.append(f"{path}: Accepted DecisionRecord '{dr_uid}' must declare an affectedComponent or linkedObject to define its scope.")

        # Check 2: Policy rules and markings
        expected_approver = get_expected_approver(obj, policy, catalog_by_id, requirement_groups, path, failures)
        if expected_approver is not None:
            actual_approver = obj.get("approver")
            if not is_non_empty(actual_approver):
                failures.append(f"{path}: Accepted DecisionRecord '{dr_uid}' requires an approver under the active policy (expected '{expected_approver}')")
            elif actual_approver != expected_approver:
                failures.append(f"{path}: Accepted DecisionRecord '{dr_uid}' has wrong approver '{actual_approver}' (expected '{expected_approver}')")

            # Transition open -> accepted requires approvalDate
            if not is_non_empty(obj.get("approvalDate")):
                failures.append(f"{path}: Accepted DecisionRecord '{dr_uid}' transitioned to accepted without proper markings (missing approvalDate)")


def validate_drafting_session(
    obj: dict[str, Any],
    path: Path,
    workspace_root: Path,
    requirement_groups: dict[str, dict[str, Any]],
    catalog_by_id: dict[str, dict[str, Any]],
    capability_ids: set[str],
    failures: list[str],
    warnings: list[str],
    active_group_ids: set[str] | None = None,
    require_active_group_disposition: bool = False,
) -> None:
    if "primaryObjectId" in obj:
        failures.append(
            f"{path}: Rename legacy field primaryObjectId to primaryObjectUid. Repair command: {repair_file_command(workspace_root, path)}"
        )
    validate_applicable_requirements(
        obj,
        path,
        requirement_groups,
        catalog_by_id,
        capability_ids,
        failures,
        warnings,
        active_group_ids,
        require_active_group_disposition,
    )

    primary_object_uid = obj.get("primaryObjectUid")
    if primary_object_uid and primary_object_uid not in catalog_by_id:
        failures.append(f"{path}: primaryObjectUid references unknown object '{primary_object_uid}'")

    generated_objects = obj.get("generatedObjects", [])
    if isinstance(generated_objects, list):
        for index, entry in enumerate(generated_objects):
            if not isinstance(entry, dict):
                continue
            if "proposedId" in entry:
                failures.append(
                    f"{path}: Rename generatedObjects[{index}].proposedId to proposedUid. Repair command: {repair_file_command(workspace_root, path)}"
                )
            ref = entry.get("ref")
            proposed_uid = entry.get("proposedUid")
            if not is_non_empty(ref) and not is_non_empty(proposed_uid):
                failures.append(f"{path}: generatedObjects[{index}] must declare either ref or proposedUid")
            if ref and ref not in catalog_by_id:
                failures.append(f"{path}: generatedObjects[{index}] references unknown object '{ref}'")

    for field_name in ("unresolvedQuestions", "assumptions", "nextSteps"):
        entries = obj.get(field_name, [])
        if not isinstance(entries, list):
            continue
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            related_objects = entry.get("relatedObjects", [])
            if not isinstance(related_objects, list):
                continue
            for ref_index, ref_entry in enumerate(related_objects):
                if not isinstance(ref_entry, dict):
                    continue
                ref = ref_entry.get("ref")
                if ref and ref not in catalog_by_id:
                    failures.append(
                        f"{path}: {field_name}[{index}].relatedObjects[{ref_index}] references unknown object '{ref}'"
                    )


def object_scope(obj: dict[str, Any]) -> str | None:
    object_type = obj.get("type")
    if object_type in VALID_REQUIREMENT_SCOPES:
        return str(object_type)
    return None


def find_relationship_for_implementation(
    obj: dict[str, Any],
    implementation: dict[str, Any],
    catalog_by_id: dict[str, dict[str, Any]],
) -> bool:
    """Return True when a relationship object satisfies a relationship implementation."""
    obj_uid = obj.get("uid")
    if not is_non_empty(obj_uid):
        return False
    ref = implementation.get("ref")
    criteria = implementation.get("criteria", {}) if isinstance(implementation.get("criteria"), dict) else {}
    capabilities = criteria.get("capabilities") or ([criteria.get("capability")] if criteria.get("capability") else [])
    for v in catalog_by_id.values():
        if not isinstance(v, dict) or v.get("type") != "relationship":
            continue
        if v.get("source") != obj_uid:
            continue
        rel_caps = v.get("capabilities", [])
        if not isinstance(rel_caps, list):
            rel_caps = []
        if ref and ref in {v.get("target"), v.get("externalTarget"), v.get("name")} | set(rel_caps):
            return True
        if capabilities and any(cap in rel_caps for cap in capabilities):
            return True
    return False


def find_deployment_configuration(obj: dict[str, Any], implementation: dict[str, Any]) -> bool:
    configurations = obj.get("deploymentConfigurations", [])
    if not isinstance(configurations, list):
        return False
    key = implementation.get("key")
    ref = implementation.get("ref")
    criteria = implementation.get("criteria", {}) if isinstance(implementation.get("criteria"), dict) else {}
    quality = criteria.get("quality")
    for configuration in configurations:
        if not isinstance(configuration, dict):
            continue
        if key and key in {configuration.get("id"), configuration.get("name")}:
            return True
        if ref and ref in {configuration.get("id"), configuration.get("name")}:
            return True
        qualities = configuration.get("addressesQualities", [])
        if quality and isinstance(qualities, list) and quality in qualities:
            return True
    return False


def find_technology_component_reference(obj: dict[str, Any], implementation: dict[str, Any], catalog_by_id: dict[str, dict[str, Any]]) -> bool:
    ref = implementation.get("ref")
    if not is_non_empty(ref):
        return False
    if obj.get("operatingSystemComponent") == ref or obj.get("computePlatformComponent") == ref or obj.get("primaryTechnologyComponent") == ref:
        return True
    for component in obj.get("internalComponents", []) or []:
        if isinstance(component, dict) and component.get("ref") == ref:
            return True
    target = catalog_by_id.get(str(ref))
    return bool(target and target.get("type") == "technology_component")


def find_technology_component_configuration(obj: dict[str, Any], implementation: dict[str, Any], catalog_by_id: dict[str, dict[str, Any]]) -> bool:
    ref = implementation.get("ref")
    key = implementation.get("key")
    criteria = implementation.get("criteria", {}) if isinstance(implementation.get("criteria"), dict) else {}
    capability = criteria.get("capability") or criteria.get("concern")
    for abb in referenced_technology_components(obj, catalog_by_id):
        if ref and abb.get("uid") != ref:
            continue
        configurations = abb.get("configurations", [])
        if not isinstance(configurations, list):
            continue
        for configuration in configurations:
            if not isinstance(configuration, dict):
                continue
            if key and key in {configuration.get("id"), configuration.get("name")}:
                return True
            caps = configuration.get("capabilities", [])
            if capability and isinstance(caps, list) and capability in caps:
                return True
    return False


def implementation_resolves(
    obj: dict[str, Any],
    implementation: dict[str, Any],
    catalog_by_id: dict[str, dict[str, Any]],
) -> bool:
    mechanism = implementation.get("mechanism")
    if mechanism == "field":
        key = implementation.get("key")
        return is_non_empty(key) and is_non_empty(get_nested_value(obj, str(key)))
    if mechanism == "note":
        # note is a drafting placeholder and does not resolve a requirement.
        return False
    if mechanism == "relationship":
        return find_relationship_for_implementation(obj, implementation, catalog_by_id)
    if mechanism == "deploymentConfiguration":
        return find_deployment_configuration(obj, implementation)
    if mechanism == "technologyComponent":
        return find_technology_component_reference(obj, implementation, catalog_by_id)
    if mechanism == "technologyComponentConfiguration":
        return find_technology_component_configuration(obj, implementation, catalog_by_id)
    if mechanism == "decisionRecord":
        criteria = implementation.get("criteria", {}) if isinstance(implementation.get("criteria"), dict) else {}
        capability = criteria.get("capability") or criteria.get("concern")
        key = implementation.get("key")
        direct_ref = implementation.get("ref")
        if is_non_empty(direct_ref):
            target = catalog_by_id.get(str(direct_ref))
            if target and target.get("type") == "decision_record":
                return True
        for entry in obj.get("decisionRecords", []) or []:
            if not isinstance(entry, dict):
                continue
            target = catalog_by_id.get(str(entry.get("ref"))) if is_non_empty(entry.get("ref")) else None
            if not target or target.get("type") != "decision_record":
                continue
            if capability and capability != "any":
                if (entry.get("capability") or entry.get("concern")) == capability:
                    return True
                continue
            if key:
                if (entry.get("key") or entry.get("concern")) == key:
                    return True
                continue
            return True
        return False
    return False


def collect_requirement_capability_refs(requirement_groups: dict[str, dict[str, Any]]) -> set[str]:
    refs: set[str] = set()
    for group in requirement_groups.values():
        for requirement in group.get("requirements", []) or []:
            if not isinstance(requirement, dict):
                continue
            related_capability = requirement.get("relatedCapability")
            if is_non_empty(related_capability):
                refs.add(str(related_capability))
            for mechanism in requirement.get("canBeSatisfiedBy", []) or []:
                if not isinstance(mechanism, dict):
                    continue
                criteria = mechanism.get("criteria")
                if not isinstance(criteria, dict):
                    continue
                capability = criteria.get("capability") or criteria.get("concern")
                if capability and capability != "any":
                    refs.add(str(capability))
    return refs



def validate_capability(
    obj: dict[str, Any],
    path: Path,
    catalog_by_id: dict[str, dict[str, Any]],
    domain_ids: set[str],
    requirement_capability_refs: set[str],
    failures: list[str],
    warnings: list[str],
) -> None:
    domain_id = obj.get("domain")
    if domain_id not in domain_ids:
        failures.append(f"{path}: Set domain to an existing domain object UID; '{domain_id}' was not found")
    capability_id = obj.get("uid")
    if is_non_empty(capability_id) and capability_id not in requirement_capability_refs:
        message = (
            f"{path}: Add this Capability to at least one RequirementGroup before approving it; "
            "approved capabilities must be traceable to a requirement demand signal"
        )
        if obj.get("catalogStatus") == "complete":
            failures.append(message)
        else:
            warnings.append(message)
    implementations = obj.get("implementations", [])
    if not isinstance(implementations, list):
        failures.append(f"{path}: Change implementations to a list of TechnologyComponent or shared service mappings")
        return
    owner = obj.get("owner")
    if implementations and not (isinstance(owner, dict) and is_non_empty(owner.get("team"))):
        failures.append(
            f"{path}: Add owner.team before assigning capability implementations; "
            "the company capability owner approves TechnologyComponent lifecycle decisions"
        )
    for index, implementation in enumerate(implementations):
        context = f"{path}: implementations[{index}]"
        if not isinstance(implementation, dict):
            failures.append(f"{context}: Change implementation entry to a mapping")
            continue
        ref = implementation.get("ref")
        target = catalog_by_id.get(str(ref)) if is_non_empty(ref) else None
        if not target or target.get("type") not in {"technology_component", "runtime_service", "data_store_service", "network_service", "ai_gateway"}:
            failures.append(f"{context}: Set ref to an existing TechnologyComponent or shared service UID; capability lifecycle applies only to discrete vendor product versions or shared enterprise services")
        lifecycle_status = implementation.get("lifecycleStatus")
        if lifecycle_status not in VALID_IMPLEMENTATION_STATUSES:
            failures.append(
                f"{context}: Set lifecycleStatus to one of {sorted(VALID_IMPLEMENTATION_STATUSES)}"
            )
        configuration = implementation.get("configuration")
        if configuration and target:
            configs = target.get("configurations", [])
            if not any(isinstance(config, dict) and config.get("id") == configuration for config in configs):
                failures.append(
                    f"{context}: Set configuration to a configuration id that exists on TechnologyComponent '{ref}'"
                )


def validate_requirement_group(
    obj: dict[str, Any],
    path: Path,
    capability_ids: set[str],
    failures: list[str],
) -> None:
    activation = obj.get("activation")
    if activation not in VALID_REQUIREMENT_ACTIVATIONS:
        failures.append(f"{path}: Set activation to 'always' or 'workspace'")
    applies_to = obj.get("appliesTo")
    if not isinstance(applies_to, list) or not applies_to:
        failures.append(f"{path}: Add appliesTo with at least one governed object type")
        applies_to = []
    invalid_scopes = [scope for scope in applies_to if scope not in VALID_REQUIREMENT_SCOPES and scope != "drafting_session"]
    if invalid_scopes:
        failures.append(f"{path}: Replace invalid appliesTo values {invalid_scopes} with supported object types")
    requirements = obj.get("requirements")
    if not isinstance(requirements, list):
        failures.append(f"{path}: Change requirements to a list")
        return
    seen: set[str] = set()
    for index, requirement in enumerate(requirements):
        context = f"{path}: requirements[{index}]"
        if not isinstance(requirement, dict):
            failures.append(f"{context}: Change requirement entry to a mapping")
            continue
        requirement_id = requirement.get("id")
        if is_non_empty(requirement_id):
            if str(requirement_id) in seen:
                failures.append(f"{context}: Rename duplicate requirement id '{requirement_id}' so it is unique in this group")
            seen.add(str(requirement_id))
        mode = requirement.get("requirementMode")
        if mode not in VALID_REQUIREMENT_MODES:
            failures.append(f"{context}: Set requirementMode to mandatory or conditional")
        if not isinstance(requirement.get("naAllowed"), bool):
            failures.append(f"{context}: Set naAllowed to true or false")
        related_capability = requirement.get("relatedCapability")
        if is_non_empty(related_capability) and related_capability not in capability_ids:
            failures.append(
                f"{context}: Set relatedCapability to an existing capability object UID; '{related_capability}' was not found"
            )
        requirement_scopes = requirement.get("appliesTo")
        if requirement_scopes is not None:
            if not isinstance(requirement_scopes, list):
                failures.append(f"{context}: Change appliesTo to a list when present")
            else:
                invalid_requirement_scopes = [
                    scope for scope in requirement_scopes if scope not in VALID_REQUIREMENT_SCOPES and scope != "drafting_session"
                ]
                if invalid_requirement_scopes:
                    failures.append(
                        f"{context}: Replace invalid requirement appliesTo values {invalid_requirement_scopes} with supported object types"
                    )
        valid_answer_types = requirement.get("validAnswerTypes")
        if not isinstance(valid_answer_types, list) or not valid_answer_types:
            failures.append(f"{context}: Add validAnswerTypes with at least one satisfaction mechanism")
        else:
            invalid_answer_types = [value for value in valid_answer_types if value not in VALID_REQUIREMENT_ANSWER_TYPES]
            if invalid_answer_types:
                failures.append(
                    f"{context}: Replace invalid validAnswerTypes {invalid_answer_types} with supported mechanisms"
                )
        mechanisms = requirement.get("canBeSatisfiedBy")
        if not isinstance(mechanisms, list) or not mechanisms:
            failures.append(f"{context}: Add canBeSatisfiedBy with at least one satisfaction mechanism")
        else:
            for mechanism_index, mechanism in enumerate(mechanisms):
                mechanism_context = f"{context}: canBeSatisfiedBy[{mechanism_index}]"
                if not isinstance(mechanism, dict):
                    failures.append(f"{mechanism_context}: Change mechanism entry to a mapping")
                    continue
                mechanism_type = mechanism.get("mechanism")
                if mechanism_type not in VALID_REQUIREMENT_ANSWER_TYPES:
                    failures.append(
                        f"{mechanism_context}: Set mechanism to one of {sorted(VALID_REQUIREMENT_ANSWER_TYPES)}"
                    )
                if "notIn" in mechanism and (mechanism_type != "field" or not isinstance(mechanism.get("notIn"), list)):
                    failures.append(f"{mechanism_context}: Use notIn only on a field mechanism, as a list of values")
                if "committedOnly" in mechanism and (
                    mechanism_type != "decisionRecord" or not isinstance(mechanism.get("committedOnly"), bool)
                ):
                    failures.append(f"{mechanism_context}: Use committedOnly only on a decisionRecord mechanism, as true or false")
                criteria = mechanism.get("criteria")
                if isinstance(criteria, dict):
                    capability = criteria.get("capability") or criteria.get("concern")
                    if capability and capability != "any" and capability not in capability_ids:
                        failures.append(
                            f"{mechanism_context}: Set criteria capability '{capability}' to an existing capability ID"
                        )
        applicability = requirement.get("applicability")
        if applicability is not None:
            validate_applicability_shape(applicability, context, failures)
        elif mode == "conditional":
            failures.append(f"{context}: Add applicability rules for conditional requirements")
        if mode == "conditional" and requirement.get("naAllowed") is not True and not decision_only_conditional(requirement):
            failures.append(
                f"{context}: Set naAllowed: true for conditional requirements (naAllowed: false is allowed only when "
                "every canBeSatisfiedBy entry is a committedOnly decisionRecord)"
            )


def decision_only_conditional(requirement: dict[str, Any]) -> bool:
    """A conditional requirement may set naAllowed: false only when a committed DecisionRecord is its sole answer.

    Applicability already scopes such a requirement to the objects that need the decision, so not-applicable would
    only let a draft or missing justification through.
    """
    mechanisms = requirement.get("canBeSatisfiedBy")
    if not isinstance(mechanisms, list) or not mechanisms:
        return False
    if len(committed_only_decision_mechanisms(requirement)) != len(mechanisms):
        return False
    answer_types = requirement.get("validAnswerTypes")
    return isinstance(answer_types, list) and set(answer_types) == {"decisionRecord"}


def validate_applicability_shape(applicability: Any, context: str, failures: list[str]) -> None:
    if not isinstance(applicability, dict):
        failures.append(f"{context}: Change applicability to a mapping with anyOf or allOf")
        return
    groups = [key for key in ("anyOf", "allOf") if key in applicability]
    if not groups:
        failures.append(f"{context}: Add applicability.anyOf or applicability.allOf")
        return
    for group in groups:
        clauses = applicability.get(group)
        if not isinstance(clauses, list) or not clauses:
            failures.append(f"{context}: Add at least one applicability.{group} clause")
            continue
        for clause_index, clause in enumerate(clauses):
            clause_context = f"{context}: applicability.{group}[{clause_index}]"
            if not isinstance(clause, dict):
                failures.append(f"{clause_context}: Change clause to a mapping")
                continue
            if not is_non_empty(clause.get("field")):
                failures.append(f"{clause_context}: Add field")
            predicates = [key for key in ("equals", "in", "contains", "truthy") if key in clause]
            if not predicates:
                failures.append(f"{clause_context}: Add equals, in, contains, or truthy")
            if "truthy" in clause and not isinstance(clause.get("truthy"), bool):
                failures.append(f"{clause_context}: Set truthy to true or false")
            if "in" in clause and not isinstance(clause.get("in"), list):
                failures.append(f"{clause_context}: Change in to a list")


def validate_applicable_requirements(
    obj: dict[str, Any],
    path: Path,
    requirement_groups: dict[str, dict[str, Any]],
    catalog_by_id: dict[str, dict[str, Any]],
    capability_ids: set[str],
    failures: list[str],
    warnings: list[str],
    active_group_ids: set[str] | None = None,
    require_active_group_disposition: bool = False,
) -> None:
    declared = obj.get("requirementGroups", [])
    if declared is None:
        declared = []
    if not isinstance(declared, list):
        warnings.append(f"{path}: Remove deprecated field 'requirementGroups' — requirement groups are now applied via workspace activation")
        declared = []
    elif declared:
        warnings.append(
            f"{path}: Remove deprecated field 'requirementGroups' — requirement groups are now applied via workspace activation and appliesTo rules"
        )
    declared_group_ids = {str(group_id) for group_id in declared if is_non_empty(group_id)}
    for group_id in sorted(declared_group_ids):
        group = requirement_groups.get(group_id)
        if not group:
            warnings.append(f"{path}: requirementGroups references unknown group '{group_id}' — remove this field")

    applicable_group_ids = applicable_requirement_group_ids(
        obj,
        requirement_groups,
        active_group_ids,
        require_active_group_disposition,
    )
    for group_id in applicable_group_ids:
        group = requirement_groups[group_id]
        try:
            requirements = resolve_requirement_group_requirements(group_id, requirement_groups)
        except (KeyError, ValueError) as exc:
            failures.append(f"{path}: Fix requirement group inheritance for '{group_id}' ({exc})")
            continue
        for requirement in requirements:
            if not isinstance(requirement, dict) or not requirement_applies_to_object(requirement, obj):
                continue
            valid, message = validate_requirement(obj, requirement, group_id, catalog_by_id)
            if not valid:
                record_requirement_gap(obj, path, message, failures, warnings)
    validate_requirement_implementations(
        obj,
        path,
        requirement_groups,
        catalog_by_id,
        failures,
        warnings,
        active_group_ids,
        require_active_group_disposition,
    )
    validate_unrequired_dependency_rationales(
        obj,
        path,
        requirement_groups,
        catalog_by_id,
        failures,
        warnings,
        active_group_ids,
        require_active_group_disposition,
    )


def validate_requirement_implementations(
    obj: dict[str, Any],
    path: Path,
    requirement_groups: dict[str, dict[str, Any]],
    catalog_by_id: dict[str, dict[str, Any]],
    failures: list[str],
    warnings: list[str],
    active_group_ids: set[str] | None = None,
    require_active_group_disposition: bool = False,
) -> None:
    scope = object_scope(obj)
    if not scope:
        return
    active_group_ids = active_group_ids or set()
    requirement_groups_field = obj.get("requirementGroups", []) or []
    declared_group_ids = {str(group_id) for group_id in requirement_groups_field} if isinstance(requirement_groups_field, list) else set()

    implementations = obj.get("requirementImplementations", [])
    if implementations is None:
        implementations = []
    if not isinstance(implementations, list):
        failures.append(f"{path}: Change requirementImplementations to a list")
        return

    implementations_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for index, implementation in enumerate(implementations):
        context = f"{path}: requirementImplementations[{index}]"
        if not isinstance(implementation, dict):
            failures.append(f"{context}: Change requirement implementation to a mapping")
            continue
        group_id = implementation.get("requirementGroup")
        requirement_id = implementation.get("requirementId")
        if not is_non_empty(group_id) or not is_non_empty(requirement_id):
            failures.append(f"{context}: Add requirementGroup and requirementId")
            continue
        group = requirement_groups.get(str(group_id))
        if not group:
            failures.append(f"{context}: Set requirementGroup to an existing requirement_group UID")
            continue
        if group.get("activation") == "workspace" and str(group_id) not in active_group_ids:
            failures.append(f"{context}: Set requirementGroup to an active workspace requirement_group UID ('{group_id}' is not active)")
            continue
        requirement = find_requirement(group, str(requirement_id), requirement_groups)
        if not requirement or not requirement_applies_to_object(requirement, obj):
            failures.append(f"{context}: Set requirementId to an applicable requirement in '{group_id}'")
            continue
        status = implementation.get("status")
        if status == "not-compliant":
            label = requirement_display_label(group, requirement)
            record_requirement_gap(
                obj,
                path,
                f"[{object_label(obj)}] Resolve not-compliant {label} from {group.get('name') or group_id} before approving this object",
                failures,
                warnings,
            )
            implementations_by_key[(str(group_id), str(requirement_id))] = implementation
            continue
        if status == "not-applicable":
            if requirement.get("naAllowed") is not True:
                failures.append(f"{context}: Use not-applicable only when the requirement sets naAllowed: true")
            implementations_by_key[(str(group_id), str(requirement_id))] = implementation
            continue
        if status != "satisfied":
            failures.append(f"{context}: Set status to satisfied, not-applicable, or not-compliant")
            continue
        mechanism = implementation.get("mechanism")
        valid_answer_types = requirement.get("validAnswerTypes", [])
        label = requirement_display_label(group, requirement)
        if mechanism == "note":
            failures.append(
                f"{context}: note is not a valid implementation mechanism — "
                "use a structural mechanism (relationship, technologyComponentConfiguration, field, etc.); "
                "inline notes are scratchpad, not evidence"
            )
            implementations_by_key[(str(group_id), str(requirement_id))] = implementation
            continue
        if mechanism and mechanism not in valid_answer_types:
            failures.append(
                f"{context}: Set mechanism to one of {valid_answer_types} for {label}"
            )
        elif mechanism and decision_implementation_uncommitted(obj, implementation, requirement, catalog_by_id):
            record_requirement_gap(
                obj,
                path,
                f"[{object_label(obj)}] Commit the DecisionRecord for {label}: only an accepted, mitigated or resolved "
                "DecisionRecord satisfies it, not an open draft",
                failures,
                warnings,
            )
        elif mechanism and not implementation_resolves(obj, implementation, catalog_by_id):
            record_requirement_gap(
                obj,
                path,
                f"[{object_label(obj)}] Update requirementImplementation for {label} because mechanism '{mechanism}' does not resolve against the object",
                failures,
                warnings,
            )
        implementations_by_key[(str(group_id), str(requirement_id))] = implementation

    for group_id in sorted(declared_group_ids & active_group_ids):
        group = requirement_groups.get(group_id)
        if not group or group.get("activation") != "workspace" or not requirement_group_applies_to_object(group, obj):
            continue
        for requirement in resolve_requirement_group_requirements(group_id, requirement_groups):
            if not isinstance(requirement, dict) or not requirement_applies_to_object(requirement, obj):
                continue
            key = (group_id, str(requirement.get("id")))
            if key not in implementations_by_key:
                label = requirement_display_label(group, requirement)
                record_requirement_gap(
                    obj,
                    path,
                    f"[{object_label(obj)}] Add requirementImplementation for active requirement {label} from {group.get('name') or group_id}",
                    failures,
                    warnings,
                )


def find_requirement(
    group: dict[str, Any],
    requirement_id: str,
    requirement_groups: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    group_id = str(group.get("uid") or "")
    for requirement in resolve_requirement_group_requirements(group_id, requirement_groups):
        if isinstance(requirement, dict) and requirement.get("id") == requirement_id:
            return requirement
    return None


def validate_service_group_structure(
    obj: dict[str, Any],
    path: Path,
    decision_record_ids: set[str],
    catalog_by_id: dict[str, dict[str, Any]],
    failures: list[str],
    require_deployment_target: bool = True,
    warnings: list[str] | None = None,
) -> None:
    scaling_units = obj.get("scalingUnits", [])
    service_groups = obj.get("serviceGroups", [])
    scaling_unit_names: set[str] = set()

    if scaling_units and not isinstance(scaling_units, list):
        failures.append(f"{path}: scalingUnits must be a list")
        scaling_units = []
    if service_groups and not isinstance(service_groups, list):
        failures.append(f"{path}: serviceGroups must be a list")
        service_groups = []

    for scaling_unit in scaling_units:
        if not isinstance(scaling_unit, dict):
            failures.append(f"{path}: each scalingUnits entry must be a mapping")
            continue
        name = scaling_unit.get("name")
        if not is_non_empty(name):
            failures.append(f"{path}: scalingUnits entries must include name")
            continue
        scaling_unit_names.add(str(name))
        unit_type = scaling_unit.get("type")
        if unit_type == "replicable" and not isinstance(scaling_unit.get("instanceCount"), int):
            failures.append(f"{path}: scalingUnit '{name}' type replicable requires integer instanceCount")

    service_group_names: set[str] = set()
    for group in service_groups:
        if not isinstance(group, dict):
            failures.append(f"{path}: each serviceGroups entry must be a mapping")
            continue
        name = group.get("name")
        deployment_target = group.get("deploymentTarget")
        if not is_non_empty(name):
            failures.append(f"{path}: serviceGroups entries must include name")
            continue
        service_group_names.add(str(name))
        if require_deployment_target and not is_non_empty(deployment_target):
            failures.append(f"{path}: serviceGroup '{name}' missing deploymentTarget")

    for group in service_groups:
        if not isinstance(group, dict) or not is_non_empty(group.get("name")):
            continue
        group_name = str(group["name"])
        scaling_unit_name = group.get("scalingUnit")
        if scaling_unit_name and scaling_unit_name not in scaling_unit_names:
            failures.append(f"{path}: serviceGroup '{group_name}' references unknown scalingUnit '{scaling_unit_name}'")

        substrate_ref = group.get("substrate")
        if substrate_ref:
            substrate_target = catalog_by_id.get(substrate_ref)
            if not substrate_target:
                failures.append(
                    f"{path}: serviceGroup '{group_name}' substrate references unknown object '{substrate_ref}'"
                )
            else:
                substrate_type = substrate_target.get("type")
                valid_substrate_types = {"runtime_service", "host"}
                if substrate_type not in valid_substrate_types:
                    failures.append(
                        f"{path}: serviceGroup '{group_name}' substrate must reference a RuntimeService or Host "
                        f"(got type '{substrate_type}')"
                    )

        for entry in group.get("deployableObjects", []) or []:
            if not isinstance(entry, dict):
                continue
            ref = entry.get("ref")
            object_type = entry.get("objectType")
            entry_label = ref or object_type or "unnamed"
            is_ra = obj.get("type") == "reference_architecture"
            target = catalog_by_id.get(ref) if ref else None
            target_type = target.get("type") if target else None
            if is_ra:
                if not ref and not object_type:
                    failures.append(
                        f"{path}: serviceGroup '{group_name}' deployable object entry must include ref or objectType"
                    )
                elif object_type and object_type not in STANDARD_TYPES:
                    failures.append(
                        f"{path}: serviceGroup '{group_name}' objectType '{object_type}' is not a valid deployable "
                        f"object type; use one of {sorted(STANDARD_TYPES)}"
                    )
                if ref and not target:
                    failures.append(f"{path}: serviceGroup '{group_name}' references unknown deployable object '{ref}'")
            else:
                if ref and not target:
                    failures.append(f"{path}: serviceGroup '{group_name}' references unknown deployable object '{ref}'")
                elif (
                    ref
                    and obj.get("type") == "software_deployment_pattern"
                    and target_type in {"host", "technology_component"}
                ):
                    failures.append(
                        f"{path}: software deployment pattern serviceGroup '{group_name}' references {target_type} "
                        f"'{ref}' directly; serviceGroups must reference service-level deployable objects, "
                        "and the Host or TechnologyComponent must be modeled on that service object"
                    )
                elif ref and target_type not in STANDARD_TYPES:
                    failures.append(f"{path}: serviceGroup '{group_name}' references unknown deployable object '{ref}'")
            diagram_tier = entry.get("diagramTier")
            if diagram_tier not in VALID_DIAGRAM_TIERS:
                failures.append(
                    f"{path}: serviceGroup '{group_name}' deployable object '{entry_label}' must set diagramTier to one of {sorted(VALID_DIAGRAM_TIERS)}"
                )
            risk_ref = entry.get("riskRef")
            if risk_ref and risk_ref not in decision_record_ids:
                failures.append(f"{path}: serviceGroup '{group_name}' deployable object '{entry_label}' references unknown DecisionRecord '{risk_ref}'")

        if group.get("connections"):
            failures.append(
                f"{path}: serviceGroup '{group_name}' contains inline connections — "
                "serviceGroup.connections was removed in favour of relationship objects; "
                "migrate each entry to a relationship file in catalog/relationships/"
            )


def validate_service_group_refs(
    obj: dict[str, Any],
    path: Path,
    decision_record_ids: set[str],
    catalog_by_id: dict[str, dict[str, Any]],
    failures: list[str],
    require_deployment_target: bool = True,
    warnings: list[str] | None = None,
) -> None:
    for risk in obj.get("decisionRecords", []):
        if not isinstance(risk, dict):
            continue
        ref = risk.get("ref")
        if ref and ref not in decision_record_ids:
            failures.append(f"{path}: decisionRecords references unknown DecisionRecord '{ref}'")

    validate_service_group_structure(
        obj,
        path,
        decision_record_ids,
        catalog_by_id,
        failures,
        require_deployment_target=require_deployment_target,
        warnings=warnings,
    )


SYSTEM_CONTAINER_TYPES = STANDARD_TYPES | {"system"}


def validate_system(
    obj: dict[str, Any],
    path: Path,
    catalog_by_id: dict[str, dict[str, Any]],
    failures: list[str],
    warnings: list[str],
) -> None:
    containers = obj.get("containers", [])
    if not isinstance(containers, list):
        return
    for index, container in enumerate(containers):
        if not isinstance(container, dict):
            continue
        ref = container.get("ref")
        if not is_non_empty(ref):
            continue
        target = catalog_by_id.get(str(ref))
        if not target:
            failures.append(
                f"{path}: containers[{index}].ref references unknown object '{ref}' — "
                "add the referenced object to the catalog or correct the UID"
            )
        elif target.get("type") not in SYSTEM_CONTAINER_TYPES:
            warnings.append(
                f"{path}: containers[{index}].ref '{ref}' has type '{target.get('type')}' — "
                f"system containers are typically deployable objects: {sorted(SYSTEM_CONTAINER_TYPES)}"
            )


def validate_relationship(
    obj: dict[str, Any],
    path: Path,
    catalog_by_id: dict[str, dict[str, Any]],
    failures: list[str],
) -> None:
    has_external_target = is_non_empty(obj.get("externalTarget"))
    target_ref = obj.get("target")
    if not has_external_target and not is_non_empty(target_ref):
        failures.append(
            f"{path}: relationship must have either target (catalog UID) or externalTarget (external system name)"
        )
    source_ref = obj.get("source")
    if is_non_empty(source_ref) and source_ref not in catalog_by_id:
        failures.append(
            f"{path}: relationship source references unknown object '{source_ref}' — "
            "add the referenced object to the catalog or correct the UID"
        )
    if is_non_empty(target_ref) and target_ref not in catalog_by_id:
        failures.append(
            f"{path}: relationship target references unknown object '{target_ref}' — "
            "add the referenced object to the catalog or correct the UID"
        )

EDGE_SLOTS = EXPOSURE_EDGE_SLOTS


def _surface_protocol(target: dict[str, Any], name: str) -> tuple[str | None, str | None]:
    """Protocol text and family of the named surface of a target: a declared interface, or a data component's
    implicit surface, whose family is the family of its targetEngine (other or unknown gives None)."""
    for item in target.get("interfaces") or []:
        if isinstance(item, dict) and str(item.get("name") or "").strip() == name and is_non_empty(item.get("protocol")):
            protocol = str(item["protocol"]).strip()
            return protocol, family(protocol)
    if name == "data" and target.get("type") == "data_component" and not target.get("interfaces"):
        engine = str(target.get("targetEngine") or "").strip()
        engine_family = family(engine) if engine else None
        if engine_family == "other":
            engine_family = None
        return (f"{engine} (implicit data surface)" if engine_family else None), engine_family
    return None, None


def _warn_listener_protocol(
    obj: dict[str, Any],
    path: Path,
    catalog_by_id: dict[str, dict[str, Any]],
    warnings: list[str],
) -> None:
    """Warn (never ratcheted) when a relationship's technology and its targetListener's protocol are in different known families."""
    if obj.get("_derived") or obj.get("type") != "relationship":
        return
    if not is_non_empty(obj.get("technology")) or not is_non_empty(obj.get("targetListener")):
        return
    listener = catalog_by_id.get(str(obj["targetListener"]).strip())
    if not _is_listener(listener):
        return
    protocol = str(listener.get("protocol") or "").strip()
    technology = str(obj["technology"]).strip()
    tech_family = family(technology)
    listener_family = family(protocol)
    if tech_family and listener_family and "other" not in (tech_family, listener_family) and tech_family != listener_family:
        warnings.append(
            f"{path}: relationship '{obj.get('name') or obj.get('uid')}' technology '{technology}' (family {tech_family}) "
            f"does not match listener '{listener.get('name') or obj['targetListener']}' with protocol '{protocol}' "
            f"(family {listener_family})"
        )


def validate_protocol_family(
    obj: dict[str, Any],
    path: Path,
    catalog_by_id: dict[str, dict[str, Any]],
    warnings: list[str],
) -> None:
    """Warn when a relationship's technology and its target's protocol are in different known families.

    The targetListener's protocol is checked when the relationship names one. The deprecated targetInterface's
    protocol is the fallback only when no targetListener is set.
    """
    _warn_listener_protocol(obj, path, catalog_by_id, warnings)
    if is_non_empty(obj.get("targetListener")):
        return
    if obj.get("_derived") or not is_non_empty(obj.get("technology")) or not is_non_empty(obj.get("targetInterface")):
        return
    target = catalog_by_id.get(obj.get("target")) if is_non_empty(obj.get("target")) else None
    if not isinstance(target, dict):
        return
    named = str(obj["targetInterface"]).strip()
    protocol, iface_family = _surface_protocol(target, named)
    technology = str(obj["technology"]).strip()
    tech_family = family(technology)
    if tech_family and iface_family and tech_family != iface_family:
        warnings.append(
            f"{path}: relationship '{obj.get('name') or obj.get('uid')}' technology '{technology}' (family {tech_family}) "
            f"does not match interface '{named}' of {target.get('name') or obj.get('target')} "
            f"with protocol '{protocol}' (family {iface_family})"
        )


def _known_service_instance(
    uid: str,
    ref: dict[str, Any],
    role_context: dict[str, Any] | None,
) -> bool:
    """True when an infrastructure object is known to be an instance, not a definition (D51).

    An object is an instance when it says serviceRole: instance, or when the workspace names a
    service definitions folder and the object lives outside it. With no serviceRole and no
    definitions folder configured the role cannot be told, so the object is not treated as one.
    """
    if ref.get("serviceRole") == "instance":
        return True
    if ref.get("serviceRole") == "definition":
        return False
    context = role_context or {}
    workspace_config = context.get("workspace_config") or {}
    if not service_definition_folders(workspace_config):
        return False
    return (
        service_role(ref, context.get("paths", {}).get(uid), workspace_config, context.get("workspace_root"))
        == "instance"
    )


def validate_exposed_through(
    obj: dict[str, Any],
    path: Path,
    catalog_by_id: dict[str, dict[str, Any]],
    failures: list[str],
    role_context: dict[str, Any] | None = None,
) -> None:
    """Fail serviceGroups[].exposedThrough values that are not none or network_service definition uids (E4).

    Not ratcheted: exposedThrough is additive, so every value is checked on every run.
    """
    if obj.get("type") != "software_deployment_pattern":
        return
    for index, group in enumerate(obj.get("serviceGroups") or []):
        if not isinstance(group, dict) or "exposedThrough" not in group:
            continue
        raw = group.get("exposedThrough")
        where = f"serviceGroups[{index}].exposedThrough"
        if raw == "none" or not isinstance(raw, (str, list)):
            continue  # a wrong field type is reported by the schema check
        if isinstance(raw, list) and not raw:
            failures.append(f"{path}: {where} is an empty list; use none or one or more network_service definition uids")
            continue
        values = raw if isinstance(raw, list) else [raw]
        seen: set[str] = set()
        for value in values:
            if value == "none":
                failures.append(f"{path}: {where} lists 'none'; none is only valid on its own, not inside a list")
                continue
            if isinstance(value, str) and value in seen:
                failures.append(f"{path}: {where} repeats '{value}'; list each edge device once, in chain order")
                continue
            if isinstance(value, str):
                seen.add(value)
            ref = catalog_by_id.get(value) if isinstance(value, str) else None
            if ref is None:
                failures.append(
                    f"{path}: {where} value '{value}' must be none or the uid of a network_service definition "
                    f"(no object has that uid)"
                )
            elif ref.get("type") != "network_service":
                failures.append(
                    f"{path}: {where} value '{value}' must be none or the uid of a network_service definition "
                    f"(got {_describe(ref, str(value))})"
                )
            elif _known_service_instance(str(value), ref, role_context):
                failures.append(
                    f"{path}: {where} value '{value}' names a network_service instance {_describe(ref, str(value))}; "
                    f"use the uid of its definition (serviceRole: definition, or an object in the service definitions folder)"
                )


def validate_fills(
    obj: dict[str, Any],
    path: Path,
    catalog_by_id: dict[str, dict[str, Any]],
    failures: list[str],
    role_context: dict[str, Any] | None = None,
) -> None:
    """Fail reference architecture fills that are not a network_service definition on an edge slot (E4).

    Not ratcheted: fills is additive, so every entry is checked on every run.
    """
    if obj.get("type") != "reference_architecture":
        return
    for index, group in enumerate(obj.get("serviceGroups") or []):
        if not isinstance(group, dict):
            continue
        for entry_index, entry in enumerate(group.get("deployableObjects") or []):
            if not isinstance(entry, dict) or "fills" not in entry:
                continue
            value = entry.get("fills")
            if not isinstance(value, str):
                continue  # a wrong field type is reported by the schema check
            where = f"serviceGroups[{index}].deployableObjects[{entry_index}]"
            slot = entry.get("slot")
            if slot not in EDGE_SLOTS:
                slot_text = f"slot '{slot}'" if is_non_empty(slot) else "an entry with no slot"
                failures.append(
                    f"{path}: {where}.fills is set on {slot_text}; only the edge slots {', '.join(EDGE_SLOTS)} are filled"
                )
            ref = catalog_by_id.get(value)
            if ref is None:
                failures.append(
                    f"{path}: {where}.fills '{value}' must be the uid of a network_service definition (no object has that uid)"
                )
                continue
            if ref.get("type") != "network_service":
                failures.append(
                    f"{path}: {where}.fills '{value}' must be the uid of a network_service definition "
                    f"(got {_describe(ref, value)})"
                )
                continue
            if _known_service_instance(value, ref, role_context):
                failures.append(
                    f"{path}: {where}.fills '{value}' names a network_service instance {_describe(ref, value)}; "
                    f"use the uid of its definition (serviceRole: definition, or an object in the service definitions folder)"
                )
            cap_uid = entry.get("capability")
            if is_non_empty(cap_uid) and not _target_satisfies_capability(value, ref, str(cap_uid), catalog_by_id):
                failures.append(
                    f"{path}: {where}.fills '{value}' ({ref.get('name') or value}) does not satisfy capability "
                    f"'{cap_uid}' of slot '{slot}'; fill it with a definition that has the capability, directly "
                    f"or through its technology component"
                )


def validate_diagram_layout(
    obj: dict[str, Any],
    path: Path,
    catalog_by_id: dict[str, dict[str, Any]],
    failures: list[str],
    warnings: list[str],
) -> None:
    pattern = obj.get("pattern")
    if is_non_empty(pattern):
        target = catalog_by_id.get(pattern)
        if target is None:
            failures.append(f"{path}: diagram_layout field 'pattern' references unknown object '{pattern}' — use the uid of a software_deployment_pattern")
        elif target.get("type") != "software_deployment_pattern":
            failures.append(
                f"{path}: diagram_layout field 'pattern' must reference a software_deployment_pattern "
                f"(got '{target.get('type')}' for '{pattern}')"
            )
    for view in ("logical", "deployment"):
        entries = obj.get(view)
        if not isinstance(entries, list):
            continue
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            position = entry.get("position")
            if position is not None and (isinstance(position, bool) or not isinstance(position, int) or position < 1):
                failures.append(f"{path}: {view}[{index}].position must be a positive integer (got {position!r})")
            ref = entry.get("ref")
            if is_non_empty(ref) and ref not in catalog_by_id and not str(ref).startswith("ext:"):
                warnings.append(f"{path}: {view}[{index}].ref '{ref}' resolves to no catalog object and is not an ext: id")


def scan_for_secrets(data: Any, path: Path, failures: list[str], current_field_path: str = "") -> None:
    if isinstance(data, dict):
        for k, v in data.items():
            field_name = f"{current_field_path}.{k}" if current_field_path else k
            k_lower = str(k).lower()
            # A secretReference is the approved indirection: its value points at a
            # secret store rather than holding a literal secret. Skip the
            # secretReference key itself, but keep scanning sibling keys so a
            # plaintext secret cannot hide inside a mapping merely because that
            # mapping also declares a secretReference.
            if k_lower == "secretreference":
                continue
            if k_lower in ("description", "architecturenotes", "notes", "rationale", "rationales", "decisionrecords"):
                continue
            if isinstance(v, str) and any(sub in k_lower for sub in ("password", "token", "secret", "privatekey", "apikey", "private_key", "api_key")):
                failures.append(
                    f"{path}: Plaintext secret leaked in field '{field_name}' ('{v}'); "
                    "sensitive fields must use a secretReference mapping to avoid security leaks"
                )
            else:
                scan_for_secrets(v, path, failures, field_name)
    elif isinstance(data, list):
        for index, item in enumerate(data):
            scan_for_secrets(item, path, failures, f"{current_field_path}[{index}]")



def extract_referenced_uids(data: Any, refs: set[str]) -> None:
    if isinstance(data, str):
        if UID_PATTERN.match(data):
            refs.add(data)
    elif isinstance(data, dict):
        for v in data.values():
            extract_referenced_uids(v, refs)
    elif isinstance(data, list):
        for item in data:
            extract_referenced_uids(item, refs)



# ---------------------------------------------------------------------------
# One-time framework source migration (repository transfer)
#
# The framework repository moved from getdraft/draftsman to BeerCanLabs/draftsman.
# GitHub redirects the old URL, but an adopting drafting table should record the
# new location directly. The update workflow prefers .draft/framework.lock's
# source over its own DRAFT_FRAMEWORK_SOURCE, and it writes the lock source back
# from the URL it just fetched, so an existing drafting table keeps the old URL
# until something rewrites it. The update workflow runs this freshly vendored
# validate.py after refreshing the framework, so the rewrite lives here.
#
# The rewrite triggers only when the lock source is exactly the old URL (an
# optional trailing slash is accepted). Forks, mirrors and any other source are
# left untouched. It is idempotent: once the lock names the new URL it does
# nothing. Only .draft/framework.lock and .draft/workspace.yaml are staged for
# the update commit. The adopter's own .github/workflows/draft-framework-update.yml
# is rewritten on disk but deliberately not staged: the update workflows push
# with the default GITHUB_TOKEN, which GitHub refuses for commits that change a
# workflow file, and neither existing adopter workflow stages that file anyway.
# ---------------------------------------------------------------------------

LEGACY_FRAMEWORK_SOURCES = (
    "https://github.com/getdraft/draftsman.git",
    "https://github.com/getdraft/draftsman.git/",
)
MIGRATED_FRAMEWORK_SOURCE = "https://github.com/BeerCanLabs/draftsman.git"
_LEGACY_SOURCE_TEXT_RE = re.compile(
    r"https://github\.com/getdraft/draftsman\.git/?(?![A-Za-z0-9._/-])"
)
_FRAMEWORK_SOURCE_LINE_RE = re.compile(
    r"^(?P<indent>\s+)source:\s*(?P<quote>['\"]?)(?P<value>[^'\"\s]+)(?P=quote)\s*(?:#.*)?$"
)


def _is_legacy_framework_source(value: Any) -> bool:
    return isinstance(value, str) and value.strip() in LEGACY_FRAMEWORK_SOURCES


def _framework_source_from_yaml(path: Path) -> Any:
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(loaded, dict):
        return None
    framework = loaded.get("framework")
    if not isinstance(framework, dict):
        return None
    return framework.get("source")


def _rewrite_lock_source(path: Path) -> bool:
    """Replace the framework.source value in framework.lock, preserving formatting."""
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    in_framework = False
    changed = False
    for index, line in enumerate(lines):
        stripped = line.rstrip("\r\n")
        if stripped and not stripped[0].isspace():
            in_framework = stripped.split("#", 1)[0].strip() == "framework:"
            continue
        if not in_framework:
            continue
        match = _FRAMEWORK_SOURCE_LINE_RE.match(stripped)
        if match and match.group("value") in LEGACY_FRAMEWORK_SOURCES:
            start, end = match.span("value")
            newline = line[len(stripped):]
            lines[index] = stripped[:start] + MIGRATED_FRAMEWORK_SOURCE + stripped[end:] + newline
            changed = True
    if changed:
        path.write_text("".join(lines), encoding="utf-8")
    return changed


def _rewrite_legacy_source_text(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    new_text = _LEGACY_SOURCE_TEXT_RE.sub(MIGRATED_FRAMEWORK_SOURCE, text)
    if new_text == text:
        return False
    path.write_text(new_text, encoding="utf-8")
    return True


def _stage_for_update_commit(workspace_root: Path, paths: list[Path]) -> None:
    """Stage migrated files so the update workflow's commit (which runs git add on a
    fixed list that omits .draft/workspace.yaml) still carries them. Best effort."""
    import subprocess

    if not paths:
        return
    try:
        inside = subprocess.run(
            ["git", "-C", str(workspace_root), "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, check=False,
        )
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            return
        subprocess.run(
            ["git", "-C", str(workspace_root), "add", "--", *[str(p) for p in paths]],
            capture_output=True, text=True, check=False,
        )
    except OSError:
        return


def migrate_legacy_framework_source(workspace_root: Path) -> list[Path]:
    """Point a drafting table that still records the pre-transfer framework URL at
    BeerCanLabs/draftsman. Returns the files changed (empty when nothing applied)."""
    workspace_root = Path(workspace_root)
    lock_path = workspace_root / ".draft" / "framework.lock"
    if not lock_path.is_file():
        return []
    if not _is_legacy_framework_source(_framework_source_from_yaml(lock_path)):
        return []

    changed: list[Path] = []
    staged: list[Path] = []
    if _rewrite_lock_source(lock_path):
        changed.append(lock_path)
        staged.append(lock_path)

    workspace_config = workspace_root / ".draft" / "workspace.yaml"
    if workspace_config.is_file() and _is_legacy_framework_source(_framework_source_from_yaml(workspace_config)):
        if _rewrite_legacy_source_text(workspace_config):
            changed.append(workspace_config)
            staged.append(workspace_config)

    workflow = workspace_root / ".github" / "workflows" / "draft-framework-update.yml"
    if _rewrite_legacy_source_text(workflow):
        changed.append(workflow)

    _stage_for_update_commit(workspace_root, staged)
    return changed

def main(argv: list[str] | None = None) -> int:

    args = parse_args(argv or sys.argv[1:])
    workspace_root = args.workspace.resolve()
    try:
        migrate_legacy_framework_source(workspace_root)
    except Exception:  # noqa: BLE001
        # The one-time source migration must never break validation.
        pass

    files = discover_workspace_yaml_files(workspace_root)
    schemas = load_schemas(SCHEMA_ROOT)
    objects: dict[Path, dict[str, Any]] = {}
    failures: list[str] = []
    warnings: list[str] = []
    workspace_requirements = load_workspace_requirements(workspace_root, failures)
    business_taxonomy = load_workspace_business_taxonomy(workspace_root, failures)
    workspace_vocabulary = load_workspace_vocabulary(workspace_root, failures, warnings)
    workspace_decision_record_approval = load_workspace_decision_record_approval_policy(workspace_root, failures)
    registration_rules, registration_rule_errors = registration_policy.load_policy(workspace_root)
    failures.extend(f"{workspace_root / '.draft' / 'workspace.yaml'}: {item}" for item in registration_rule_errors)

    for path in files:
        try:
            with path.open("r", encoding="utf-8") as handle:
                docs = list(yaml.safe_load_all(handle))
            docs = [d for d in docs if d is not None]
            if not docs:
                objects[path] = {}
            elif len(docs) == 1:
                if not isinstance(docs[0], dict):
                    failures.append(f"{path}: top-level YAML document must be a mapping")
                else:
                    objects[path] = docs[0]
            else:
                for idx, doc in enumerate(docs):
                    if not isinstance(doc, dict):
                        failures.append(f"{path} (document {idx+1}): top-level YAML document must be a mapping")
                    else:
                        doc_path = Path(f"{path.as_posix()}:{idx}")
                        objects[doc_path] = doc
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{path}: failed to parse YAML ({exc})")

    structural_failures = list(failures)
    validate_object_uids(objects, workspace_root, failures)
    before_patches = len(failures)
    objects = apply_object_patches(objects, failures)
    structural_failures.extend(failures[before_patches:])

    catalog_by_id = {
        obj["uid"]: obj
        for obj in objects.values()
        if isinstance(obj, dict) and is_non_empty(obj.get("uid"))
    }
    
    from uid_utils import derive_inline_relationships
    derived = derive_inline_relationships(catalog_by_id)
    catalog_by_id.update(derived)

    requirement_groups = {
        object_id: obj for object_id, obj in catalog_by_id.items() if obj.get("type") == "requirement_group"
    }
    requirement_capability_refs = collect_requirement_capability_refs(requirement_groups)
    capability_ids = {object_id for object_id, obj in catalog_by_id.items() if obj.get("type") == "capability"}
    domain_ids = {object_id for object_id, obj in catalog_by_id.items() if obj.get("type") == "domain"}
    decision_record_ids = {object_id for object_id, obj in catalog_by_id.items() if obj.get("type") == "decision_record"}
    catalog_ids = set(catalog_by_id.keys())
    active_group_ids = workspace_requirements["active_groups"]
    require_active_group_disposition = workspace_requirements["require_active_group_disposition"]
    validate_workspace_requirements(workspace_root, active_group_ids, catalog_by_id, failures, warnings)
    validate_workspace_vocabulary_references(objects, workspace_vocabulary, failures, warnings)
    validate_duplicate_capability_domain_names(objects, workspace_root, warnings)
    validate_capability_ownership_patches(objects, catalog_by_id, capability_ids, warnings)
    exposure_role_context: dict[str, Any] = {
        "workspace_root": workspace_root,
        "workspace_config": load_workspace_config(workspace_root, []),
        "paths": {
            str(o["uid"]): p
            for p, o in sorted(objects.items())
            if isinstance(o, dict) and is_non_empty(o.get("uid"))
        },
    }

    for path, obj in objects.items():
        if obj.get("type") is None:
            continue
        scan_for_secrets(obj, path, failures)
        if obj.get("type") == "vocabulary":
            validate_vocabulary_document(obj, path, failures, warnings)
            continue
        if obj.get("type") == "vocabulary_proposal":
            validate_vocabulary_proposal(obj, path, workspace_vocabulary, failures, warnings)
            continue
        validate_against_schema(obj, path, schemas, failures, warnings)
        validate_internal_component_configuration_refs(obj, path, catalog_by_id, failures)
        validate_product_service_architecture_refs(obj, path, failures)
        if obj.get("type") == "capability":
            validate_capability(obj, path, catalog_by_id, domain_ids, requirement_capability_refs, failures, warnings)
        if obj.get("type") == "requirement_group":
            validate_requirement_group(obj, path, capability_ids, failures)
        if obj.get("type") == "technology_component":
            validate_component(
                obj,
                path,
                requirement_groups,
                catalog_by_id,
                capability_ids,
                failures,
                warnings,
                active_group_ids,
                require_active_group_disposition,
            )
        if obj.get("type") == "decision_record":
            validate_decision_record(
                obj,
                path,
                catalog_by_id,
                requirement_groups,
                workspace_decision_record_approval,
                failures,
                warnings,
            )
        if obj.get("type") == "listener":
            validate_applicable_requirements(
                obj,
                path,
                requirement_groups,
                catalog_by_id,
                capability_ids,
                failures,
                warnings,
                active_group_ids,
                require_active_group_disposition,
            )
        if obj.get("type") == "relationship":
            validate_relationship(obj, path, catalog_by_id, failures)
            validate_protocol_family(obj, path, catalog_by_id, warnings)
        if obj.get("type") == "software_deployment_pattern":
            validate_exposed_through(obj, path, catalog_by_id, failures, exposure_role_context)
        if obj.get("type") == "reference_architecture":
            validate_fills(obj, path, catalog_by_id, failures, exposure_role_context)
        if obj.get("type") == "diagram_layout":
            validate_diagram_layout(obj, path, catalog_by_id, failures, warnings)
        if obj.get("type") == "system":
            validate_system(obj, path, catalog_by_id, failures, warnings)
        if obj.get("type") == "environment_tier":
            validate_environment_tier(obj, path, failures, warnings)
        if obj.get("type") == "drafting_session":
            validate_drafting_session(
                obj,
                path,
                workspace_root,
                requirement_groups,
                catalog_by_id,
                capability_ids,
                failures,
                warnings,
                active_group_ids,
                require_active_group_disposition,
            )
        if obj.get("type") in STANDARD_TYPES:
            validate_standard(
                obj,
                path,
                requirement_groups,
                catalog_by_id,
                catalog_ids,
                capability_ids,
                failures,
                warnings,
                active_group_ids,
                require_active_group_disposition,
            )
        if obj.get("type") == "reference_architecture":
            validate_ra(
                obj,
                path,
                requirement_groups,
                catalog_by_id,
                capability_ids,
                failures,
                warnings,
                active_group_ids,
                require_active_group_disposition,
            )
            validate_service_group_refs(
                obj,
                path,
                decision_record_ids,
                catalog_by_id,
                failures,
                require_deployment_target=False,
                warnings=warnings,
            )
        if obj.get("type") == "software_deployment_pattern":
            validate_software_deployment_pattern(
                obj,
                path,
                requirement_groups,
                catalog_by_id,
                capability_ids,
                business_taxonomy,
                failures,
                warnings,
                active_group_ids,
                require_active_group_disposition,
            )
            validate_service_group_refs(obj, path, decision_record_ids, catalog_by_id, failures, warnings=warnings)
        elif obj.get("type") == "product_registration":
            validate_product_registration(obj, path, business_taxonomy, failures, warnings, registration_rules)

    if args.deployment_ready:
        sdp_uid, target_uid = args.deployment_ready
        sdp_obj = catalog_by_id.get(sdp_uid)
        target_obj = catalog_by_id.get(target_uid)

        if not sdp_obj:
            failures.append(f"Deployment readiness check failed: SoftwareDeploymentPattern UID '{sdp_uid}' not found in catalog")
        elif sdp_obj.get("type") != "software_deployment_pattern":
            failures.append(f"Deployment readiness check failed: Object '{sdp_uid}' is a '{sdp_obj.get('type')}', not a software_deployment_pattern")

        if not target_obj:
            failures.append(f"Deployment readiness check failed: DeploymentTarget UID '{target_uid}' not found in catalog")
        elif target_obj.get("type") != "deployment_target":
            failures.append(f"Deployment readiness check failed: Object '{target_uid}' is a '{target_obj.get('type')}', not a deployment_target")

        if sdp_obj and target_obj and sdp_obj.get("type") == "software_deployment_pattern" and target_obj.get("type") == "deployment_target":
            sdp_status = sdp_obj.get("catalogStatus")
            if sdp_status != "complete":
                failures.append(f"Deployment readiness check failed: SoftwareDeploymentPattern '{sdp_obj.get('name') or sdp_uid}' has catalogStatus '{sdp_status}' instead of 'complete'")
            target_status = target_obj.get("catalogStatus")
            if target_status != "complete":
                failures.append(f"Deployment readiness check failed: DeploymentTarget '{target_obj.get('name') or target_uid}' has catalogStatus '{target_status}' instead of 'complete'")

            visited = set()
            queue = [sdp_uid]
            while queue:
                current_uid = queue.pop(0)
                if current_uid in visited:
                    continue
                visited.add(current_uid)
                ref_obj = catalog_by_id.get(current_uid)
                if ref_obj:
                    refs = set()
                    extract_referenced_uids(ref_obj, refs)
                    for ref in refs:
                        if ref in catalog_by_id and ref not in visited:
                            queue.append(ref)

            for ref_uid in sorted(visited):
                if ref_uid == sdp_uid:
                    continue
                ref_obj = catalog_by_id.get(ref_uid)
                if ref_obj:
                    status = ref_obj.get("catalogStatus")
                    if status != "complete":
                        failures.append(
                            f"Deployment readiness check failed: Object '{ref_obj.get('name') or ref_uid}' "
                            f"(type: {ref_obj.get('type')}, uid: {ref_uid}) in SDP closed graph has catalogStatus "
                            f"'{status}' instead of 'complete'"
                        )
                    if ref_obj.get("type") in {"host", "runtime_service", "data_store_service", "network_service", "ai_gateway"}:
                        prov_model = ref_obj.get("provisioningModel", "reference-only")
                        if prov_model != "deployable":
                            failures.append(
                                f"Deployment readiness check failed: Shared service '{ref_obj.get('name') or ref_uid}' "
                                f"(type: {ref_obj.get('type')}, uid: {ref_uid}) in SDP closed graph is reference-only (provisioningModel: {prov_model}). "
                                f"Deployment-ready patterns must compose only deployable shared services."
                            )

            if not failures:
                print("")
                print(f"SoftwareDeploymentPattern '{sdp_obj.get('name')}' is deployment-ready for DeploymentTarget '{target_obj.get('name')}' (200 OK).")

    ratchet_violations = collect_ratchet_violations(
        objects, catalog_by_id, workspace_root, load_workspace_config(workspace_root, [])
    )
    if args.write_baseline:
        if structural_failures:
            print("Refusing to write the baseline: YAML parse or object patch failures would silently drop objects from it.")
            print("Fix these first, then rerun --write-baseline:")
            for failure in structural_failures:
                print(f"- {failure}")
            return 1
        count = write_baseline(workspace_root, ratchet_violations)
        print(f"Wrote {count} baseline entries to {BASELINE_RELATIVE_PATH.as_posix()}.")
    use_baseline = args.write_baseline or not args.no_baseline
    baseline = load_baseline(workspace_root, failures) if use_baseline else {}
    apply_ratchet(ratchet_violations, baseline, use_baseline, failures, warnings)

    failing_paths = {entry.split(":", 1)[0] for entry in failures}

    for path in files:
        if str(path) in failing_paths:
            print(f"FAIL {display_path(path)}")
        elif not args.quiet and not args.summary_only:
            print(f"PASS {display_path(path)}")

    if failures:
        if not args.summary_only:
            print("")
            print("Validation failures:")
            for failure in failures:
                print(f"- {failure}")
        if warnings and not args.quiet and not args.summary_only:
            print("")
            print("Validation warnings:")
            for warning in warnings:
                print(f"- {warning}")
        return 1

    if warnings and not args.quiet and not args.summary_only:
        print("")
        print("Validation warnings:")
        for warning in warnings:
            print(f"- {warning}")

    print("")
    print(f"Validated {len(files)} catalog files successfully.")
    return 0



if __name__ == "__main__":
    # Trigger minor version promotion detection
    sys.exit(main())

