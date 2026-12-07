#!/usr/bin/env python3
"""Write the dense synthetic diagram catalog (invented names only).

Usage: python3 make_dense.py WORKSPACE_DIR

Writes WORKSPACE_DIR/catalog/dense-pattern.yaml. Output depends only on the
constants below: no timestamps, no paths, no environment values. Run it twice
and the bytes are identical. The catalog is not committed: it is generated
YAML over the review diff limit, and the test builds a workspace from this script.

The pattern is shaped like a dense adopter SDP: 28 placed components, 3 zones,
and about 100 relationships that name listeners and protocols. One application
component exposes many listeners, and one caller uses every one of them, which
is what used to stretch the tier gap by one label row per connection.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import yaml

# Crockford base32, so every uid matches the catalog uid pattern (no I, L, O, U).
HUB_LISTENERS = 72
EXTRA_RELATIONSHIPS = 29  # 72 + 29 = 101
PRES_COUNT = 6
APP_COUNT = 14
DATA_COUNT = 8
LABELS = [
    "calls",
    "connects to",
    "redirects the browser to",
    "reads",
    "writes",
    "publishes",
    "queries",
    "notifies",
    "syncs with",
    "subscribes to",
]
PROTOCOLS = ["HTTPS", "WebSocket", "gRPC", "AMQP", "HTTP", "SQL"]
ZONES = [
    {"id": "fx-public", "name": "FX Public Edge", "tier": "frontend"},
    {"id": "fx-app", "name": "FX Application", "tier": "application"},
    {"id": "fx-data", "name": "FX Data", "tier": "data"},
]
ZONE_OF = {"presentation": "fx-public", "application": "fx-app", "data": "fx-data"}


def uid(prefix: str, index: int) -> str:
    return f"FXDN{prefix}{index:05d}-0001"


def component(index: int, name: str) -> dict[str, Any]:
    return {
        "schemaVersion": "1.0",
        "uid": uid("C", index),
        "type": "product_component",
        "name": name,
        "description": f"{name} is an invented component in the dense diagram fixture.",
        "repoUrl": f"https://fx.example/dense/{index}",
        "owner": {"team": "fx-team-dense"},
        "classification": "api-service" if index > PRES_COUNT else "web-application",
        "runtimeRequirement": "FX Dense Runtime 1",
        "catalogStatus": "incomplete",
        "lifecycleStatus": "candidate",
    }


def listener(index: int, owner: str, protocol: str, endpoint: str) -> dict[str, Any]:
    return {
        "schemaVersion": "1.0",
        "uid": uid("E", index),
        "type": "listener",
        "name": f"FX Dense Endpoint {index:03d}",
        "owner": {"kind": "product_component", "ref": owner},
        "protocol": protocol,
        "port": 8000 + index,
        "endpoint": endpoint,
        "authenticationModel": "oauth",
        "catalogStatus": "incomplete",
    }


def relationship(index: int, source: str, target: str, label: str, technology: str, listener_uid: str) -> dict[str, Any]:
    return {
        "schemaVersion": "1.0",
        "uid": uid("R", index),
        "type": "relationship",
        "name": f"FX Dense Edge {index:03d}",
        "source": source,
        "target": target,
        "label": label,
        "technology": technology,
        "targetListener": listener_uid,
        "direction": "synchronous",
        "catalogStatus": "incomplete",
    }


def build() -> list[dict[str, Any]]:
    pres = [uid("C", i) for i in range(1, PRES_COUNT + 1)]
    apps = [uid("C", PRES_COUNT + i) for i in range(1, APP_COUNT + 1)]
    data = [uid("C", PRES_COUNT + APP_COUNT + i) for i in range(1, DATA_COUNT + 1)]
    hub = apps[0]
    names = (
        [(u, f"FX Dense Web {i + 1:02d}", "presentation") for i, u in enumerate(pres)]
        + [(u, f"FX Dense API {i + 1:02d}", "application") for i, u in enumerate(apps)]
        + [(u, f"FX Dense Store {i + 1:02d}", "data") for i, u in enumerate(data)]
    )
    # names index is not the uid index; rebuild components from the uid number.
    docs: list[dict[str, Any]] = []
    tiers: dict[str, str] = {}
    for index, (comp_uid, name, tier) in enumerate(names, start=1):
        docs.append(component(index, name))
        tiers[comp_uid] = tier
    listeners: list[dict[str, Any]] = []
    rels: list[dict[str, Any]] = []
    # The hub owns one listener per call from the first web component.
    for k in range(HUB_LISTENERS):
        protocol = PROTOCOLS[k % len(PROTOCOLS)]
        label = LABELS[k % len(LABELS)]
        listeners.append(listener(k + 1, hub, protocol, f"/v1/op/{k}"))
        rels.append(relationship(k + 1, pres[0], hub, label, protocol, uid("E", k + 1)))
    # The remaining relationships spread across the other components, one listener each.
    next_listener = HUB_LISTENERS + 1
    next_rel = HUB_LISTENERS + 1
    for n in range(EXTRA_RELATIONSHIPS):
        source = apps[n % len(apps)]
        target = data[n % len(data)] if n % 2 == 0 else apps[(n + 3) % len(apps)]
        if source == target:
            target = data[n % len(data)]
        protocol = "SQL" if tiers[target] == "data" else PROTOCOLS[n % 3]
        label = "reads" if protocol == "SQL" else LABELS[n % len(LABELS)]
        listeners.append(listener(next_listener, target, protocol, f"/v1/extra/{n}"))
        rels.append(relationship(next_rel, source, target, label, protocol, uid("E", next_listener)))
        next_listener += 1
        next_rel += 1
    runtime = {
        "schemaVersion": "1.0",
        "uid": uid("T", 1),
        "type": "runtime_service",
        "name": "FX Dense Runtime",
        "productName": "FX Dense Runtime",
        "deliveryModel": "paas",
        "vendor": "FX Dense",
        "productName": "FX Dense Runtime",
        "productVersion": "1",
        "owner": {"team": "fx-team-dense"},
        "catalogStatus": "incomplete",
        "lifecycleStatus": "candidate",
    }
    deployable = [
        {"ref": comp_uid, "diagramTier": tiers[comp_uid], "networkZone": ZONE_OF[tiers[comp_uid]]}
        for comp_uid, _name, _tier in names
    ]
    sdp = {
        "schemaVersion": "1.0",
        "uid": uid("P", 1),
        "type": "software_deployment_pattern",
        "name": "FX Dense Pattern",
        "description": "Generated by make_dense.py. Invented names; do not edit by hand.",
        "owner": {"team": "fx-team-dense"},
        "catalogStatus": "incomplete",
        "lifecycleStatus": "candidate",
        "networkZones": ZONES,
        "serviceGroups": [
            {
                "name": "FX Dense Primary",
                "deploymentTarget": "fx-cloud-east",
                "substrate": uid("T", 1),
                "deployableObjects": deployable,
            }
        ],
    }
    return [sdp, runtime, *docs, *listeners, *rels]


def main(argv: list[str]) -> int:
    root = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parent
    out = root / "catalog"
    out.mkdir(parents=True, exist_ok=True)
    text = "# Generated by tests/fixtures/dense_diagram_workspace/make_dense.py. Do not edit by hand.\n"
    text += yaml.safe_dump_all(build(), sort_keys=False, allow_unicode=True, width=100)
    path = out / "dense-pattern.yaml"
    path.write_text(text, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
