"""Issue 499: data-only groups are not captioned 'substrate not recorded', and a
product group with no substrate or a placed object with no networkZone is warned.

Diagram checks use the generator's model. Validation checks run validate.py.
A ratcheted rule is an error until the pattern is in the baseline, then a
baseline: warning. The data-only case stays clean either way.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from framework.tools import generate_diagram
from tests.test_generate_diagram import model_of, store_containers, svg_for

REPO_ROOT = Path(__file__).resolve().parents[1]
VALIDATE = REPO_ROOT / "framework" / "tools" / "validate.py"

SDP = "01M7C499A1-SDP1"
DC = "01M7C499A2-DC01"
DSS = "01M7C499A3-DSS1"
PC = "01M7C499A4-PC01"
RT = "01M7C499A5-RT01"
SUBSTRATE = "sdp-product-substrate"
ZONE = "sdp-network-zone"


def _base(uid: str, typ: str, name: str, **extra: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schemaVersion": "1.0",
        "uid": uid,
        "type": typ,
        "name": name,
        "catalogStatus": "stub",
        "lifecycleStatus": "candidate",
    }
    doc.update(extra)
    return doc


def _store(uid: str = DSS, name: str = "Durable Store") -> dict[str, Any]:
    return _base(
        uid,
        "data_store_service",
        name,
        deliveryModel="saas",
        vendor="Example",
        productName="Example Store",
        productVersion="1",
    )


def _data(uid: str = DC, name: str = "Entries", runs_on: str | None = DSS) -> dict[str, Any]:
    doc = _base(
        uid,
        "data_component",
        name,
        repoUrl="https://example.invalid/entries",
        owner={"team": "fx"},
        targetEngine="postgresql",
        dataClassification="internal",
        containsPII=False,
    )
    if runs_on is not None:
        doc["runsOn"] = runs_on
    return doc


def _product(uid: str = PC, name: str = "Operator CLI", runs_on: str | None = None) -> dict[str, Any]:
    doc = _base(
        uid,
        "product_component",
        name,
        repoUrl="https://example.invalid/cli",
        owner={"team": "fx"},
        classification="cli",
    )
    if runs_on is not None:
        doc["runsOn"] = runs_on
    return doc


def _runtime(uid: str = RT, name: str = "Cluster") -> dict[str, Any]:
    return _base(uid, "runtime_service", name, deliveryModel="paas", vendor="Example", productName="Example Runtime", productVersion="1")


def _entry(ref: str, zone: str | None, tier: str) -> dict[str, Any]:
    entry: dict[str, Any] = {"ref": ref, "diagramTier": tier}
    if zone is not None:
        entry["networkZone"] = zone
    return entry


def _pattern(groups: list[dict[str, Any]], zones: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    doc = _base(SDP, "software_deployment_pattern", "Repro Pattern")
    doc["networkZones"] = zones if zones is not None else [{"id": "data", "name": "Data", "tier": "data"}]
    doc["serviceGroups"] = groups
    return doc


def _group(name: str, entries: list[dict[str, Any]], substrate: str | None = None, target: str = "cloud-region-1") -> dict[str, Any]:
    group: dict[str, Any] = {"name": name, "deploymentTarget": target, "deployableObjects": entries}
    if substrate is not None:
        group["substrate"] = substrate
    return group


class SubstrateZoneDiagramTests(unittest.TestCase):
    def test_data_only_group_with_resolved_stores_omits_the_substrate_caption(self) -> None:
        objects = [
            _store(),
            _data(),
            _pattern([_group("Durable stores", [_entry(DC, "data", "data")])]),
        ]
        model = model_of(objects, selector=SDP)
        group = model.containers[0]
        self.assertEqual(group.caption, "")
        self.assertFalse([w for w in model.warnings if w.startswith("substrate not recorded")])
        self.assertFalse([w for w in model.warnings if w.startswith("data store not recorded")])
        self.assertFalse([w for w in model.warnings if w.startswith("zone not recorded")])
        svg = svg_for(objects, "deployment", SDP)
        boxes = store_containers(svg)
        self.assertIn("Durable Store", boxes)
        self.assertEqual(boxes["Durable Store"][0], DSS)
        self.assertNotIn("substrate not recorded", svg)

    def test_data_only_group_missing_runs_on_keeps_the_data_store_gap_only(self) -> None:
        objects = [
            _data(runs_on=None),
            _pattern([_group("Durable stores", [_entry(DC, "data", "data")])]),
        ]
        model = model_of(objects, selector=SDP)
        self.assertEqual(model.containers[0].caption, "")
        self.assertFalse([w for w in model.warnings if "substrate not recorded" in w])
        self.assertEqual(
            [w for w in model.warnings if w.startswith("data store not recorded")],
            [f"data store not recorded: Entries ({DC}) has no runsOn data store service"],
        )
        stores = [(st.uid, st.name, st.members) for lane in model.containers[0].lanes for st in lane.stores]
        self.assertEqual(stores, [("", "data store not recorded", [DC])])

    def test_product_group_without_substrate_keeps_the_caption_and_warns(self) -> None:
        objects = [
            _product(),
            _pattern([_group("Operator clients", [_entry(PC, None, "presentation")], target="operator-workstation")]),
        ]
        model = model_of(objects, selector=SDP)
        self.assertEqual(model.containers[0].caption, "substrate not recorded")
        self.assertIn(
            "substrate not recorded: Operator clients places product components and no runtime or host is recorded",
            model.warnings,
        )
        self.assertIn(f"zone not recorded: Operator CLI ({PC}) has no networkZone", model.warnings)
        self.assertEqual([lane.name for lane in model.containers[0].lanes], ["zone not recorded"])
        page = generate_diagram.render_page(model, generate_diagram.diagram_of(model))
        self.assertIn("<h2>Warnings</h2>", page)
        self.assertIn("substrate not recorded: Operator clients", page)
        self.assertIn(f"zone not recorded: Operator CLI ({PC})", page)

    def test_product_group_with_recorded_or_derived_substrate_has_no_substrate_warning(self) -> None:
        recorded_objects = [
            _runtime(),
            _product(runs_on=RT),
            _pattern([_group("Operator clients", [_entry(PC, "data", "presentation")], substrate=RT)]),
        ]
        recorded = model_of(recorded_objects, selector=SDP)
        self.assertEqual(recorded.containers[0].caption, "Cluster")
        self.assertFalse([w for w in recorded.warnings if "substrate" in w])

        derived_objects = [
            _runtime(),
            _product(runs_on=RT),
            _pattern([_group("Operator clients", [_entry(PC, "data", "presentation")])]),
        ]
        derived = model_of(derived_objects, selector=SDP)
        self.assertEqual(derived.containers[0].caption, "Cluster derived")
        self.assertEqual(derived.containers[0].uid, RT)
        self.assertFalse([w for w in derived.warnings if w.startswith("substrate not recorded")])

    def test_repro_fragment_captions_only_the_product_group(self) -> None:
        # The issue's sanitized SDP: a data-only group with a resolved store, and a
        # product group with no substrate and no zone.
        objects = [
            _store(),
            _data(),
            _product(),
            _pattern(
                [
                    _group("Durable stores", [_entry(DC, "data", "data")]),
                    _group("Operator clients", [_entry(PC, None, "presentation")], target="operator-workstation"),
                ]
            ),
        ]
        model = model_of(objects, selector=SDP)
        by_name = {container.group: container for container in model.containers}
        self.assertEqual(by_name["Durable stores"].caption, "")
        self.assertEqual(by_name["Operator clients"].caption, "substrate not recorded")
        self.assertEqual(
            [(st.uid, st.members) for lane in by_name["Durable stores"].lanes for st in lane.stores],
            [(DSS, [DC])],
        )
        self.assertEqual([lane.name for lane in by_name["Operator clients"].lanes], ["zone not recorded"])
        substrate = [w for w in model.warnings if w.startswith("substrate not recorded")]
        self.assertEqual(
            substrate,
            ["substrate not recorded: Operator clients places product components and no runtime or host is recorded"],
        )
        self.assertIn(f"zone not recorded: Operator CLI ({PC}) has no networkZone", model.warnings)
        self.assertFalse(any(DC in w and w.startswith("zone not recorded") for w in model.warnings))
        page = generate_diagram.render_page(model, generate_diagram.diagram_of(model))
        warnings = page.split("<h2>Warnings</h2>", 1)[1].split("</section>", 1)[0]
        self.assertIn("Operator clients", warnings)
        self.assertNotIn("Durable stores", warnings)
        self.assertIn("zone not recorded", warnings)


class SubstrateZoneValidateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name)
        (self.ws / "catalog").mkdir()

    def put(self, obj: dict[str, Any]) -> None:
        path = self.ws / "catalog" / f"{obj['uid']}.yaml"
        path.write_text(yaml.safe_dump(obj, sort_keys=False), encoding="utf-8")

    def run_validate(self, *flags: str) -> tuple[int, str]:
        proc = subprocess.run(
            [sys.executable, str(VALIDATE), "--workspace", str(self.ws), *flags],
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode, proc.stdout + proc.stderr

    def rule_lines(self, out: str, rule: str) -> list[str]:
        return [
            line
            for line in out.splitlines()
            if line.startswith("- ") and not line.startswith("- baseline:") and f"[{rule}]" in line
        ]

    def baseline_lines(self, out: str, rule: str) -> list[str]:
        return [line for line in out.splitlines() if line.startswith("- baseline:") and f"[{rule}]" in line]

    def test_resolved_data_only_group_does_not_warn(self) -> None:
        self.put(_store())
        self.put(_data())
        self.put(_pattern([_group("Durable stores", [_entry(DC, "data", "data")])]))
        code, out = self.run_validate()
        self.assertEqual(0, code, out)
        self.assertNotIn(SUBSTRATE, out)
        self.assertNotIn(ZONE, out)

    def test_data_only_group_missing_runs_on_does_not_raise_the_substrate_rule(self) -> None:
        self.put(_data(runs_on=None))
        self.put(_pattern([_group("Durable stores", [_entry(DC, "data", "data")])]))
        _code, out = self.run_validate()
        self.assertEqual([], self.rule_lines(out, SUBSTRATE), out)
        self.assertNotIn("substrate", out.lower())

    def test_product_group_without_substrate_is_a_ratcheted_warning(self) -> None:
        self.put(_product())
        self.put(_pattern([_group("Operator clients", [_entry(PC, "data", "presentation")], target="operator-workstation")]))
        code, out = self.run_validate()
        self.assertEqual(1, code, out)
        lines = self.rule_lines(out, SUBSTRATE)
        self.assertEqual(1, len(lines), out)
        self.assertIn("Operator clients", lines[0])
        self.assertIn("do not agree on a RuntimeService or Host runsOn", lines[0])
        self.assertEqual([], self.rule_lines(out, ZONE), out)
        self.run_validate("--write-baseline")
        code, out = self.run_validate()
        self.assertEqual(0, code, out)
        self.assertEqual([], self.rule_lines(out, SUBSTRATE), out)
        self.assertTrue(self.baseline_lines(out, SUBSTRATE), out)
        self.assertIn("baseline:", out)

    def test_derived_and_recorded_substrate_do_not_warn(self) -> None:
        self.put(_runtime())
        self.put(_product(runs_on=RT))
        self.put(_pattern([_group("Operator clients", [_entry(PC, "data", "presentation")], substrate=RT)]))
        code, out = self.run_validate()
        self.assertEqual(0, code, out)
        self.assertNotIn(SUBSTRATE, out)

        self.put(_pattern([_group("Operator clients", [_entry(PC, "data", "presentation")])]))
        code, out = self.run_validate()
        self.assertEqual(0, code, out)
        self.assertNotIn(SUBSTRATE, out)

    def test_missing_network_zone_is_a_ratcheted_warning(self) -> None:
        self.put(_runtime())
        self.put(_product(runs_on=RT))
        self.put(_pattern([_group("Operator clients", [_entry(PC, None, "presentation")], substrate=RT)]))
        code, out = self.run_validate()
        self.assertEqual(1, code, out)
        self.assertEqual([], self.rule_lines(out, SUBSTRATE), out)
        lines = self.rule_lines(out, ZONE)
        self.assertEqual(1, len(lines), out)
        self.assertIn(PC, lines[0])
        self.assertIn("has no networkZone", lines[0])
        self.run_validate("--write-baseline")
        code, out = self.run_validate()
        self.assertEqual(0, code, out)
        self.assertTrue(self.baseline_lines(out, ZONE), out)
        self.assertEqual([], self.rule_lines(out, ZONE), out)

    def test_repro_fragment_flags_only_the_product_group(self) -> None:
        self.put(_store())
        self.put(_data())
        self.put(_product())
        self.put(
            _pattern(
                [
                    _group("Durable stores", [_entry(DC, "data", "data")]),
                    _group("Operator clients", [_entry(PC, None, "presentation")], target="operator-workstation"),
                ]
            )
        )
        code, out = self.run_validate()
        self.assertEqual(1, code, out)
        substrate = self.rule_lines(out, SUBSTRATE)
        self.assertEqual(1, len(substrate), out)
        self.assertIn("Operator clients", substrate[0])
        self.assertNotIn("Durable stores", substrate[0])
        zone = self.rule_lines(out, ZONE)
        self.assertEqual(1, len(zone), out)
        self.assertIn(PC, zone[0])
        self.assertNotIn(DC, zone[0])
        self.run_validate("--write-baseline")
        code, out = self.run_validate()
        self.assertEqual(0, code, out)
        self.assertTrue(self.baseline_lines(out, SUBSTRATE), out)
        self.assertTrue(self.baseline_lines(out, ZONE), out)


if __name__ == "__main__":
    unittest.main()
