from __future__ import annotations

import contextlib
import hashlib
import inspect
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.dom.minidom
from pathlib import Path

import yaml

from framework.tools import generate_diagram
from generate_c4 import load_catalog
from uid_utils import derive_inline_relationships
from tests import diagram_harness as harness

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = REPO_ROOT / "examples"
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "diagram_workspace"
# Edge crossings allowed in the large logical figure (AC14). Set from the first committed golden; lower only on purpose.
# Raised from 869 to 873 by S12 (D35): the old router hid crossings in 96 collinear overlaps between 73 distinct pairs
# of co-visible edges drawn on top of each other (collinear runs count as no crossing); D35 forbids that, so those
# edges now cross on separate tracks.
LARGE_MAX_CROSSINGS = 873


def edge_polylines(svg: str) -> list:
    """(from uid, to uid, [(x, y), ...]) for every routed edge; self-loop curves are skipped. An edge through an edge
    device chain (AC8: later paths carry data-via, the device box they leave) counts as one polyline per piece:
    source to the first device, device to device, the last device to the target."""
    found = []
    for match in re.finditer(
        r'<g class="edge" data-from="([^"]*)" data-to="([^"]*)"><title>[^<]*</title>((?:<path class="ln[^"]*"(?: data-via="[^"]*")? d="M[-\d. L]+"[^>]*/>)+)',
        svg,
    ):
        ends = [match.group(1).replace("&amp;", "&")]
        paths = []
        for via, d in re.findall(r'<path class="ln[^"]*"(?: data-via="([^"]*)")? d="(M[-\d. L]+)"', match.group(3)):
            if via:
                ends.append(via)
            numbers = [float(n) for n in re.findall(r"-?\d+(?:\.\d+)?", d)]
            paths.append(list(zip(numbers[0::2], numbers[1::2])))
        ends.append(match.group(2).replace("&amp;", "&"))
        found.extend((ends[k], ends[k + 1], pts) for k, pts in enumerate(paths))
    return found


def edge_pieces(svg: str) -> dict:
    """(from uid, to uid) of each drawn edge -> its pieces [(piece from, piece to, points), ...]; one piece unless the
    edge passes an edge device chain (AC8). The first edge of a pair wins."""
    found: dict = {}
    pieces = edge_polylines(svg)
    for source, target in re.findall(r'<g class="edge" data-from="([^"]*)" data-to="([^"]*)"><title>[^<]*</title><path class="ln', svg):
        source, target = xml_unescape(source), xml_unescape(target)
        if source == target:  # a self-loop curve has no polyline
            continue
        run = [pieces.pop(0)]
        while run[-1][1] != target:
            run.append(pieces.pop(0))
        found.setdefault((source, target), run)
    return found


def count_crossings(svg: str) -> int:
    """Proper crossings between segments of edges that do not share a node."""
    segments = []
    for source, target, pts in edge_polylines(svg):
        for (ax, ay), (bx, by) in zip(pts, pts[1:]):
            segments.append(({source, target}, (ax, ay, bx, by)))

    def side(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> float:
        return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)

    total = 0
    for i, (ends_a, (ax, ay, bx, by)) in enumerate(segments):
        for ends_b, (cx, cy, dx, dy) in segments[i + 1 :]:
            if ends_a & ends_b:
                continue
            d1, d2 = side(ax, ay, bx, by, cx, cy), side(ax, ay, bx, by, dx, dy)
            d3, d4 = side(cx, cy, dx, dy, ax, ay), side(cx, cy, dx, dy, bx, by)
            if d1 * d2 < 0 and d3 * d4 < 0:
                total += 1
    return total


def edges_hitting_foreign_boxes(svg: str) -> list:
    """Edges with a segment that passes through the interior of a box that is not one of its endpoints."""
    rects = node_rects(svg)
    hits = []
    for source, target, pts in edge_polylines(svg):
        for (ax, ay), (bx, by) in zip(pts, pts[1:]):
            lo_x, hi_x, lo_y, hi_y = min(ax, bx), max(ax, bx), min(ay, by), max(ay, by)
            for uid, (x, y, w, h) in rects.items():
                if uid in (source, target):
                    continue
                if lo_x < x + w and x < hi_x and lo_y < y + h and y < hi_y or (
                    lo_x == hi_x and x < lo_x < x + w and lo_y < y + h and y < hi_y
                ) or (lo_y == hi_y and y < lo_y < y + h and lo_x < x + w and x < hi_x):
                    hits.append((source, target, uid))
    return hits


def endpoint_rects(svg: str) -> dict:
    """uid -> (x, y, w, h) of every box, and of every drawn container (its first rectangle) in a deployment SVG."""
    rects = dict(node_rects(svg))
    for m in re.finditer(r'<g class="group[^"]*" data-id="([^"]*)"[^>]*>.*?<rect class="grp" x="(\d+)" y="(\d+)" width="(\d+)" height="(\d+)"', svg, re.S):
        rects.setdefault(xml_unescape(m.group(1)), tuple(int(m.group(k)) for k in range(2, 6)))
    return rects


def _line_of(a: tuple, b: tuple):
    """(axis, coordinate, lo, hi) of an axis-parallel segment of positive length, else None."""
    if a[0] == b[0] and a[1] != b[1]:
        return ("v", a[0], min(a[1], b[1]), max(a[1], b[1]))
    if a[1] == b[1] and a[0] != b[0]:
        return ("h", a[1], min(a[0], b[0]), max(a[0], b[0]))
    return None


def _common_prefix(p: list, q: list) -> list:
    """The polyline two routes share from their first point until they part (D36: the shared run of a bundle)."""
    if not p or not q or p[0] != q[0]:
        return []
    out, cur, i, j = [p[0]], p[0], 0, 0
    while i + 1 < len(p) and j + 1 < len(q):
        lp, lq = abs(p[i + 1][0] - cur[0]) + abs(p[i + 1][1] - cur[1]), abs(q[j + 1][0] - cur[0]) + abs(q[j + 1][1] - cur[1])
        if lp == 0:
            i += 1
            continue
        if lq == 0:
            j += 1
            continue
        dp = ((p[i + 1][0] - cur[0]) / lp, (p[i + 1][1] - cur[1]) / lp)
        dq = ((q[j + 1][0] - cur[0]) / lq, (q[j + 1][1] - cur[1]) / lq)
        if dp != dq:
            break
        step = min(lp, lq)
        cur = (cur[0] + dp[0] * step, cur[1] + dp[1] * step)
        out.append(cur)
        i += lp == step
        j += lq == step
    return out


def _covered(line: tuple, path: list) -> bool:
    """Whether the overlap ``line`` lies on the polyline ``path``."""
    axis, coord, lo, hi = line
    spans = sorted(
        (seg[2], seg[3]) for seg in (_line_of(a, b) for a, b in zip(path, path[1:])) if seg and seg[0] == axis and seg[1] == coord
    )
    reach = None
    for a, b in spans:
        if reach is None or a > reach[1]:
            reach = [a, b]
        else:
            reach[1] = max(reach[1], b)
        if reach[0] <= lo and hi <= reach[1]:
            return True
    return False


def covisible_track_clashes(svg: str) -> list:
    """D35: pairs of co-visible edges (sharing an endpoint uid) with collinear runs that overlap, outside the part
    of their routes a fan bundle shares (D36: the common start of two edges of one source, the common end of two
    edges of one target). Horizontal runs that share a y over an overlapping x span, and vertical runs that share an
    x over an overlapping y span, both count."""
    edges = edge_polylines(svg)
    clashes = []
    for n, (s1, t1, p1) in enumerate(edges):
        for s2, t2, p2 in edges[n + 1 :]:
            if not {s1, t1} & {s2, t2}:
                continue
            prefix = _common_prefix(p1, p2) if s1 == s2 else []
            suffix = _common_prefix(p1[::-1], p2[::-1]) if t1 == t2 else []
            for a, b in zip(p1, p1[1:]):
                one = _line_of(a, b)
                for c, d in zip(p2, p2[1:]):
                    two = _line_of(c, d)
                    if not one or not two or one[:2] != two[:2]:
                        continue
                    lo, hi = max(one[2], two[2]), min(one[3], two[3])
                    if hi <= lo:
                        continue
                    shared = (one[0], one[1], lo, hi)
                    if not (_covered(shared, prefix) or _covered(shared, suffix)):
                        clashes.append((s1, t1, s2, t2, shared))
    return clashes


def covisible_stub_crossings(svg: str, free_x: list) -> list:
    """D35, D36: a horizontal run of one edge that crosses a vertical of a co-visible edge (sharing an endpoint uid),
    where the vertical is not inside one of the free x ranges ``free_x`` (gutters and channels, which runs cross by
    design): a box's stub or the drop of an edge into the next row."""
    edges = edge_polylines(svg)
    out = []
    for n1, (s1, t1, p1) in enumerate(edges):
        for (ax, ay), (bx, by) in zip(p1, p1[1:]):
            if ay != by:
                continue
            x0, x1 = min(ax, bx), max(ax, bx)
            for n2, (s2, t2, p2) in enumerate(edges):
                if n2 == n1 or not {s1, t1} & {s2, t2}:
                    continue
                for (cx, cy), (dx, dy) in zip(p2, p2[1:]):
                    if cx == dx and not any(lo < cx < hi for lo, hi in free_x) and x0 < cx < x1 and min(cy, dy) < ay < max(cy, dy):
                        out.append((s1, t1, s2, t2, (cx, ay)))
    return out


def logical_free_x(catalog: dict, uid: str) -> list:
    """The gutters of a logical figure, as x ranges."""
    layout = generate_diagram.layout_logical(generate_diagram.build_diagram_model(catalog, catalog[uid], False))
    return [(left, left + width) for left, width in layout.spaces]


def side_violations(svg: str) -> list:
    """D36: edges whose first point is not on the bottom side of the source, whose last point is not on the top side
    of the target, or whose first or last segment does not run downward."""
    rects = endpoint_rects(svg)
    bad = []
    for source, target, pts in edge_polylines(svg):
        sx, sy, sw, sh = rects[source]
        tx, ty, tw, _th = rects[target]
        (x0, y0), (x1, y1) = pts[0], pts[-1]
        if not (abs(y0 - (sy + sh)) < 0.11 and sx <= x0 <= sx + sw and pts[1][1] > y0):
            bad.append((source, target, "start", pts[0]))
        if not (abs(y1 - ty) < 0.11 and tx <= x1 <= tx + tw and pts[-2][1] < y1):
            bad.append((source, target, "end", pts[-1]))
    return bad


def logical_svg(catalog: dict, uid: str, placed_only: bool = False) -> str:
    model = generate_diagram.build_diagram_model(catalog, catalog[uid], placed_only)
    return generate_diagram.render_logical_svg(model)


def deployment_svg(catalog: dict, uid: str, placed_only: bool = False) -> str:
    model = generate_diagram.build_diagram_model(catalog, catalog[uid], placed_only)
    return generate_diagram.render_deployment_svg(model)


def xml_escape(text: str) -> str:
    return generate_diagram.xml_text(text)


def xml_unescape(text: str) -> str:
    import html

    return html.unescape(text)


def node_rects(svg: str) -> dict:
    """uid -> (x, y, w, h) of each node box in a logical SVG."""
    found = {}
    for match in re.finditer(r'<g class="node[^"]*" data-id="([^"]*)">.*?<rect class="box" x="(\d+)" y="(\d+)" width="(\d+)" height="(\d+)"', svg):
        found[match.group(1).replace("&amp;", "&")] = tuple(int(match.group(i)) for i in range(2, 6))
    return found


def write_workspace(root: Path, objects: list[dict]) -> Path:
    catalog = root / "catalog"
    catalog.mkdir(parents=True)
    for index, obj in enumerate(objects):
        (catalog / f"obj-{index}.yaml").write_text(yaml.safe_dump(obj), encoding="utf-8")
    return root


def component(uid: str, name: str, **extra: object) -> dict:
    return {
        "schemaVersion": "1.0",
        "uid": uid,
        "type": "product_component",
        "name": name,
        "description": f"{name} description",
        "owner": {"team": "team-a"},
        **extra,
    }


def pattern(refs_by_group: dict[str, list[str]]) -> dict:
    return {
        "schemaVersion": "1.0",
        "uid": "SDP-1",
        "type": "software_deployment_pattern",
        "name": "Demo Pattern",
        "description": "demo",
        "owner": {"team": "team-a"},
        "serviceGroups": [
            {"name": name, "deploymentTarget": "azure", "deployableObjects": [{"ref": r} for r in refs]}
            for name, refs in refs_by_group.items()
        ],
    }


def relationship(uid: str, source: str, target: str, label: str) -> dict:
    return {"schemaVersion": "1.0", "uid": uid, "type": "relationship", "name": uid, "source": source, "target": target, "label": label}


def svg_of(page: str) -> str:
    match = re.search(r"<svg.*?</svg>", page, re.S)
    assert match, "page has no svg"
    return match.group(0)


def figure_of(page: str, fig_id: str) -> str:
    """The inline SVG of one figure of the page, by its element id (D19)."""
    match = re.search(r'<svg id="' + fig_id + r'".*?</svg>', page, re.S)
    assert match, f"page has no figure {fig_id}"
    return match.group(0)


def logical_of(page: str) -> str:
    return figure_of(page, "fig-logical")


def node_count(svg: str) -> int:
    return len(re.findall(r'<g class="node[ "]', svg))


def svg_for(objects: list, view: str = "logical", uid: str = "SDP-1") -> str:
    with tempfile.TemporaryDirectory() as tmp:
        catalog = load_catalog(write_workspace(Path(tmp), objects))
        return logical_svg(catalog, uid) if view == "logical" else deployment_svg(catalog, uid)


def data_ids(svg: str) -> set:
    """Every data-id attribute of an element in the SVG, parsed as XML."""
    doc = xml.dom.minidom.parseString(svg)
    return {el.getAttribute("data-id") for el in doc.getElementsByTagName("g") if el.getAttribute("data-id")}


def class_of(svg: str, uid: str) -> str:
    """The class attribute of the node or group element whose data-id is uid."""
    match = re.search(r'<g class="((?:node|group)[^"]*)"[^>]*data-id="' + re.escape(uid) + '"', svg)
    assert match, f"no element with data-id {uid}"
    return match.group(1)


def edge_classes(svg: str) -> dict:
    """(from, to) -> class attribute of the edge path, for edges whose pair is unique in the figure."""
    return {
        (s, t): cls
        for s, t, cls in re.findall(r'<g class="edge" data-from="([^"]*)" data-to="([^"]*)"><title>[^<]*</title><path class="([^"]*)"', svg)
    }


def edge_paths(svg: str) -> dict:
    """(from, to) -> the path's attribute text after d, which holds the arrowhead markers."""
    return {
        (s, t): attrs
        for s, t, attrs in re.findall(
            r'<g class="edge" data-from="([^"]*)" data-to="([^"]*)"><title>[^<]*</title><path class="[^"]*" d="[^"]*"([^>]*)/>', svg
        )
    }


ALLOWED_ONE_HOP = [
    "product_component",
    "data_component",
    "data_store_service",
    "runtime_service",
    "network_service",
    "ai_gateway",
    "host",
]
FIXTURE_SDP = "FXSDP00001-0001"


def named_pattern(uid: str, name: str, refs: list[str]) -> dict:
    """A pattern with one service group holding refs, under the given uid and name."""
    sdp = pattern({"G": refs})
    sdp["uid"] = uid
    sdp["name"] = name
    return sdp


def run_cli(argv: list[str]) -> tuple:
    """Run the CLI in process: (exit code, stdout, stderr). Usage errors (SystemExit) become their code."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = generate_diagram.main(argv)
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def plain(uid: str, obj_type: str, name: str, **extra: object) -> dict:
    return {"schemaVersion": "1.0", "uid": uid, "type": obj_type, "name": name, **extra}


def model_of(objects: list, placed_only: bool = False, selector=None) -> generate_diagram.Model:
    with tempfile.TemporaryDirectory() as tmp:
        _, model = generate_diagram.build(write_workspace(Path(tmp), objects), selector, placed_only=placed_only)
    return model


def fixture_model(placed_only: bool = False) -> generate_diagram.Model:
    catalog = load_catalog(FIXTURE)
    return generate_diagram.Model(catalog, catalog[FIXTURE_SDP], placed_only)


class GenerateDiagramTests(unittest.TestCase):
    def test_example_workspace_renders_valid_self_contained_page(self) -> None:
        page, model = generate_diagram.build(EXAMPLES, "OpenStack IaaS Platform")
        xml.dom.minidom.parseString(svg_of(page))
        self.assertIn("OpenStack IaaS Platform Architecture", page)
        # D43: every placed object here is infrastructure, so the logical view has nothing to draw and the
        # deployment view carries every edge.
        self.assertIn("nothing to draw", page)
        self.assertEqual(figure_of(page, "fig-deployment").count('<g class="edge"'), len(model.edges))
        catalog = load_catalog(EXAMPLES)
        deployment = deployment_svg(catalog, model.sdp["uid"])
        xml.dom.minidom.parseString(deployment)
        self.assertGreater(deployment.count('<g class="edge"'), 0)
        self.assertGreater(len(model.relationships), 0)
        self.assertNotRegex(page, r'(?:src|href)="https?://')

    def test_output_is_deterministic(self) -> None:
        first, _ = generate_diagram.build(EXAMPLES, "OpenStack IaaS Platform")
        second, _ = generate_diagram.build(EXAMPLES, "OpenStack IaaS Platform")
        self.assertEqual(first, second)

    def test_component_without_relationship_gets_no_arrow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = write_workspace(
                Path(tmp),
                [component("A-1", "Alpha"), component("B-1", "Beta"), pattern({"Group": ["A-1", "B-1"]})],
            )
            page, model = generate_diagram.build(workspace, None)
        self.assertEqual(model.relationships, [])
        self.assertEqual(page.count('class="edge"'), 0)
        self.assertEqual(node_count(logical_of(page)), 2)
        self.assertIn("No relationship objects connect these objects.", page)

    def test_relationship_draws_exactly_one_arrow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = write_workspace(
                Path(tmp),
                [
                    component("A-1", "Alpha"),
                    component("B-1", "Beta"),
                    pattern({"Group": ["A-1", "B-1"]}),
                    relationship("R-1", "A-1", "B-1", "calls"),
                ],
            )
            page, _ = generate_diagram.build(workspace, "Demo Pattern")
        self.assertEqual(logical_of(page).count('<g class="edge"'), 1)
        self.assertIn('data-from="A-1" data-to="B-1"', page)

    def test_unplaced_component_is_drawn_only_when_it_has_a_relationship(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = write_workspace(
                Path(tmp),
                [
                    component("A-1", "Alpha"),
                    component("U-1", "Linked Unplaced"),
                    component("U-2", "Lonely Unplaced"),
                    pattern({"Group": ["A-1"]}),
                    relationship("R-1", "A-1", "U-1", "calls"),
                ],
            )
            page, model = generate_diagram.build(workspace, None)
        svg = svg_of(page)
        self.assertIn("Linked Unplaced", svg)
        self.assertNotIn("Lonely Unplaced", svg)
        self.assertIn("not placed in any pattern", svg)  # D5 caption of the outside lane
        # One-hop scope (D2): an object with no relationship to a placed object is out of scope.
        self.assertNotIn("Lonely Unplaced", page)
        self.assertIn("Linked Unplaced", page)
        self.assertEqual(model.unplaced_drawn, ["U-1"])

    def _lane_model(self, extra: list, placed_only: bool = False) -> tuple:
        objects = [component("A-1", "Alpha"), pattern({"Group": ["A-1"]})] + extra
        with tempfile.TemporaryDirectory() as tmp:
            return generate_diagram.build(write_workspace(Path(tmp), objects), None, placed_only=placed_only)

    def test_edge_between_two_unplaced_objects_is_not_drawn_or_tabled(self) -> None:
        # AC24 / D41: U-1 is a dependency of A-1; U-2 is too; the U-1 to U-2 relationship is nobody's business here.
        page, model = self._lane_model(
            [
                component("U-1", "Dep One"),
                component("U-2", "Dep Two"),
                relationship("R-1", "A-1", "U-1", "uses"),
                relationship("R-2", "A-1", "U-2", "uses too"),
                relationship("R-3", "U-1", "U-2", "talks to"),
            ]
        )
        self.assertEqual(sorted((e.source, e.target) for e in model.edges), [("A-1", "U-1"), ("A-1", "U-2")])
        self.assertEqual(sorted(r["uid"] for r in model.relationship_rows), ["R-1", "R-2"])
        self.assertNotIn("talks to", page)
        self.assertIn("Dep One", page)
        self.assertIn("Dep Two", page)
        self.assertNotIn('data-from="U-1" data-to="U-2"', page)

    def test_consumer_is_not_drawn_listed_or_tabled(self) -> None:
        # AC25 / D42: C-1 only sources a relationship into a placed object.
        page, model = self._lane_model([component("C-1", "Caller Only"), component("U-1", "Dep One"), relationship("R-1", "C-1", "A-1", "calls"), relationship("R-2", "A-1", "U-1", "uses")])
        self.assertNotIn("Caller Only", page)
        self.assertNotIn("C-1", model.scope)
        self.assertEqual(model.unplaced_drawn, ["U-1"])
        self.assertEqual([r["uid"] for r in model.relationship_rows], ["R-2"])
        self.assertEqual([(e.source, e.target) for e in model.edges], [("A-1", "U-1")])
        self.assertIn("Dep One", page)

    def test_dependency_and_consumer_is_drawn_with_only_its_dependency_edge(self) -> None:
        page, model = self._lane_model([component("U-1", "Both Ways"), relationship("R-1", "A-1", "U-1", "uses"), relationship("R-2", "U-1", "A-1", "calls back")])
        self.assertEqual([(e.source, e.target, e.label) for e in model.edges], [("A-1", "U-1", "uses")])
        self.assertEqual([r["uid"] for r in model.relationship_rows], ["R-1"])
        self.assertIn("Both Ways", page)
        self.assertNotIn("calls back", page)

    def test_derived_dependency_enters_scope_and_derived_consumer_does_not(self) -> None:
        deps = {"runtimeSpec": {"dependencies": [{"ref": "U-1", "purpose": "reads"}]}}
        consumer = {"runtimeSpec": {"dependencies": [{"ref": "A-1", "purpose": "calls"}]}}
        page, model = self._lane_model([component("U-1", "Derived Dep"), component("C-1", "Derived Caller", **consumer)])
        self.assertNotIn("Derived Caller", page)
        self.assertEqual(model.edges, [])
        objects = [component("A-2", "Alpha Two", **deps), component("U-1", "Derived Dep"), pattern({"Group": ["A-2"]})]
        with tempfile.TemporaryDirectory() as tmp:
            page, model = generate_diagram.build(write_workspace(Path(tmp), objects), None)
        self.assertIn("Derived Dep", page)
        self.assertEqual([(e.source, e.target, e.origin) for e in model.edges], [("A-2", "U-1", "inline dependency")])

    def test_lane_caption_is_external_interactions(self) -> None:
        page, model = self._lane_model([component("U-1", "Dep One"), relationship("R-1", "A-1", "U-1", "uses")])
        self.assertEqual(page.count(">External interactions</text>"), 2)
        self.assertNotIn("Outside this pattern", page)

    def test_placed_only_has_no_lane_and_renders_identically_twice(self) -> None:
        extra = [component("U-1", "Dep One"), component("C-1", "Caller Only"), relationship("R-1", "A-1", "U-1", "uses"), relationship("R-2", "C-1", "A-1", "calls")]
        page, model = self._lane_model(extra, placed_only=True)
        self.assertNotIn("External interactions", page)
        self.assertNotIn("Dep One", page)
        self.assertEqual(self._lane_model(extra)[0], self._lane_model(extra)[0])

    def test_placed_only_excludes_unplaced_components(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = write_workspace(
                Path(tmp),
                [
                    component("A-1", "Alpha"),
                    component("U-1", "Linked Unplaced"),
                    pattern({"Group": ["A-1"]}),
                    relationship("R-1", "U-1", "A-1", "calls"),
                ],
            )
            page, model = generate_diagram.build(workspace, None, placed_only=True)
        self.assertEqual(model.relationships, [])
        self.assertNotIn("Linked Unplaced", page)
        self.assertEqual(model.undrawn_relationship_count, 1)

    def test_unknown_reference_is_a_warning_not_a_node(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = write_workspace(Path(tmp), [component("A-1", "Alpha"), pattern({"Group": ["A-1", "MISSING-1"]})])
            _, model = generate_diagram.build(workspace, None)
        # The placed component also gets a derived tier warning (D4); only the unknown uid is checked here.
        unknown = [w for w in model.warnings if "unknown uid" in w]
        self.assertEqual(len(unknown), 1)
        self.assertIn("MISSING-1", unknown[0])

    def test_text_is_escaped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = write_workspace(
                Path(tmp),
                [component("A-1", "<script>alert(1)</script>"), pattern({"Group": ["A-1"]})],
            )
            page, _ = generate_diagram.build(workspace, None)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)

    def test_multiple_patterns_require_a_selector(self) -> None:
        second = pattern({"Group": []})
        second["uid"], second["name"] = "SDP-2", "Other Pattern"
        with tempfile.TemporaryDirectory() as tmp:
            workspace = write_workspace(Path(tmp), [component("A-1", "Alpha"), pattern({"Group": ["A-1"]}), second])
            with self.assertRaises(SystemExit):
                generate_diagram.build(workspace, None)
            _, model = generate_diagram.build(workspace, "other pattern")
        self.assertEqual(model.sdp["uid"], "SDP-2")

    def test_cli_writes_output_and_list_prints_patterns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "diagram.html"
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = generate_diagram.main(["--workspace", str(EXAMPLES), "--sdp", "OpenStack IaaS Platform", "--output", str(out)])
            self.assertEqual(code, 0)
            self.assertTrue(out.read_text(encoding="utf-8").startswith("<!doctype html>"))
            listing = io.StringIO()
            with contextlib.redirect_stdout(listing):
                generate_diagram.main(["--workspace", str(EXAMPLES), "--list"])
            self.assertIn("OpenStack IaaS Platform", listing.getvalue())


    def _build(self, objects, **kw):
        with tempfile.TemporaryDirectory() as tmp:
            return generate_diagram.build(write_workspace(Path(tmp), objects), None, **kw)

    def test_self_relationship_is_drawn_as_a_visible_loop(self) -> None:
        page, model = self._build(
            [component("A-1", "Alpha"), pattern({"G": ["A-1"]}), relationship("R-1", "A-1", "A-1", "retries")]
        )
        svg = svg_of(page)
        xml.dom.minidom.parseString(svg)
        self.assertEqual(logical_of(page).count('<g class="edge"'), 1)
        self.assertIn("M", re.search(r'<path class="ln" d="([^"]+)"', svg).group(1))
        self.assertIn("retries", svg)
        self.assertNotIn("nan", svg.lower())

    def test_uid_in_two_groups_warns_and_draws_once(self) -> None:
        page, model = self._build([component("A-1", "Alpha"), pattern({"G1": ["A-1"], "G2": ["A-1"]})])
        self.assertEqual(node_count(logical_of(page)), 1)
        self.assertTrue(any("G1" in w and "G2" in w for w in model.warnings))

    def test_malformed_service_group_entries_warn(self) -> None:
        sdp = pattern({"G": ["A-1"]})
        sdp["serviceGroups"].append("not a mapping")
        sdp["serviceGroups"][0]["deployableObjects"].append({"name": "no ref"})
        _, model = self._build([component("A-1", "Alpha"), sdp])
        joined = " ".join(model.warnings)
        self.assertIn("not a mapping", joined)
        self.assertIn("without a ref", joined)

    def test_empty_target_and_missing_label_are_said_plainly(self) -> None:
        sdp = pattern({"G": ["A-1", "B-1"]})
        sdp["serviceGroups"][0]["deploymentTarget"] = ""
        page, _ = self._build(
            [component("A-1", "Alpha"), component("B-1", "Beta"), sdp, relationship("R-1", "A-1", "B-1", "")]
        )
        self.assertIn("deployment target not recorded", page)
        self.assertIn("no label recorded", page)

    def test_lifecycle_filter_offers_every_schema_value(self) -> None:
        page, _ = self._build([component("A-1", "Alpha"), pattern({"G": ["A-1"]})])
        for value in ("candidate", "preferred", "existing-only", "retired", "deprecated"):
            self.assertIn(f'<option value="{value}">{value}</option>', page)

    def test_facts_render_bools_lists_and_flag_unrenderable_values(self) -> None:
        sdp = pattern({"G": ["A-1"]})
        sdp["architectureNotes"] = {"multiRegion": False, "regions": ["east", "west"], "nested": [{"a": 1}]}
        page, _ = self._build([component("A-1", "Alpha"), sdp])
        self.assertIn("false", page)
        self.assertIn("east; west", page)
        self.assertIn("not shown on this page", page)

    def test_empty_pattern_renders(self) -> None:
        page, model = self._build([pattern({})])
        self.assertEqual(node_count(page), 0)
        self.assertEqual(len(model.scope), 0)

    def test_attribute_and_label_escaping(self) -> None:
        page, _ = self._build(
            [
                component("A-1", 'Al"><script>x</script>'),
                component("B-1", "Beta"),
                pattern({"G": ["A-1", "B-1"]}),
                relationship("R-1", "A-1", "B-1", '<img src=x onerror=y>'),
            ]
        )
        self.assertNotIn("<script>x", page)
        self.assertNotIn("<img src=x", page)

    def test_placed_only_with_team_scope_drops_unplaced(self) -> None:
        page, model = self._build(
            [
                component("A-1", "Alpha"),
                component("B-1", "Beta"),
                pattern({"G": ["A-1"]}),
                relationship("R-1", "A-1", "B-1", "calls"),
            ],
            placed_only=True,
        )
        self.assertEqual(node_count(logical_of(page)), 1)
        self.assertEqual(model.edges, [])
        self.assertEqual(model.undrawn_relationship_count, 1)

    def test_cli_errors_and_output_handling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(generate_diagram.main(["--workspace", str(Path(tmp) / "nope")]), 2)
            self.assertIn("catalog/", err.getvalue())
            workspace = write_workspace(Path(tmp) / "ws", [component("A-1", "Alpha"), pattern({"G": ["A-1"]})])
            out = Path(tmp) / "deep" / "dir" / "d.html"
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                self.assertEqual(generate_diagram.main(["--workspace", str(workspace), "--output", str(out)]), 0)
                self.assertEqual(generate_diagram.main(["--workspace", str(workspace), "--output", str(out)]), 0)
            self.assertTrue(out.is_file())
            self.assertIn("replaced the existing file", buffer.getvalue())
            blocker = Path(tmp) / "file"
            blocker.write_text("x")
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                code = generate_diagram.main(["--workspace", str(workspace), "--output", str(blocker / "d.html")])
            self.assertEqual(code, 1)
            self.assertIn("cannot write", err.getvalue())


    def test_empty_group_and_empty_pattern_are_stated(self) -> None:
        sdp = pattern({"Full": ["A-1"], "Empty": []})
        page, _ = self._build([component("A-1", "Alpha"), sdp])
        self.assertIn("recorded with no objects to draw: Empty (azure)", page)
        page, _ = self._build([pattern({})])
        self.assertIn("nothing to draw", page)
        logical_section = page.split('<section class="sec" id="logical">')[1].split('<section class="sec" id="deployment">')[0]
        self.assertNotIn("<svg", logical_section)

    def test_non_string_notes_key_does_not_crash(self) -> None:
        sdp = pattern({"G": ["A-1"]})
        sdp["architectureNotes"] = {1: "one"}
        page, _ = self._build([component("A-1", "Alpha"), sdp])
        self.assertIn("one", page)

    def test_ambiguous_selector_errors_and_uid_wins(self) -> None:
        a, b = pattern({"G": []}), pattern({"G": []})
        b["uid"], b["name"] = "SDP-2", "Demo Pattern"
        with tempfile.TemporaryDirectory() as tmp:
            ws = write_workspace(Path(tmp), [a, b])
            with self.assertRaises(SystemExit):
                generate_diagram.build(ws, "Demo Pattern")
            _, model = generate_diagram.build(ws, "SDP-2")
            self.assertEqual(model.sdp["uid"], "SDP-2")

REGISTRY_SDP = "FXSDP00002-0001"
LARGE_SDP = "FXSDP00003-0001"
INFRA_FIXTURE_UIDS = ("FXNET00002-0001", "FXDST00002-0001", "FXDST00003-0001", "FXHST00002-0001")


def store_containers(svg: str) -> dict:
    """data-group caption -> (data-id or "", (x, y, w, h)) of each data store container (D45)."""
    found = {}
    for m in re.finditer(
        r'<g class="group store[^"]*"(?: data-id="([^"]*)")? data-group="([^"]*)"><title>[^<]*</title>'
        r'<rect class="grp" x="(\d+)" y="(\d+)" width="(\d+)" height="(\d+)"',
        svg,
    ):
        found[m.group(2)] = (m.group(1) or "", tuple(int(m.group(i)) for i in range(3, 7)))
    return found


class InfrastructurePlacementTests(unittest.TestCase):
    """S17: infrastructure in the deployment view only (D43), no borrowed flows (D44), data components in their store (D45)."""

    def registry(self) -> tuple:
        catalog = load_catalog(FIXTURE)
        return catalog, generate_diagram.Model(catalog, catalog[REGISTRY_SDP], False)

    def test_logical_view_has_no_placed_infrastructure(self) -> None:  # AC26
        catalog, model = self.registry()
        logical, deployment = logical_svg(catalog, REGISTRY_SDP), deployment_svg(catalog, REGISTRY_SDP)
        ids = {n.uid for n in model.nodes_for_view("logical")}
        for uid in INFRA_FIXTURE_UIDS:
            self.assertNotIn(uid, ids)
            self.assertNotIn(f'data-id="{uid}"', logical)
        self.assertIn("FXNET00002-0001", node_rects(deployment))  # a placed network service is a deployment box
        self.assertIn("FXHST00002-0001", node_rects(deployment))  # and so is a placed host
        for uid in ("FXDST00002-0001", "FXDST00003-0001"):  # placed data store services are containers there
            self.assertIn(f'data-id="{uid}"', deployment)
        self.assertEqual(edges_hitting_foreign_boxes(logical), [])
        # No edge of the logical view touches the infrastructure; the deployment view draws it.
        self.assertNotIn("FXNET00002-0001", " ".join(f"{s} {t}" for s, t, _p in edge_polylines(logical)))
        self.assertIn("FXNET00002-0001", " ".join(f"{s} {t}" for s, t, _p in edge_polylines(deployment)))

    def test_all_five_infrastructure_types_leave_the_logical_view(self) -> None:  # AC26
        objects = [
            plain("N-1", "network_service", "Edge"),
            plain("R-1", "runtime_service", "Runner"),
            plain("H-1", "host", "Box"),
            plain("G-1", "ai_gateway", "Llm"),
            plain("S-1", "data_store_service", "Store"),
            component("C-1", "App"),
            plain("D-1", "data_component", "Rows", runsOn="S-1"),
            pattern({"G": ["N-1", "R-1", "H-1", "G-1", "S-1", "C-1", "D-1"]}),
            relationship("E-1", "C-1", "N-1", "uses"),
            relationship("E-2", "C-1", "D-1", "reads"),
        ]
        model = model_of(objects)
        self.assertEqual({n.uid for n in model.nodes_for_view("logical")}, {"C-1", "D-1"})
        deployment = {n.uid for n in model.nodes_for_view("deployment")}
        self.assertEqual(deployment, {"N-1", "R-1", "H-1", "G-1", "C-1", "D-1"})  # S-1 is D-1's container
        self.assertEqual(len(model.relationship_rows), 2)  # the edge to the network service keeps its table row
        logical = svg_for(objects)
        self.assertNotIn("N-1", data_ids(logical))
        self.assertEqual(len(edge_polylines(logical)), 1)
        self.assertEqual(len(edge_polylines(svg_for(objects, "deployment"))), 2)

    def test_unplaced_infrastructure_dependency_stays_in_the_lane(self) -> None:  # AC26
        catalog, model = self.registry()
        nodes = {n.uid: n for n in model.nodes_for_view("logical")}
        self.assertTrue(nodes["FXRTC00004-0001"].outside)
        self.assertIn("FXRTC00004-0001", node_rects(logical_svg(catalog, REGISTRY_SDP)))
        self.assertIn("FXRTC00004-0001", node_rects(deployment_svg(catalog, REGISTRY_SDP)))

    def test_infrastructure_relationships_to_other_patterns_are_not_borrowed(self) -> None:  # AC27
        catalog, model = self.registry()
        labels = {(row["from"], row["to"]) for row in model.relationship_rows}
        self.assertIn(("FX Ledger Gateway", "FX Shared Ledger"), labels)
        self.assertNotIn("FX Web Shop", {to for _from, to in labels})
        self.assertNotIn("FXEDG00014-0001", {e.uid for e in model.edges})
        self.assertNotIn("FXPRD00001-0001", model.scope)  # the elsewhere-placed target does not enter scope
        for svg in (logical_svg(catalog, REGISTRY_SDP), deployment_svg(catalog, REGISTRY_SDP)):
            self.assertNotIn("FXPRD00001-0001", data_ids(svg))
        self.assertNotIn("routes shop requests", generate_diagram.render_page(model, generate_diagram.diagram_of(model)))

    def test_infrastructure_sourced_relationships_drop_only_targets_other_patterns_place(self) -> None:  # AC27, R5
        other = pattern({"Shop": ["X-1"]})
        other.update({"uid": "SDP-2", "name": "Shop Pattern"})
        objects = [
            plain("N-1", "network_service", "Edge"),
            component("C-1", "Placed"),
            component("X-1", "Elsewhere"),
            component("U-1", "Never Placed"),
            pattern({"G": ["N-1", "C-1"]}),
            other,
            relationship("E-1", "N-1", "C-1", "routes here"),
            relationship("E-2", "N-1", "X-1", "routes away"),
            relationship("E-3", "N-1", "U-1", "to nobody's pattern"),
            {"schemaVersion": "1.0", "uid": "E-4", "type": "relationship", "name": "E-4", "source": "N-1", "externalTarget": "Partner", "label": "out"},
            relationship("E-5", "C-1", "U-1", "calls"),
        ]
        model = model_of(objects, selector="SDP-1")
        self.assertEqual([e.uid for e in model.edges], ["E-1", "E-3", "E-4", "E-5"])  # only E-2, to another pattern's object, is dropped
        self.assertEqual({r["uid"] for r in model.relationship_rows}, {"E-1", "E-3", "E-4", "E-5"})
        self.assertEqual(model.scope, {"N-1", "C-1", "U-1"})
        self.assertNotIn("X-1", model.scope)
        # A lane node that only infrastructure reaches would have no edge in the logical view, so it is left out there.
        logical = {n.uid for n in model.nodes_for_view("logical")}
        self.assertIn("U-1", logical)  # also a dependency of a component
        self.assertFalse(any(n.external for n in model.nodes_for_view("logical")))
        self.assertTrue(any(n.external for n in model.nodes_for_view("deployment")))

    def test_openstack_example_keeps_infrastructure_external_dependencies(self) -> None:  # R5
        _page, model = generate_diagram.build(EXAMPLES, "OpenStack IaaS Platform")
        externals = [n for n in model.nodes_for_view("deployment") if n.external]
        self.assertGreater(len(externals), 0)
        self.assertTrue(any(e.target == externals[0].uid for e in model.edges))

    def test_data_components_sit_in_their_data_store_container(self) -> None:  # AC28
        catalog, model = self.registry()
        svg = deployment_svg(catalog, REGISTRY_SDP)
        xml.dom.minidom.parseString(svg)
        boxes = store_containers(svg)
        self.assertEqual(sorted(boxes), ["FX Audit Store", "FX Ledger Store", "data store not recorded"])
        self.assertEqual(boxes["FX Ledger Store"][0], "FXDST00002-0001")
        self.assertEqual(boxes["data store not recorded"][0], "")
        rects = node_rects(svg)

        def inside(uid: str, caption: str) -> bool:
            bx, by, bw, bh = boxes[caption][1]
            x, y, w, h = rects[uid]
            return bx <= x and by <= y and x + w <= bx + bw and y + h <= by + bh

        self.assertTrue(inside("FXDCP00002-0001", "FX Ledger Store"))  # two data components share one container
        self.assertTrue(inside("FXDCP00003-0001", "FX Ledger Store"))
        self.assertTrue(inside("FXDCP00004-0001", "FX Audit Store"))  # a third has its own
        self.assertTrue(inside("FXDCP00005-0001", "data store not recorded"))  # no runsOn
        self.assertFalse(inside("FXDCP00004-0001", "FX Ledger Store"))
        self.assertNotRegex(svg, r'<g class="node[^"]*" data-id="FXDST0000[23]-0001"')  # the stores have no boxes
        warnings = [w for w in model.warnings if w.startswith("data store not recorded")]
        self.assertEqual(warnings, ["data store not recorded: FX Ledger Scratch (FXDCP00005-0001) has no runsOn data store service"])
        lane = re.search(r'<g class="zlane" data-zone="fx-data">.*?<g class="group store"', svg, re.S)
        self.assertIsNotNone(lane, "the container is drawn inside its data components' zone lane")

    def test_store_with_no_data_components_stays_a_box(self) -> None:  # AC28
        catalog = load_catalog(FIXTURE)
        svg = deployment_svg(catalog, FIXTURE_SDP)
        self.assertIn("FXDST00001-0001", node_rects(svg))
        self.assertIn("data store not recorded", store_containers(svg))  # FX Session Cache has no runsOn
        self.assertNotIn("FXDST00001-0001", {u for u, _r in store_containers(svg).values()})

    def test_store_container_is_per_group(self) -> None:  # AC28
        objects = [
            plain("S-1", "data_store_service", "Shared Store"),
            plain("D-1", "data_component", "One", runsOn="S-1"),
            plain("D-2", "data_component", "Two", runsOn="S-1"),
            plain("D-3", "data_component", "Three"),
            plain("S-2", "data_store_service", "Other Store"),
            plain("D-4", "data_component", "Four", runsOn="S-2"),  # keeps S-1 from being derived as group A's substrate
            pattern({"A": ["S-1", "D-1", "D-4"], "B": ["D-2", "D-3"]}),
        ]
        model = model_of(objects)
        stores = [[(st.uid, st.members) for lane in c.lanes for st in lane.stores] for c in model.containers]
        self.assertEqual(stores, [[("S-1", ["D-1"]), ("S-2", ["D-4"])], [("S-1", ["D-2"]), ("", ["D-3"])]])
        self.assertEqual(len([w for w in model.warnings if w.startswith("data store not recorded")]), 1)
        svg = svg_for(objects, "deployment")
        xml.dom.minidom.parseString(svg)
        self.assertEqual(svg.count('data-group="Shared Store"'), 2)  # one container per group, not one per store

    def test_edges_attach_to_the_data_component_box_and_the_store_border(self) -> None:
        catalog, _model = self.registry()
        svg = deployment_svg(catalog, REGISTRY_SDP)
        rects = node_rects(svg)
        boxes = store_containers(svg)
        seen = 0
        for source, target, pts in edge_polylines(svg):
            if source != "FXPRD00010-0001":
                continue
            if target.startswith("FXDCP"):
                x, y, w, _h = rects[target]
                ex, ey = pts[-1]
                self.assertEqual(ey, y, target)  # the last point lies on the top side of the box
                self.assertTrue(x <= ex <= x + w, target)
                seen += 1
            elif target == "FXDST00002-0001":
                x, y, w, h = boxes["FX Ledger Store"][1]
                ex, ey = pts[-1]
                on_border = (ey in (y, y + h) and x <= ex <= x + w) or (ex in (x, x + w) and y <= ey <= y + h)
                self.assertTrue(on_border, pts[-1])
                self.assertNotIn(target, rects)
                seen += 1
        self.assertEqual(seen, 5)

    def test_store_containers_are_deterministic_and_on_the_grid(self) -> None:
        catalog = load_catalog(FIXTURE)
        first = deployment_svg(catalog, REGISTRY_SDP)
        self.assertEqual(first, deployment_svg(load_catalog(FIXTURE), REGISTRY_SDP))
        self.assertEqual(side_violations(first), [])  # D36 holds for edges into store containers and their data components
        self.assertEqual(covisible_track_clashes(first), [])
        self.assertEqual(first, deployment_svg(dict(reversed(list(catalog.items()))), REGISTRY_SDP))
        for _uid, (x, y, _w, _h) in node_rects(first).items():
            self.assertEqual((x % generate_diagram.GRID, y % generate_diagram.GRID), (0, 0))
        for _uid, (_x, (x, y, _w, _h)) in store_containers(first).items():
            self.assertEqual((x % generate_diagram.GRID, y % generate_diagram.GRID), (0, 0))
        self.assertEqual(logical_svg(catalog, REGISTRY_SDP), logical_svg(load_catalog(FIXTURE), REGISTRY_SDP))

    def test_layout_writer_lists_data_components_and_store_containers(self) -> None:
        catalog = load_catalog(FIXTURE)
        model = generate_diagram.Model(catalog, catalog[REGISTRY_SDP], False)
        order = generate_diagram.drawn_order(model)["deployment"]
        drawn = [uid for container in order for uid in container]
        for uid in ("FXDCP00002-0001", "FXDCP00005-0001", "FXDST00002-0001", "FXDST00003-0001", "FXNET00002-0001"):
            self.assertIn(uid, drawn)
        self.assertEqual(len(drawn), len(set(drawn)))


class InfrastructureReviewFixTests(unittest.TestCase):
    """S17 review round 1: R1 to R9."""

    @staticmethod
    def stores_of(model) -> list:
        return [(c.group, lane.zone, [(st.uid, st.name, st.members) for st in lane.stores]) for c in model.containers for lane in c.lanes]

    def test_store_that_is_another_groups_substrate_is_still_a_container_here(self) -> None:  # R1
        objects = [
            plain("S-1", "data_store_service", "Ledger Store"),
            plain("D-1", "data_component", "Entries", runsOn="S-1"),
            plain("D-2", "data_component", "Marts", runsOn="S-1"),
            pattern({"A": ["S-1", "D-1"], "B": ["D-2"]}),
        ]
        objects[-1]["serviceGroups"][0]["substrate"] = "S-1"
        model = model_of(objects)
        by_group: dict = {}
        for group, _zone, stores in self.stores_of(model):
            by_group.setdefault(group, []).extend((uid, members) for uid, _name, members in stores)
        self.assertEqual(by_group.get("A", []), [])  # D-1 runs on its own group's substrate: a plain box (D7)
        self.assertEqual(by_group["B"], [("S-1", ["D-2"])])  # D-2 gets a container

    def test_layout_written_from_the_drawn_order_renders_identically(self) -> None:  # R2
        objects = [
            plain("S-1", "data_store_service", "Alpha Store"),
            plain("S-2", "data_store_service", "Beta Store"),
            plain("D-1", "data_component", "One", runsOn="S-1"),
            plain("D-2", "data_component", "Loose"),
            plain("D-3", "data_component", "Three", runsOn="S-2"),
            pattern({"G": ["D-1", "D-2", "D-3"]}),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            catalog = load_catalog(write_workspace(Path(tmp), objects))
        model = generate_diagram.Model(catalog, catalog["SDP-1"], False)
        before = generate_diagram.render_deployment_svg(generate_diagram.diagram_of(model))
        self.assertEqual([st[0] for _g, _z, sts in self.stores_of(model) for st in sts], ["S-1", "S-2", ""])  # 'not recorded' last
        order = generate_diagram.drawn_order(model)["deployment"]
        entries = generate_diagram._layout_entries(order, {})
        catalog["LAY-1"] = {"uid": "LAY-1", "type": "diagram_layout", "name": "L", "pattern": "SDP-1", "deployment": entries}
        again = generate_diagram.Model(catalog, catalog["SDP-1"], False)
        self.assertEqual(generate_diagram.render_deployment_svg(generate_diagram.diagram_of(again)), before)
        second = generate_diagram._layout_entries(generate_diagram.drawn_order(again)["deployment"], dict(again.layout_positions["deployment"]))
        self.assertEqual(second, entries)  # a second write changes nothing

    def test_store_listed_beside_its_data_components_is_not_a_derived_substrate(self) -> None:  # R3
        objects = [
            plain("S-1", "data_store_service", "Ledger Store"),
            plain("D-1", "data_component", "Entries", runsOn="S-1"),
            plain("D-2", "data_component", "Balances", runsOn="S-1"),
            component("C-1", "App"),
            pattern({"App": ["C-1"], "Data": ["S-1", "D-1", "D-2"]}),
        ]
        model = model_of(objects)
        data = next(c for c in model.containers if c.group == "Data")
        self.assertEqual((data.uid, data.derived, data.caption), ("", False, ""))
        self.assertEqual(self.stores_of(model)[1][2], [("S-1", "Ledger Store", ["D-1", "D-2"])])
        self.assertEqual(
            [w for w in model.warnings if "substrate" in w and "derived" not in w and "tier" not in w],
            ["substrate not recorded: App places product components and no runtime or host is recorded"],
        )
        self.assertFalse(any("data_store_service" in w for w in model.warnings))
        # A product component without runsOn must not pull the whole group into a store container.
        mixed = [*objects[:-1], component("C-2", "Loose"), pattern({"Data": ["S-1", "D-1", "C-2"]})]
        again = model_of(mixed)
        group = next(c for c in again.containers if c.group == "Data")
        self.assertEqual(group.uid, "")
        self.assertEqual([m for lane in group.lanes for m in lane.members], ["C-2"])

    def test_data_component_on_its_store_is_not_a_conflict_with_the_runtime_substrate(self) -> None:  # R4
        objects = [
            plain("RT-1", "runtime_service", "Cluster"),
            plain("S-1", "data_store_service", "Ledger Store"),
            component("C-1", "App", runsOn="RT-1"),
            plain("D-1", "data_component", "Entries", runsOn="S-1"),
            pattern({"App": ["C-1", "D-1"]}),
        ]
        objects[-1]["serviceGroups"][0]["substrate"] = "RT-1"
        model = model_of(objects)
        self.assertEqual(model.conflicts, [])
        self.assertFalse([w for w in model.warnings if w.startswith("conflict")])
        self.assertEqual(self.stores_of(model)[0][2], [("S-1", "Ledger Store", ["D-1"])])

    def test_nothing_to_draw_text_says_only_what_is_true(self) -> None:  # R6
        infra = model_of([plain("N-1", "network_service", "Edge"), pattern({"G": ["N-1"]})])
        page = generate_diagram.render_page(infra, generate_diagram.diagram_of(infra))
        self.assertIn("its infrastructure is in the deployment diagram", page)
        self.assertNotIn("records no dependency", page)
        empty = model_of([pattern({})])
        page = generate_diagram.render_page(empty, generate_diagram.diagram_of(empty))
        self.assertIn("No object is placed in a service group, so there is nothing to draw", page)
        self.assertNotIn("its infrastructure is in the deployment diagram", page)

    def test_objects_drawn_counts_either_view(self) -> None:  # R7
        model = model_of([plain("N-1", "network_service", "Edge"), plain("H-1", "host", "Box"), pattern({"G": ["N-1", "H-1"]})])
        page = generate_diagram.render_page(model, generate_diagram.diagram_of(model))
        self.assertIn("<b>2</b> objects drawn", page)

    def test_data_component_in_another_zone_than_its_store_container_is_warned(self) -> None:  # R8
        objects = [
            plain("S-1", "data_store_service", "Shared Store"),
            plain("D-1", "data_component", "One", runsOn="S-1"),
            plain("D-2", "data_component", "Two", runsOn="S-1"),
            pattern({"G": ["D-1", "D-2"]}),
        ]
        sdp = objects[-1]
        sdp["networkZones"] = [{"id": "z1", "name": "Zone One", "tier": "data"}, {"id": "z2", "name": "Zone Two", "tier": "data"}]
        sdp["serviceGroups"][0]["deployableObjects"][0]["networkZone"] = "z1"
        sdp["serviceGroups"][0]["deployableObjects"][1]["networkZone"] = "z2"
        model = model_of(objects)
        self.assertIn("data component Two zone z2 drawn in lane Zone One", model.warnings)
        self.assertEqual([w for w in model.warnings if w.startswith("data component")], ["data component Two zone z2 drawn in lane Zone One"])

    def test_data_component_on_a_runtime_or_host_is_captioned_with_the_type(self) -> None:  # R9
        objects = [
            plain("RT-1", "runtime_service", "Cluster"),
            plain("D-1", "data_component", "On Runtime", runsOn="RT-1"),
            plain("RT-2", "runtime_service", "Other Cluster"),
            component("C-1", "App", runsOn="RT-2"),  # two runsOn targets: no derived substrate
            pattern({"G": ["C-1", "D-1"], "Infra": ["RT-1", "RT-2"]}),
        ]
        model = model_of(objects)
        self.assertEqual(self.stores_of(model)[0][2], [("RT-1", "Cluster (runtime_service)", ["D-1"])])
        self.assertIn("data store Cluster (RT-1) has type runtime_service; expected data_store_service", model.warnings)
        self.assertFalse([w for w in model.warnings if w.startswith("data store not recorded")])


class InfrastructureReviewRoundTwoTests(unittest.TestCase):
    """S17 review round 2: R1 to R3."""

    def test_unresolved_runs_on_is_a_not_recorded_container_not_a_substrate(self) -> None:  # R1
        alone = model_of([
            plain("D-1", "data_component", "Entries", runsOn="FXDST-MISSING"),
            component("C-1", "App"),
            pattern({"App": ["C-1"], "Data": ["D-1"]}),
        ])
        data = next(c for c in alone.containers if c.group == "Data")
        self.assertEqual(data.caption, "")
        self.assertFalse([w for w in alone.warnings if w.startswith("substrate not recorded") and "Data" in w])
        self.assertEqual([(st.uid, st.name, st.members) for lane in data.lanes for st in lane.stores], [("", "data store not recorded", ["D-1"])])
        self.assertFalse([w for w in alone.warnings if "unknown substrate" in w])
        self.assertEqual(len([w for w in alone.warnings if w.startswith("data store not recorded")]), 1)
        objects = [
            plain("RT-1", "runtime_service", "Cluster"),
            component("C-1", "App", runsOn="RT-1"),
            plain("D-1", "data_component", "Entries", runsOn="FXDST-MISSING"),
            pattern({"App": ["C-1", "D-1"]}),
        ]
        objects[-1]["serviceGroups"][0]["substrate"] = "RT-1"
        recorded = model_of(objects)
        self.assertEqual(recorded.conflicts, [])
        self.assertFalse([w for w in recorded.warnings if w.startswith("conflict")])
        objects[-1]["serviceGroups"][0].pop("substrate")
        derived = model_of(objects)  # the component's runsOn does not stop RT-1 being derived
        self.assertEqual(derived.containers[0].uid, "RT-1")

    def test_group_whose_objects_are_all_store_containers_elsewhere_is_not_drawn(self) -> None:  # R2
        objects = [
            plain("RT-1", "runtime_service", "Cluster"),
            plain("H-1", "host", "Metal"),
            plain("D-3", "data_component", "On Runtime", runsOn="RT-1"),
            plain("D-4", "data_component", "On Host", runsOn="H-1"),
            component("C-1", "App"),
            pattern({"G": ["C-1", "D-3", "D-4"], "Infra": ["RT-1", "H-1"]}),
        ]
        model = model_of(objects)
        infra = next(c for c in model.containers if c.group == "Infra")
        self.assertFalse(infra.drawn)
        svg = svg_for(objects, "deployment")
        self.assertNotIn('data-group="Infra"', svg)
        notes = " ".join(re.findall(r'<text class="cap"[^>]*>([^<]*)</text>', svg))
        self.assertIn("recorded with no objects to draw: Infra (azure)", notes)

    def test_undeclared_zone_on_a_later_store_member_is_warned(self) -> None:  # R3
        objects = [
            plain("S-1", "data_store_service", "Store"),
            plain("D-1", "data_component", "One", runsOn="S-1"),
            plain("D-2", "data_component", "Two", runsOn="S-1"),
            pattern({"G": ["D-1", "D-2"]}),
        ]
        objects[-1]["networkZones"] = [{"id": "z1", "name": "Zone One", "tier": "data"}]
        objects[-1]["serviceGroups"][0]["deployableObjects"][1]["networkZone"] = "zz-undeclared"
        model = model_of(objects)
        self.assertIn("undeclared network zone: zz-undeclared in G", model.warnings)
        objects[-1]["serviceGroups"][0]["deployableObjects"][0]["networkZone"] = "z1"
        model = model_of(objects)
        self.assertIn("undeclared network zone: zz-undeclared in G", model.warnings)
        self.assertIn("data component Two zone zz-undeclared drawn in lane Zone One", model.warnings)


if __name__ == "__main__":
    unittest.main()


class LaterStoryTests(unittest.TestCase):
    """Tests written ahead of the stories that implement them (D30). Each story removes its own markers."""

    def test_build_from_catalog_signature(self) -> None:
        params = list(inspect.signature(generate_diagram.build_from_catalog).parameters)
        self.assertEqual(params, ["catalog", "selector", "placed_only"])

    def test_build_from_catalog_returns_page_and_model(self) -> None:
        catalog = load_catalog(FIXTURE)
        page, model = generate_diagram.build_from_catalog(catalog, "FXSDP00001-0001", False)
        self.assertIsInstance(page, str)
        self.assertIsInstance(model, generate_diagram.Model)

    def test_one_hop_scope(self) -> None:
        # The fixture has no consumer, so add one: an unplaced object that only sources into a placed object.
        catalog = load_catalog(FIXTURE)
        first_placed = next(iter(fixture_model().placement))
        catalog["FXCON00001-0001"] = component("FXCON00001-0001", "Consumer Only")
        catalog["FXREL09999-0001"] = relationship("FXREL09999-0001", "FXCON00001-0001", first_placed, "calls")
        model = generate_diagram.Model(catalog, catalog[FIXTURE_SDP], False)
        nodes = model.nodes_for_view("logical")
        ids = {node.uid for node in nodes}
        self.assertNotIn("FXCON00001-0001", ids)
        placed = set(model.placement)
        infra = {u for u in placed if catalog[u]["type"] in generate_diagram.INFRA_TYPES}  # D43: deployment view only
        self.assertTrue(infra)
        self.assertTrue((placed - infra) <= ids)
        self.assertFalse(infra & ids)
        # One hop: unplaced objects a placed object sources a relationship to (D42) are nodes.
        self.assertIn("FXPRD00005-0001", ids)
        self.assertIn("FXPRD00010-0001", ids)
        # Two hops: reached only through the outside object FXPRD00010-0001, so not nodes.
        self.assertNotIn("FXDST00002-0001", ids)
        self.assertNotIn("FXHST00002-0001", ids)
        # Exact set: placed objects, allow-listed direct endpoints, and external nodes for placed sources.
        expected = set(placed) - infra
        for rel in catalog.values():
            if rel.get("type") != "relationship" or generate_diagram.is_runs_on(rel):
                continue
            source, target = rel.get("source") or "", rel.get("target") or ""
            if source in infra:  # D44: a placed infrastructure object's relationships never extend scope
                continue
            if source in placed and target:
                if catalog.get(target, {}).get("type") in ALLOWED_ONE_HOP:
                    expected.add(target)
            elif source in placed and rel.get("externalTarget"):
                expected.add("ext:" + hashlib.sha256(" ".join(str(rel["externalTarget"]).split()).encode("utf-8")).hexdigest()[:12])
            # D42: a source outside the placed set (a consumer) never enters scope.
        self.assertEqual(ids, expected - infra)
        self.assertTrue(all(e.source in placed for e in model.edges))
        for node in nodes:
            if node.outside and not node.external:
                self.assertTrue(
                    any(
                        e.source in placed and e.target == node.uid
                        for e in model.edges
                    ),
                    node.uid,
                )

    def test_one_hop_type_allow_list(self) -> None:
        objects = [plain("P-1", "product_component", "Placed")]
        for index, obj_type in enumerate(ALLOWED_ONE_HOP):
            objects.append(plain(f"T-{index}", obj_type, f"Allowed {index}"))
            objects.append(relationship(f"R-{index}", "P-1", f"T-{index}", "uses"))
        objects.append(plain("X-1", "api_contract", "Not Allowed"))
        objects.append(relationship("R-x", "P-1", "X-1", "documents"))
        objects.append(pattern({"G": ["P-1"]}))
        model = model_of(objects)
        ids = {node.uid for node in model.nodes_for_view("logical")}
        for index in range(len(ALLOWED_ONE_HOP)):
            self.assertIn(f"T-{index}", ids)
        self.assertNotIn("X-1", ids)
        self.assertNotIn("R-x", {edge.uid for edge in model.edges})
        self.assertEqual(len(model.edges), len(ALLOWED_ONE_HOP))

    def test_runs_on_does_not_extend_scope(self) -> None:
        model = fixture_model()
        ids = {node.uid for node in model.nodes_for_view("logical")}
        # FXHST00001-0001 hosts a placed data store only through a derived runs on relationship.
        self.assertNotIn("FXHST00001-0001", ids)
        runs_on = [obj for obj in load_catalog(FIXTURE).values() if generate_diagram.is_runs_on(obj)]
        self.assertTrue(runs_on)
        edge_uids = {edge.uid for edge in model.edges}
        row_uids = {row["uid"] for row in model.relationship_rows}
        for rel in runs_on:
            self.assertNotIn(rel["uid"], edge_uids)
            self.assertNotIn(rel["uid"], row_uids)
        inline = model_of(
            [plain("A-1", "product_component", "Alpha", runsOn="H-1"), plain("H-1", "host", "Host"), pattern({"G": ["A-1"]})]
        )
        self.assertEqual({node.uid for node in inline.nodes_for_view("logical")}, {"A-1"})
        self.assertEqual(inline.edges, [])

    def test_placed_only_restriction(self) -> None:
        model = fixture_model(placed_only=True)
        placed = set(model.placement)
        nodes = model.nodes_for_view("logical")
        self.assertTrue(all(node.placed for node in nodes))
        self.assertFalse(any(node.external for node in nodes))
        self.assertTrue(all(e.source in placed and e.target in placed for e in model.edges))
        self.assertGreater(len(model.edges), 0)

    def test_undrawn_relationship_count(self) -> None:
        catalog = load_catalog(FIXTURE)
        placed = set(fixture_model().placement)
        expected = 0
        for obj in catalog.values():
            if obj.get("type") != "relationship" or generate_diagram.is_runs_on(obj):
                continue
            source, target = obj.get("source") or "", obj.get("target") or ""
            if (source in placed or target in placed) and not (source in placed and target in placed):
                expected += 1
        placed_only = fixture_model(placed_only=True)
        self.assertEqual(placed_only.undrawn_relationship_count, expected)
        # FXEDG00008 (external), FXEDG00009 and FXEDG00010 leave the placed set; FXEDG00014 comes in from the
        # registry pattern's gateway.
        self.assertEqual(expected, 4)
        self.assertEqual(fixture_model().undrawn_relationship_count, 1)  # FXEDG00014: a consumer, not drawn (D42)

    def test_outside_lane_classification(self) -> None:
        model = fixture_model()
        nodes = {node.uid: node for node in model.nodes_for_view("logical")}
        self.assertFalse(nodes["FXPRD00001-0001"].outside)
        self.assertTrue(nodes["FXPRD00010-0001"].outside)
        self.assertEqual(nodes["FXPRD00010-0001"].caption, "FX Registry Pattern")
        self.assertEqual(nodes["FXPRD00005-0001"].caption, "not placed in any pattern")
        self.assertEqual([n.caption for n in nodes.values() if n.external], ["external"])
        objects = [
            plain("P-1", "product_component", "Placed"),
            plain("S-1", "product_component", "Shared"),
            relationship("R-1", "P-1", "S-1", "uses"),
            pattern({"G": ["P-1"]}),
        ]
        for uid, name in (("SDP-2", "Second Pattern"), ("SDP-3", "Third Pattern")):
            other = pattern({"G": ["S-1"]})
            other["uid"], other["name"] = uid, name
            objects.append(other)
        multi = model_of(objects, selector="Demo Pattern")
        shared = {node.uid: node for node in multi.nodes_for_view("logical")}["S-1"]
        self.assertEqual(shared.caption, "placed in 2 other patterns")
        # Two distinct other patterns that share a display name still count as two.
        same_name = [
            plain("P-1", "product_component", "Placed"),
            plain("S-1", "product_component", "Shared"),
            relationship("R-1", "P-1", "S-1", "uses"),
            pattern({"G": ["P-1"]}),
        ]
        for uid in ("SDP-2", "SDP-3"):
            other = pattern({"G": ["S-1"]})
            other["uid"], other["name"] = uid, "Same Name"
            same_name.append(other)
        twins = {n.uid: n for n in model_of(same_name, selector="Demo Pattern").nodes_for_view("logical")}
        self.assertEqual(twins["S-1"].caption, "placed in 2 other patterns")

    def test_derived_tier_warning(self) -> None:
        model = fixture_model()
        tier_warnings = [w for w in model.warnings if w.startswith("derived tier:")]
        self.assertEqual(tier_warnings, ["derived tier: FX Order Worker (FXPRD00003-0001) -> application"])
        nodes = {node.uid: node for node in model.nodes_for_view("logical")}
        self.assertTrue(nodes["FXPRD00003-0001"].derived)
        self.assertEqual(nodes["FXPRD00003-0001"].band, "application")
        self.assertEqual([n.uid for n in nodes.values() if n.derived], ["FXPRD00003-0001"])
        # FXPRD00005-0001 is an unplaced endpoint without a tier: no warning.
        self.assertFalse(any("FXPRD00005-0001" in w for w in model.warnings))

    def test_external_nodes(self) -> None:
        model = fixture_model()
        expected = "ext:" + hashlib.sha256("FX Payment Provider".encode("utf-8")).hexdigest()[:12]
        external = [node for node in model.nodes_for_view("logical") if node.external]
        self.assertEqual([node.uid for node in external], [expected])
        self.assertEqual(external[0].caption, "external")
        self.assertTrue(external[0].outside)
        self.assertTrue(any(e.source == "FXPRD00002-0001" and e.target == expected for e in model.edges))
        # Surrounding and repeated whitespace is trimmed and collapsed before hashing (D3).
        objects = [
            plain("A-1", "product_component", "Alpha"),
            plain("R-1", "relationship", "R-1", source="A-1", externalTarget="  Payments   API  ", label="calls"),
            plain("R-2", "relationship", "R-2", source="A-1", externalTarget="Payments API", label="calls"),
            pattern({"G": ["A-1"]}),
        ]
        ext = [node for node in model_of(objects).nodes_for_view("logical") if node.external]
        self.assertEqual(len(ext), 1)
        self.assertRegex(ext[0].uid, r"^ext:[0-9a-f]{12}$")
        self.assertEqual(ext[0].uid, "ext:" + hashlib.sha256(b"Payments API").hexdigest()[:12])
        self.assertEqual(ext[0].caption, "external")
        self.assertEqual(model_of(objects, placed_only=True).undrawn_relationship_count, 2)

    def test_duplicate_placement(self) -> None:
        model = fixture_model()
        duplicates = [w for w in model.warnings if w.startswith("duplicate placement:")]
        self.assertEqual(
            duplicates,
            ["duplicate placement: FX Order Worker (FXPRD00003-0001) first placed in Application; also listed in Batch"],
        )
        drawn = [node for node in model.nodes_for_view("logical") if node.uid == "FXPRD00003-0001"]
        self.assertEqual(len(drawn), 1)
        self.assertEqual(model.placement["FXPRD00003-0001"]["group"], "Application")
        same_group = model_of([plain("A-1", "product_component", "Alpha"), pattern({"G": ["A-1", "A-1"]})])
        self.assertIn("duplicate placement: Alpha (A-1) first placed in G; also listed in G", same_group.warnings)
        self.assertEqual(len(same_group.nodes_for_view("logical")), 1)

    def test_derived_relationships(self) -> None:
        model = fixture_model()
        rows = {row["label"]: row for row in model.relationship_rows}
        self.assertEqual(rows["session-read"]["source"], "inline dependency")
        self.assertEqual(rows["places orders"]["source"], "relationship object")
        self.assertNotIn("runs on", rows)
        dependencies = [edge for edge in model.edges if edge.origin == "inline dependency"]
        self.assertEqual([(e.source, e.target) for e in dependencies], [("FXPRD00002-0001", "FXDCP00001-0001")])
        self.assertTrue(dependencies[0].derived)
        self.assertIn("FXDCP00001-0001", model.scope)

    def test_malformed_service_groups_model(self) -> None:
        catalog = load_catalog(FIXTURE)
        malformed = dict(catalog[FIXTURE_SDP], serviceGroups="Edge")
        with self.assertRaises(ValueError) as raised:
            generate_diagram.Model(catalog, malformed, False)
        self.assertEqual(str(raised.exception), "serviceGroups must be a list")
        sdp = pattern({"G": []})
        sdp["serviceGroups"] = "not a list"
        with tempfile.TemporaryDirectory() as tmp:
            workspace = write_workspace(Path(tmp), [sdp])
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                code = generate_diagram.main(["--workspace", str(workspace)])
        self.assertEqual(code, 1)
        self.assertTrue(err.getvalue().startswith("error: serviceGroups must be a list"))

    def test_container_caption_variants(self) -> None:
        objects = [
            plain("RTC-1", "runtime_service", "Cluster"),
            plain("RTC-2", "runtime_service", "Cluster Two", host="HST-1"),
            plain("HST-1", "host", "Host One"),
            plain("DST-1", "data_store_service", "Store"),
            plain("P-1", "product_component", "Alpha"),
            plain("P-2", "product_component", "Beta", runsOn="RTC-1"),
            plain("P-3", "product_component", "Gamma", runsOn="RTC-1"),
            plain("P-4", "product_component", "Delta", runsOn="RTC-1"),
            plain("P-5", "product_component", "Epsilon", runsOn="RTC-2"),
            plain("P-6", "product_component", "Zeta"),
            plain("P-7", "product_component", "Eta"),
            plain("P-8", "product_component", "Theta"),
            pattern({"One": ["P-1"], "Two": ["P-2", "P-3"], "Three": ["P-4", "P-5"], "Four": ["P-6"], "Five": ["P-7"], "Six": ["P-8"]}),
        ]
        sdp = objects[-1]
        groups = sdp["serviceGroups"]
        groups[0]["substrate"] = "RTC-1"
        groups[3]["substrate"] = "FX-MISSING"
        groups[4]["substrate"] = "DST-1"
        groups[5]["substrate"] = "RTC-2"
        model = model_of(objects)
        captions = [container.caption for container in model.containers]
        self.assertEqual(
            captions,
            [
                "Cluster",
                "Cluster derived",
                "substrate not recorded",
                "substrate not found: FX-MISSING",
                "Store (data_store_service)",
                "Cluster Two on Host One",
            ],
        )
        self.assertEqual(model.containers[0].uid, "RTC-1")
        self.assertTrue(model.containers[1].derived)
        self.assertEqual(model.containers[2].uid, "")
        self.assertEqual(model.containers[3].uid, "")
        self.assertEqual(model.containers[5].members, ["P-8"])

    def test_substrate_type_mismatch_and_unknown_uid_warnings(self) -> None:
        objects = [
            plain("DST-1", "data_store_service", "Store"),
            plain("P-1", "product_component", "Alpha"),
            plain("P-2", "product_component", "Beta"),
            pattern({"Data": ["P-1"], "Other": ["P-2"]}),
        ]
        objects[-1]["serviceGroups"][0]["substrate"] = "DST-1"
        objects[-1]["serviceGroups"][1]["substrate"] = "FX-MISSING"
        model = model_of(objects)
        self.assertIn("substrate Store (DST-1) has type data_store_service; expected runtime_service or host", model.warnings)
        self.assertIn("unknown substrate uid 'FX-MISSING' in Other", model.warnings)
        self.assertEqual(model.containers[1].uid, "")
        # A recorded substrate is drawn as the container even when its type is not allowed.
        self.assertEqual(model.containers[0].uid, "DST-1")
        self.assertEqual(model.containers[0].caption, "Store (data_store_service)")

    def test_conflict_warning(self) -> None:
        objects = [
            plain("RTC-1", "runtime_service", "Cluster"),
            plain("RTC-2", "runtime_service", "Cluster Two"),
            plain("P-1", "product_component", "Alpha", runsOn="RTC-2"),
            plain("P-2", "product_component", "Beta", runsOn="RTC-1"),
            pattern({"G": ["P-1", "P-2"]}),
        ]
        objects[-1]["serviceGroups"][0]["substrate"] = "RTC-1"
        model = model_of(objects)
        self.assertEqual(len(model.conflicts), 1)
        self.assertEqual(model.conflicts[0].component, "P-1")
        self.assertIn("conflict: Alpha runsOn Cluster Two; group substrate is Cluster", model.warnings)
        self.assertEqual(model.containers[0].caption, "Cluster")
        # A derived substrate never conflicts: every runsOn agrees by construction.
        objects[-1]["serviceGroups"][0].pop("substrate")
        self.assertEqual(model_of(objects[:-1] + [pattern({"G": ["P-2"]})]).conflicts, [])

    def test_zone_assignment_and_warning(self) -> None:
        objects = [
            plain("A-1", "product_component", "Data Part"),
            plain("B-1", "product_component", "App Part"),
            plain("C-1", "product_component", "Unzoned"),
            plain("D-1", "product_component", "Stray"),
        ]
        sdp = pattern({"G": []})
        sdp["networkZones"] = [
            {"id": "z-app", "name": "App Zone", "tier": "application"},
            {"id": "z-data", "name": "Data Zone", "tier": "data"},
        ]
        sdp["serviceGroups"][0]["deployableObjects"] = [
            {"ref": "A-1", "networkZone": "z-data"},
            {"ref": "B-1", "networkZone": "z-app"},
            {"ref": "C-1"},
            {"ref": "D-1", "networkZone": "z-gone"},
        ]
        model = model_of(objects + [sdp])
        lanes = model.containers[0].lanes
        self.assertEqual([lane.name for lane in lanes], ["App Zone", "Data Zone", "zone not recorded"])
        self.assertEqual([lane.members for lane in lanes], [["B-1"], ["A-1"], ["C-1", "D-1"]])
        self.assertEqual(lanes[0].tier, "application")
        self.assertIn("undeclared network zone: z-gone in G", model.warnings)
        self.assertEqual([w for w in model.warnings if w.startswith("undeclared")], ["undeclared network zone: z-gone in G"])

    def test_node_sets_per_view(self) -> None:
        objects = [
            plain("RTC-1", "runtime_service", "Cluster"),
            plain("RTC-2", "runtime_service", "Cluster Two"),
            plain("P-1", "product_component", "Alpha"),
            plain("P-2", "product_component", "Beta"),
            pattern({"G": ["RTC-1", "P-1"], "H": ["P-2"]}),
        ]
        objects[-1]["serviceGroups"][0]["substrate"] = "RTC-1"
        objects[-1]["serviceGroups"][1]["substrate"] = "RTC-2"
        model = model_of(objects)
        logical = {node.uid for node in model.nodes_for_view("logical")}
        deployment = {node.uid for node in model.nodes_for_view("deployment")}
        self.assertNotIn("RTC-1", logical)  # D43: placed infrastructure is not in the logical view
        self.assertNotIn("RTC-1", deployment)
        self.assertEqual(model.containers[0].uid, "RTC-1")
        # A substrate that is neither placed nor a one-hop endpoint is a container only.
        self.assertNotIn("RTC-2", logical)
        self.assertNotIn("RTC-2", deployment)
        self.assertEqual(model.containers[1].uid, "RTC-2")
        self.assertEqual(logical, {"P-1", "P-2"})
        self.assertEqual(deployment, {"P-1", "P-2"})
        self.assertEqual(
            [w for w in model.warnings if w.startswith("substrate also listed")],
            ["substrate also listed as deployable object: Cluster (RTC-1) in G"],
        )
        self.assertEqual(model.containers[0].members, ["P-1"])
        with self.assertRaises(ValueError):
            model.nodes_for_view("unknown")

    def test_warning_dedup_sorted(self) -> None:
        objects = [
            plain("DST-1", "data_store_service", "Store"),
            plain("P-1", "product_component", "Alpha"),
            plain("P-2", "product_component", "Beta"),
        ]
        sdp = pattern({})
        sdp["serviceGroups"] = [
            {"name": "One", "deploymentTarget": "azure", "substrate": "DST-1",
             "deployableObjects": [{"ref": "P-1", "diagramTier": "application"}]},
            {"name": "Two", "deploymentTarget": "azure", "substrate": "DST-1",
             "deployableObjects": [{"ref": "P-2", "diagramTier": "application"}]},
            {"name": "Zeta", "deploymentTarget": "azure", "substrate": "FX-MISSING", "deployableObjects": []},
            {"name": "alpha", "deploymentTarget": "azure", "substrate": "FX-MISSING", "deployableObjects": []},
        ]
        model = model_of(objects + [sdp])
        # Code-point order: "Z" (U+005A) sorts before "a" (U+0061), so "Zeta" precedes "alpha".
        self.assertEqual(
            model.warnings,
            [
                "substrate Store (DST-1) has type data_store_service; expected runtime_service or host",
                "unknown substrate uid 'FX-MISSING' in Zeta",
                "unknown substrate uid 'FX-MISSING' in alpha",
                "zone not recorded: Alpha (P-1) has no networkZone",
                "zone not recorded: Beta (P-2) has no networkZone",
            ],
        )
        self.assertEqual(model.warning_count_line, "5 warnings")

    def test_substrate_placed_in_other_group_is_not_a_lane_member(self) -> None:
        objects = [
            plain("RTC-1", "runtime_service", "Cluster"),
            plain("P-1", "product_component", "Alpha"),
            plain("P-2", "product_component", "Beta"),
        ]
        sdp = pattern({})
        sdp["networkZones"] = [{"id": "z-app", "name": "App Zone", "tier": "application"}]
        sdp["serviceGroups"] = [
            {"name": "A", "deploymentTarget": "azure", "substrate": "RTC-1",
             "deployableObjects": [{"ref": "P-1", "networkZone": "z-app", "diagramTier": "application"}]},
            {"name": "B", "deploymentTarget": "azure",
             "deployableObjects": [
                 {"ref": "RTC-1", "networkZone": "z-app", "diagramTier": "utility"},
                 {"ref": "P-2", "networkZone": "z-app", "diagramTier": "application"},
             ]},
        ]
        model = model_of(objects + [sdp])
        group_b = next(c for c in model.containers if c.group == "B")
        self.assertNotIn("RTC-1", group_b.members)
        self.assertEqual(group_b.members, ["P-2"])
        lane_members = [uid for container in model.containers for lane in container.lanes for uid in lane.members]
        self.assertNotIn("RTC-1", lane_members)
        deployment = {node.uid for node in model.nodes_for_view("deployment")}
        self.assertNotIn("RTC-1", deployment)
        for uid in lane_members:
            self.assertIn(uid, deployment)
        self.assertNotIn("RTC-1", {node.uid for node in model.nodes_for_view("logical")})  # D43

    def test_logical_golden(self) -> None:
        catalog = load_catalog(FIXTURE)
        patterns = generate_diagram.sdps(catalog)
        self.assertEqual(len(patterns), 3)
        for sdp in patterns:
            with self.subTest(sdp=sdp["uid"]):
                path = harness.golden_path(generate_diagram.slug(sdp["name"]), "logical")
                harness.check_golden(self, path, lambda: logical_svg(catalog, sdp["uid"]).encode("utf-8"))

    def test_logical_bands_and_dashed_derived(self) -> None:
        objects = [
            plain("N-1", "product_component", "Gateway"),
            plain("P-1", "product_component", "Alpha"),
            plain("D-1", "data_component", "Store"),
            plain("H-1", "product_component", "Machine"),
            plain("P-2", "product_component", "Tiered"),
            plain("X-1", "product_component", "Elsewhere"),
            pattern({"G": ["N-1", "P-1", "D-1", "H-1", "P-2"]}),
            relationship("R-1", "P-1", "X-1", "calls"),
        ]
        entries = next(o for o in objects if o["uid"] == "SDP-1")["serviceGroups"][0]["deployableObjects"]
        for index, tier in ((0, "presentation"), (2, "data"), (3, "utility"), (4, "utility")):
            entries[index]["diagramTier"] = tier
        catalog = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        svg = logical_svg(catalog, "SDP-1")
        xml.dom.minidom.parseString(svg)
        rects = node_rects(svg)
        ys = {uid: rects[uid][1] for uid in rects}
        self.assertLess(ys["N-1"], ys["P-1"])
        self.assertLess(ys["P-1"], ys["D-1"])
        self.assertLess(ys["D-1"], ys["H-1"])
        self.assertEqual(ys["H-1"], ys["P-2"])  # recorded diagramTier utility puts P-2 beside the host
        self.assertIn('<g class="node dashed" data-id="P-1">', svg)
        self.assertNotIn('<g class="node dashed" data-id="P-2">', svg)
        # A one-hop endpoint placed nowhere is in the outside lane and drawn solid (D4).
        self.assertIn('<g class="node outside" data-id="X-1">', svg)
        self.assertNotRegex(svg, r'class="node[^"]*dashed[^"]*" data-id="X-1"')

    def test_barycentre_tie_break_by_uid(self) -> None:
        layers = [["T-1"], ["B-9", "A-1", "C-5"]]
        pairs = [("T-1", "B-9"), ("T-1", "A-1"), ("T-1", "C-5")]
        self.assertEqual(generate_diagram.barycentre_order(layers, pairs), [["T-1"], ["A-1", "B-9", "C-5"]])
        # Ties compare code points, not locale: "Z" sorts before "a".
        self.assertEqual(generate_diagram.barycentre_order([["a-1", "Z-1"]], []), [["Z-1", "a-1"]])

    def test_barycentre_orders_by_neighbour_position(self) -> None:
        layers = [["T-1", "T-2"], ["L-1", "L-2"]]
        pairs = [("T-1", "L-2"), ("T-2", "L-1")]
        self.assertEqual(generate_diagram.barycentre_order(layers, pairs), [["T-1", "T-2"], ["L-2", "L-1"]])

    def test_grid_snapping(self) -> None:
        catalog = load_catalog(FIXTURE)
        for sdp in generate_diagram.sdps(catalog):
            model = generate_diagram.build_diagram_model(catalog, sdp, False)
            layout = generate_diagram.layout_logical(model)
            self.assertEqual(set(layout.pos), {n.uid for n in model.nodes})
            for uid, (x, y) in layout.pos.items():
                self.assertEqual((x % generate_diagram.GRID, y % generate_diagram.GRID), (0, 0), uid)

    def test_external_node_in_outside_lane(self) -> None:
        catalog = load_catalog(FIXTURE)
        svg = logical_svg(catalog, FIXTURE_SDP)
        model = generate_diagram.build_diagram_model(catalog, catalog[FIXTURE_SDP], False)
        externals = [n for n in model.nodes if n.external]
        self.assertEqual(len(externals), 1)
        rects = node_rects(svg)
        inner = [rects[n.uid][0] for n in model.nodes if not n.outside]
        lane = [rects[n.uid][0] for n in model.nodes if n.outside]
        self.assertGreater(min(lane), max(inner))
        self.assertEqual(len(set(lane)), 1)
        self.assertEqual(max(rects[u][0] + rects[u][2] for u in rects), rects[externals[0].uid][0] + rects[externals[0].uid][2])
        self.assertEqual(svg.count(f'data-to="{externals[0].uid}"'), 1)
        # Lane captions (D5): other pattern's name, "not placed in any pattern", "external".
        for caption in ("external", "not placed in any pattern", "FX Registry Pattern"):
            self.assertIn(f">{caption}</text>", svg)
        self.assertNotIn("<desc>external", svg)

    def test_outside_lane_order_band_first(self) -> None:
        objects = [
            plain("A-1", "product_component", "Alpha"),
            plain("Z-N", "network_service", "Zed Net"),
            plain("B-D", "data_store_service", "Bee Store"),
            plain("C-A", "product_component", "Cee App"),
            pattern({"G": ["A-1"]}),
            relationship("R-1", "A-1", "B-D", "reads"),
            relationship("R-2", "A-1", "C-A", "calls"),
            relationship("R-3", "A-1", "Z-N", "uses"),
            {**relationship("R-4", "A-1", "", "talks"), "externalTarget": "Partner"},
        ]
        catalog = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        model = generate_diagram.build_diagram_model(catalog, catalog["SDP-1"], False)
        layout = generate_diagram.layout_logical(model)
        names = [next(n.name for n in model.nodes if n.uid == uid) for uid in layout.lane_order]
        self.assertEqual(names, ["Zed Net", "Cee App", "Bee Store", "Partner"])
        svg = generate_diagram.render_logical_svg(model)
        self.assertEqual(svg.count(">not placed in any pattern</text>"), 3)
        self.assertIn(">external</text>", svg)

    def test_svg_escaping(self) -> None:
        name = 'A<b> & "C"'
        catalog = load_catalog(
            write_workspace(Path(tempfile.mkdtemp()), [component("A-1", name), component("B-1", "Beta"), pattern({"G": ["A-1", "B-1"]}), relationship("R-1", "A-1", "B-1", "x <y> & z")])
        )
        svg = logical_svg(catalog, "SDP-1")
        xml.dom.minidom.parseString(svg)
        self.assertIn("A&lt;b&gt; &amp; &quot;C&quot;", svg)
        self.assertNotIn("<b>", svg)
        self.assertIn("x &lt;y&gt; &amp; z", svg)

    def test_large_logical_svg_valid_fast_low_crossings(self) -> None:
        import time

        catalog = load_catalog(FIXTURE)
        uid = "FXSDP00003-0001"
        started = time.monotonic()
        svg = logical_svg(catalog, uid)
        self.assertLess(time.monotonic() - started, 30)
        xml.dom.minidom.parseString(svg)
        crossings = count_crossings(svg)
        self.assertLessEqual(crossings, LARGE_MAX_CROSSINGS, f"{crossings} crossings")

    def test_edges_avoid_foreign_boxes(self) -> None:
        catalog = load_catalog(FIXTURE)
        for sdp in generate_diagram.sdps(catalog):
            svg = logical_svg(catalog, sdp["uid"])
            self.assertGreater(len(edge_polylines(svg)), 0)
            self.assertEqual(edges_hitting_foreign_boxes(svg), [], sdp["uid"])

    def test_wrapped_band_has_no_overlapping_boxes(self) -> None:
        uids = [f"P-{i:02d}" for i in range(9)]
        objects = [component(u, u) for u in uids] + [pattern({"G": uids})]
        for entry in objects[-1]["serviceGroups"][0]["deployableObjects"]:
            entry["diagramTier"] = "application"
        catalog = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        rects = list(node_rects(logical_svg(catalog, "SDP-1")).values())
        self.assertEqual(len(rects), 9)
        self.assertGreater(len({r[1] for r in rects}), 1)
        self.assertLessEqual(len({r[0] for r in rects}), generate_diagram.LOGICAL_COLUMNS)
        for i, (ax, ay, aw, ah) in enumerate(rects):
            for bx, by, bw, bh in rects[i + 1 :]:
                apart = ax + aw <= bx or bx + bw <= ax or ay + ah <= by or by + bh <= ay
                self.assertTrue(apart, ((ax, ay), (bx, by)))

    def test_logical_substrate_is_box(self) -> None:
        catalog = load_catalog(FIXTURE)
        svg = logical_svg(catalog, FIXTURE_SDP)
        self.assertNotIn('data-id="FXRTC00001-0001"', svg)  # D43: placed infrastructure is deployment-only

    def test_logical_order_independent_of_insertion_order(self) -> None:
        catalog = load_catalog(FIXTURE)
        for uid in ("FXSDP00001-0001", "FXSDP00003-0001"):
            reversed_catalog = dict(reversed(list(catalog.items())))
            self.assertEqual(logical_svg(catalog, uid), logical_svg(reversed_catalog, uid))

    def test_svg_desc_has_no_version(self) -> None:
        catalog = load_catalog(FIXTURE)
        for sdp in generate_diagram.sdps(catalog):
            for svg in (logical_svg(catalog, sdp["uid"]), deployment_svg(catalog, sdp["uid"])):
                desc = re.search(r"<desc>(.*?)</desc>", svg).group(1)
                self.assertEqual(desc, f"generate_diagram {sdp['uid']}")
                self.assertNotRegex(svg, r"\d+\.\d+\.\d+")
                self.assertNotRegex(svg, r"\d{4}-\d{2}-\d{2}T|/Users/|/home/|[A-Za-z]:\\")
                self.assertNotIn(str(REPO_ROOT), svg)

    def test_deployment_golden(self) -> None:
        catalog = load_catalog(FIXTURE)
        patterns = generate_diagram.sdps(catalog)
        self.assertEqual(len(patterns), 3)
        for sdp in patterns:
            with self.subTest(sdp=sdp["uid"]):
                path = harness.golden_path(generate_diagram.slug(sdp["name"]), "deployment")
                harness.check_golden(self, path, lambda: deployment_svg(catalog, sdp["uid"]).encode("utf-8"))

    def test_nesting_order(self) -> None:
        catalog = load_catalog(FIXTURE)
        svg = deployment_svg(catalog, FIXTURE_SDP)
        xml.dom.minidom.parseString(svg)
        model = generate_diagram.build_diagram_model(catalog, catalog[FIXTURE_SDP], False)
        expected_targets: list = []
        for container in model.containers:
            if container.drawn and container.target not in expected_targets:
                expected_targets.append(container.target)
        self.assertEqual(re.findall(r'<g class="target" data-target="([^"]*)"', svg), expected_targets)
        drawn = [c for c in model.containers if c.drawn]
        self.assertEqual(re.findall(r'<g class="(?!group store)group[^"]*"(?: data-id="[^"]*")? data-group="([^"]*)"', svg), [
            c.group for t in expected_targets for c in drawn if c.target == t
        ])
        dom = xml.dom.minidom.parseString(svg)
        for target in dom.getElementsByTagName("g"):
            if target.getAttribute("class") != "target":
                continue
            groups = [g for g in target.childNodes if getattr(g, "tagName", "") == "g"]
            self.assertTrue(groups)
            for group in groups:
                self.assertTrue(group.getAttribute("class").startswith("group"))
                for lane in [x for x in group.childNodes if getattr(x, "tagName", "") == "g"]:
                    self.assertEqual(lane.getAttribute("class"), "zlane")
                    for box in [x for x in lane.childNodes if getattr(x, "tagName", "") == "g"]:
                        self.assertTrue(box.getAttribute("class").startswith(("node", "group store")))  # D45
        ids = re.findall(r'<g class="node[^"]*" data-id="([^"]*)"', svg)
        in_lanes = [uid for c in drawn for lane in c.lanes for uid in lane.members]
        self.assertEqual([i for i in ids if i in in_lanes], [u for t in expected_targets for c in drawn if c.target == t for lane in c.lanes for u in generate_diagram.apply_positions(lane.members, model.deployment_positions)])

    def test_zone_lanes_order_and_fallback(self) -> None:
        catalog = load_catalog(FIXTURE)
        svg = deployment_svg(catalog, FIXTURE_SDP)
        self.assertEqual(svg.count('data-id="FXRTC00002-0001" data-group'), 1)
        group = re.search(r'<g class="group[^"]*" data-id="FXRTC00002-0001".*?(?=<g class="group|</g></g></svg>|</g>\n<g class="target")', svg, re.S).group(0)
        self.assertEqual(re.findall(r'<g class="zlane" data-zone="([^"]*)"', group), ["fx-app", "fx-data"])
        captions = re.findall(r'class="zc"[^>]*>([^<]*)<', svg)
        self.assertIn("FX Data Zone (data)", captions)
        self.assertIn("zone not recorded", captions)
        self.assertLess(captions.index("FX App Zone (application)"), captions.index("FX Data Zone (data)"))

    def test_substrate_container_not_node(self) -> None:
        catalog = load_catalog(FIXTURE)
        uid = "FXRTC00001-0001"
        deployment = deployment_svg(catalog, FIXTURE_SDP)
        self.assertRegex(deployment, rf'<g class="group[^"]*" data-id="{uid}"')
        self.assertNotRegex(deployment, rf'<g class="node[^"]*" data-id="{uid}"')
        self.assertNotIn(f'data-id="{uid}"', logical_svg(catalog, FIXTURE_SDP))  # D43

    def test_container_captions_and_conflict(self) -> None:
        catalog = load_catalog(FIXTURE)
        model = generate_diagram.build_diagram_model(catalog, catalog[FIXTURE_SDP], False)
        svg = deployment_svg(catalog, FIXTURE_SDP)
        captions = re.findall(r'class="gc"[^>]*>([^<]*)<', svg)
        self.assertEqual(captions, [xml_unescape(c.caption) for c in model.containers if c.drawn and c.caption])
        self.assertIn("substrate not recorded", captions)
        objects = [
            plain("RTC-1", "runtime_service", "Cluster"),
            plain("RTC-2", "runtime_service", "Other"),
            plain("P-1", "product_component", "Alpha", runsOn="RTC-2"),
            pattern({"G": ["P-1"]}),
        ]
        objects[-1]["serviceGroups"][0]["substrate"] = "RTC-1"
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        svg = deployment_svg(cat, "SDP-1")
        self.assertIn('class="gc" x="', svg)
        self.assertEqual(re.findall(r'class="gc"[^>]*>([^<]*)<', svg), ["Cluster"])
        self.assertEqual(len(model_of(objects).conflicts), 1)

    def test_empty_group_caption(self) -> None:
        catalog = load_catalog(FIXTURE)
        model = generate_diagram.build_diagram_model(catalog, catalog[FIXTURE_SDP], False)
        empty = [c for c in model.containers if not c.drawn]
        self.assertTrue(empty)
        svg = deployment_svg(catalog, FIXTURE_SDP)
        self.assertIn("Service groups recorded with no objects to draw", svg)
        for container in empty:
            self.assertIn(xml_escape(container.group), svg)
            self.assertNotIn(f'data-group="{xml_escape(container.group)}"', svg)

    def test_container_edge_attachment(self) -> None:
        objects = [
            plain("RTC-1", "runtime_service", "Cluster"),
            plain("P-1", "product_component", "Alpha"),
            plain("P-2", "product_component", "Beta"),
            pattern({"G": ["P-1", "RTC-1"], "H": ["P-2"]}),
            relationship("R-1", "RTC-1", "P-2", "serves"),
        ]
        objects[-2]["serviceGroups"][0]["substrate"] = "RTC-1"
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        svg = deployment_svg(cat, "SDP-1")
        xml.dom.minidom.parseString(svg)
        self.assertRegex(svg, r'<g class="group[^"]*" data-id="RTC-1"')
        self.assertIn("<title>Cluster serves Beta</title>", svg)  # the object's name, not the container caption
        (_, _, pts), = edge_polylines(svg)
        gx, gy, gw, gh = endpoint_rects(svg)["RTC-1"]
        box = node_rects(svg)["P-2"]
        # D29 as amended by D36: the container end is on its bottom border at centre + ATTACH_DX (the edge leaves
        # it), the box end on the box's top side at centre - ATTACH_DX (the edge enters it).
        self.assertEqual(pts[0], (gx + gw // 2 + generate_diagram.ATTACH_DX, gy + gh))
        self.assertEqual(pts[-1], (box[0] + box[2] // 2 - generate_diagram.ATTACH_DX, box[1]))
        for (ax, ay), (bx, by) in zip(pts, pts[1:]):
            self.assertTrue(ax == bx or ay == by, "orthogonal route")
        self._assert_runs_clean(svg)

    def test_deployment_edges_avoid_foreign_boxes(self) -> None:
        catalog = load_catalog(FIXTURE)
        for sdp in generate_diagram.sdps(catalog):
            svg = deployment_svg(catalog, sdp["uid"])
            self.assertGreater(len(edge_polylines(svg)), 0)
            self.assertEqual(edges_hitting_foreign_boxes(svg), [], sdp["uid"])
            self.assertEqual(covisible_track_clashes(svg), [], sdp["uid"])  # D35: only co-visible edges must not share

    def _small_pair(self, extra: list) -> str:
        objects = [component("A-1", "Alpha"), component("B-1", "Beta"), pattern({"G": ["A-1", "B-1"]})] + extra
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        return deployment_svg(cat, "SDP-1")

    def test_deployment_repeated_self_loops_are_distinct(self) -> None:
        svg = self._small_pair([relationship("R-1", "A-1", "A-1", "one"), relationship("R-2", "A-1", "A-1", "two")])
        loops = re.findall(r'<g class="edge" data-from="A-1" data-to="A-1">.*?<path class="ln" d="([^"]*)"', svg)
        self.assertEqual(len(loops), 2)
        self.assertNotEqual(loops[0], loops[1])

    def test_deployment_parallel_edges_bend_apart(self) -> None:
        svg = self._small_pair([relationship("R-1", "A-1", "B-1", "x"), relationship("R-2", "B-1", "A-1", "y")])
        paths = re.findall(r'<path class="ln" d="(M[^"]*)"', svg)
        self.assertEqual(len(paths), 2)
        self.assertNotEqual(paths[0], paths[1])
        self.assertNotEqual(sorted(paths[0].split(" L")[1:-1]), [])

    def test_deployment_long_container_text_stays_inside(self) -> None:
        long_group = "A very long service group name " * 4
        objects = [component("A-1", "Alpha"), pattern({long_group.strip(): ["A-1"]})]
        objects[-1]["serviceGroups"][0]["substrate"] = "FX-MISSING-SUBSTRATE-WITH-A-LONG-IDENTIFIER-0001"
        objects[-1]["deploymentTarget"] = "t"
        objects[-1]["serviceGroups"][0]["deploymentTarget"] = "a deployment target with a rather long recorded name " * 2
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        svg = deployment_svg(cat, "SDP-1")
        xml.dom.minidom.parseString(svg)
        grp = re.search(r'<rect class="grp" x="(\d+)" y="(\d+)" width="(\d+)" height="(\d+)"', svg)
        gx, gy, gw, gh = (int(grp.group(i)) for i in range(1, 5))
        texts = re.findall(r'<text class="(?:gl|gc)" x="(\d+)" y="(\d+)">([^<]*)</text>', svg)
        self.assertGreater(len(texts), 3)
        for x, y, text in texts:
            self.assertLessEqual(int(x) + len(text) * generate_diagram.DEPLOY_CHAR_W, gx + gw)
            self.assertLess(int(y), gy + gh)
        joined = " ".join(t for _x, _y, t in texts)
        self.assertIn("substrate not found:", joined)
        self.assertIn("LONG-IDENTIFIER-0001", joined.replace(" ", ""))
        tgt = re.search(r'<rect class="tgt" x="(\d+)" y="(\d+)" width="(\d+)" height="(\d+)"', svg)
        for x, _y, text in re.findall(r'<text class="tl" x="(\d+)" y="(\d+)">([^<]*)</text>', svg):
            self.assertLessEqual(int(x) + len(text) * generate_diagram.DEPLOY_CHAR_W, int(tgt.group(1)) + int(tgt.group(3)))

    def test_deployment_edge_tooltip_uses_names(self) -> None:
        svg = self._small_pair([relationship("R-1", "A-1", "B-1", "calls")])
        self.assertIn("<title>Alpha calls Beta</title>", svg)

    def test_declared_zone_lane_precedes_zone_not_recorded(self) -> None:
        objects = [component("A-1", "Alpha"), component("B-1", "Beta"), pattern({"G": ["A-1", "B-1"]})]
        sdp = objects[-1]
        sdp["networkZones"] = [{"id": "z1", "name": "Zone One", "tier": "frontend"}]
        sdp["serviceGroups"][0]["deployableObjects"][1]["networkZone"] = "z1"
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        svg = deployment_svg(cat, "SDP-1")
        self.assertEqual(svg.count('<g class="group'), 1)
        self.assertEqual(re.findall(r'<g class="zlane" data-zone="([^"]*)"', svg), ["z1", ""])
        self.assertEqual(re.findall(r'class="zc"[^>]*>([^<]*)<', svg), ["Zone One (frontend)", "zone not recorded"])

    def test_deployment_horizontal_runs_do_not_overlap_or_touch_text_and_borders(self) -> None:
        catalog = load_catalog(FIXTURE)
        for sdp in generate_diagram.sdps(catalog):
            svg = deployment_svg(catalog, sdp["uid"])
            self._assert_runs_clean(svg)  # D35: co-visible runs keep apart; others may share a track
            horizontals = []
            for _s, _t, pts in edge_polylines(svg):
                for (ax, ay), (bx, by) in zip(pts, pts[1:]):
                    if ay == by and ax != bx:
                        horizontals.append((ay, min(ax, bx), max(ax, bx)))
            lanes = [tuple(int(v) for v in m) for m in re.findall(r'<rect class="zl" x="(\d+)" y="(\d+)" width="(\d+)" height="(\d+)"', svg)]
            captions = [int(y) for y in re.findall(r'<text class="zc" x="\d+" y="(\d+)"', svg)]
            self.assertGreaterEqual(len(captions), len(lanes))
            for y, x0, x1 in horizontals:
                for lx, ly, lw, lh in lanes:
                    if not (x0 < lx + lw and lx < x1):
                        continue
                    self.assertGreaterEqual(abs(y - ly), 3, f"run on lane top border at y={y}")
                    self.assertGreaterEqual(abs(y - (ly + lh)), 3, f"run on lane bottom border at y={y}")
                    for cy in captions:
                        if ly <= cy <= ly + 40:
                            self.assertFalse(cy - 13 <= y <= cy + 8, f"run inside caption band at y={y}")

    def test_deployment_derived_host_and_mismatch_captions(self) -> None:
        objects = [
            plain("RTC-1", "runtime_service", "Cluster"),
            plain("RTC-2", "runtime_service", "Cluster Two", host="HST-1"),
            plain("HST-1", "host", "Host One"),
            plain("DST-1", "data_store_service", "Store"),
            plain("P-2", "product_component", "Beta", runsOn="RTC-1"),
            plain("P-5", "product_component", "Epsilon", runsOn="RTC-2"),
            plain("P-7", "product_component", "Eta"),
            pattern({"Derived": ["P-2"], "OnHost": ["P-5"], "Mismatch": ["P-7"]}),
        ]
        groups = objects[-1]["serviceGroups"]
        groups[1]["substrate"] = "RTC-2"
        groups[2]["substrate"] = "DST-1"
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        model = generate_diagram.build_diagram_model(cat, cat["SDP-1"], False)
        svg = deployment_svg(cat, "SDP-1")
        xml.dom.minidom.parseString(svg)
        groups_svg = re.findall(r'<g class="(group[^"]*)"[^>]*>.*?(?=<g class="group|</g>\n</g>\n<g class="group|$)', svg, re.S)
        self.assertEqual(groups_svg, ["group dashed", "group", "group"])
        captions = []
        for block in re.split(r'(?=<g class="group)', svg)[1:]:
            captions.append(" ".join(xml_unescape(t) for t in re.findall(r'class="gc"[^>]*>([^<]*)<', block.split('<g class="zlane"')[0])))
        self.assertEqual(captions, [c.caption for c in model.containers])
        self.assertEqual(captions, ["Cluster derived", "Cluster Two on Host One", "Store (data_store_service)"])

    def test_deployment_self_loops_are_clear_of_other_edges(self) -> None:
        catalog = load_catalog(FIXTURE)
        for sdp in generate_diagram.sdps(catalog):
            svg = deployment_svg(catalog, sdp["uid"])
            routed = edge_polylines(svg)
            for match in re.finditer(r'<g class="edge" data-from="([^"]*)" data-to="\1"><title>[^<]*</title><path class="ln" d="(M[^"]*)"', svg):
                numbers = [float(n) for n in re.findall(r"-?\d+(?:\.\d+)?", match.group(2))]
                x0, x1, y0, y1 = min(numbers[0::2]), max(numbers[0::2]), min(numbers[1::2]), max(numbers[1::2])
                for _s, _t, pts in routed:
                    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
                        crosses = min(ax, bx) <= x1 and max(ax, bx) >= x0 and min(ay, by) <= y1 and max(ay, by) >= y0
                        self.assertFalse(crosses, f"edge segment {(ax, ay, bx, by)} runs through the self-loop of {match.group(1)}")

    def test_deployment_rects_inside_viewbox(self) -> None:
        catalog = load_catalog(FIXTURE)
        objects = [component("A-1", "Alpha"), pattern({"G": ["A-1"]}), relationship("R-1", "A-1", "A-1", "loop")]
        small = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        svgs = [deployment_svg(catalog, sdp["uid"]) for sdp in generate_diagram.sdps(catalog)] + [deployment_svg(small, "SDP-1")]
        own = [plain("RT-1", "runtime_service", "Runtime"), pattern({"Own": ["RT-1"]})] + [relationship(f"R-{k}", "RT-1", "RT-1", f"loop {k}") for k in range(7)]
        own[1]["serviceGroups"][0]["substrate"] = "RT-1"
        svgs.append(deployment_svg(load_catalog(write_workspace(Path(tempfile.mkdtemp()), own)), "SDP-1"))
        for svg in svgs:
            width, height = (int(v) for v in re.search(r'viewBox="0 0 (\d+) (\d+)"', svg).groups())
            for x, y, w, h in re.findall(r'<rect class="[^"]*" x="(-?\d+)" y="(-?\d+)" width="(\d+)" height="(\d+)"', svg):
                self.assertGreaterEqual(int(x), 0)
                self.assertLessEqual(int(x) + int(w), width, (x, w, width))
                self.assertLessEqual(int(y) + int(h), height)
            for d in re.findall(r'<path class="ln" d="([^"]*)"', svg):  # loops and routes too, control points included
                numbers = [float(n) for n in re.findall(r"-?\d+(?:\.\d+)?", d)]
                self.assertLessEqual(max(numbers[0::2]), width, d)
                self.assertGreaterEqual(min(numbers[1::2]), 0, d)

    def test_vertical_runs_keep_clear_of_container_borders(self) -> None:
        catalog = load_catalog(FIXTURE)
        for sdp in generate_diagram.sdps(catalog):
            svg = deployment_svg(catalog, sdp["uid"])
            borders = []
            for x, y, w, h in re.findall(r'<rect class="(?:tgt|grp|zl|lane stray|lane)" x="(-?\d+)" y="(-?\d+)" width="(\d+)" height="(\d+)"', svg):
                borders += [(int(x), int(y), int(y) + int(h)), (int(x) + int(w), int(y), int(y) + int(h))]
            for _s, _t, pts in edge_polylines(svg):
                for (ax, ay), (bx, by) in zip(pts, pts[1:]):
                    if ax != bx:
                        continue
                    for bxx, by0, by1 in borders:
                        if min(ay, by) < by1 and max(ay, by) > by0:
                            self.assertGreaterEqual(abs(ax - bxx), generate_diagram.DEPLOY_BORDER_CLEAR, f"vertical run at x={ax} beside border x={bxx}")

    def test_stray_substrates_joined_by_an_edge_render(self) -> None:
        objects = [
            plain("RTC-1", "runtime_service", "One"),
            plain("RTC-2", "runtime_service", "Two"),
            pattern({"E1": [], "E2": []}),
            relationship("R-1", "RTC-1", "RTC-2", "talks"),
        ]
        objects[2]["serviceGroups"][0]["substrate"] = "RTC-1"
        objects[2]["serviceGroups"][1]["substrate"] = "RTC-2"
        for name in ("RTC-1", "RTC-2"):
            objects[2]["serviceGroups"][0 if name == "RTC-1" else 1]["deployableObjects"] = [{"ref": name}]
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        svg = deployment_svg(cat, "SDP-1")
        xml.dom.minidom.parseString(svg)
        self.assertEqual(len(edge_polylines(svg)), 1)
        self.assertEqual(edges_hitting_foreign_boxes(svg), [])

    def test_unplaced_substrate_of_empty_group_is_warned(self) -> None:
        objects = [component("P-1", "Alpha"), plain("RTC-9", "runtime_service", "Lonely"), pattern({"Full": ["P-1"], "Empty": []})]
        objects[2]["serviceGroups"][1]["substrate"] = "RTC-9"
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        model = generate_diagram.build_diagram_model(cat, cat["SDP-1"], False)
        self.assertEqual(
            [w for w in model.warnings if w.startswith("substrate of a group")],
            ["substrate of a group with no drawable objects is not drawn: Lonely (RTC-9) in Empty"],
        )
        self.assertNotIn('data-id="RTC-9"', deployment_svg(cat, "SDP-1"))

    def _borders_of(self, svg: str) -> tuple:
        rect = r'<rect class="%s" x="(-?\d+)" y="(-?\d+)" width="(\d+)" height="(\d+)"'
        return tuple([tuple(int(v) for v in m) for m in re.findall(rect % cls, svg)] for cls in ("tgt", "grp", "zl"))

    def test_deployment_geometry_stays_inside_borders(self) -> None:
        catalog = load_catalog(FIXTURE)
        objects = [component("A-1", "Alpha"), component("B-1", "Beta"), pattern({"G": ["A-1", "B-1"]})]
        objects += [relationship(f"R-{k}", "A-1", "A-1", f"loop {k}") for k in range(3)]
        small = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        cases = [deployment_svg(catalog, sdp["uid"]) for sdp in generate_diagram.sdps(catalog)] + [deployment_svg(small, "SDP-1")]
        for svg in cases:
            targets, groups, lanes = self._borders_of(svg)

            def inside(inner: tuple, outer: tuple, margin: int = 3) -> bool:
                return (
                    inner[0] >= outer[0] + margin and inner[1] >= outer[1] + margin
                    and inner[0] + inner[2] <= outer[0] + outer[2] - margin and inner[1] + inner[3] <= outer[1] + outer[3] - margin
                )

            for group in groups:
                self.assertTrue(any(inside(group, t) for t in targets), group)
            for lane in lanes:
                self.assertTrue(any(inside(lane, g) for g in groups), lane)
            strays = [tuple(int(v) for v in m) for m in re.findall(r'<rect class="lane stray" x="(-?\d+)" y="(-?\d+)" width="(\d+)" height="(\d+)"', svg)]
            for box in node_rects(svg).values():
                if not targets or box[0] < max(t[0] + t[2] for t in targets):
                    self.assertTrue(any(inside(box, lane) for lane in lanes + strays), box)
            outside = re.search(r'<rect class="lane" x="(\d+)" y="(\d+)" width="(\d+)" height="(\d+)"', svg)
            for match in re.finditer(r'<g class="edge" data-from="([^"]*)" data-to="\1"><title>[^<]*</title><path class="ln" d="(M[^"]*)"', svg):
                numbers = [float(n) for n in re.findall(r"-?\d+(?:\.\d+)?", match.group(2))]
                box = node_rects(svg).get(match.group(1).replace("&amp;", "&"))
                if box is None:
                    continue  # a container's loop sits on the container border, not inside a lane
                loop = (min(numbers[0::2]), min(numbers[1::2]), max(numbers[0::2]) - min(numbers[0::2]), max(numbers[1::2]) - min(numbers[1::2]))
                homes = lanes + strays
                if outside and box[0] >= int(outside.group(1)):
                    homes = [tuple(int(outside.group(i)) for i in range(1, 5))]
                self.assertTrue(any(inside(loop, lane) for lane in homes), f"loop {loop} leaves its lane")
        self.assertEqual(len(re.findall(r'class="ln[^"]*" d="M[\d.]+ [\d.]+ C', cases[-1])), 3)  # the line paths; the D34 overlay repeats each

    def test_loops_keep_the_logical_shape(self) -> None:
        objects = [component("A-1", "Alpha"), pattern({"G": ["A-1"]}), relationship("R-1", "A-1", "A-1", "one"), relationship("R-2", "A-1", "A-1", "two")]
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        deploy = deployment_svg(cat, "SDP-1")
        logical = logical_svg(cat, "SDP-1")
        shape = lambda svg: [re.sub(r"-?\d+(?:\.\d+)?", "#", d) for d in re.findall(r'class="ln[^"]*" d="(M[^"]*C[^"]*)"', svg)]
        self.assertEqual(shape(deploy), shape(logical))
        self.assertEqual(len(shape(deploy)), 2)

    def test_group_listing_only_its_own_substrate_is_drawn_as_its_container(self) -> None:
        # D7 with D29: the substrate listed among the group's own objects is the container, never a box (R2 of the
        # third S6 review), and the group is drawn even though it has no box inside.
        objects = [
            plain("RTC-1", "runtime_service", "Cluster"),
            component("P-1", "Alpha"),
            pattern({"Full": ["P-1"], "Own": ["RTC-1"]}),
            relationship("R-1", "RTC-1", "P-1", "serves"),
        ]
        objects[2]["serviceGroups"][1]["substrate"] = "RTC-1"
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        model = generate_diagram.build_diagram_model(cat, cat["SDP-1"], False)
        svg = deployment_svg(cat, "SDP-1")
        xml.dom.minidom.parseString(svg)
        self.assertRegex(svg, r'<g class="group" data-id="RTC-1" data-group="Own">')
        self.assertNotRegex(svg, r'<g class="node[^"]*" data-id="RTC-1"')
        self.assertNotIn('class="stray"', svg)
        self.assertIn('data-from="RTC-1" data-to="P-1"', svg)
        self.assertNotIn("Service groups recorded with no objects", svg)
        self.assertIn("substrate also listed as deployable object: Cluster (RTC-1) in Own", model.warnings)
        self.assertEqual([w for w in model.warnings if w.startswith("substrate of a group")], [])
        self.assertEqual([(c.group, c.drawn, c.members) for c in model.containers], [("Full", True, ["P-1"]), ("Own", True, [])])
        self.assertEqual(edges_hitting_foreign_boxes(svg), [])

    def test_group_listing_only_an_undrawn_groups_substrate_is_drawn(self) -> None:
        # D6 with D29: a group with no objects is not drawn, so its substrate is not a container; the group that
        # lists that object draws it as a box (R1 of the third S6 review).
        objects = [plain("RTC-1", "runtime_service", "Cluster"), pattern({"Lists": ["RTC-1"], "Empty": []})]
        objects[1]["serviceGroups"][1]["substrate"] = "RTC-1"
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        model = generate_diagram.build_diagram_model(cat, cat["SDP-1"], False)
        svg = deployment_svg(cat, "SDP-1")
        xml.dom.minidom.parseString(svg)
        self.assertRegex(svg, r'<g class="group" data-group="Lists">')
        self.assertRegex(svg, r'<g class="node[^"]*" data-id="RTC-1"')
        self.assertNotIn('data-id="RTC-1" data-group', svg)
        self.assertIn("Empty (azure)", svg.split("Service groups recorded with no objects")[1])
        self.assertEqual([(c.group, c.drawn) for c in model.containers], [("Lists", True), ("Empty", False)])
        self.assertIn("substrate of a group with no drawable objects kept as a box: Cluster (RTC-1) in Empty", model.warnings)

    def test_targets_follow_document_order_of_every_group(self) -> None:
        # D6: a target named first by a group that is not drawn still comes first.
        objects = [component("P-1", "Alpha"), component("P-2", "Beta"), pattern({"E": [], "A": ["P-1"], "B": ["P-2"]})]
        groups = objects[2]["serviceGroups"]
        groups[0]["deploymentTarget"] = groups[2]["deploymentTarget"] = "later-in-the-alphabet"
        groups[1]["deploymentTarget"] = "azure"
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        svg = deployment_svg(cat, "SDP-1")
        self.assertEqual(re.findall(r'<g class="target" data-target="([^"]*)"', svg), ["later-in-the-alphabet", "azure"])

    def test_container_and_its_own_boxes_attach_bottom_out_top_in(self) -> None:
        # D29 as amended by D36: edges between a container and boxes drawn inside it leave through the bottom side
        # and enter through the top side like every other edge, so no end sits on a side border.
        objects = [plain("RTC-1", "runtime_service", "Cluster")] + [component(f"P-{k}", f"Part {k}") for k in range(6)]
        objects.append(pattern({"G": [f"P-{k}" for k in range(6)] + ["RTC-1"]}))
        objects[-1]["serviceGroups"][0]["substrate"] = "RTC-1"
        objects += [relationship("R-1", "P-0", "RTC-1", "deploys to"), relationship("R-2", "RTC-1", "P-3", "hosts"), relationship("R-3", "P-3", "RTC-1", "reports to")]
        objects += [relationship("R-4", "P-0", "RTC-1", "also")]
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        svg = deployment_svg(cat, "SDP-1")
        xml.dom.minidom.parseString(svg)
        polys = edge_polylines(svg)
        self.assertEqual(len(polys), 4)
        gx, gy, gw, gh = endpoint_rects(svg)["RTC-1"]
        for _s, _t, pts in polys:
            self.assertFalse(any(px in (gx, gx + gw) and gy < py < gy + gh for px, py in pts), pts)
        into = [pts[-1] for _s, t_uid, pts in polys if t_uid == "RTC-1"]
        self.assertEqual(len(set(into)), 1, "the container's in-edges share one attachment point (D36)")
        self.assertEqual(into[0][1], gy)
        self._assert_runs_clean(svg)
        self.assertEqual(edges_hitting_foreign_boxes(svg), [])
        self.assertTrue(all(int(x) % generate_diagram.GRID == 0 and int(y) % generate_diagram.GRID == 0 for x, y, _w, _h in node_rects(svg).values()))

    def test_all_empty_groups_caption_fits_the_figure(self) -> None:
        # D6: when every group is empty the caption is the figure's only content; the viewBox must hold it.
        objects = [component("P-1", "Alpha"), pattern({"Alpha Group": [], "Beta Group": []})]
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        svg = deployment_svg(cat, "SDP-1")
        xml.dom.minidom.parseString(svg)
        width = int(re.search(r'viewBox="0 0 (\d+) (\d+)"', svg).group(1))
        captions = re.findall(r'<text class="cap" x="(\d+)" y="\d+">([^<]*)</text>', svg)
        self.assertTrue(captions)
        for x, text in captions:
            self.assertLessEqual(int(x) + 6 * len(text), width, text)
        self.assertIn("Alpha Group (azure), Beta Group (azure)", " ".join(text for _x, text in captions))

    def test_hub_in_edges_share_one_top_attachment(self) -> None:
        # D36: 60 inbound edges on one box all enter through its top side at one attachment point and share its
        # in-run; D35: the band above the hub grows only by the tracks its runs need, not by the edge count.
        names = [f"P-{k:02d}" for k in range(60)]
        objects = [component(u, u) for u in names] + [component("HUB-1", "Hub"), pattern({"G": names + ["HUB-1"]})]
        objects += [relationship(f"R-{k:02d}", u, "HUB-1", "calls") for k, u in enumerate(names)]
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        svg = deployment_svg(cat, "SDP-1")
        rects = node_rects(svg)
        hub = rects["HUB-1"]
        ends = {pts[-1] for _s, _t, pts in edge_polylines(svg)}
        self.assertEqual(ends, {(hub[0] + hub[2] // 2 - generate_diagram.ATTACH_DX, hub[1])})
        row_above = max(y + h for _x, y, _w, h in rects.values() if y + h <= hub[1])
        tracks = 1 + sum(1 for _x, y, _w, h in rects.values() if y + h == row_above)  # the hub's in-run and the out-runs above it
        self.assertLessEqual(hub[1] - row_above, -(-generate_diagram._band_height(tracks, 0, generate_diagram.LABEL_BAND, generate_diagram.LABEL_BAND) // 10) * 10)
        self._assert_runs_clean(svg)
        self.assertEqual(edges_hitting_foreign_boxes(svg), [])

    def test_box_centred_on_its_own_container_attaches_to_the_border(self) -> None:
        # The ray from the container centre toward a box centred exactly on it has no direction (review round 4, R1):
        # the end must still lie on the container border, never inside it.
        objects = [plain("RT-1", "runtime_service", "Runtime")] + [component(f"C-{k}", f"Comp {k}") for k in range(7)]
        sdp = pattern({"G": [f"C-{k}" for k in range(7)]})
        sdp["networkZones"] = [{"id": "z0", "name": "Zone Zero"}, {"id": "z1", "name": "Zone One"}]
        sdp["serviceGroups"][0]["substrate"] = "RT-1"
        for entry, zone in zip(sdp["serviceGroups"][0]["deployableObjects"], ("z1", "z1", "z0", "z1", "z1", None, "z0")):
            if zone:
                entry["networkZone"] = zone
        objects += [sdp, relationship("R-1", "C-1", "RT-1", "a"), relationship("R-2", "C-2", "RT-1", "b"), relationship("R-6", "C-6", "RT-1", "c")]
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        svg = deployment_svg(cat, "SDP-1")
        self.assertEqual(len(edge_polylines(svg)), 3)
        self._assert_runs_clean(svg)
        self.assertEqual(edges_hitting_foreign_boxes(svg), [])
        objects2 = [plain("RT-1", "runtime_service", "Runtime"), component("A-1", "Alpha"), pattern({"G": ["A-1"]}), relationship("R-1", "A-1", "RT-1", "x")]
        objects2[2]["serviceGroups"][0]["substrate"] = "RT-1"  # one box: its centre x is left of the container centre
        cat2 = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects2))
        self._assert_runs_clean(deployment_svg(cat2, "SDP-1"))

    def test_self_relationship_on_a_container_is_a_loop_on_its_corner(self) -> None:
        # D13 with D29: a self-relationship whose endpoint is drawn as a container keeps the loop, off the
        # container's top-right corner, clear of the container's other edge ends and of the channels.
        objects = [plain("RT-1", "runtime_service", "Runtime"), component("A-1", "Alpha"), component("O-1", "Outside"), pattern({"G": ["A-1", "RT-1"], "Other": ["O-1"]})]
        objects[3]["serviceGroups"][0]["substrate"] = "RT-1"
        objects += [relationship("R-1", "RT-1", "RT-1", "self"), relationship("R-2", "RT-1", "A-1", "serves"), relationship("R-3", "RT-1", "O-1", "calls")]
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        svg = deployment_svg(cat, "SDP-1")
        xml.dom.minidom.parseString(svg)
        loop = re.search(r'<g class="edge" data-from="RT-1" data-to="RT-1"><title>[^<]*</title><path class="ln" d="(M[^"]*C[^"]*)"', svg)
        self.assertIsNotNone(loop, "the container's self-relationship is drawn")
        numbers = [float(n) for n in re.findall(r"-?\d+(?:\.\d+)?", loop.group(1))]
        gx, gy, gw, _gh = (int(v) for v in re.search(r'<rect class="grp" x="(\d+)" y="(\d+)" width="(\d+)" height="(\d+)"', svg).groups())
        self.assertEqual((numbers[0], numbers[1]), (gx + gw - generate_diagram.LOGICAL_BOX_W + generate_diagram.LOGICAL_BOX_W * 0.62, gy))
        x0, x1, y0, y1 = min(numbers[0::2]), max(numbers[0::2]), min(numbers[1::2]), max(numbers[1::2])
        for _s, _t, pts in edge_polylines(svg):
            for (ax, ay), (bx, by) in zip(pts, pts[1:]):
                self.assertFalse(min(ax, bx) <= x1 and max(ax, bx) >= x0 and min(ay, by) <= y1 and max(ay, by) >= y0, f"segment {(ax, ay, bx, by)} meets the container loop")
        self._assert_runs_clean(svg)
        self.assertNotIn('data-from="RT-1"', logical_svg(cat, "SDP-1"))  # D43: infrastructure edges are deployment-only

    def test_many_container_out_edges_share_one_bottom_attachment(self) -> None:
        # A group listing only its own substrate is a small container with twelve edges to two outside nodes: D36
        # sends all of them through one attachment point on its bottom border, whatever the border's length.
        objects = [plain("RT-1", "runtime_service", "Runtime"), component("O-1", "Outside One"), component("O-2", "Outside Two"), pattern({"Own": ["RT-1"], "Other": ["O-1", "O-2"]})]
        objects[3]["serviceGroups"][0]["substrate"] = "RT-1"
        objects += [relationship(f"R-{k:02d}", "RT-1", "O-1" if k % 2 else "O-2", f"rel {k}") for k in range(12)]
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        svg = deployment_svg(cat, "SDP-1")
        polys = edge_polylines(svg)
        self.assertEqual(len(polys), 12)
        starts = [pts[0] for _s, _t, pts in polys]
        gx, gy, gw, gh = endpoint_rects(svg)["RT-1"]
        self.assertEqual(set(starts), {(gx + gw // 2 + generate_diagram.ATTACH_DX, gy + gh)}, "D36: one bottom attachment point")
        self._assert_runs_clean(svg)
        self.assertEqual(edges_hitting_foreign_boxes(svg), [])

    def test_groups_naming_each_others_substrate_are_both_drawn(self) -> None:
        # G lists RT-2 and names RT-1 as substrate; H lists RT-1 and names RT-2. Neither object may vanish: both
        # groups are drawn, each as the container of its own substrate (review round 6, R1).
        objects = [plain("RT-1", "runtime_service", "Runtime One"), plain("RT-2", "runtime_service", "Runtime Two"), component("P-1", "Alpha"), pattern({"G": ["RT-2"], "H": ["RT-1"], "J": ["P-1"]})]
        objects[3]["serviceGroups"][0]["substrate"] = "RT-1"
        objects[3]["serviceGroups"][1]["substrate"] = "RT-2"
        objects += [relationship("R-1", "RT-1", "P-1", "uses"), relationship("R-2", "RT-1", "RT-2", "peers")]
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        model = generate_diagram.build_diagram_model(cat, cat["SDP-1"], False)
        self.assertEqual([(c.group, c.drawn, c.members) for c in model.containers], [("G", True, []), ("H", True, []), ("J", True, ["P-1"])])
        svg = deployment_svg(cat, "SDP-1")
        xml.dom.minidom.parseString(svg)
        self.assertRegex(svg, r'<g class="group" data-id="RT-1" data-group="G">')
        self.assertRegex(svg, r'<g class="group" data-id="RT-2" data-group="H">')
        self.assertEqual(len(edge_polylines(svg)), 2)
        self.assertNotIn("Service groups recorded with no objects", svg)
        self.assertEqual([w for w in model.warnings if w.startswith("substrate of a group")], [])
        self._assert_runs_clean(svg)

    def test_container_out_edges_share_one_attachment_clear_of_its_loop(self) -> None:
        # A container with a self-loop, eight edges to an outside node above and eleven to one below: D36 sends all
        # nineteen through one bottom attachment point, and the routes stay clean of the loop (D13).
        objects = [plain("RT-1", "runtime_service", "Runtime"), component("O-1", "Above"), component("O-2", "Below"), component("P-1", "Alpha"), pattern({"Up": ["O-1"], "Own": ["RT-1"], "Down": ["O-2"], "Rest": ["P-1"]})]
        objects[4]["serviceGroups"][1]["substrate"] = "RT-1"
        objects += [relationship("R-00", "RT-1", "RT-1", "self")]
        objects += [relationship(f"R-{k:02d}", "RT-1", "O-1", f"up {k}") for k in range(1, 9)]
        objects += [relationship(f"R-{k:02d}", "RT-1", "O-2", f"down {k}") for k in range(9, 20)]
        objects += [relationship("R-90", "P-1", "O-1", "x")] + [relationship(f"R-{k}", "P-1", "O-2", "y") for k in range(91, 97)]
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        svg = deployment_svg(cat, "SDP-1")
        polys = edge_polylines(svg)
        starts = [pts[0] for s_uid, _t, pts in polys if s_uid == "RT-1"]
        self.assertEqual(len(starts), 19)
        self.assertEqual(len(set(starts)), 1, "D36: the container's out-edges share one attachment point")
        self._assert_runs_clean(svg)

    def test_deployment_boxes_sit_on_the_grid(self) -> None:
        # D14: positions snapped to a fixed grid, in the deployment view as well.
        catalog = load_catalog(FIXTURE)
        for sdp in generate_diagram.sdps(catalog):
            for uid, (x, y, _w, _h) in node_rects(deployment_svg(catalog, sdp["uid"])).items():
                self.assertEqual((x % generate_diagram.GRID, y % generate_diagram.GRID), (0, 0), (sdp["uid"], uid, x, y))

    def _seeded_objects(self, seed: int, zones: bool = False, outside: bool = False) -> list:
        """A random but reproducible pattern: shared runtime and host substrates over three targets, substrates
        listed in their own group, boxes in every column with edges to their own container, loops, parallel
        edges, outside nodes with many edges, external endpoints and, optionally, declared zones."""
        import random

        rnd = random.Random(seed)
        runtimes = [plain(f"RT-{k}", "runtime_service", f"Runtime {k}") for k in range(3)] + [plain("HST-1", "host", "Host One")]
        comps = [component(f"C-{k}", f"Comp {k}") for k in range(rnd.randint(4, 16))]
        groups: dict = {}
        pool = [c["uid"] for c in comps]
        rnd.shuffle(pool)
        for g in range(rnd.randint(2, 5)):
            take = pool[: rnd.randint(0, 5)]
            pool = pool[len(take) :]
            groups[f"G{g}"] = take
        sdp = pattern(groups)
        if zones:
            sdp["networkZones"] = [{"id": "z1", "name": "Zone One", "tier": "frontend"}, {"id": "z2", "name": "Zone Two", "tier": "data"}]
        for entry in sdp["serviceGroups"]:
            entry["deploymentTarget"] = rnd.choice(["target-a", "target-b", "target-c"])
            if rnd.random() < 0.8:
                entry["substrate"] = rnd.choice(["RT-0", "RT-1", "RT-2", "HST-1"])
                if rnd.random() < 0.3:
                    entry["deployableObjects"].append({"ref": entry["substrate"]})
            if zones:
                for obj in entry["deployableObjects"]:
                    r = rnd.random()
                    if r < 0.7:
                        obj["networkZone"] = "z1" if r < 0.4 else "z2"
        uids = [c["uid"] for c in comps] + [r["uid"] for r in runtimes]
        extra = []
        if outside:
            extra = [component(f"O-{k}", f"Outside {k}") for k in range(rnd.randint(1, 4))]
            uids += [o["uid"] for o in extra]
        rels = [relationship(f"R-{k:02d}", rnd.choice(uids), rnd.choice(uids), f"rel {k}") for k in range(rnd.randint(6, 30))]
        for k, rel in enumerate(rels):  # two-line labels (D37): every third edge records a technology, drawn without the rng
            if k % 3 == 0:
                rel["technology"] = "HTTPS"
        if len(rels) % 2 == 0:  # and a self-loop with a technology on a box that also takes edges
            for n, label in enumerate(("retries", "audits")):  # two loops; the technology goes on the first or the second by seed
                loop = relationship(f"R-LP{n}", uids[0], uids[0], label)
                if n == seed % 2:
                    loop["technology"] = "gRPC"
                rels.append(loop)
        if rnd.random() < 0.5:
            rels.append({"schemaVersion": "1.0", "uid": "R-X", "type": "relationship", "name": "R-X", "source": uids[0], "externalTarget": "Outside Service", "label": "calls"})
        return runtimes + comps + extra + [sdp] + rels

    def test_outside_node_runs_dodge_dense_stack_runs(self) -> None:
        # One row of three boxes with six pairwise edges, plus an outside node whose six edges come first in uid
        # order so its channels lie left of the stack edges' channels: every outside-lane run must dodge a stack
        # run, which needs more levels than the lane's own edge count (review round 2, R1).
        objects = [component(u, u) for u in ("A-1", "B-1", "C-1")] + [component("O-1", "Outside")]
        objects.append(pattern({"G": ["A-1", "B-1", "C-1"]}))
        objects += [relationship(f"R-0{k}", u, "O-1", "o") for k, u in enumerate(("A-1", "B-1", "C-1", "A-1", "B-1", "C-1"))]
        pairs = [("A-1", "B-1"), ("B-1", "C-1"), ("A-1", "C-1"), ("B-1", "A-1"), ("C-1", "B-1"), ("C-1", "A-1")]
        objects += [relationship(f"R-1{k}", a, b, "s") for k, (a, b) in enumerate(pairs)]
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        svg = deployment_svg(cat, "SDP-1")
        self.assertEqual(len(edge_polylines(svg)), 12)
        self._assert_runs_clean(svg)
        self.assertEqual(edges_hitting_foreign_boxes(svg), [])

    def test_in_edges_from_one_column_join_the_containers_in_run(self) -> None:
        # Two first-column boxes in different rows of one container both call it: D36 sends both through their own
        # bottom sides to the container's single top attachment point (D29 as amended by D36).
        parts = [component(f"P-{k:02d}", f"Part {k}") for k in range(12)]
        objects = [plain("RTC-1", "runtime_service", "Cluster")] + parts + [pattern({"G": [p["uid"] for p in parts]})]
        objects[-1]["serviceGroups"][0]["substrate"] = "RTC-1"
        objects += [relationship("R-1", "P-03", "RTC-1", "a"), relationship("R-2", "P-00", "RTC-1", "b")]
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        svg = deployment_svg(cat, "SDP-1")
        polys = edge_polylines(svg)
        self.assertEqual(len(polys), 2)
        self.assertEqual(polys[0][2][-1], polys[1][2][-1])
        self._assert_runs_clean(svg)

    def test_seeded_patterns_route_cleanly(self) -> None:
        for seed in range(1, 16):
          for zones, outside in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(seed=seed, zones=zones, outside=outside):
                cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), self._seeded_objects(seed, zones, outside)))
                svg = deployment_svg(cat, "SDP-1")
                xml.dom.minidom.parseString(svg)
                self._assert_runs_clean(svg)
                self.assertEqual(edges_hitting_foreign_boxes(svg), [])
                for uid, (x, y, _w, _h) in node_rects(svg).items():
                    self.assertEqual((x % generate_diagram.GRID, y % generate_diagram.GRID), (0, 0), (uid, x, y))
                self.assertEqual(svg, deployment_svg(dict(reversed(list(cat.items()))), "SDP-1"))
                # AC21 in the logical figure too: D35 tracks, D36 sides, no foreign box, byte-identical.
                logical = logical_svg(cat, "SDP-1")
                xml.dom.minidom.parseString(logical)
                self.assertEqual(side_violations(logical), [])
                self.assertEqual(covisible_track_clashes(logical), [])
                self.assertEqual(edges_hitting_foreign_boxes(logical), [])
                self.assertEqual(covisible_stub_crossings(logical, logical_free_x(cat, "SDP-1")), [])
                self.assertEqual(logical, logical_svg(dict(reversed(list(cat.items()))), "SDP-1"))
                self._assert_labels_clean(logical)  # AC22, D37
                self._assert_labels_clean(svg)

    def test_fixture_routes_keep_covisible_tracks_apart_and_attach_bottom_out_top_in(self) -> None:
        # AC21 on every fixture pattern, both figures.
        catalog = load_catalog(FIXTURE)
        for sdp in generate_diagram.sdps(catalog):
            for render in (logical_svg, deployment_svg):
                with self.subTest(sdp=sdp["uid"], view=render.__name__):
                    svg = render(catalog, sdp["uid"])
                    self.assertGreater(len(edge_polylines(svg)), 0)
                    self.assertEqual(side_violations(svg), [])
                    self.assertEqual(covisible_track_clashes(svg), [])
                    self.assertEqual(edges_hitting_foreign_boxes(svg), [])
                    if render is logical_svg:  # the deployment figure checks stubs in _assert_runs_clean
                        self.assertEqual(covisible_stub_crossings(svg, logical_free_x(catalog, sdp["uid"])), [])

    def test_logical_stubs_are_not_crossed_whatever_the_document_order(self) -> None:
        # Review round 1, R1: four services in one row feeding one database in the next, and a hub with eight
        # in-edges from the row above, in forward, reversed and mixed relationship order. No run may cross a
        # co-visible stub or drop, and the figure must be the same in every order.
        def tiered(objects: list, tiers: dict) -> list:
            for entry in objects[-1]["serviceGroups"][0]["deployableObjects"]:
                entry["diagramTier"] = tiers[entry["ref"]]
            return objects

        services = [f"S-{k}" for k in range(4)]
        ups = [f"U-{k:02d}" for k in range(8)]
        cases = {
            "staircase": (services + ["DB-1"], {**{u: "application" for u in services}, "DB-1": "data"}, [(u, "DB-1") for u in services]),
            "hub": (ups + ["HUB-1"], {**{u: "presentation" for u in ups}, "HUB-1": "application"}, [(ups[(k * 5) % 8], "HUB-1") for k in range(8)]),
        }
        for name, (uids, tiers, pairs) in cases.items():
            renders = []
            for order in (pairs, pairs[::-1], pairs[1::2] + pairs[0::2]):
                objects = tiered([component(u, u) for u in uids] + [pattern({"G": uids})], tiers)
                objects += [relationship(f"R-{n}", a, b, "reads") for n, (a, b) in enumerate(order)]
                cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
                svg = logical_svg(cat, "SDP-1")
                with self.subTest(case=name, order=order[0]):
                    self.assertEqual(covisible_stub_crossings(svg, logical_free_x(cat, "SDP-1")), [])
                    self.assertEqual(covisible_track_clashes(svg), [])
                renders.append(re.sub(r"<title>[^<]*</title>|data-[a-z]+=\"R-\d+\"", "", "\n".join(sorted(re.findall(r'<path class="ln[^"]*" d="[^"]*"', svg)))))
            self.assertEqual(len(set(renders)), 1, f"{name}: routes depend on relationship order")

    def test_fan_out_into_one_gutter_shares_attachment_and_first_run(self) -> None:
        # D36 on the fixture: the out-edges of one box share their first point and their first run (the stub down
        # to the out-run and the out-run's y); out-edges that go on into the same gutter share the run to it too.
        catalog = load_catalog(FIXTURE)
        seen = 0
        for sdp in generate_diagram.sdps(catalog):
            for render in (logical_svg, deployment_svg):
                by_source: dict = {}
                for source, _t, pts in edge_polylines(render(catalog, sdp["uid"])):
                    by_source.setdefault(source, []).append(pts)
                for source, routes in sorted(by_source.items()):
                    if len(routes) < 2:
                        continue
                    self.assertEqual(len({pts[0] for pts in routes}), 1, (sdp["uid"], source))
                    self.assertEqual(len({pts[1] for pts in routes}), 1, (sdp["uid"], source))
                    gutters: dict = {}
                    for pts in routes:
                        if len(pts) >= 5:  # down, across to a gutter or channel, then along it
                            gutters.setdefault(pts[2][0], []).append(pts)
                    for x, group in sorted(gutters.items()):
                        if len(group) >= 2:
                            seen += 1
                            self.assertEqual(len({tuple(pts[:3]) for pts in group}), 1, (sdp["uid"], source, x))
        self.assertGreater(seen, 0, "the fixture must have a box with two out-edges into one gutter")

    def test_row_gaps_grow_only_with_covisible_density(self) -> None:
        # D35 growth bound: 16 boxes in one band, 160 edges i -> i + k (k = 1..10, mod 16), so every box has 20 edges
        # and the largest set of pairwise co-visible edges is 20. No row gap may exceed 20 * pitch + 2 * pad.
        uids = [f"P-{i:02d}" for i in range(16)]
        objects = [component(u, u) for u in uids] + [pattern({"G": uids})]
        for entry in objects[-1]["serviceGroups"][0]["deployableObjects"]:
            entry["diagramTier"] = "application"
        edges = [(uids[i], uids[(i + k) % 16]) for k in range(1, 11) for i in range(16)]
        objects += [relationship(f"R-{n:03d}", a, b, "x") for n, (a, b) in enumerate(edges)]
        degree: dict = {}
        for a, b in edges:
            degree[a] = degree.get(a, 0) + 1
            degree[b] = degree.get(b, 0) + 1
        self.assertEqual((len(edges), max(degree.values())), (160, 20))
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        svg = logical_svg(cat, "SDP-1")
        self.assertEqual(len(edge_polylines(svg)), 160)
        # Plus the D37 label bands a gap reserves at its top and bottom (one label row each here); they are not tracks.
        bound = 20 * generate_diagram.TRACK_PITCH + 2 * generate_diagram.LOGICAL_TRACK_PAD + 2 * generate_diagram.LABEL_BAND
        rows = sorted({y for _x, y, _w, _h in node_rects(svg).values()})
        self.assertEqual(len(rows), 4)
        for upper, lower in zip(rows, rows[1:]):
            self.assertLessEqual(lower - upper - generate_diagram.LOGICAL_BOX_H, bound, (upper, lower))
        band_y, band_h = (int(v) for v in re.search(r'<rect class="band" x="\d+" y="(\d+)" width="\d+" height="(\d+)"', svg).groups())
        self.assertLessEqual(rows[0] - band_y, bound)  # the gap above the first row
        self.assertLessEqual(band_y + band_h - rows[-1] - generate_diagram.LOGICAL_BOX_H, bound)  # and below the last
        self.assertEqual(side_violations(svg), [])
        self.assertEqual(covisible_track_clashes(svg), [])
        self.assertEqual(edges_hitting_foreign_boxes(svg), [])

    def test_edge_runs_stay_in_free_bands_and_channels(self) -> None:
        """Comb routing: vertical runs are stubs inside a lane or channels right of every target and left of the
        outside lane; horizontal runs never cross a target label, group header or lane caption area."""
        catalog = load_catalog(FIXTURE)
        for sdp in generate_diagram.sdps(catalog):
            svg = deployment_svg(catalog, sdp["uid"])
            rect = r'<rect class="%s" x="(-?\d+)" y="(-?\d+)" width="(\d+)" height="(\d+)"'
            targets, groups, lanes = ([tuple(int(v) for v in m) for m in re.findall(rect % cls, svg)] for cls in ("tgt", "grp", "zl"))
            outside = re.search(rect % "lane", svg)
            lane_left = int(outside.group(1)) if outside else math.inf
            stack_right = max(x + w for x, _y, w, _h in targets)
            heads = []  # caption areas: from the top of a target, group or lane to its first child
            for x, y, w, h in targets:  # the label; the band below it carries the first group's container ends
                heads.append((x, x + w, y, y + generate_diagram.DEPLOY_TARGET_HEAD))
            for x, y, w, h in groups:
                inner = [l for l in lanes if x < l[0] < x + w and y < l[1] < y + h]
                # a data store container (D45) has no lanes; its caption and type chip fill the top 44 px
                heads.append((x, x + w, y, min(l[1] for l in inner) if inner else min(y + h, y + 44)))
            for x, y, w, h in lanes:
                heads.append((x, x + w, y, y + generate_diagram.DEPLOY_LANE_HEAD))
            for _s, _t, pts in edge_polylines(svg):
                for (ax, ay), (bx, by) in zip(pts, pts[1:]):
                    if ax == bx:
                        in_lane = any(x < ax < x + w and y < min(ay, by) and max(ay, by) < y + h + generate_diagram.DEPLOY_PAD for x, y, w, h in lanes)
                        beside = any(x - generate_diagram.DEPLOY_PAD < ax < x for x, _y, _w, _h in groups)  # left-border container end
                        in_outside = bool(outside) and lane_left < ax < lane_left + int(outside.group(3))
                        self.assertTrue(in_lane or beside or in_outside or stack_right < ax < lane_left, f"vertical run at x={ax} is neither a stub nor a channel")
                    elif ay == by:
                        for x0, x1, y0, y1 in heads:
                            self.assertFalse(min(ax, bx) < x1 and x0 < max(ax, bx) and y0 <= ay <= y1, f"run at y={ay} crosses a caption area")

    def _assert_runs_clean(self, svg: str) -> None:
        """D35, D36: every edge leaves its source's bottom and enters its target's top; co-visible edges (sharing an
        endpoint) never share a track outside their fan bundle; co-visible horizontal runs closer than DEPLOY_LEVEL
        in y are DEPLOY_LEVEL apart in x; and no run crosses the stub of a co-visible edge (channels, and the lane
        gutters same-lane edges use, are the verticals a run may cross). A stub is the first or last segment of an
        edge; every middle vertical is a channel or a gutter. Edges that share no endpoint may share a track (D35)."""
        self.assertEqual(side_violations(svg), [])
        self.assertEqual(covisible_track_clashes(svg), [])
        targets = [tuple(int(v) for v in m) for m in re.findall(r'<rect class="tgt" x="(-?\d+)" y="(-?\d+)" width="(\d+)" height="(\d+)"', svg)]
        outside = re.search(r'<rect class="lane" x="(-?\d+)"', svg)
        stack_right = max([x + w for x, _y, w, _h in targets], default=0)
        lane_left = int(outside.group(1)) if outside else math.inf
        edges = edge_polylines(svg)
        verticals, horizontals = [], []
        for number, (_s, _t, pts) in enumerate(edges):
            for k, ((ax, ay), (bx, by)) in enumerate(zip(pts, pts[1:])):
                if ax == bx and ay != by and k in (0, len(pts) - 2):
                    verticals.append((ax, min(ay, by), max(ay, by), number))
                elif ay == by and ax != bx:
                    horizontals.append((ay, min(ax, bx), max(ax, bx), number))

        def covisible(n1: int, n2: int) -> bool:
            return n1 != n2 and bool({edges[n1][0], edges[n1][1]} & {edges[n2][0], edges[n2][1]})

        for i, (y, x0, x1, n1) in enumerate(horizontals):
            for y2, a0, a1, n2 in horizontals[i + 1 :]:
                if covisible(n1, n2) and 0 < abs(y - y2) < generate_diagram.DEPLOY_LEVEL:
                    self.assertGreaterEqual(max(a0 - x1, x0 - a1), generate_diagram.DEPLOY_LEVEL, f"horizontal runs too close at y={y} and y={y2}")
        for y, x0, x1, n1 in horizontals:
            for x, y0, y1, n2 in verticals:
                if covisible(n1, n2) and not (stack_right < x < lane_left) and x0 < x < x1 and y0 < y < y1:
                    self.fail(f"run of edge {n1} at y={y} crosses the stub of edge {n2} at x={x}")

    def test_hub_with_many_inbound_edges_has_clean_runs(self) -> None:
        names = [f"P-{k:02d}" for k in range(20)]
        objects = [component(u, u) for u in names] + [component("HUB-1", "Hub"), pattern({"G": names + ["HUB-1"]})]
        objects += [relationship(f"R-{k:02d}", u, "HUB-1", "calls") for k, u in enumerate(names)]
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        svg = deployment_svg(cat, "SDP-1")
        xml.dom.minidom.parseString(svg)
        self.assertEqual(len(edge_polylines(svg)), 20)
        self._assert_runs_clean(svg)
        self.assertEqual(edges_hitting_foreign_boxes(svg), [])
        self.assertEqual(len({pts[-1] for _s, _t, pts in edge_polylines(svg)}), 1, "D36: the hub's in-edges share one point")
        for sdp in generate_diagram.sdps(load_catalog(FIXTURE)):
            self._assert_runs_clean(deployment_svg(load_catalog(FIXTURE), sdp["uid"]))

    def test_two_edges_leaving_one_container_share_attachment_and_out_run(self) -> None:
        objects = [
            plain("RTC-1", "runtime_service", "Cluster"),
            component("P-1", "Alpha"),
            component("X-1", "Xray"),
            component("Y-1", "Yankee"),
            pattern({"G": ["P-1", "RTC-1"], "H": ["X-1"], "I": ["Y-1"]}),
            relationship("R-1", "RTC-1", "X-1", "one"),
            relationship("R-2", "RTC-1", "Y-1", "two"),
        ]
        objects[4]["serviceGroups"][0]["substrate"] = "RTC-1"
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        svg = deployment_svg(cat, "SDP-1")
        paths = edge_polylines(svg)
        self.assertEqual(len(paths), 2)
        self.assertEqual(paths[0][2][:2], paths[1][2][:2])  # D36: one attachment point and one out-run
        group = re.search(r'<g class="group[^"]*" data-id="RTC-1"[^>]*>.*?<rect class="grp" x="(\d+)" y="(\d+)" width="(\d+)" height="(\d+)"', svg, re.S)
        gx, gy, gw, gh = (int(group.group(i)) for i in range(1, 5))
        for _s, _t, pts in paths:
            px, py = pts[0]
            self.assertTrue(gx <= px <= gx + gw and abs(py - (gy + gh)) < 0.11, "start lies on the container's bottom border")
        self._assert_runs_clean(svg)

    def test_placed_substrate_of_empty_group_stays_in_its_drawn_group(self) -> None:
        objects = [plain("RTC-1", "runtime_service", "Cluster"), component("P-1", "Alpha"), pattern({"A": ["P-1", "RTC-1"], "B": []})]
        objects[2]["serviceGroups"][1]["substrate"] = "RTC-1"
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        svg = deployment_svg(cat, "SDP-1")
        xml.dom.minidom.parseString(svg)
        self.assertNotIn('class="stray"', svg)
        lane = re.search(r'<g class="zlane".*?</g>\n</g>', svg, re.S).group(0)
        self.assertIn('data-id="P-1"', lane)
        self.assertIn('data-id="RTC-1"', lane)
        self.assertIn("Service groups recorded with no objects", svg)

    def test_outside_lane_in_deployment(self) -> None:
        catalog = load_catalog(FIXTURE)
        model = generate_diagram.build_diagram_model(catalog, catalog[FIXTURE_SDP], False)
        outer = [n for n in model.deployment_nodes if n.outside]
        self.assertTrue(outer)
        deployment = deployment_svg(catalog, FIXTURE_SDP)
        self.assertIn("External interactions", deployment)
        target_right = max(int(x) + int(w) for x, w in re.findall(r'<rect class="tgt" x="(\d+)" y="\d+" width="(\d+)"', deployment))
        rects = node_rects(deployment)
        logical = logical_svg(catalog, FIXTURE_SDP)
        for node in outer:
            self.assertGreater(rects[node.uid][0], target_right)
            if node.caption:
                self.assertIn(xml_escape(node.caption), deployment)
                self.assertIn(xml_escape(node.caption), logical)

    def test_deployment_order_independent_of_insertion_order(self) -> None:
        catalog = load_catalog(FIXTURE)
        for uid in (FIXTURE_SDP, "FXSDP00003-0001"):
            self.assertEqual(deployment_svg(catalog, uid), deployment_svg(dict(reversed(list(catalog.items()))), uid))

    def test_large_deployment_svg_valid_fast(self) -> None:
        import time

        catalog = load_catalog(FIXTURE)
        started = time.monotonic()
        svg = deployment_svg(catalog, "FXSDP00003-0001")
        self.assertLess(time.monotonic() - started, 30)
        xml.dom.minidom.parseString(svg)

    def test_edge_stroke_classes(self) -> None:
        objects = [component(f"C-{n}", n) for n in "ABCD"] + [pattern({"G": ["C-A", "C-B", "C-C", "C-D"]})]
        objects += [
            relationship("R-ASYNC", "C-A", "C-B", "a"),
            relationship("R-EVENT", "C-B", "C-C", "e"),
            relationship("R-SYNC", "C-C", "C-D", "s"),
            relationship("R-NONE", "C-D", "C-A", "n"),
        ]
        objects[5]["direction"] = "asynchronous"
        objects[6]["direction"] = "event"
        objects[7]["direction"] = "synchronous"
        classes = edge_classes(svg_for(objects))
        self.assertIn("dashed", classes[("C-A", "C-B")])
        self.assertIn("dotted", classes[("C-B", "C-C")])
        self.assertEqual(classes[("C-C", "C-D")], "ln")
        self.assertEqual(classes[("C-D", "C-A")], "ln")
        self.assertNotIn("dashed", classes[("C-C", "C-D")])
        self.assertNotIn("dotted", classes[("C-D", "C-A")])
        deployment = svg_for(objects, view="deployment")
        self.assertIn("dashed", edge_classes(deployment)[("C-A", "C-B")])

    def test_flow_arrowheads(self) -> None:
        names = "ABCDEFGH"
        objects = [component(f"C-{n}", n) for n in names] + [pattern({"G": [f"C-{n}" for n in names]})]
        flows = {("A", "B"): "inbound", ("C", "D"): "bidirectional", ("E", "F"): "outbound", ("G", "H"): None}
        for index, ((source, target), flow) in enumerate(flows.items()):
            rel = relationship(f"R-{index}", f"C-{source}", f"C-{target}", source)
            if flow:
                rel["flow"] = flow
            objects.append(rel)
        svg = svg_for(objects)
        paths = edge_paths(svg)
        start_marker, end_marker = 'marker-start="url(#lg-start)"', 'marker-end="url(#lg-end)"'
        self.assertIn(start_marker, paths[("C-A", "C-B")])
        self.assertNotIn(end_marker, paths[("C-A", "C-B")])
        self.assertIn(start_marker, paths[("C-C", "C-D")])
        self.assertIn(end_marker, paths[("C-C", "C-D")])
        self.assertIn(end_marker, paths[("C-E", "C-F")])
        self.assertNotIn(start_marker, paths[("C-E", "C-F")])
        self.assertIn(end_marker, paths[("C-G", "C-H")])
        self.assertNotIn(start_marker, paths[("C-G", "C-H")])
        self.assertIn('id="lg-start"', svg)
        self.assertIn('id="lg-end"', svg)

    def test_unknown_flow_warning(self) -> None:
        objects = [component("C-A", "A"), component("C-B", "B"), pattern({"G": ["C-A", "C-B"]})]
        rel = relationship("REL-X", "C-A", "C-B", "sideways")
        rel["flow"] = "sideways"
        objects.append(rel)
        model = model_of(objects)
        self.assertIn("unknown flow 'sideways' on REL-X", model.warnings)
        svg = svg_for(objects)
        self.assertIn('marker-end="url(#lg-end)"', edge_paths(svg)[("C-A", "C-B")])
        self.assertNotIn('marker-start="url(#lg-start)"', edge_paths(svg)[("C-A", "C-B")])

    def test_labels_show_with_the_edge_and_callout_on_hover(self) -> None:
        # D37: no permanent labels whatever the edge count; two labels per edge, shown by direction; callout on hover.
        def chain(count: int) -> str:
            objects = [component(f"C-{n}", f"N{n}") for n in range(count + 1)]
            objects.append(pattern({"G": [f"C-{n}" for n in range(count + 1)]}))
            for n in range(count):
                rel = relationship(f"R-{n}", f"C-{n}", f"C-{n + 1}", f"rel {n}")
                if n == 0:
                    rel["technology"] = "HTTPS"
                objects.append(rel)
            return svg_for(objects)

        for count in (3, 9):
            svg = chain(count)
            self.assertEqual(svg.count('class="lb lb-s"'), count)
            self.assertEqual(svg.count('class="lb lb-t"'), count)
            self.assertEqual(svg.count('<text class="callout"'), count)
        self.assertRegex(svg, r'<tspan class="tech" x="[\d.]+" dy="14">HTTPS</tspan>')
        self.assertRegex(svg, r'<text class="callout"[^>]*>rel 0<tspan class="tech"> / HTTPS</tspan></text>')  # the callout keeps one line
        self.assertIn(".lb .tech{font-weight:400}", svg)
        self.assertIn(".lb{display:none}", svg)
        self.assertIn(".edge.on.out .lb-t,.edge.on.in .lb-s{display:inline}", svg)
        self.assertIn(".callout{display:none;", svg)
        self.assertIn(".edge:hover .callout{display:inline}", svg)
        self.assertNotIn(".edge:hover .lb", svg)
        self.assertIn("<title>N0 rel 0 N1</title>", svg)
        self.assertFalse(hasattr(generate_diagram, "LABEL_LIMIT"))
        self.assertFalse(hasattr(generate_diagram, "_polyline_mid"))

    @staticmethod
    def _label_elements(svg: str) -> list:
        """One dict per label element (lb-s, lb-t, loop) with its box by the _label_mid metrics (6.2 px a character, 14 px tall)."""
        found = []
        for source, target, body in re.findall(r'<g class="edge" data-from="([^"]*)" data-to="([^"]*)">(.*?)</g>', svg, re.S):
            # An edge through an edge device chain (AC8) has one path per piece; their points follow each other.
            pts = [
                (float(a), float(b))
                for d in re.findall(r'<path class="ln[^"]*"(?: data-via="[^"]*")? d="([^"]*)"', body)
                for a, b in re.findall(r"[ML]([\d.-]+) ([\d.-]+)", d)
            ]
            for kind, x, base, anchor, text in re.findall(r'<text class="lb lb-([st])" x="([\d.]+)" y="([\d.]+)" text-anchor="(start|end)">(.*?)</text>', body):
                lines = [xml_unescape(t) for t in re.findall(r"<tspan[^>]*>(.*?)</tspan>", text)]
                w = max(len(t) for t in lines) * 6.2 + 4
                found.append(
                    {
                        "source": source, "target": target, "loop": source == target, "kind": kind, "x": float(x), "pts": pts, "anchor": anchor,
                        "box": ((float(x) - 2) if anchor == "start" else (float(x) - w + 2), float(base) - 10, w, 14 * len(lines)),
                        "text": " / ".join(lines), "lines": lines,
                    }
                )
            m = re.search(r'<text class="callout" x="([\d.]+)" y="([\d.]+)" text-anchor="middle">(.*?)</text>', body)
            if m:
                full = len(xml_unescape(re.sub(r"<[^>]*>", "", m.group(3))))
                width = full * generate_diagram.CALLOUT_CHAR_W + 6
                found.append(
                    {
                        "source": source, "target": target, "loop": source == target, "kind": "callout", "x": float(m.group(1)), "pts": pts,
                        "box": (float(m.group(1)) - width / 2, float(m.group(2)) - 10, width, 18), "text": xml_unescape(re.sub(r"<[^>]*>", "", m.group(3))),
                    }
                )
        return found

    @staticmethod
    def _gap(px: float, py: float, box: tuple) -> float:
        dx = max(box[0] - px, 0, px - (box[0] + box[2]))
        dy = max(box[1] - py, 0, py - (box[1] + box[3]))
        return dx + dy

    @staticmethod
    def _captions(svg: str) -> list:
        return [
            (float(x), float(y) - 11, len(xml_unescape(text)) * 7 + 4, 12)
            for _cls, x, y, text in re.findall(r'<text class="(bl|ll|zc|gl|gc|tl)" x="([\d.]+)" y="([\d.]+)">([^<]*)</text>', svg)
        ]

    def _assert_labels_clean(self, svg: str) -> None:
        elements = self._label_elements(svg)
        labels = [el for el in elements if el["kind"] != "callout"]
        nodes = node_rects(svg)
        captions = self._captions(svg)
        width, height = (int(v) for v in re.search(r'viewBox="0 0 (\d+) (\d+)"', svg).groups())
        borders = [
            tuple(float(v) for v in m)
            for m in re.findall(r'<rect class="(?:tgt|grp|zl|band|lane)" x="([\d.-]+)" y="([\d.-]+)" width="([\d.]+)" height="([\d.]+)"', svg)
        ]
        for el in labels:  # no label text on a node box or a caption
            for box in list(nodes.values()) + captions:
                self.assertEqual(generate_diagram._overlap(el["box"], box), 0, (el["text"], el["box"], box))
        for el in labels:  # R1, R2: inside the figure, across no container, zone, target, band or lane border, on no vertical track
            x, y, w, h = el["box"]
            self.assertTrue(0 <= x and x + w <= width and 0 <= y and y + h <= height, (el["text"], el["box"], width, height))
            for bx, by, bw, bh in borders:
                inside = bx <= x and x + w <= bx + bw and by <= y and y + h <= by + bh
                self.assertTrue(inside or generate_diagram._overlap(el["box"], (bx, by, bw, bh)) == 0, (el["text"], el["box"], (bx, by, bw, bh)))
            for other in elements:  # every vertical segment of every route: tracks (middle) and stubs (first and last)
                for (ax, ay), (bx2, by2) in zip(other["pts"], other["pts"][1:]):
                    if ax == bx2:
                        self.assertFalse(x < ax < x + w and min(ay, by2) < y + h and y < max(ay, by2), (el["text"], el["box"], ax, ay, by2))
        for el in labels:  # R1 (round 3): no horizontal route segment runs through a label
            x, y, w, h = el["box"]
            for other in elements:
                for (ax, ay), (bx2, by2) in zip(other["pts"], other["pts"][1:]):
                    if ay == by2 and ax != bx2:
                        self.assertFalse(y < ay < y + h and min(ax, bx2) < x + w and x < max(ax, bx2), (el["text"], el["box"], ay, ax, bx2))
        for curve in re.findall(r'<path class="ln[^"]*" d="M([\d.-]+) ([\d.-]+) C([\d.-]+) ([\d.-]+) ([\d.-]+) ([\d.-]+) ([\d.-]+) ([\d.-]+)"', svg):
            x0, y0, x1, y1, x2, y2, x3, y3 = (float(v) for v in curve)  # a self-loop curve: no label box on it (D37 R2)
            for i in range(101):
                t = i / 100
                px = (1 - t) ** 3 * x0 + 3 * (1 - t) ** 2 * t * x1 + 3 * (1 - t) * t * t * x2 + t ** 3 * x3
                py = (1 - t) ** 3 * y0 + 3 * (1 - t) ** 2 * t * y1 + 3 * (1 - t) * t * t * y2 + t ** 3 * y3
                for el in labels:
                    bx, by, bw, bh = el["box"]
                    self.assertFalse(bx <= px <= bx + bw and by <= py <= by + bh, ("label on a loop curve", el["text"], el["box"], (px, py)))
        for el in elements:  # callouts keep clear of node boxes and captions (loop callouts also of visible labels, below)
            if el["kind"] == "callout" and not el["loop"]:
                for box in list(nodes.values()) + captions:
                    self.assertEqual(generate_diagram._overlap(el["box"], box), 0, ("callout", el["text"], box))
        for uid in sorted(nodes):
            shown = [
                el["box"]
                for el in labels
                if (el["loop"] and el["source"] == uid)
                or (not el["loop"] and ((el["source"] == uid and el["kind"] == "t") or (el["target"] == uid and el["kind"] == "s")))
            ]
            for el in elements:  # R3: a loop's callout avoids node boxes, captions and every label shown with its box
                if el["kind"] == "callout" and el["loop"] and el["source"] == uid:
                    for box in shown + list(nodes.values()) + captions:
                        self.assertEqual(generate_diagram._overlap(el["box"], box), 0, ("loop callout", el["text"], box))
            # AC22: for every box, the labels shown when it is selected are pairwise disjoint.
            for i, a in enumerate(shown):
                for b in shown[i + 1 :]:
                    self.assertEqual(generate_diagram._overlap(a, b), 0, (uid, a, b))
        # Each stub label is a label band from its own end's attachment point (vertically), one row more per
        # same-pair sibling and past the loop rise of a target with self-loops; it starts 5 px inside its own box.
        pair_count: dict = {}
        for el in labels:
            if not el["loop"] and el["kind"] == "s":
                pair_count[(el["source"], el["target"])] = pair_count.get((el["source"], el["target"]), 0) + 1
        loops_of: dict = {}
        for el in labels:
            if el["loop"]:
                loops_of[el["source"]] = loops_of.get(el["source"], 0) + 1
        # AC9: with every label shown, the target-end labels entering one box from different sources through
        # different entrances are pairwise disjoint (each entrance has its own block of rows, stacked from the box
        # upward in entrance order). Labels through one entrance share its rows by D37 and show one box at a time.
        into = [el for el in labels if not el["loop"] and el["kind"] == "t"]
        for i, a in enumerate(into):
            for b in into[i + 1 :]:
                if a["target"] == b["target"] and a["source"] != b["source"] and a["pts"][-1][0] != b["pts"][-1][0]:
                    self.assertEqual(generate_diagram._overlap(a["box"], b["box"]), 0, ("into one box", a["target"], a["text"], b["text"]))
        slot_pair_count: dict = {}
        for el in into:
            sk = (el["source"], el["target"], el["pts"][-1][0])
            slot_pair_count[sk] = slot_pair_count.get(sk, 0) + 1
        blocks: dict = {}  # (target, entrance x) -> rows of that entrance's block
        for el in into:
            key = (el["target"], el["pts"][-1][0])
            blocks[key] = max(blocks.get(key, 0), slot_pair_count[(el["source"], el["target"], el["pts"][-1][0])])
        for el in labels:
            if el["loop"]:
                continue
            end = el["pts"][0] if el["kind"] == "s" else el["pts"][-1]
            two_line = any(  # the row height in effect: two-line rows where a labelled edge of the same gap records a technology
                len(o["lines"]) == 2 and not o["loop"] and o["kind"] == el["kind"] and (o["pts"][0] if o["kind"] == "s" else o["pts"][-1])[1] == end[1]
                for o in labels
            )
            count_here = slot_pair_count[(el["source"], el["target"], end[0])] if el["kind"] == "t" else pair_count[(el["source"], el["target"])]
            allowed = generate_diagram._pitch(two_line) * count_here
            if el["kind"] == "t":  # AC9: past the blocks of the box's lower entrances
                allowed += generate_diagram._pitch(two_line) * sum(n for (t, x), n in blocks.items() if t == el["target"] and x < end[0])
            if el["kind"] == "t" and loops_of.get(el["target"]):
                allowed += generate_diagram.LOOP_RISE + generate_diagram.LOOP_STEP * (loops_of[el["target"]] - 1)
                allowed += generate_diagram.LABEL_H * sum(1 for o in labels if o["loop"] and o["source"] == el["target"] and len(o["lines"]) == 2)
            self.assertLessEqual(self._gap(el["box"][0], end[1], el["box"]), allowed, el["text"])
            uid = el["source"] if el["kind"] == "s" else el["target"]
            if uid in nodes:
                nx, _ny, nw, _nh = nodes[uid]
                if end[0] > nx + nw / 2:
                    self.assertEqual((el["anchor"], el["x"]), ("start", nx + generate_diagram.LABEL_DX), el["text"])
                else:
                    self.assertEqual((el["anchor"], el["x"]), ("end", nx + nw - generate_diagram.LABEL_DX), el["text"])

    def test_callout_sits_on_the_line(self) -> None:
        for render, sdp in ((logical_svg, "FXSDP00002-0001"), (deployment_svg, "FXSDP00002-0001")):
            svg = render(load_catalog(FIXTURE), sdp)
            seen = 0
            for body in re.findall(r'<g class="edge"[^>]*>(.*?)</g>', svg, re.S):
                m = re.search(r'<text class="callout" x="([\d.]+)" y="([\d.]+)"', body)
                if not m:
                    continue
                seen += 1
                pts = [(float(a), float(b)) for a, b in re.findall(r"[ML]([\d.-]+) ([\d.-]+)", re.search(r'<path class="ln[^"]*" d="([^"]*)"', body).group(1))]
                if len(pts) < 2:
                    continue
                cx, cy = float(m.group(1)), float(m.group(2)) + 6
                on_line = any(
                    min(a[0], b[0]) - 0.1 <= cx <= max(a[0], b[0]) + 0.1 and min(a[1], b[1]) - 0.1 <= cy <= max(a[1], b[1]) + 0.1
                    for a, b in zip(pts, pts[1:])
                )
                self.assertTrue(on_line or "<path" in body, body)
            self.assertGreater(seen, 0)

    def test_labels_sit_by_their_own_end_without_collisions(self) -> None:
        catalog = load_catalog(FIXTURE)
        seen = 0
        for sdp in generate_diagram.sdps(catalog):
            for render in (logical_svg, deployment_svg):
                with self.subTest(sdp=sdp["uid"], view=render.__name__):
                    svg = render(catalog, sdp["uid"])
                    self._assert_labels_clean(svg)
                    seen += len(self._label_elements(svg))
                    self.assertEqual(svg, render(catalog, sdp["uid"]))
        self.assertGreater(seen, 0)

    def test_stacked_labels_for_one_ordered_pair(self) -> None:
        objects = [component("C-A", "A"), component("C-B", "B"), pattern({"G": ["C-A", "C-B"]})]
        objects += [relationship(f"R-{n}", "C-A", "C-B", f"rel {n}") for n in range(3)]
        for svg in (svg_for(objects), deployment_svg(load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects)), "SDP-1")):
            for kind in ("s", "t"):
                ys = [el["box"][1] for el in self._label_elements(svg) if el["kind"] == kind]
                self.assertEqual(len(ys), 3)
                self.assertEqual(len({round(y) for y in ys}), 3)
                self.assertGreaterEqual(min(b - a for a, b in zip(sorted(ys), sorted(ys)[1:])), generate_diagram.LABEL_BAND)
            self._assert_labels_clean(svg)

    def test_multi_listener_same_source_scales_linearly(self) -> None:
        # #508: when one source calls a target across N distinct listeners, each entrance block holds only the edges
        # entering through that entrance (O(N) rows), not the pair-wide multiplicity per entrance (O(N^2) rows).
        n_listeners = 12
        objects = [
            component("C-SRC", "Caller"),
            component("C-OTHER", "Other Caller"),
            component("C-TGT", "Target"),
        ]
        for k in range(n_listeners):
            objects.append(listener(f"LST-{k:02d}", "C-TGT", "https", 8000 + k, f"/v1/ep-{k}"))
        sdp = pattern({"G": ["C-SRC", "C-OTHER", "C-TGT"]})
        sdp["serviceGroups"][0]["deployableObjects"][0]["diagramTier"] = "presentation"
        sdp["serviceGroups"][0]["deployableObjects"][1]["diagramTier"] = "presentation"
        sdp["serviceGroups"][0]["deployableObjects"][2]["diagramTier"] = "application"
        objects.append(sdp)
        for k in range(n_listeners):
            rel = relationship(f"R-SRC-{k:02d}", "C-SRC", "C-TGT", f"call {k}")
            rel["technology"] = "HTTPS"
            rel["targetListener"] = f"LST-{k:02d}"
            objects.append(rel)
        # Second caller hitting entrance 1 twice verifies mixed-caller block sizing and non-overlap.
        for j in range(2):
            rel = relationship(f"R-OTH-{j:02d}", "C-OTHER", "C-TGT", f"other {j}")
            rel["technology"] = "HTTPS"
            rel["targetListener"] = "LST-01"
            objects.append(rel)
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        l_svg = logical_svg(cat, "SDP-1")
        d_svg = deployment_svg(cat, "SDP-1")
        # Before #508 fix, 12 listeners from one source reserved 12 * 12 * 32 = 4,608 px for target labels alone.
        for name, svg in (("logical", l_svg), ("deployment", d_svg)):
            with self.subTest(view=name):
                vb = [int(v) for v in re.search(r'viewBox="0 0 (\d+) (\d+)"', svg).groups()]
                self.assertLess(vb[1], 1500, f"{name} height regressed to quadratic blowup: {vb}")
                self._assert_labels_clean(svg)
        self.assertEqual(covisible_track_clashes(l_svg), [])
        self.assertEqual(edges_hitting_foreign_boxes(l_svg), [])
        self.assertEqual(side_violations(l_svg), [])

    def test_large_multi_listener_pattern_stays_compact(self) -> None:
        # #508 scale check: 28 placed objects across 3 zones and 101 relationships with multi-listener targets
        # (16, 13, 10 listeners) renders at a few thousand units instead of 14,000-20,000+.
        lmap = {
            "C-15": [f"L15-{k:02d}" for k in range(16)],
            "C-20": [f"L20-{k:02d}" for k in range(13)],
            "C-25": [f"L25-{k:02d}" for k in range(10)],
        }
        tiers = ("presentation", "application", "data", "utility")
        nodes = [
            generate_diagram.DiagramNode(
                uid=f"C-{i:02d}", name=f"Comp {i}", node_type="product_component", placed=True,
                band=tiers[min(3, i * 4 // 28)], listeners=lmap.get(f"C-{i:02d}", []),
            )
            for i in range(28)
        ]
        edges: list[generate_diagram.DiagramEdge] = []
        for src, tgt, lsts in (("C-05", "C-15", lmap["C-15"]), ("C-10", "C-20", lmap["C-20"]), ("C-15", "C-25", lmap["C-25"])):
            for k, lst in enumerate(lsts):
                edges.append(generate_diagram.DiagramEdge(source=src, target=tgt, label=f"op {k}", technology="HTTPS", target_listener=lst))
        for i in range(101 - len(edges)):
            edges.append(generate_diagram.DiagramEdge(source=f"C-{i % 28:02d}", target=f"C-{(i + 3) % 28:02d}", label=f"e{i}", technology="HTTPS"))
        lanes = [
            generate_diagram.DiagramLane(zone="Z1", name="Public", tier="presentation", members=[f"C-{i:02d}" for i in range(0, 9)]),
            generate_diagram.DiagramLane(zone="Z2", name="App", tier="application", members=[f"C-{i:02d}" for i in range(9, 19)]),
            generate_diagram.DiagramLane(zone="Z3", name="Data", tier="data", members=[f"C-{i:02d}" for i in range(19, 28)]),
        ]
        containers = [generate_diagram.DiagramContainer(uid="G1", caption="K8s", group="Main", target="AWS", members=[n.uid for n in nodes], lanes=lanes, drawn=True)]
        model = generate_diagram.DiagramModel(sdp_uid="SDP-1", nodes=nodes, deployment_nodes=nodes, edges=edges, containers=containers)
        l_svg = generate_diagram.render_logical_svg(model)
        d_svg = generate_diagram.render_deployment_svg(model)
        l_h = int(re.search(r'viewBox="0 0 \d+ (\d+)"', l_svg).group(1))
        d_h = int(re.search(r'viewBox="0 0 \d+ (\d+)"', d_svg).group(1))
        self.assertLess(l_h, 5000, f"logical view too tall: {l_h}")
        self.assertLess(d_h, 6000, f"deployment view too tall: {d_h}")
        self.assertEqual(l_svg, generate_diagram.render_logical_svg(model))
        self.assertEqual(d_svg, generate_diagram.render_deployment_svg(model))

    def test_dense_target_end_labels_do_not_intersect_entrance_stubs(self) -> None:
        # #511: 16 entrances at TRACK_PITCH (5 px) used to force a 4-character clipped lb-t over a stub by ~2 px.
        n = 16
        objects = [component("C-SRC", "Caller"), component("C-TGT", "Target")]
        for k in range(n):
            objects.append(listener(f"LST-{k:02d}", "C-TGT", "https", 8000 + k, f"/v1/ep-{k}"))
        sdp = pattern({"G": ["C-SRC", "C-TGT"]})
        sdp["serviceGroups"][0]["deployableObjects"][0]["diagramTier"] = "presentation"
        sdp["serviceGroups"][0]["deployableObjects"][1]["diagramTier"] = "application"
        objects.append(sdp)
        for k in range(n):
            rel = relationship(f"R-{k:02d}", "C-SRC", "C-TGT", f"op {k}")
            rel["technology"] = "HTTPS"
            rel["targetListener"] = f"LST-{k:02d}"
            objects.append(rel)
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        left, width = 840, generate_diagram.LOGICAL_BOX_W
        stubs = tuple(left + generate_diagram.ATTACH_FIRST + k * generate_diagram.TRACK_PITCH for k in range(n))
        x, anchor, limit = generate_diagram._stub_side(left, width, stubs[-1], stubs[:-1])
        box = generate_diagram._label_box_at(
            x, 0, generate_diagram.DiagramEdge("A", "T", label="op 15", technology="HTTPS"), limit, anchor
        )
        bx, _by, bw, _bh = box
        for stub in stubs:
            self.assertFalse(bx < stub < bx + bw, (limit, box, stub))
        for name, svg in (("logical", logical_svg(cat, "SDP-1")), ("deployment", deployment_svg(cat, "SDP-1"))):
            with self.subTest(view=name):
                labels = [el for el in self._label_elements(svg) if el["kind"] == "t"]
                stub_segs = []
                for el in labels:
                    for (ax, ay), (bx2, by2) in reversed(list(zip(el["pts"], el["pts"][1:]))):
                        if ax == bx2:
                            stub_segs.append((ax, ay, by2))
                            break
                hits = []
                for el in labels:
                    x0, y0, w, h = el["box"]
                    for stub_x, ay, by2 in stub_segs:
                        if x0 < stub_x < x0 + w and min(ay, by2) < y0 + h and y0 < max(ay, by2):
                            hits.append((el["text"], el["box"], stub_x, ay, by2))
                self.assertEqual(hits, [], f"{name} lb-t boxes intersect entrance stubs: {hits}")

    def test_label_text_is_clipped_to_the_box_width(self) -> None:
        objects = [component("C-A", "A"), component("C-B", "B"), pattern({"G": ["C-A", "C-B"]})]
        rel = relationship("R-1", "C-A", "C-B", "a very long label that keeps going and going forever and ever")
        rel["technology"] = "PostgreSQL wire protocol"
        objects.append(rel)
        svg = svg_for(objects)
        for el in self._label_elements(svg):
            if el["kind"] == "callout":
                continue
            self.assertLessEqual(el["box"][2], generate_diagram.LOGICAL_BOX_W - 10)
            self.assertEqual(len(el["lines"]), 2)  # D37 two-line amendment: each line is clipped on its own
            self.assertTrue(all(line.endswith("...") for line in el["lines"]), el["lines"])
            self.assertEqual(el["box"][3], generate_diagram.LABEL_ROW)
        self.assertIn(">a very long label that keeps going and going forever and ever<tspan class=\"tech\"> / PostgreSQL wire protocol</tspan></text>", svg)  # the callout keeps the full single line
        self.assertIn('<tspan class="tech" x="', svg)

    def test_two_line_labels_and_row_heights(self) -> None:
        # D37 two-line amendment (AC35): phrase then technology, one line without a technology, 28 px rows only where a
        # labelled edge of the gap records a technology, 14 px rows otherwise.
        self.assertEqual((generate_diagram.LABEL_ROW, generate_diagram.LABEL_H), (28, 14))
        self.assertEqual((generate_diagram._row_h(True), generate_diagram._row_h(False)), (28, 14))
        self.assertEqual(generate_diagram._pitch(True) - generate_diagram._pitch(False), 14)

        def build(techs: list) -> list:
            objects = [component("C-A", "A"), component("C-B", "B"), pattern({"G": ["C-A", "C-B"]})]
            for n, tech in enumerate(techs):
                rel = relationship(f"R-{n}", "C-A", "C-B", f"rel {n}")
                if tech:
                    rel["technology"] = tech
                objects.append(rel)
            return objects

        def render(objects: list, view: Any) -> str:
            return svg_for(objects) if view is logical_svg else deployment_svg(load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects)), "SDP-1")

        def height(svg: str) -> int:
            return int(re.search(r'viewBox="0 0 \d+ (\d+)"', svg).group(1))

        for view in (logical_svg, deployment_svg):
            with self.subTest(view=view.__name__):
                plain = render(build([None, None, None]), view)
                mixed = render(build(["HTTPS", None, "gRPC"]), view)
                for svg in (plain, mixed):
                    self._assert_labels_clean(svg)
                    xml.dom.minidom.parseString(svg)
                # no technology anywhere: one line, 14 px boxes, rows 18 px apart (LABEL_BAND)
                for el in self._label_elements(plain):
                    if el["kind"] != "callout":
                        self.assertEqual((len(el["lines"]), el["box"][3]), (1, 14))
                        self.assertNotIn('class="tech"', re.search(r'<text class="lb lb-%s"[^>]*>(.*?)</text>' % el["kind"], plain).group(0))
                for kind in ("s", "t"):
                    ys = sorted(el["box"][1] for el in self._label_elements(plain) if el["kind"] == kind)
                    self.assertEqual([b - a for a, b in zip(ys, ys[1:])], [generate_diagram.LABEL_BAND] * 2)
                # a technology in the gap: its edges carry phrase then technology, the others one line, rows 32 px apart
                lines = {el["text"].split(" / ")[0]: el["lines"] for el in self._label_elements(mixed) if el["kind"] == "s"}
                self.assertEqual(lines, {"rel 0": ["rel 0", "HTTPS"], "rel 1": ["rel 1"], "rel 2": ["rel 2", "gRPC"]})
                for kind in ("s", "t"):
                    ys = sorted(el["box"][1] for el in self._label_elements(mixed) if el["kind"] == kind)
                    self.assertEqual([b - a for a, b in zip(ys, ys[1:])], [generate_diagram._pitch(True)] * 2)
                self.assertIn('<tspan class="tech" x="', mixed)
                self.assertRegex(mixed, r'<tspan x="[\d.]+" dy="0">rel 0</tspan><tspan class="tech" x="[\d.]+" dy="14">HTTPS</tspan>')
                # the figure grows by the extra 14 px per band row, top and bottom bands, within the 10 px grid
                growth = height(mixed) - height(plain)
                self.assertTrue(2 * 3 * 14 - 10 < growth < 2 * 3 * 14 + 10, growth)
                self.assertEqual(mixed, render(build(["HTTPS", None, "gRPC"]), view))

    def test_each_label_line_is_clipped_on_its_own_and_loops_follow_the_rule(self) -> None:
        objects = [component("C-A", "A"), component("C-B", "B"), pattern({"G": ["C-A", "C-B"]})]
        rel = relationship("R-1", "C-A", "C-B", "short")
        rel["technology"] = "PostgreSQL wire protocol over a very long tunnel"
        loop = relationship("R-2", "C-A", "C-A", "retries failed payments after waiting")
        loop["technology"] = "Kafka"
        objects += [rel, loop]
        svg = svg_for(objects)
        self._assert_labels_clean(svg)
        ends = [el for el in self._label_elements(svg) if el["kind"] in ("s", "t") and not el["loop"]]
        for el in ends:
            self.assertEqual(el["lines"][0], "short")  # the short phrase is not clipped by the long technology
            self.assertTrue(el["lines"][1].endswith("..."), el["lines"])
        loops = [el for el in self._label_elements(svg) if el["loop"] and el["kind"] != "callout"]
        self.assertEqual(len(loops), 1)
        self.assertEqual(len(loops[0]["lines"]), 2)
        self.assertEqual((loops[0]["lines"][1], loops[0]["box"][3]), ("Kafka", 28))

    def _shape(self, name: str) -> list:
        def tier(objects: list, tiers: dict) -> list:
            sdp = next(o for o in objects if o["type"] == "software_deployment_pattern")
            for entry in sdp["serviceGroups"][0]["deployableObjects"]:
                entry["diagramTier"] = tiers[entry["ref"]]
            return objects

        if name == "hub12in":
            srcs = [f"S-{k:02d}" for k in range(12)]
            objects = [component(u, u) for u in srcs] + [component("H-1", "Hub"), pattern({"G": srcs + ["H-1"]})]
            objects += [relationship(f"R-{k:02d}", u, "H-1", f"rel {k}") for k, u in enumerate(srcs)]
            return tier(objects, {**{u: "presentation" for u in srcs}, "H-1": "application"})
        if name == "hub8out":
            tgts = [f"T-{k:02d}" for k in range(8)]
            objects = [component(u, u) for u in tgts] + [component("H-1", "Hub"), pattern({"G": ["H-1"] + tgts})]
            objects += [relationship(f"R-{k:02d}", "H-1", u, f"writes {k}") for k, u in enumerate(tgts)]
            return tier(objects, {**{u: "data" for u in tgts}, "H-1": "application"})
        if name == "zone3in":
            objects = [component(u, u) for u in ("C-A", "C-B", "C-C", "C-X")] + [pattern({"G": ["C-A", "C-B", "C-C", "C-X"]})]
            objects[-1]["networkZones"] = [{"id": "z1", "name": "Zone One", "tier": "frontend"}, {"id": "z2", "name": "Zone Two", "tier": "data"}]
            for entry in objects[-1]["serviceGroups"][0]["deployableObjects"]:
                entry["networkZone"] = "z2" if entry["ref"] == "C-X" else "z1"
            objects += [relationship(f"R-{n}", u, "C-X", f"reads {n}") for n, u in enumerate(("C-A", "C-B", "C-C"))]
            return tier(objects, {"C-A": "presentation", "C-B": "presentation", "C-C": "presentation", "C-X": "data"})
        if name == "hub12in_long":
            srcs = [f"S-{k:02d}" for k in range(12)]
            objects = [component(u, u) for u in srcs] + [component("H-1", "Hub"), pattern({"G": srcs + ["H-1"]})]
            objects += [relationship(f"R-{k:02d}", u, "H-1", f"reads the shared customer profile {k}") for k, u in enumerate(srcs)]
            return tier(objects, {**{u: "presentation" for u in srcs}, "H-1": "application"})
        if name == "longlabels":
            ids = ["S-0", "S-1", "S-2", "D-1", "N-1", "N-2"]
            objects = [component(u, u) for u in ids] + [pattern({"G": ids})]
            for k in range(3):
                rel = relationship(f"R-{k}", f"S-{k}", "D-1", "reads from and writes to")
                rel["technology"] = "PostgreSQL wire protocol"
                objects.append(rel)
            return tier(objects, {"S-0": "presentation", "S-1": "presentation", "S-2": "presentation", "D-1": "data", "N-1": "data", "N-2": "data"})
        if name == "upward":
            ids = ["W-1", "A-1", "Q-1", "D-1"]
            objects = [component(u, u) for u in ids] + [pattern({"G": ids})]
            objects += [
                relationship("R-1", "W-1", "A-1", "calls"), relationship("R-2", "A-1", "D-1", "reads and writes orders"),
                relationship("R-3", "Q-1", "W-1", "delivers order status events"), relationship("R-4", "A-1", "Q-1", "publishes order events"),
            ]
            return tier(objects, {"W-1": "presentation", "A-1": "application", "Q-1": "data", "D-1": "data"})
        if name == "webshop":
            names = {
                "W-1": "presentation", "M-1": "presentation", "A-1": "application", "B-1": "application", "U-1": "application",
                "I-1": "application", "N-1": "application", "D-1": "data", "D-2": "data", "K-1": "data", "C-1": "data",
            }
            objects = [component(u, u) for u in names] + [component("X-1", "Identity provider"), component("X-2", "Payment processor"), pattern({"G": list(names)})]
            rels = [
                ("W-1", "A-1", "places orders", "HTTPS"), ("W-1", "B-1", "browses catalog", "HTTPS"), ("W-1", "U-1", "signs in", "OIDC"),
                ("W-1", "C-1", "stores session", "Redis"), ("M-1", "A-1", "places orders", "HTTPS"), ("M-1", "B-1", "browses catalog", "HTTPS"),
                ("M-1", "U-1", "signs in", "OIDC"), ("A-1", "D-1", "reads and writes orders", "PostgreSQL"),
                ("A-1", "K-1", "publishes order placed events", "Kafka"), ("A-1", "I-1", "reserves stock", "gRPC"), ("A-1", "X-2", "charges cards", "HTTPS"),
                ("A-1", "U-1", "validates tokens", "HTTPS"), ("B-1", "D-2", "reads catalog", "PostgreSQL"), ("I-1", "D-2", "updates stock levels", "PostgreSQL"),
                ("I-1", "K-1", "publishes stock events", "Kafka"), ("K-1", "N-1", "delivers order placed events", "Kafka"),
                ("K-1", "I-1", "delivers order placed events", "Kafka"), ("N-1", "W-1", "pushes order status", "WebSocket"),
                ("U-1", "X-1", "federates sign-in", "OIDC"), ("U-1", "C-1", "caches tokens", "Redis"), ("A-1", "A-1", "retries failed payments", ""),
            ]
            for k, (src, dst, label, tech) in enumerate(rels):
                rel = relationship(f"R-{k:02d}", src, dst, label)
                if tech:
                    rel["technology"] = tech
                objects.append(rel)
            return tier(objects, names)
        if name in ("loop2_second", "loop3_third", "loop3_middle"):  # one-line and two-line loop labels in every order
            ids = ["C-A", "C-B", "C-C", "C-X", "C-U"]
            objects = [component(u, u) for u in ids] + [pattern({"G": ids})]
            tech = {"loop2_second": (0, 1), "loop3_third": (0, 0, 1), "loop3_middle": (0, 1, 0)}[name]
            rels = [("C-X", "C-X", f"loop {k}", bool(t)) for k, t in enumerate(tech)] + [("C-A", "C-X", "consumes", True), ("C-B", "C-X", "queries", False), ("C-C", "C-X", "publishes", True)]
            for k, (src, dst, label, has) in enumerate(rels):
                rel = relationship(f"R-{k}", src, dst, label)
                if has:
                    rel["technology"] = "HTTPS"
                objects.append(rel)
            return tier(objects, {"C-U": "presentation", "C-A": "application", "C-B": "application", "C-C": "application", "C-X": "data"})
        if name == "loop2tech":  # two self-loops with technologies on one box, beside three in-edges
            ids = ["C-A", "C-B", "C-C", "C-X", "C-U"]
            objects = [component(u, u) for u in ids] + [pattern({"G": ids})]
            for k, (src, dst, label) in enumerate([("C-X", "C-X", "checks own health"), ("C-A", "C-X", "consumes order messages"), ("C-B", "C-X", "queries"), ("C-C", "C-X", "publishes"), ("C-X", "C-X", "retries")]):
                rel = relationship(f"R-{k}", src, dst, label)
                rel["technology"] = ("HTTPS", "AMQP", "SQL", "Kafka", "gRPC")[k]
                objects.append(rel)
            return tier(objects, {"C-U": "presentation", "C-A": "application", "C-B": "application", "C-C": "application", "C-X": "data"})
        ids = ["C-A", "C-B", "C-C", "C-X", "C-U"]  # loop_plus_in
        objects = [component(u, u) for u in ids] + [pattern({"G": ids})]
        objects += [
            relationship("R-0", "C-X", "C-X", "checks own health"),
            relationship("R-1", "C-A", "C-X", "consumes order messages"),
            relationship("R-2", "C-B", "C-X", "queries"),
            relationship("R-3", "C-C", "C-X", "publishes"),
            relationship("R-4", "C-X", "C-X", "retries"),
        ]
        return tier(objects, {"C-U": "presentation", "C-A": "application", "C-B": "application", "C-C": "application", "C-X": "data"})

    def test_loop_label_steps_up_clear_of_what_it_would_overlap(self) -> None:
        # R5: the self-loop collision step. A label that starts on an obstacle moves up until it is clear.
        edge = generate_diagram.DiagramEdge("N-1", "N-1", "checks own health")
        other = generate_diagram.DiagramEdge("N-0", "N-1", "feeds")
        base = (186.0, 200.0, 16)
        free = generate_diagram._edge_label_svgs([(0, edge)], {}, {}, {0: (100.0, 200, 200.0)}, [])
        self.assertIn('y="200.0"', free[0])
        tops = {1: (((100.0, 200, 220.0), 150.0), ((100.0, 200, 180.0), 190.0))}  # the source end's label box sits on the loop label's row
        pushed = generate_diagram._edge_label_svgs(
            [(0, edge), (1, other)], {1: [(0, 0), (0, 300)]}, tops, {0: (100.0, 200, 200.0)}, [(0, 190, 400, 20)]
        )
        y = float(re.search(r'class="lb lb-t" x="[\d.]+" y="([\d.]+)"', pushed[0]).group(1))
        self.assertLess(y, 200.0 - generate_diagram.LABEL_BAND + 1)
        box = (base[0] - 2, y - 10, generate_diagram._label_len(edge, base[2]) * generate_diagram.LABEL_CHAR_W + 4, 14)
        self.assertEqual(generate_diagram._overlap(box, (0, 190, 400, 20)), 0)
        # and the loop's callout keeps clear of the labels visible with its box
        callout = re.search(r'class="callout" x="([\d.]+)" y="([\d.]+)"', pushed[0])
        self.assertIsNotNone(callout)

    def test_callout_obstacles_include_every_caption(self) -> None:
        # R5: the callout avoids captions in both views (zone, group, target and lane captions in the deployment view).
        seen = []
        real = generate_diagram._edge_label_svgs

        def spy(edges, routes, tops, loops, obstacles, show=None):
            seen.append(list(obstacles))
            return real(edges, routes, tops, loops, obstacles, show)

        cases = [(load_catalog(FIXTURE), "FXSDP00002-0001"), (load_catalog(FIXTURE), "FXSDP00001-0001"),
                 (load_catalog(write_workspace(Path(tempfile.mkdtemp()), self._shape("zone3in"))), "SDP-1")]
        generate_diagram._edge_label_svgs = spy
        try:
            for cat, sdp in cases:
                for render in (logical_svg, deployment_svg):
                    seen.clear()
                    svg = render(cat, sdp)
                    captions = self._captions(svg)
                    self.assertTrue(captions)
                    for caption in captions:
                        self.assertTrue(any(generate_diagram._overlap(caption, o) > 0 for o in seen[-1]), (render.__name__, caption))
        finally:
            generate_diagram._edge_label_svgs = real

    def test_callout_avoids_labels_visible_with_its_endpoints(self) -> None:
        # R2 (round 3): FXPRD00003 pinned, FXPRD00002 -> FXPRD00003 hovered: the callout overlaps none of the labels
        # then visible (lb-t of out edges and lb-s of in edges of either end).
        for render in (logical_svg, deployment_svg):
            svg = render(load_catalog(FIXTURE), "FXSDP00001-0001")
            elements = self._label_elements(svg)
            hovered = [el for el in elements if el["kind"] == "callout" and el["source"] == "FXPRD00002-0001" and el["target"] == "FXPRD00003-0001"]
            self.assertTrue(hovered, render.__name__)
            for call in hovered:
                for end in ("FXPRD00002-0001", "FXPRD00003-0001"):
                    for el in elements:
                        if el["kind"] != "callout" and not el["loop"] and ((el["source"] == end and el["kind"] == "t") or (el["target"] == end and el["kind"] == "s")):
                            self.assertEqual(generate_diagram._overlap(call["box"], el["box"]), 0, (render.__name__, call["text"], el["text"]))

    def test_label_shapes_from_review(self) -> None:
        for name in ("hub12in", "hub12in_long", "hub8out", "zone3in", "loop_plus_in", "loop2tech", "loop2_second", "loop3_third", "loop3_middle", "upward", "longlabels", "webshop"):
            cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), self._shape(name)))
            for render in (logical_svg, deployment_svg):
                with self.subTest(shape=name, view=render.__name__):
                    svg = render(cat, "SDP-1")
                    xml.dom.minidom.parseString(svg)
                    self.assertTrue(self._label_elements(svg))
                    self._assert_labels_clean(svg)
                    self.assertEqual(edges_hitting_foreign_boxes(svg), [])
                    self.assertEqual(covisible_track_clashes(svg), [])

    def test_node_type_chip_and_tech_line(self) -> None:
        objects = [
            component("C-P", "Api", language="Python"),
            plain("D-1", "data_component", "Ledger", targetEngine="PostgreSQL"),
            plain("TC-1", "technology_component", "Engine X"),
            plain("S-1", "data_store_service", "Cache", productName="Aurora"),
            plain("S-2", "data_store_service", "Queue", primaryTechnologyComponent="TC-1"),
            plain("R-1", "runtime_service", "Runner", primaryTechnologyComponent="TC-MISSING"),
            plain("N-1", "network_service", "Edge", productName="Gateway Pro"),
            plain("G-1", "ai_gateway", "Llm"),
            plain("H-1", "host", "Box", computePlatformComponent="TC-1"),
            plain("H-2", "host", "Box two", operatingSystemComponent="TC-MISSING"),
        ]
        ids = [o["uid"] for o in objects if o["type"] != "technology_component"]
        objects.append(pattern({"G": ids}))
        external = relationship("R-EXT", "C-P", "", "calls out")
        external["externalTarget"] = "Partner API"
        objects.append(external)
        catalog = {o["uid"]: o for o in objects}
        tech = {uid: generate_diagram.technology_line(catalog, catalog[uid]) for uid in ids}
        self.assertEqual(tech["C-P"], "Python")
        self.assertEqual(tech["D-1"], "PostgreSQL")
        self.assertEqual(tech["S-1"], "Aurora")
        self.assertEqual(tech["S-2"], "Engine X")
        self.assertEqual(tech["R-1"], "TC-MISSING")
        self.assertEqual(tech["N-1"], "Gateway Pro")
        self.assertEqual(tech["G-1"], "")
        self.assertEqual(tech["H-1"], "Engine X")
        self.assertEqual(tech["H-2"], "TC-MISSING")
        svg = svg_for(objects, "deployment")  # D43: infrastructure boxes are drawn in the deployment view
        for chip in ("component", "data", "runtime", "network", "ai gateway", "host", "data store", "external"):
            self.assertRegex(svg, rf'class="chip-t" x="\d+" y="\d+">{chip}</text>', chip)
        self.assertIn('class="tech-line"', svg)
        self.assertRegex(svg, r'class="tech-line" x="\d+" y="\d+">TC-MISSING</text>')
        self.assertRegex(svg, r'class="tech-line" x="\d+" y="\d+">Python</text>')

    def test_lifecycle_and_theme_css(self) -> None:
        objects = [
            component("C-RET", "Old", lifecycleStatus="retired"),
            component("C-DEP", "Aging", lifecycleStatus="deprecated"),
            plain("SUB-1", "runtime_service", "Host Pool", lifecycleStatus="deprecated"),
            pattern({"G": ["C-RET", "C-DEP"]}),
        ]
        objects[3]["serviceGroups"][0]["substrate"] = "SUB-1"
        logical = svg_for(objects)
        self.assertIn("ret", class_of(logical, "C-RET").split())
        self.assertIn("dep", class_of(logical, "C-DEP").split())
        deployment = svg_for(objects, view="deployment")
        self.assertIn("dep", class_of(deployment, "SUB-1").split())
        for svg in (logical, deployment):
            self.assertIn("--chip-component:#dbeafe", svg)
            self.assertIn("@media (prefers-color-scheme:dark)", svg)
            self.assertIn('[data-theme="dark"]', svg)
            self.assertIn("--chip-component:#1e3a5f", svg)
            self.assertIn(".dep .box{stroke:var(--amber,#a85a00)}", svg)

    def test_svg_data_id_parity(self) -> None:
        catalog = load_catalog(FIXTURE)
        shared_seen = 0
        for sdp in generate_diagram.sdps(catalog):
            with self.subTest(sdp=sdp["uid"]):
                model = generate_diagram.build_diagram_model(catalog, sdp, False)
                logical = logical_svg(catalog, sdp["uid"])
                deployment = deployment_svg(catalog, sdp["uid"])
                logical_uids = {n.uid for n in model.nodes}
                deployment_uids = {n.uid for n in model.deployment_nodes}
                deployment_uids |= {c.uid for c in model.containers if c.uid and c.drawn}
                shared = logical_uids & deployment_uids
                shared_seen += len(shared)
                logical_ids, deployment_ids = data_ids(logical), data_ids(deployment)
                self.assertTrue(shared <= logical_ids, sorted(shared - logical_ids))
                self.assertTrue(shared <= deployment_ids, sorted(shared - deployment_ids))
        self.assertGreater(shared_seen, 0)

    def test_dependency_edges_drawn_like_relationships(self) -> None:
        catalog = load_catalog(FIXTURE)
        sdp = next(p for p in generate_diagram.sdps(catalog) if p["uid"] == "FXSDP00001-0001")
        model = generate_diagram.build_diagram_model(catalog, sdp, False)
        derived = [e for e in model.edges if e.derived]
        self.assertTrue(derived)
        svg = logical_svg(catalog, sdp["uid"])
        for edge in derived:
            self.assertIn(f'data-from="{xml_escape(edge.source)}" data-to="{xml_escape(edge.target)}"', svg)
        self.assertNotIn("runs on", svg)
        catalog_rels = [o for o in catalog.values() if generate_diagram.is_runs_on(o)]
        real = {
            (o.get("source"), o.get("target"))
            for o in catalog.values()
            if o.get("type") == "relationship" and not o.get("_derived")
        }
        checked = 0
        for rel in catalog_rels:
            pair = (rel["source"], rel["target"])
            if pair in real:
                continue
            checked += 1
            self.assertNotIn(f'data-from="{xml_escape(pair[0])}" data-to="{xml_escape(pair[1])}"', svg, pair)
        self.assertGreater(checked, 0)

    def test_page_section_order(self) -> None:
        for uid in [sdp["uid"] for sdp in generate_diagram.sdps(load_catalog(FIXTURE))]:
            page, model = generate_diagram.build(FIXTURE, uid)
            markers = [
                ("<header>", "header"),
                ('<div class="counts">', "counts"),
                ('id="logical"', "logical"),
                ('id="deployment"', "deployment"),
                ("<h2>Recorded relationships</h2>", "relationships"),
                ("<h2>Recorded characteristics</h2>", "characteristics"),
                ("<h2>Open questions on record</h2>", "questions"),
                ("<h2>Object inventory</h2>", "inventory"),
                ("<footer", "footer"),
            ]
            self.assertEqual(bool(model.conflicts), "<h2>Recorded conflicts</h2>" in page, uid)
            if model.conflicts:
                markers.insert(5, ("<h2>Recorded conflicts</h2>", "conflicts"))
            positions = [page.index(marker) for marker, _ in markers]
            self.assertEqual(positions, sorted(positions), f"sections out of D19 order for {uid}")

    def test_page_header_and_counts(self) -> None:
        sdp = pattern({"Web": ["A-1"]})
        sdp["lifecycleStatus"] = "candidate"
        sdp["followsReferenceArchitecture"] = "RA-1"
        objects = [component("A-1", "Alpha"), component("RA-1", "FX Reference Platform"), sdp]
        with tempfile.TemporaryDirectory() as tmp:
            page, _ = generate_diagram.build(write_workspace(Path(tmp), objects), None)
            self.assertIn("Demo Pattern Architecture", page)
            self.assertIn("Lifecycle: <b>candidate</b>", page)
            self.assertIn("Owner team: <b>team-a</b>", page)
            self.assertIn("Reference architecture: <b>FX Reference Platform</b>", page)
            sdp["followsReferenceArchitecture"] = "RA-MISSING"
            page, _ = generate_diagram.build(write_workspace(Path(tmp) / "unresolved", objects[:1] + [sdp]), None)
            self.assertNotIn("Reference architecture", page)
        catalog = load_catalog(FIXTURE)
        placed_only_page, model = generate_diagram.build(FIXTURE, FIXTURE_SDP, placed_only=True)
        self.assertGreater(model.undrawn_relationship_count, 0)
        self.assertIn(
            f"{model.undrawn_relationship_count} recorded relationships lead outside the placed set and are not drawn",
            placed_only_page,
        )
        full_page, _ = generate_diagram.build(FIXTURE, FIXTURE_SDP)
        self.assertNotIn("lead outside the placed set", full_page)
        self.assertIsNotNone(catalog)

    def test_footer_version_only_in_html(self) -> None:
        version = generate_diagram.framework_version()
        self.assertNotEqual(version, "version not recorded")
        catalog = load_catalog(FIXTURE)
        for uid in [sdp["uid"] for sdp in generate_diagram.sdps(catalog)]:
            page, _ = generate_diagram.build(FIXTURE, uid)
            footer = page.split('<footer class="foot">')[1].split("</footer>")[0]
            self.assertIn(version, footer)
            self.assertNotIn(version, logical_of(page))
            self.assertNotIn(version, figure_of(page, "fig-deployment"))
            self.assertNotIn(version, logical_svg(catalog, uid))
            self.assertNotIn(version, deployment_svg(catalog, uid))

    def test_footer_version_in_a_vendored_layout(self) -> None:
        # A vendored copy keeps tools/ beside draft-framework.yaml inside the framework directory (D15).
        with tempfile.TemporaryDirectory() as tmp:
            framework = Path(tmp) / "framework"
            tools = framework / "tools"
            tools.mkdir(parents=True)
            (framework / "draft-framework.yaml").write_text('version: "9.8.7"\n', encoding="utf-8")
            for name in ("generate_diagram.py", "generate_c4.py", "protocol_families.py", "exposure.py"):
                (tools / name).write_text((REPO_ROOT / "framework" / "tools" / name).read_text(encoding="utf-8"), encoding="utf-8")
            script = "import sys; sys.path.insert(0, sys.argv[1]); import generate_diagram as g; print(g.framework_version())"
            result = subprocess.run([sys.executable, "-I", "-c", script, str(tools)], capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip(), "9.8.7")

    def test_relationship_source_column(self) -> None:
        page, model = generate_diagram.build(FIXTURE, FIXTURE_SDP)
        sources = {row["source"] for row in model.relationship_rows}
        self.assertIn("inline dependency", sources)
        self.assertIn("relationship object", sources)
        self.assertIn("<th>Source</th>", page)
        self.assertNotIn("runs on", [row["label"] for row in model.relationship_rows])
        for row in model.relationship_rows:
            self.assertIn(f"<td>{row['source']}</td>", page)

    def test_conflicts_section(self) -> None:
        page, model = generate_diagram.build(FIXTURE, FIXTURE_SDP)
        self.assertTrue(model.conflicts)
        self.assertIn("<h2>Recorded conflicts</h2>", page)
        self.assertIn(f"<td>{model.name(model.conflicts[0].component)}</td>", page)
        sdp = pattern({"Web": ["A-1"]})
        sdp["serviceGroups"][0]["substrate"] = "RT-1"
        objects = [component("A-1", "Alpha", runsOn="RT-1"), component("RT-1", "Runtime", type="runtime_service"), sdp]
        with tempfile.TemporaryDirectory() as tmp:
            agreed, _ = generate_diagram.build(write_workspace(Path(tmp), objects), None)
        self.assertNotIn("Recorded conflicts", agreed)
        sdp["serviceGroups"][0]["substrate"] = "RT-2"
        objects = [component("A-1", "Alpha", runsOn="RT-1"), component("RT-1", "Runtime", type="runtime_service"), component("RT-2", "Other Runtime", type="runtime_service"), sdp]
        with tempfile.TemporaryDirectory() as tmp:
            disagreed, _ = generate_diagram.build(write_workspace(Path(tmp), objects), None)
        self.assertIn("<h2>Recorded conflicts</h2>", disagreed)

    def test_characteristics_and_inventory(self) -> None:
        sdp = pattern({"Web": ["A-1"]})
        sdp["scalingUnits"] = [{"name": "Web pool", "type": "instance", "instanceCount": 3}]
        sdp["tierVariants"] = [{"tier": "production", "deploymentTarget": "fx-east"}]
        objects = [component("A-1", "Alpha", language="Rust"), sdp]
        with tempfile.TemporaryDirectory() as tmp:
            page, _ = generate_diagram.build(write_workspace(Path(tmp), objects), None)
        characteristics = page.split("<h2>Recorded characteristics</h2>")[1].split("<h2>Open questions on record</h2>")[0]
        self.assertIn("Web pool", characteristics)
        self.assertIn("production", characteristics)
        self.assertNotIn("Web pool", logical_of(page))
        self.assertNotIn("Web pool", figure_of(page, "fig-deployment"))
        self.assertIn("<h2>Open questions on record</h2>", page)
        catalog = load_catalog(FIXTURE)
        page, model = generate_diagram.build(FIXTURE, FIXTURE_SDP)
        rows = generate_diagram.inventory_rows(model)
        self.assertIn("<th>Language / runtime</th>", page)
        checked = 0
        for uid in model.scope:
            if uid not in catalog:
                continue
            tech = generate_diagram.technology_line(catalog, catalog[uid])
            if tech:
                checked += 1
                self.assertIn(f"<td>{xml_escape(tech)}</td>", rows)
        self.assertGreater(checked, 0)

    def test_warnings_stderr_single_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "page.html"
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                code = generate_diagram.main(["--workspace", str(FIXTURE), "--sdp", FIXTURE_SDP, "--output", str(out)])
            _, model = generate_diagram.build(FIXTURE, FIXTURE_SDP)
        self.assertEqual(code, 0)
        lines = err.getvalue().splitlines()
        self.assertTrue(model.warnings)
        self.assertEqual(lines[0], f"{len(model.warnings)} warnings")
        self.assertEqual(lines[1:], sorted(set(model.warnings)))
        with tempfile.TemporaryDirectory() as tmp:
            placed = pattern({"Group": ["A-1"]})
            placed["serviceGroups"][0]["deployableObjects"][0]["diagramTier"] = "application"
            workspace = write_workspace(Path(tmp), [component("A-1", "Alpha"), placed])
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                generate_diagram.main(["--workspace", str(workspace), "--output", str(Path(tmp) / "p.html")])
        self.assertEqual(
            err.getvalue(),
            "2 warnings\n"
            "substrate not recorded: Group places product components and no runtime or host is recorded\n"
            "zone not recorded: Alpha (A-1) has no networkZone\n",
        )

    def test_pin_script_cross_figure(self) -> None:
        page, _ = generate_diagram.build(FIXTURE, FIXTURE_SDP)
        self.assertEqual(page.count("<script>"), 1)
        self.assertIn('<svg id="fig-logical"', page)
        self.assertIn('<svg id="fig-deployment"', page)
        script = page.split("<script>")[1].split("</script>")[0]
        self.assertIn("'fig-logical'", script)
        self.assertIn("'fig-deployment'", script)
        css = page.split("<style>")[1].split("</style>")[0]
        for token in ("--hi-edge:#7c3a6b", "--hi-node:#006064", "svg .edge.on .ln{stroke:var(--hi-edge)", "svg .node.on .box{stroke:var(--hi-node)", "svg .group.on>.grp{stroke:var(--hi-node)"):
            self.assertIn(token, css)
        # With every connection shown, selecting a box fades the other connections and raises its own.
        self.assertIn("svg.focus:not(.quiet) .edge:not(.on){opacity:.15}", css)
        self.assertIn("appendChild(el)", script, "highlighted edges are raised above the others")
        # D34: connections hidden until a box is selected; direction colours; show-all toggle; legend
        self.assertIn("svg.quiet .edge:not(.on){display:none}", css)
        self.assertEqual(css.count("--hi-out:"), 3, "light, auto-dark and forced-dark values")
        self.assertEqual(css.count("--hi-in:"), 3)
        for token in ("svg .edge.on.out .ln{stroke:var(--hi-out)}", "svg .edge.on.in .ln{stroke:var(--hi-in)}", ".key .o i{border-color:var(--hi-out)}"):
            self.assertIn(token, css)
        self.assertNotIn("svg.classList.add('quiet')", script, "every connection is shown by default; the toggle hides them")
        self.assertIn("tog.checked=true", script)
        self.assertIn("svg.classList.toggle('quiet',!tog.checked)", script)
        self.assertIn("el.classList.toggle('out',on&&a===id)", script)
        self.assertIn("el.classList.toggle('in',on&&a!==id&&to===id)", script)
        self.assertEqual(page.count('data-all="fig-logical"'), 1)
        self.assertEqual(page.count('data-all="fig-deployment"'), 1)
        self.assertEqual(page.count("Show all connections"), 2)
        self.assertEqual(page.count('<span class="key">'), 2)
        self.assertEqual(page.count('<span class="o"><i></i>calls it makes</span>'), 2, "legend names the outbound colour under each figure")
        self.assertEqual(page.count('<span class="i"><i></i>calls it receives</span>'), 2, "legend names the inbound colour under each figure")
        for fid in ("fig-logical", "fig-deployment"):  # toggle and legend sit directly under the heading
            self.assertRegex(page, r'</h2><label class="tog"><input type="checkbox" data-all="' + fid + '" checked>')

    def test_flow_overlay_per_edge(self) -> None:
        # D34: every drawn edge carries an animated overlay hidden until the edge is highlighted; its direction follows flow.
        objects = [component("A-1", "Alpha"), component("B-1", "Beta"), component("C-1", "Gamma"), component("D-1", "Delta"),
                   pattern({"G": ["A-1", "B-1", "C-1", "D-1"]}),
                   relationship("R-1", "A-1", "B-1", "calls"),
                   dict(relationship("R-2", "A-1", "C-1", "calls"), flow="inbound"),
                   dict(relationship("R-3", "A-1", "D-1", "calls"), flow="bidirectional")]
        cat = load_catalog(write_workspace(Path(tempfile.mkdtemp()), objects))
        for svg in (logical_svg(cat, "SDP-1"), deployment_svg(cat, "SDP-1")):
            groups = re.findall(r'<g class="edge" data-from="([^"]+)" data-to="([^"]+)">(.*?)</g>', svg, re.S)
            self.assertEqual(len(groups), 3)
            by_target = {t: body for _s, t, body in groups}
            self.assertEqual(by_target["B-1"].count('<path class="fl" d='), 1)
            self.assertEqual(by_target["B-1"].count('class="fl rev"'), 0)
            self.assertEqual(by_target["C-1"].count('<path class="fl rev" d='), 1)
            self.assertEqual(by_target["C-1"].count('<path class="fl" d='), 0)
            self.assertEqual(by_target["D-1"].count('<path class="fl" d='), 1)
            self.assertEqual(by_target["D-1"].count('<path class="fl rev" d='), 1)
            for _s, _t, body in groups:  # the overlay traces the line exactly
                ln = re.search(r'<path class="ln[^"]*" d="([^"]+)"', body).group(1)
                for fl in re.findall(r'<path class="fl(?: rev)?" d="([^"]+)"', body):
                    self.assertEqual(fl, ln)
            style = svg.split("<style>")[1].split("</style>")[0]
            self.assertIn(".fl{display:none;", style)
            self.assertIn("@keyframes flow{to{stroke-dashoffset:-10}}", style)
            self.assertIn("@media (prefers-reduced-motion:reduce){.fl{animation:none}}", style)
            self.assertIn(".fl.rev{animation-direction:reverse}", style)

    def test_property_render_twice(self) -> None:
        for uid in [sdp["uid"] for sdp in generate_diagram.sdps(load_catalog(FIXTURE))]:
            harness.assert_render_twice(self, lambda: generate_diagram.build(FIXTURE, uid)[0].encode("utf-8"))

    def test_property_reversed_discovery(self) -> None:
        for uid in [sdp["uid"] for sdp in generate_diagram.sdps(load_catalog(FIXTURE))]:
            harness.assert_reversed_discovery(self, lambda: generate_diagram.build(FIXTURE, uid)[0].encode("utf-8"))

    def test_property_shuffled_catalog(self) -> None:
        catalog = load_catalog(FIXTURE)
        for uid in [sdp["uid"] for sdp in generate_diagram.sdps(catalog)]:
            harness.assert_shuffled_catalog(
                self, lambda c: generate_diagram.build_from_catalog(c, uid)[0].encode("utf-8"), catalog
            )

    def test_cli_argument_matrix(self) -> None:
        cases = [
            ["--workspace", str(EXAMPLES), "--all"],
            ["--workspace", str(EXAMPLES), "--all", "--output-dir", "unused", "--sdp", "FX"],
            ["--workspace", str(EXAMPLES), "--all", "--output-dir", "unused", "--output", "unused.html"],
            ["--workspace", str(EXAMPLES), "--list", "--sdp", "FX"],
            ["--workspace", str(EXAMPLES), "--list", "--all"],
            ["--workspace", str(EXAMPLES), "--list", "--output", "unused.html"],
            ["--workspace", str(EXAMPLES), "--list", "--output-dir", "unused"],
            ["--workspace", str(EXAMPLES), "--list", "--svg-dir", "unused"],
            ["--workspace", str(EXAMPLES), "--output-dir", "unused"],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                code, _, err = run_cli(argv)
                self.assertEqual(code, 2)
                self.assertIn("error:", err)

    def test_all_no_catalog_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            code, _, err = run_cli(["--workspace", str(Path(tmp) / "nope"), "--all", "--output-dir", str(out_dir)])
            self.assertEqual(code, 2)
            self.assertIn("catalog/", err)
            self.assertFalse(out_dir.exists(), "nothing may be rendered or created before the catalog check")

    def test_all_no_sdp_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = write_workspace(Path(tmp) / "ws", [component("A-1", "Alpha")])
            code, out, err = run_cli(["--workspace", str(workspace), "--all", "--output-dir", str(Path(tmp) / "out")])
        self.assertEqual(code, 1)
        self.assertIn("no software_deployment_pattern objects found", err)
        self.assertEqual(out, "")

    def test_all_continues_after_malformed_pattern(self) -> None:
        good = named_pattern("SDP-G", "Good Pattern", ["A-1"])
        bad = named_pattern("SDP-B", "Bad Pattern", [])
        bad["serviceGroups"] = "not a list"
        with tempfile.TemporaryDirectory() as tmp:
            workspace = write_workspace(Path(tmp) / "ws", [component("A-1", "Alpha"), good, bad])
            out_dir = Path(tmp) / "out"
            code, out, err = run_cli(["--workspace", str(workspace), "--all", "--output-dir", str(out_dir)])
            self.assertEqual(code, 1)
            self.assertTrue((out_dir / "good-pattern.html").is_file())
            self.assertFalse((out_dir / "bad-pattern.html").exists())
        self.assertIn("error: Bad Pattern (SDP-B): serviceGroups must be a list", err)
        self.assertEqual(out.count("\n"), 1)
        self.assertTrue(out.startswith("SDP-G\tGood Pattern\t"))

    def test_single_mode_malformed_exit_1(self) -> None:
        bad = named_pattern("SDP-B", "Bad Pattern", [])
        bad["serviceGroups"] = "not a list"
        with tempfile.TemporaryDirectory() as tmp:
            workspace = write_workspace(Path(tmp) / "ws", [bad])
            code, _, err = run_cli(["--workspace", str(workspace), "--output", str(Path(tmp) / "p.html")])
        self.assertEqual(code, 1)
        self.assertTrue(err.startswith("error:"), err)

    def test_slug_collision_suffix(self) -> None:
        objects = [
            component("A-1", "Alpha"),
            named_pattern("SDP-A", "Demo Pattern", ["A-1"]),
            named_pattern("SDP-B", "Demo Pattern", ["A-1"]),
            named_pattern("SDP-C", "Other Pattern", ["A-1"]),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            workspace = write_workspace(Path(tmp) / "ws", objects)
            out_dir, svg_dir = Path(tmp) / "html", Path(tmp) / "svg"
            code, _, err = run_cli(["--workspace", str(workspace), "--all", "--output-dir", str(out_dir), "--svg-dir", str(svg_dir)])
            self.assertEqual(code, 0)
            for stem in ("demo-pattern-sdp-a", "demo-pattern-sdp-b"):
                self.assertTrue((out_dir / f"{stem}.html").is_file())
                self.assertTrue((svg_dir / f"{stem}-logical.svg").is_file())
                self.assertTrue((svg_dir / f"{stem}-deployment.svg").is_file())
            self.assertTrue((out_dir / "other-pattern.html").is_file())
            self.assertFalse((out_dir / "demo-pattern.html").exists())
        self.assertEqual(err.count("slug collision: demo-pattern used by 2 patterns; uid suffix added"), 1)

    def test_svg_dir_matches_goldens(self) -> None:
        for sdp in generate_diagram.sdps(load_catalog(FIXTURE)):
            with self.subTest(sdp=sdp["uid"]), tempfile.TemporaryDirectory() as tmp:
                svg_dir = Path(tmp) / "svg"
                code, _, _ = run_cli(
                    ["--workspace", str(FIXTURE), "--sdp", sdp["uid"], "--output", str(Path(tmp) / "p.html"), "--svg-dir", str(svg_dir)]
                )
                self.assertEqual(code, 0)
                for view in ("logical", "deployment"):
                    produced = (svg_dir / f"{generate_diagram.slug(sdp['name'])}-{view}.svg").read_bytes()
                    harness.check_golden(self, harness.golden_path(generate_diagram.slug(sdp["name"]), view), lambda: produced)

    def test_subprocess_hashseed_identical(self) -> None:
        for sdp in generate_diagram.sdps(load_catalog(FIXTURE)):
            outputs = {}
            for seed in ("0", "4242"):
                with self.subTest(sdp=sdp["uid"], seed=seed), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "framework.tools.generate_diagram",
                            "--workspace",
                            str(FIXTURE),
                            "--sdp",
                            sdp["uid"],
                            "--output",
                            str(root / "page.html"),
                            "--svg-dir",
                            str(root / "svg"),
                        ],
                        cwd=str(REPO_ROOT),
                        env=dict(os.environ, PYTHONHASHSEED=seed),
                        check=True,
                        capture_output=True,
                    )
                    outputs[seed] = {
                        str(path.relative_to(root)): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()
                    }
            self.assertEqual(sorted(outputs["0"]), sorted(outputs["4242"]))
            self.assertIn("page.html", outputs["0"])
            self.assertEqual(outputs["0"], outputs["4242"], f"hash seed changed the bytes of {sdp['uid']}")

    def test_all_on_examples_and_fixture_exit_0(self) -> None:
        for workspace in (EXAMPLES, FIXTURE):
            with self.subTest(workspace=workspace.name), tempfile.TemporaryDirectory() as tmp:
                html_dir, svg_dir = Path(tmp) / "html", Path(tmp) / "svg"
                code, out, err = run_cli(["--workspace", str(workspace), "--all", "--output-dir", str(html_dir), "--svg-dir", str(svg_dir)])
                count = len(generate_diagram.sdps(load_catalog(workspace)))
                self.assertEqual(code, 0, err)
                self.assertEqual(len(list(html_dir.glob("*.html"))), count)
                self.assertEqual(len(list(svg_dir.glob("*.svg"))), 2 * count)
                self.assertEqual(len([line for line in out.splitlines() if line.count("\t") == 3]), count)


class SameContainerRoutingTests(unittest.TestCase):
    """E1: edges between boxes of one zone lane or one tier band stay inside it; show-all default; density."""

    @staticmethod
    def _edges(svg: str) -> list:
        """(from, to, vertices) for every edge path or polyline, vertices read from its d or points attribute."""
        root = xml.dom.minidom.parseString(svg).documentElement
        found = []
        for g in root.getElementsByTagName("g"):
            if g.getAttribute("class") != "edge":
                continue
            line = next((e for tag in ("path", "polyline") for e in g.getElementsByTagName(tag) if e.getAttribute("class").startswith("ln")), None)
            assert line is not None, "edge without a line"
            attr = line.getAttribute("d") or line.getAttribute("points")
            numbers = [float(n) for n in re.findall(r"-?\d+(?:\.\d+)?", attr)]
            found.append((g.getAttribute("data-from"), g.getAttribute("data-to"), list(zip(numbers[0::2], numbers[1::2]))))
        return found

    @staticmethod
    def _rect(element) -> tuple:
        rect = next(c for c in element.childNodes if getattr(c, "tagName", "") == "rect")
        return tuple(float(rect.getAttribute(k)) for k in ("x", "y", "width", "height"))

    def _assert_inside(self, label: str, source: str, target: str, pts: list, rect: tuple) -> None:
        x, y, w, h = rect
        for px, py in pts:
            self.assertTrue(x <= px <= x + w and y <= py <= y + h, f"{label}: {source}->{target} vertex {(px, py)} outside {rect}")

    def test_same_container_edges_stay_inside_container(self) -> None:
        catalog = load_catalog(FIXTURE)
        checked = {"logical": 0, "deployment": 0}
        for sdp_uid in (FIXTURE_SDP, REGISTRY_SDP, LARGE_SDP):
            # Fresh renders only; the committed goldens are never read here.
            logical = logical_svg(catalog, sdp_uid)
            bands = [tuple(float(m.group(i)) for i in range(1, 5)) for m in re.finditer(r'<rect class="band" x="(-?[\d.]+)" y="(-?[\d.]+)" width="([\d.]+)" height="([\d.]+)"', logical)]
            nodes = node_rects(logical)

            def band_of(uid: str):
                if uid not in nodes:
                    return None
                nx, ny, nw, nh = nodes[uid]
                return next((b for b in bands if b[0] <= nx and nx + nw <= b[0] + b[2] and b[1] <= ny and ny + nh <= b[1] + b[3]), None)

            for source, target, pts in self._edges(logical):
                band = band_of(source)
                if source != target and band is not None and band == band_of(target):
                    self._assert_inside("logical band", source, target, pts, band)
                    checked["logical"] += 1

            deployment = xml.dom.minidom.parseString(deployment_svg(catalog, sdp_uid))
            lane_of: dict[str, tuple] = {}
            for g in deployment.documentElement.getElementsByTagName("g"):
                if g.getAttribute("class") == "zlane":
                    rect = self._rect(g)
                    # Only boxes directly in the lane: boxes inside a data store container keep the existing routing.
                    for child in g.childNodes:
                        if getattr(child, "tagName", "") == "g" and child.getAttribute("class").split()[0] == "node":
                            lane_of[child.getAttribute("data-id")] = (id(g), rect)
            for source, target, pts in self._edges(deployment_svg(catalog, sdp_uid)):
                if source != target and source in lane_of and target in lane_of and lane_of[source][0] == lane_of[target][0]:
                    self._assert_inside("deployment lane", source, target, pts, lane_of[source][1])
                    checked["deployment"] += 1
        self.assertGreater(checked["logical"], 0, "fixture has no same-band edge to check")
        self.assertGreater(checked["deployment"], 0, "fixture has no same-lane edge to check")

    def test_toolbars_default_to_show_all(self) -> None:
        page, _ = generate_diagram.build(FIXTURE, FIXTURE_SDP)
        for fid in ("fig-logical", "fig-deployment"):
            self.assertRegex(page, r'<input type="checkbox" data-all="' + fid + r'" checked>')
        css = page.split("<style>")[1].split("</style>")[0]
        script = page.split("<script>")[1].split("</script>")[0]
        self.assertIn("svg.focus:not(.quiet) .edge:not(.on){opacity:.15}", css)
        self.assertIn("svg.classList.toggle('focus',!!id)", script)
        self.assertIn("tog.checked=true", script)

    def test_description_paragraphs_describe_show_all_default(self) -> None:
        page, _ = generate_diagram.build(FIXTURE, FIXTURE_SDP)
        self.assertEqual(page.count("All connections are shown"), 2)
        self.assertIn("Clear the checkbox to hide them until a box is selected", page)
        self.assertNotIn("Connections are hidden until you hover", page)

    def test_column_constants_and_natural_width(self) -> None:
        self.assertEqual(generate_diagram.LOGICAL_COLUMNS, 5)
        self.assertEqual(generate_diagram.DEPLOY_COLUMNS, 4)
        self.assertEqual(generate_diagram.LOGICAL_BOX_W, 200)
        self.assertEqual(generate_diagram.FIGURE_MIN_WIDTH, 760)
        page, _ = generate_diagram.build(FIXTURE, "FX Large Synthetic Pattern")
        css = page.split("<style>")[1].split("</style>")[0]
        self.assertIn(f"min-width:{generate_diagram.FIGURE_MIN_WIDTH}px", css)
        self.assertIn("svg.actual-size{width:var(--natural-width);min-width:var(--natural-width);max-width:none}", css)
        self.assertRegex(page, r"\.scroll,\.tw\{overflow-x:auto")
        script = page.split("<script>")[1].split("</script>")[0]
        self.assertIn("data-fig-fit", script)
        self.assertIn("actual-size", script)
        for fid in ("fig-logical", "fig-deployment"):
            fig = figure_of(page, fid)
            width = int(re.search(r'<svg [^>]*?width="(\d+)"', fig).group(1))
            self.assertGreater(width, generate_diagram.FIGURE_MIN_WIDTH)
            self.assertIsNone(re.search(r'min-width:\d+px', fig), fig[:200])
            self.assertEqual(int(re.search(r'data-natural-width="(\d+)"', fig).group(1)), width)
            self.assertIn(f'style="--natural-width:{width}px"', fig)
            self.assertIn(f'data-fig-fit="{fid}"', page)
            self.assertIn(f'aria-pressed="true" title="Scale the figure to the page width, or show it at actual size and scroll">Fit width</button>', page)

    def test_default_figures_emit_no_inline_min_width_wider_than_the_floor(self) -> None:
        page, _ = generate_diagram.build(FIXTURE, "FX Large Synthetic Pattern")
        floor = generate_diagram.FIGURE_MIN_WIDTH
        for fid in ("fig-logical", "fig-deployment"):
            fig = figure_of(page, fid)
            for match in re.finditer(r'min-width:(\d+)px', fig):
                self.assertLessEqual(int(match.group(1)), floor, fid)
            self.assertNotIn('style="min-width:', fig)

    def test_examples_workspace_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs = []
            for n in (1, 2):
                out, svg = Path(tmp) / f"html{n}", Path(tmp) / f"svg{n}"
                code, _o, _e = run_cli(["--workspace", str(EXAMPLES), "--all", "--output-dir", str(out), "--svg-dir", str(svg)])
                self.assertEqual(code, 0)
                runs.append({p.relative_to(out.parent).as_posix().replace(f"html{n}", "h").replace(f"svg{n}", "s"): p.read_bytes() for d in (out, svg) for p in sorted(d.iterdir())})
            self.assertTrue(runs[0])
            self.assertEqual(runs[0], runs[1])


class InterfaceEntranceTests(unittest.TestCase):
    """AC5: one attachment point per declared interface on a box's top edge, in both views."""

    @staticmethod
    def expected_x(left: float, count: int, index: int) -> float:
        """The plan's formula, written out here (not the renderer's helper)."""
        if count <= 1:
            return left + 200 / 2 - 20
        step = max(5, int(60 / (count - 1) / 5 + 0.5) * 5)
        return left + 30 + index * step

    def test_attachment_points_for_one_two_three_and_fourteen_interfaces(self) -> None:
        self.assertEqual([self.expected_x(0, 1, 0)], [80])
        self.assertEqual([self.expected_x(0, 2, i) for i in range(2)], [30, 90])
        self.assertEqual([self.expected_x(0, 3, i) for i in range(3)], [30, 60, 90])
        self.assertEqual([self.expected_x(0, 14, i) for i in (0, 13)], [30, 95])
        for count in (0, 1, 2, 3, 14):
            for index in range(max(count, 1)):
                with self.subTest(count=count, index=index):
                    edge = generate_diagram.DiagramEdge("a", "b")
                    names = [f"i{k}" for k in range(count)]
                    edge.target_interface = names[index] if count else ""
                    got = generate_diagram.attach_in(100, 200, generate_diagram._slot(names, edge))
                    self.assertEqual(got, self.expected_x(100, count, index))
                    self.assertEqual(got % 5, 0)

    def test_entrance_selection(self) -> None:
        names = ["x", "y", "z"]
        pick = lambda name: generate_diagram._slot(names, generate_diagram.DiagramEdge("a", "b", target_interface=name))
        self.assertEqual(pick("z"), (2, 3))
        self.assertEqual(pick(""), (0, 3))
        self.assertEqual(pick("nope"), (0, 3))  # a derived _interface that names no surface: the first point

    def test_fixture_edges_enter_through_their_interface(self) -> None:
        # (source, target, interface index, count): the fixture's two-interface component and two-interface data component
        cases = [
            ("FXPRD00001-0001", "FXPRD00002-0001", 0, 3),  # targetInterface orders-api
            ("FXPRD00003-0001", "FXPRD00002-0001", 1, 3),  # targetInterface order-events
            ("FXPRD00001-0001", "FXDCP00001-0001", 0, 2),  # targetInterface session-write
            ("FXPRD00002-0001", "FXDCP00001-0001", 1, 2),  # derived dependency, interface session-read
            ("FXPRD00006-0001", "FXPRD00002-0001", 2, 3),  # targetInterface order-admin: the third of three
        ]
        catalog = load_catalog(FIXTURE)
        for view, render in (("logical", logical_svg), ("deployment", deployment_svg)):
            svg = render(catalog, FIXTURE_SDP)
            rects = node_rects(svg)
            routes = {pair: run[-1][2] for pair, run in edge_pieces(svg).items()}  # the last piece enters the target
            for source, target, index, count in cases:
                with self.subTest(view=view, source=source, target=target):
                    pts = routes[(source, target)]
                    self.assertEqual(pts[-1][0], self.expected_x(rects[target][0], count, index))
                    self.assertEqual(pts[-1][1], rects[target][1])

    def test_edges_without_a_named_interface_enter_the_first_point_and_single_surfaces_keep_centre(self) -> None:
        objects = [
            component("PC-1", "Caller", runtimeSpec={"dependencies": [{"ref": "PC-2", "interface": "unknown"}, {"ref": "DC-1"}]}),
            component("PC-2", "Two", interfaces=[{"name": "a", "protocol": "REST"}, {"name": "b", "protocol": "gRPC"}]),
            {"schemaVersion": "1.0", "uid": "DC-1", "type": "data_component", "name": "Store", "targetEngine": "postgresql"},
            pattern({"G": ["PC-1", "PC-2", "DC-1"]}),
        ]
        for view in ("logical", "deployment"):
            svg = svg_for(objects, view)
            rects = node_rects(svg)
            routes = {(a, b): pts for a, b, pts in edge_polylines(svg)}
            self.assertEqual(routes[("PC-1", "PC-2")][-1][0], self.expected_x(rects["PC-2"][0], 2, 0), view)
            self.assertEqual(routes[("PC-1", "DC-1")][-1][0], self.expected_x(rects["DC-1"][0], 1, 0), view)

    def test_examples_and_fixture_render_identically_twice(self) -> None:
        for root in (FIXTURE, REPO_ROOT / "examples"):
            catalog = load_catalog(root)
            for sdp in generate_diagram.sdps(catalog):
                for render in (logical_svg, deployment_svg):
                    self.assertEqual(render(catalog, sdp["uid"]), render(catalog, sdp["uid"]))


def listener(uid: str, owner: str, protocol: str, port: int, endpoint: str = "/", kind: str = "product_component") -> dict:
    return plain(uid, "listener", uid, owner={"kind": kind, "ref": owner}, protocol=protocol, port=port, endpoint=endpoint,
                 authenticationModel="oauth", catalogStatus="complete")


class ListenerEntranceTests(unittest.TestCase):
    """#341 E5 S5.1: one attachment point per owned listener object, and targetListener picks it, in both views."""

    expected_x = staticmethod(InterfaceEntranceTests.expected_x)

    def objects(self, **caller: object) -> list:
        return [
            component("PC-1", "Caller", **caller),
            component("PC-3", "Other Caller"),
            component("PC-2", "Orders", interfaces=[{"name": "api", "protocol": "REST"}, {"name": "rpc", "protocol": "gRPC"}]),
            # written out of LISTENER_ORDER on purpose: LS-API (8080 /), LS-ADMIN (8080 /admin), LS-RPC (8092)
            listener("LS-RPC", "PC-2", "gRPC", 8092),
            listener("LS-ADMIN", "PC-2", "HTTP", 8080, "/admin"),
            listener("LS-API", "PC-2", "HTTP", 8080, "/"),
            listener("LS-ELSE", "PC-3", "HTTP", 80),
            plain("REL-1", "relationship", "calls rpc", source="PC-1", target="PC-2", label="calls rpc", targetListener="LS-RPC", targetInterface="api"),
            plain("REL-2", "relationship", "calls admin", source="PC-3", target="PC-2", label="calls admin", targetListener="LS-ADMIN"),
            pattern({"G": ["PC-1", "PC-3", "PC-2"]}),
        ]

    def test_owned_listener_order_is_fixed(self) -> None:
        objects = self.objects()
        catalog = {o["uid"]: o for o in objects}
        self.assertEqual(generate_diagram.owned_listeners(catalog)["PC-2"], ["LS-API", "LS-ADMIN", "LS-RPC"])
        backwards = {o["uid"]: o for o in reversed(objects)}
        self.assertEqual(generate_diagram.owned_listeners(backwards), generate_diagram.owned_listeners(catalog))
        same = {**catalog, "LS-B": listener("LS-B", "PC-2", "http", 8080, "/admin/"), "LS-A": listener("LS-A", "PC-2", "HTTP", 8080, "/admin")}
        self.assertEqual(generate_diagram.owned_listeners(same)["PC-2"][1:4], ["LS-A", "LS-ADMIN", "LS-B"])  # ties by uid

    def test_nodes_carry_listeners_and_entrances_prefer_them(self) -> None:
        model = generate_diagram.diagram_of(model_of(self.objects()))
        node = {n.uid: n for n in model.nodes}["PC-2"]
        self.assertEqual(node.listeners, ["LS-API", "LS-ADMIN", "LS-RPC"])
        self.assertEqual(generate_diagram.entrance_keys(node), node.listeners)
        caller = {n.uid: n for n in model.nodes}["PC-1"]
        self.assertEqual(generate_diagram.entrance_keys(caller), [])
        self.assertNotIn("LS-RPC", {n.uid for n in model.nodes})  # a listener is never a box

    def test_target_listener_wins_over_target_interface(self) -> None:
        keys = ["LS-ADMIN", "LS-API", "LS-RPC"]
        edge = generate_diagram.DiagramEdge("a", "b", target_interface="LS-API", target_listener="LS-RPC")
        self.assertEqual(generate_diagram._slot(keys, edge), (2, 3))
        self.assertEqual(generate_diagram._slot(keys, generate_diagram.DiagramEdge("a", "b", target_interface="api")), (0, 3))
        self.assertEqual(generate_diagram._slot(["api", "rpc"], generate_diagram.DiagramEdge("a", "b", target_interface="rpc", target_listener="LS-RPC")), (1, 2))

    def test_edges_enter_the_listener_they_name_in_both_views(self) -> None:
        for view in ("logical", "deployment"):
            svg = svg_for(self.objects(), view)
            rects = node_rects(svg)
            routes = {(a, b): pts for a, b, pts in edge_polylines(svg)}
            with self.subTest(view=view):
                self.assertEqual(routes[("PC-1", "PC-2")][-1][0], self.expected_x(rects["PC-2"][0], 3, 2))
                self.assertEqual(routes[("PC-3", "PC-2")][-1][0], self.expected_x(rects["PC-2"][0], 3, 1))
                self.assertEqual(routes[("PC-1", "PC-2")][-1][1], rects["PC-2"][1])

    def test_edge_listener_first_and_interface_only_as_fallback(self) -> None:
        # a listener plus a legacy targetInterface: the edge keeps the listener only (entrance, family, port)
        model = model_of(self.objects())
        edges = {e.uid: e for e in model.edges}
        self.assertEqual((edges["REL-1"].target_listener, edges["REL-1"].target_interface), ("LS-RPC", ""))
        self.assertEqual(model._relationship_family(edges["REL-1"]), (generate_diagram.family("gRPC"), "gRPC", "LS-RPC"))
        # no targetListener: the interface decides exactly as before
        objects = self.objects()
        objects[7] = {k: v for k, v in objects[7].items() if k != "targetListener"}
        legacy = {e.uid: e for e in model_of(objects).edges}["REL-1"]
        self.assertEqual((legacy.target_listener, legacy.target_interface), ("", "api"))
        fam, protocol, name = model_of(objects)._relationship_family(legacy)
        self.assertEqual((fam, protocol, name), (generate_diagram.family("REST"), "REST", "api"))
        # the listener wins even when the interface names a different protocol
        self.assertNotEqual(generate_diagram.family("gRPC"), generate_diagram.family("REST"))

    def test_a_listener_owned_by_another_object_is_ignored(self) -> None:
        objects = self.objects()
        objects[7] = {**objects[7], "targetListener": "LS-ELSE"}
        edge = [e for e in model_of(objects).edges if e.uid == "REL-1"][0]
        self.assertEqual(edge.target_listener, "")
        svg = svg_for(objects)
        rects = node_rects(svg)
        routes = {(a, b): pts for a, b, pts in edge_polylines(svg)}
        self.assertEqual(routes[("PC-1", "PC-2")][-1][0], self.expected_x(rects["PC-2"][0], 3, 0))

    def test_derived_dependency_naming_a_listener_enters_it(self) -> None:
        objects = [o for o in self.objects() if o["uid"] not in ("REL-1", "REL-2")]
        objects[0] = component("PC-1", "Caller", runtimeSpec={"dependencies": [{"ref": "PC-2", "interface": "LS-ADMIN"}]})
        svg = svg_for(objects)
        rects = node_rects(svg)
        routes = {(a, b): pts for a, b, pts in edge_polylines(svg)}
        self.assertEqual(routes[("PC-1", "PC-2")][-1][0], self.expected_x(rects["PC-2"][0], 3, 1))

    def test_labels_are_unchanged_and_no_port_in_the_application_view(self) -> None:
        with_listeners = svg_for(self.objects())
        self.assertNotIn("8092", with_listeners)
        self.assertNotIn("8080", with_listeners)
        self.assertIn("calls rpc", with_listeners)

    def test_render_does_not_depend_on_file_order(self) -> None:
        for view in ("logical", "deployment"):
            self.assertEqual(svg_for(self.objects(), view), svg_for(list(reversed(self.objects())), view), view)


class PortResolutionTests(unittest.TestCase):
    """Port resolution and the deployment-view port labels (interfaces-exposure, AC6 and AC7 for target ports)."""

    @staticmethod
    def cat(*objects: dict) -> dict:
        return {o["uid"]: o for o in objects}

    @staticmethod
    def rel(uid: str, source: str, target: str, **extra: object) -> dict:
        return plain(uid, "relationship", uid, source=source, target=target, **extra)

    def model(self, objects: list, groups: list, **sdp_extra: object) -> generate_diagram.Model:
        sdp = {
            **plain("SDP-1", "software_deployment_pattern", "Demo Pattern"),
            "networkZones": [{"id": "z1", "name": "Zone One", "tier": "application"}, {"id": "z2", "name": "Zone Two", "tier": "data"}],
            "serviceGroups": groups,
            **sdp_extra,
        }
        return generate_diagram.Model(self.cat(*objects, sdp), sdp, False)

    def derived_model(self, objects: list, groups: list) -> generate_diagram.Model:
        """A model whose catalog also holds the relationships derived from runtimeSpec.dependencies."""
        sdp = {**plain("SDP-1", "software_deployment_pattern", "Demo Pattern"), "serviceGroups": groups}
        catalog = self.cat(*objects, sdp)
        catalog.update(derive_inline_relationships(catalog))
        return generate_diagram.Model(catalog, sdp, False)

    @staticmethod
    def group(name: str, refs: list, target: str = "east", **extra: object) -> dict:
        return {"name": name, "deploymentTarget": target, "deployableObjects": [{"ref": r, "networkZone": "z1"} for r in refs], **extra}

    def far(self, objects: list, groups: list) -> list:
        """The far-end technology line of every edge of the model, in edge order."""
        return [e.far_tech for e in self.model(objects, groups).deployment_edges]

    def one_edge(self, target_obj: dict, extra_objects: list = (), rel: dict | None = None, groups: list | None = None) -> str:
        source = plain("SRC", "product_component", "Source")
        objects = [source, target_obj, *extra_objects, rel or self.rel("R1", "SRC", target_obj["uid"], technology="")]
        found = self.far(objects, groups or [self.group("G", ["SRC", target_obj["uid"]])])
        self.assertEqual(len(found), 1)
        return found[0]

    def test_own_inbound_port_by_family_http_port_for_rest_interface(self) -> None:
        target = plain(
            "TGT", "product_component", "Target",
            interfaces=[{"name": "api", "protocol": "REST"}],
            runtimeSpec={"ports": [{"number": 9090, "protocol": "gRPC", "name": "g"}, {"number": 8080, "protocol": "HTTP", "name": "http"}]},
        )
        rel = self.rel("R1", "SRC", "TGT", targetInterface="api")
        self.assertEqual(self.one_edge(target, rel=rel), "http 8080")

    def test_own_port_by_interface_name_when_no_family_matches(self) -> None:
        target = plain(
            "TGT", "product_component", "Target",
            interfaces=[{"name": "events", "protocol": "other"}],
            runtimeSpec={"ports": [{"number": 7001, "protocol": "Thing", "name": "audit"}, {"number": 7002, "protocol": "Thing", "name": "events"}]},
        )
        self.assertEqual(self.one_edge(target, rel=self.rel("R1", "SRC", "TGT", targetInterface="events")), "Thing 7002")

    def test_outbound_ports_never_count(self) -> None:
        ports = [{"number": 9999, "protocol": "gRPC", "name": "out", "direction": "outbound"}]
        target = plain("TGT", "product_component", "Target", interfaces=[{"name": "g", "protocol": "gRPC"}], runtimeSpec={"ports": ports})
        self.assertEqual(self.one_edge(target, rel=self.rel("R1", "SRC", "TGT", targetInterface="g")), "")
        ports += [{"number": 8092, "protocol": "gRPC", "name": "in", "direction": "bidirectional"}]
        self.assertEqual(self.one_edge(target, rel=self.rel("R1", "SRC", "TGT", targetInterface="g")), "gRPC 8092")
        ports[0]["direction"] = "inbound"  # an undirected or inbound port before it wins by order
        self.assertEqual(self.one_edge(target, rel=self.rel("R1", "SRC", "TGT", targetInterface="g")), "gRPC 9999")

    def test_substrate_listener_by_family_then_single_listener(self) -> None:
        target = plain("TGT", "product_component", "Target", interfaces=[{"name": "g", "protocol": "gRPC"}])
        both = plain("RT", "runtime_service", "Runtime", listeners=[
            {"name": "http", "protocol": "REST", "port": 8080}, {"name": "grpc", "protocol": "gRPC", "port": 8092}])
        groups = [self.group("G", ["SRC", "TGT"], substrate="RT")]
        rel = self.rel("R1", "SRC", "TGT", targetInterface="g")
        self.assertEqual(self.one_edge(target, [both], rel, groups), "gRPC 8092")
        single = plain("RT", "runtime_service", "Runtime", listeners=[{"name": "https", "protocol": "REST", "port": 8443}])
        self.assertEqual(self.one_edge(target, [single], rel, groups), "https 8443")  # no family match, one listener
        none = plain("RT", "runtime_service", "Runtime", listeners=[
            {"name": "a", "protocol": "REST", "port": 1}, {"name": "b", "protocol": "REST", "port": 2}])
        self.assertEqual(self.one_edge(target, [none], rel, groups), "")  # no family match, two listeners

    def test_substrate_falls_back_to_runs_on_without_a_group_substrate(self) -> None:
        target = plain("TGT", "product_component", "Target", runsOn="RT")
        rt = plain("RT", "runtime_service", "Runtime", listeners=[{"name": "http", "protocol": "HTTP", "port": 80}])
        self.assertEqual(self.one_edge(target, [rt]), "http 80")

    def test_data_component_uses_its_stores_listener_redis_by_interface(self) -> None:
        target = plain("TGT", "data_component", "Cache", runsOn="ST", interfaces=[{"name": "data", "protocol": "Redis"}])
        store = plain("ST", "data_store_service", "Store", listeners=[
            {"name": "sql", "protocol": "SQL", "port": 5432}, {"name": "redis", "protocol": "Redis", "port": 6379}])
        self.assertEqual(self.one_edge(target, [store]), "Redis 6379")

    def test_data_component_implicit_surface_from_target_engine(self) -> None:
        target = plain("TGT", "data_component", "Orders", runsOn="ST", targetEngine="postgresql")
        store = plain("ST", "data_store_service", "Store", listeners=[
            {"name": "redis", "protocol": "Redis", "port": 6379}, {"name": "sql", "protocol": "SQL", "port": 5432}])
        self.assertEqual(self.one_edge(target, [store]), "SQL 5432")

    def test_data_component_engine_family_is_its_own(self) -> None:
        target = plain("TGT", "data_component", "Docs", runsOn="ST", targetEngine="mongodb")
        store = plain("ST", "data_store_service", "Store", listeners=[
            {"name": "web", "protocol": "REST", "port": 8080}, {"name": "m", "protocol": "MongoDB", "port": 27017}])
        self.assertEqual(self.one_edge(target, [store]), "MongoDB 27017")

    def test_other_interface_matches_only_other_and_ignores_technology(self) -> None:
        target = plain("TGT", "product_component", "Target", interfaces=[{"name": "ev", "protocol": "other"}])
        rt = plain("RT", "runtime_service", "Runtime", listeners=[
            {"name": "https", "protocol": "REST", "port": 443}, {"name": "ev", "protocol": "other", "port": 7000}])
        rel = self.rel("R1", "SRC", "TGT", targetInterface="ev", technology="HTTPS")
        self.assertEqual(self.one_edge(target, [rt], rel, [self.group("G", ["SRC", "TGT"], substrate="RT")]), "HTTPS · other 7000")

    def test_port_only_edge_draws_no_source_label_and_a_one_line_row(self) -> None:
        store = plain("ST", "data_store_service", "Store", listeners=[{"name": "sql", "protocol": "SQL", "port": 5432}])
        model = self.model(
            [plain("SRC", "product_component", "Source"), store, plain("R1", "relationship", "R1", source="SRC", target="ST")],
            [self.group("G", ["SRC"]), self.group("S", ["ST"], target="west")],
        )
        svg = generate_diagram.render_deployment_svg(generate_diagram.diagram_of(model))
        body = re.search(r'<g class="edge" data-from="SRC" data-to="ST">(.*?)</g>', svg, re.S).group(1)
        self.assertNotIn('class="lb lb-s"', body)
        self.assertEqual(re.findall(r'<tspan[^>]*>([^<]*)</tspan>', re.search(r'<text class="lb lb-t".*?</text>', body, re.S).group(0)), ["SQL 5432"])
        self.assertFalse(generate_diagram._has_tech(generate_diagram.DiagramEdge(source="a", target="b", far_tech="SQL 5432")))

    def test_data_component_without_a_store_has_no_port(self) -> None:
        self.assertEqual(self.one_edge(plain("TGT", "data_component", "Orders", targetEngine="postgresql")), "")

    def test_data_store_target_matches_by_technology_then_single(self) -> None:
        store = plain("TGT", "data_store_service", "Store", listeners=[
            {"name": "redis", "protocol": "Redis", "port": 6379}, {"name": "sql", "protocol": "SQL", "port": 5432}])
        self.assertEqual(self.one_edge(store, rel=self.rel("R1", "SRC", "TGT", technology="PostgreSQL")), "PostgreSQL · SQL 5432")
        self.assertEqual(self.one_edge(store), "")  # nothing to match on and two listeners
        single = plain("TGT", "data_store_service", "Store", listeners=[{"name": "sql", "protocol": "SQL", "port": 5432}])
        self.assertEqual(self.one_edge(single), "SQL 5432")

    def test_external_target_and_self_loop_have_no_port(self) -> None:
        source = plain("SRC", "product_component", "Source", runsOn="RT", interfaces=[{"name": "a", "protocol": "REST"}])
        rt = plain("RT", "runtime_service", "Runtime", listeners=[{"name": "http", "protocol": "REST", "port": 80}])
        rels = [plain("R1", "relationship", "R1", source="SRC", externalTarget="Somewhere"), self.rel("R2", "SRC", "SRC")]
        model = self.model([source, rt, *rels], [self.group("G", ["SRC"])])
        self.assertEqual([e.far_tech for e in model.deployment_edges], ["", ""])

    def test_derived_dependency_interface_hint(self) -> None:
        target = plain("TGT", "product_component", "Target", interfaces=[{"name": "rest", "protocol": "REST"}, {"name": "g", "protocol": "gRPC"}], runsOn="RT")
        rt = plain("RT", "runtime_service", "Runtime", listeners=[
            {"name": "http", "protocol": "REST", "port": 8080}, {"name": "grpc", "protocol": "gRPC", "port": 8092}])
        source = plain("SRC", "product_component", "Source", runtimeSpec={"dependencies": [{"ref": "TGT", "interface": "g"}]})
        model = self.derived_model([source, target, rt], [self.group("G", ["SRC", "TGT"])])
        (edge,) = model.deployment_edges
        self.assertEqual((edge.target_interface, edge.far_tech), ("g", "gRPC 8092"))
        # a hint that names no interface only picks the family; the edge keeps no targetInterface
        source["runtimeSpec"]["dependencies"][0]["interface"] = "HTTP/2 stream"
        (edge,) = self.derived_model([source, target, rt], [self.group("G", ["SRC", "TGT"])]).deployment_edges
        self.assertEqual((edge.target_interface, edge.interface_hint, edge.far_tech), ("", "HTTP/2 stream", "gRPC 8092"))

    def test_label_technology_rule(self) -> None:
        far = generate_diagram.far_end_technology
        self.assertEqual(far("", "SQL 5432"), "SQL 5432")
        self.assertEqual(far(" sql ", "SQL 5432"), "SQL 5432")  # case-insensitive and trimmed
        self.assertEqual(far("gRPC", "gRPC 8092"), "gRPC 8092")
        self.assertEqual(far("PostgreSQL wire protocol", "SQL 5432"), "PostgreSQL wire protocol · SQL 5432")
        self.assertEqual(far("REST", "gRPC 8092"), "REST · gRPC 8092")
        self.assertEqual(far("HTTPS JSON", "http 8080"), "HTTPS JSON · http 8080")
        self.assertEqual(far("SQL", ""), "SQL")  # no port: the recorded technology as is
        self.assertEqual(generate_diagram.port_chain([], "SQL 5432"), "SQL 5432")

    def test_listener_text_prints_web_listeners_by_name(self) -> None:
        text = generate_diagram.listener_text
        self.assertEqual(text({"name": "HTTPS", "protocol": "REST", "port": 443}), "https 443")
        self.assertEqual(text({"name": "web", "protocol": "HTTP", "port": 80}), "web 80")
        self.assertEqual(text({"name": "", "protocol": "HTTPS", "port": 443}), "https 443")
        self.assertEqual(text({"name": "sql", "protocol": "SQL", "port": 5432}), "SQL 5432")
        self.assertEqual(text({"name": "g", "protocol": "HTTP/2", "port": 8092}), "HTTP/2 8092")
        self.assertEqual(text({"name": "g", "protocol": "HTTP/2", "port": 8092}, "gRPC"), "gRPC 8092")
        self.assertEqual(text({"name": "http", "protocol": "HTTP", "port": 8080}, "gRPC"), "http 8080")  # web keeps its name

    def test_family_matched_port_prints_the_interface_protocol(self) -> None:  # amendment A2
        own = plain(
            "TGT", "product_component", "Target",
            interfaces=[{"name": "admin", "protocol": "gRPC"}],
            runtimeSpec={"ports": [{"number": 8092, "protocol": "HTTP/2", "name": "h2", "direction": "inbound"}]},
        )
        rel = self.rel("R1", "SRC", "TGT", targetInterface="admin", technology="gRPC")
        self.assertEqual(self.one_edge(own, rel=rel), "gRPC 8092")  # not gRPC · HTTP/2 8092
        # a substrate listener matched by family prints the interface's word too
        target = plain("TGT", "product_component", "Target", interfaces=[{"name": "admin", "protocol": "gRPC"}])
        rt = plain("RT", "runtime_service", "Runtime", listeners=[
            {"name": "web", "protocol": "REST", "port": 8080}, {"name": "h2", "protocol": "HTTP/2", "port": 8092}])
        groups = [self.group("G", ["SRC", "TGT"], substrate="RT")]
        self.assertEqual(self.one_edge(target, [rt], rel, groups), "gRPC 8092")
        # an unmatched single-listener fallback prints as recorded
        lone = plain("RT", "runtime_service", "Runtime", listeners=[{"name": "t", "protocol": "Thrift", "port": 9090}])
        self.assertEqual(self.one_edge(target, [lone], rel, groups), "gRPC · Thrift 9090")
        # the web family keeps the lower-cased-name rule: a REST interface on a REST port reads by its name
        web = plain("TGT", "product_component", "Target", interfaces=[{"name": "api", "protocol": "REST"}],
                    runtimeSpec={"ports": [{"number": 8082, "protocol": "REST", "name": "rest"}]})
        self.assertEqual(self.one_edge(web, rel=self.rel("R1", "SRC", "TGT", targetInterface="api")), "rest 8082")

    def test_deployment_labels_on_fixture_edges_and_the_application_view_has_no_ports(self) -> None:
        catalog = load_catalog(FIXTURE)
        deployment = deployment_svg(catalog, FIXTURE_SDP)
        logical = logical_svg(catalog, FIXTURE_SDP)

        def far_lines(svg: str, source: str, target: str) -> list:
            """The label phrase and the technology line of an edge, from its callout (the labels clip long text)."""
            body = re.search(rf'<g class="edge" data-from="{source}" data-to="{target}">(.*?)</g>', svg, re.S).group(1)
            callout = re.search(r'<text class="callout"[^>]*>(.*?)</text>', body, re.S).group(1)
            phrase, tech = re.match(r'([^<]*)(?:<tspan class="tech">(?: / )?([^<]*)</tspan>)?', callout).groups()
            return [xml_unescape(phrase), xml_unescape(tech or "")]

        self.assertEqual(far_lines(deployment, "FXPRD00001-0001", "FXPRD00002-0001"), ["places orders", "HTTPS JSON · http 8080"])
        self.assertEqual(far_lines(deployment, "FXPRD00003-0001", "FXPRD00002-0001"), ["consumes order messages", "AMQP 5672"])
        # from fx-dc-west into the exposed Application group: through the load balancer's gRPC listener (AC6, AC7)
        self.assertEqual(far_lines(deployment, "FXPRD00006-0001", "FXPRD00002-0001"), ["administers orders", "gRPC 8443 → gRPC 8092 via FX Public Load Balancer"])
        self.assertEqual(far_lines(deployment, "FXPRD00002-0001", "FXDST00001-0001"), ["reads and writes orders", "SQL 5432"])
        self.assertEqual(far_lines(deployment, "FXPRD00004-0001", "FXDST00001-0001"), ["reads historic carts", "PostgreSQL wire protocol · SQL 5432"])
        # A2: FX Order API's port 8092 is recorded as HTTP/2 and matched to the gRPC interface by family: it reads gRPC 8092
        self.assertEqual(far_lines(deployment, "FXPRD00004-0001", "FXPRD00002-0001"), ["replays legacy orders", "gRPC 8092"])
        self.assertEqual(far_lines(logical, "FXPRD00003-0001", "FXPRD00002-0001"), ["consumes order messages", "AMQP"])
        self.assertEqual(far_lines(logical, "FXPRD00001-0001", "FXPRD00002-0001"), ["places orders", "HTTPS JSON"])
        reg_deployment = deployment_svg(catalog, "FXSDP00002-0001")
        self.assertEqual(far_lines(reg_deployment, "FXPRD00010-0001", "FXDCP00004-0001"), ["writes audit trail", "Redis 6379"])
        self.assertEqual(far_lines(reg_deployment, "FXNET00002-0001", "FXPRD00010-0001"), ["routes ledger requests", "https 8443"])
        for port in ("5432", "5433", "6379", "8080", "8092", "8443"):
            self.assertNotIn(port, logical)
            self.assertNotIn(port, logical_svg(catalog, "FXSDP00002-0001"))

    def test_generate_diagram_imports_protocol_families(self) -> None:
        source = (REPO_ROOT / "framework" / "tools" / "generate_diagram.py").read_text(encoding="utf-8")
        self.assertRegex(source, r"(?m)^from protocol_families import family\b")
        self.assertNotRegex(source, r"PROTOCOL_FAMILY|ENGINE_PROTOCOL|def family\b")
        tree = __import__("ast").parse(source)
        names = {t.id for n in tree.body if isinstance(n, __import__("ast").Assign) for t in n.targets if isinstance(t, __import__("ast").Name)}
        self.assertEqual([n for n in names if "PROTOCOL" in n.upper()], [])


class EdgeDeviceChainTests(unittest.TestCase):
    """AC8: the exposure model, the edge device row of an exposed zone lane and the hops through it (deployment view)."""

    LB = plain("LB", "network_service", "Balancer", productName="FX Balancer", listeners=[
        {"name": "https", "protocol": "REST", "port": 443}, {"name": "grpc", "protocol": "gRPC", "port": 8443}])
    FW = plain("FW", "network_service", "Firewall", listeners=[{"name": "https", "protocol": "REST", "port": 443}])
    BARE = plain("BARE", "network_service", "Bare")  # no listener: contributes no port

    @staticmethod
    def ra(*entries: dict) -> dict:
        return plain("RA-1", "reference_architecture", "Reference", serviceGroups=[{"name": "Edge", "deployableObjects": list(entries)}])

    @staticmethod
    def group(name: str, refs: list, target: str = "east", zone: str = "z1", **extra: object) -> dict:
        return {"name": name, "deploymentTarget": target, "deployableObjects": [{"ref": r, "networkZone": zone} for r in refs], **extra}

    def model(self, objects: list, groups: list, follows: str = "RA-1") -> generate_diagram.Model:
        sdp = {
            **plain("SDP-1", "software_deployment_pattern", "Demo Pattern"),
            "networkZones": [{"id": "z1", "name": "Zone One", "tier": "application"}, {"id": "z2", "name": "Zone Two", "tier": "data"}],
            "serviceGroups": groups,
        }
        if follows:
            sdp["followsReferenceArchitecture"] = follows
        catalog = {o["uid"]: o for o in [*objects, sdp]}
        return generate_diagram.Model(catalog, sdp, False)

    def chains(self, model: generate_diagram.Model) -> dict:
        return {c.group: c.exposed_through for c in model.containers}

    def test_exposure_rules(self) -> None:
        web = plain("WEB", "product_component", "Web")
        data = plain("DAT", "data_component", "Data")
        lb_slot = {"objectType": "network_service", "slot": "load-balancer", "fills": "LB"}
        objects = [web, data, self.LB, self.FW, self.ra(lb_slot)]
        model = self.model(objects, [
            self.group("Default", ["WEB"]),
            self.group("Off", ["WEB"], exposedThrough="none"),
            self.group("One", ["WEB"], exposedThrough="FW"),
            self.group("Two", ["WEB"], exposedThrough=["LB", "FW"]),
            self.group("DataTier", ["DAT"]),
            self.group("DataOwn", ["DAT"], exposedThrough="FW"),
        ])
        got = self.chains(model)
        # Off, One, Two and DataOwn list WEB or DAT again (placed first above); they still carry their own chain
        self.assertEqual(got["Default"], ["LB"])
        self.assertEqual(got["DataTier"], [])  # a data tier is never exposed by the slot default
        groups = [self.group("Off", ["WEB"], exposedThrough="none"), self.group("One", ["WEB"], target="w1", exposedThrough="FW"),
                  self.group("Two", ["WEB"], target="w2", exposedThrough=["LB", "FW"]), self.group("DataOwn", ["DAT"], exposedThrough="FW")]
        for g in groups:
            with self.subTest(group=g["name"]):
                self.assertEqual(self.chains(self.model(objects, [g]))[g["name"]], {"Off": [], "One": ["FW"], "Two": ["LB", "FW"], "DataOwn": ["FW"]}[g["name"]])
        # no reference architecture, an unfilled slot, a non-edge slot: not exposed
        self.assertEqual(self.chains(self.model(objects, [self.group("G", ["WEB"])], follows=""))["G"], [])
        for entry in ({"slot": "load-balancer"}, {"slot": "application-runtime", "fills": "LB"}):
            objects2 = [web, self.LB, self.ra(entry)]
            self.assertEqual(self.chains(self.model(objects2, [self.group("G", ["WEB"])]))["G"], [])

    def test_slot_chain_order_is_protection_then_availability_then_routing(self) -> None:
        ingress = plain("ING", "network_service", "Ingress")
        entries = [{"slot": "ingress", "fills": "ING"}, {"slot": "load-balancer", "fills": "LB"}, {"slot": "firewall", "fills": "FW"}]
        model = self.model([plain("WEB", "product_component", "Web"), self.LB, self.FW, ingress, self.ra(*entries)], [self.group("G", ["WEB"])])
        self.assertEqual(self.chains(model)["G"], ["FW", "LB", "ING"])

    def test_one_row_per_exposed_group_in_its_own_first_lane(self) -> None:
        # A3: groups never share a row; two groups with the same chain in one target and zone each draw it
        comps = [plain(u, "product_component", u) for u in ("A", "B", "C", "A2")]
        objects = [*comps, self.LB, self.FW, self.ra({"slot": "load-balancer", "fills": "LB"})]
        sdp_groups = [
            self.group("GA", ["A"]), self.group("GB", ["B"]), self.group("GC", ["C"], exposedThrough=["FW", "LB"]),
        ]
        sdp_groups[0]["deployableObjects"].append({"ref": "A2", "networkZone": "z2"})  # a second lane: no row there
        model = self.model(objects, sdp_groups)
        lanes = {c.group: c.lanes for c in model.containers}
        self.assertEqual([(c.definitions, c.groups) for c in lanes["GA"][0].chains], [(["LB"], ["GA"])])
        self.assertEqual(lanes["GA"][1].chains, [])
        self.assertEqual([(c.definitions, c.groups) for c in lanes["GB"][0].chains], [(["LB"], ["GB"])])
        self.assertEqual([c.definitions for c in lanes["GC"][0].chains], [["FW", "LB"]])
        svg = generate_diagram.render_deployment_svg(generate_diagram.diagram_of(model))
        rects = node_rects(svg)
        groups = {g: tuple(int(v) for v in m) for g, *m in re.findall(
            r'<g class="group[^"]*"(?: data-id="[^"]*")? data-group="([^"]*)"><title>[^<]*</title><rect class="grp" x="(\d+)" y="(\d+)" width="(\d+)" height="(\d+)"', svg)}
        for name, member in (("GA", "A"), ("GB", "B"), ("GC", "C")):
            (row,) = lanes[name][0].chains
            gx, gy, gw, gh = groups[name]
            for box in row.boxes:  # inside the group's own container, above its first lane's boxes
                x, y, w, h = rects[box]
                self.assertTrue(gx <= x and x + w <= gx + gw and gy <= y and y + h <= gy + gh, (name, box))
                self.assertLess(y, rects[member][1])
        fw, lb = lanes["GC"][0].chains[0].boxes
        self.assertEqual(rects[fw][1], rects[lb][1])
        self.assertLess(rects[fw][0], rects[lb][0])
        self.assertNotIn(">fronts ", svg)  # one chain per row: no caption
        self.assertEqual(len(re.findall(r'class="node[^"]*" data-id="exposure:', svg)), 4)

    def test_hops_only_from_another_target_and_only_through_the_target_chain(self) -> None:
        rel = lambda uid, s, t, **kw: plain(uid, "relationship", uid, source=s, target=t, **kw)
        objects = [
            plain("IN", "product_component", "Inside", interfaces=[{"name": "api", "protocol": "REST"}],
                  runtimeSpec={"ports": [{"number": 8080, "protocol": "HTTP", "name": "http"}]}),
            plain("SAME", "product_component", "Same"), plain("FAR", "product_component", "Far"), plain("OFF", "product_component", "Off"),
            self.LB, self.FW, self.BARE, self.ra({"slot": "load-balancer", "fills": "LB"}),
            rel("R1", "FAR", "IN", targetInterface="api", technology="HTTPS"),  # other target: hop
            rel("R2", "SAME", "IN", targetInterface="api"),  # same target, other group: no hop
            rel("R3", "IN", "FAR"),  # into the far group, whose own chain is [FW, BARE]; the source's chain is not used
            rel("R4", "IN", "OFF"),  # into a group with exposedThrough none
            rel("R5", "FAR", "LB"),  # into the placed device of the chain itself: no hop (it would loop through itself)
            rel("R6", "FAR", "RT"),  # into the exposed group's substrate container: through its chain
            plain("RT", "runtime_service", "Runtime"),
        ]
        model = self.model(objects, [
            self.group("Front", ["IN", "LB"], substrate="RT"), self.group("Side", ["SAME"]),
            self.group("Far", ["FAR"], target="west", exposedThrough=["FW", "BARE"]), self.group("Off", ["OFF"], target="west", exposedThrough="none"),
        ])
        edges = {e.uid: e for e in model.deployment_edges}
        self.assertEqual([model.device_ref[b] for b in edges["R1"].hops], ["LB"])
        self.assertEqual(edges["R1"].far_tech, "https 443 → http 8080")
        self.assertEqual(edges["R1"].hop_names, ["Balancer"])
        self.assertEqual((edges["R2"].hops, edges["R4"].hops, edges["R5"].hops), ([], [], []))
        self.assertEqual([model.device_ref[b] for b in edges["R6"].hops], ["LB"])
        svg = generate_diagram.render_deployment_svg(generate_diagram.diagram_of(model))
        pieces = edge_pieces(svg)
        (box,) = model.hop_of["IN"]  # the Front group's row: its load balancer
        self.assertEqual([(a, b) for a, b, _p in pieces[("FAR", box)]], [("FAR", box)])  # R5: one piece, into the box
        self.assertEqual([(a, b) for a, b, _p in pieces[("FAR", "RT")]], [("FAR", box), (box, "RT")])
        self.assertEqual([model.device_ref[b] for b in edges["R3"].hops], ["FW", "BARE"])
        self.assertEqual(edges["R3"].far_tech, "https 443")  # FW's single listener; BARE has none and adds nothing
        self.assertEqual(generate_diagram._callout_tech(edges["R3"]), "https 443 via Firewall via Bare")
        self.assertEqual(generate_diagram._callout_tech(model.edges[0]), "HTTPS")  # the Application view's edges carry no hop

    def test_placed_device_outside_its_groups_chain_keeps_its_box_and_its_edges_hop(self) -> None:
        # round 2: LB is placed in Edge (exposedThrough none); App's slot-default chain holds LB; Far is fronted by FW
        objects = [plain("APP", "product_component", "App"), plain("FAR", "product_component", "Far"), self.LB, self.FW,
                   self.ra({"slot": "load-balancer", "fills": "LB"}), plain("R1", "relationship", "R1", source="LB", target="FAR")]
        model = self.model(objects, [
            self.group("Edge", ["LB"], exposedThrough="none"), self.group("App", ["APP"]),
            self.group("Far", ["FAR"], target="west", exposedThrough="FW"),
        ])
        self.assertEqual(model.row_devices, {})
        self.assertIn("LB", [n.uid for n in model.nodes_for_view("deployment")])
        lanes = {c.group: c.lanes for c in model.containers}
        self.assertEqual(lanes["Edge"][0].members, ["LB"])  # its placed box stays in its own container
        self.assertEqual([c.definitions for c in lanes["App"][0].chains], [["LB"]])  # App draws its own copy
        (edge,) = model.deployment_edges
        self.assertEqual([model.device_ref[b] for b in edge.hops], ["FW"])  # a placed device's edge hops like any other
        svg = generate_diagram.render_deployment_svg(generate_diagram.diagram_of(model))
        self.assertIn('data-id="LB"', svg)
        self.assertEqual([(a, b) for a, b, _p in edge_pieces(svg)[("LB", "FAR")]], [("LB", edge.hops[0]), (edge.hops[0], "FAR")])

    def test_device_also_placed_is_drawn_only_in_the_row_and_keeps_its_edges(self) -> None:
        objects = [plain("WEB", "product_component", "Web"), self.LB, self.ra({"slot": "load-balancer", "fills": "LB"}),
                   plain("R1", "relationship", "R1", source="LB", target="WEB", label="routes")]
        model = self.model(objects, [self.group("G", ["WEB", "LB"])])
        self.assertNotIn("LB", [n.uid for n in model.nodes_for_view("deployment")])
        svg = generate_diagram.render_deployment_svg(generate_diagram.diagram_of(model))
        self.assertNotIn('data-id="LB"', svg)
        (box,) = model.devices
        self.assertIn(f'<g class="edge" data-from="{box}" data-to="WEB">', svg)
        # an unplaced device that a placed object reaches stays in the outside lane as well
        objects[-1] = plain("R1", "relationship", "R1", source="WEB", target="LB", label="checks")
        model = self.model(objects, [self.group("G", ["WEB"])])
        self.assertIn("LB", [n.uid for n in model.nodes_for_view("deployment") if n.outside])

    # ------------------------------------------------------------------ the fixture (fresh SVG)
    @staticmethod
    def lane_boxes(svg: str) -> dict:
        """(group name, zone id) -> the data-id of every box drawn in that zone lane, in drawn order."""
        out = {}
        marks = list(re.finditer(r'<g class="(group|zlane)(?:[^"]*)"(?: data-id="[^"]*")? data-(?:group|zone)="([^"]*)">', svg))
        marks = [m for m in marks if 'class="group store' not in m.group(0)]
        group = ""
        for k, m in enumerate(marks):
            if m.group(1) == "group":
                group = m.group(2)
                continue
            end = marks[k + 1].start() if k + 1 < len(marks) else len(svg)
            out[(group, m.group(2))] = re.findall(r'<g class="node[^"]*" data-id="([^"]*)">', svg[m.start() : end])
        return out

    def test_fixture_device_rows(self) -> None:
        catalog = load_catalog(FIXTURE)
        svg = deployment_svg(catalog, FIXTURE_SDP)
        lanes = self.lane_boxes(svg)
        devices = {k: [u.split(":")[-1] for u in v if u.startswith("exposure:")] for k, v in lanes.items()}
        # A3: Web and Application share target and zone, and each draws its own row in its own first lane
        self.assertEqual(devices[("Web", "fx-app")], ["FXNET00003-0001"])
        self.assertEqual(devices[("Application", "fx-app")], ["FXNET00003-0001"])
        self.assertEqual(devices[("Application", "fx-data")], [])  # only the group's first lane
        self.assertEqual(devices[("Partner", "fx-public")], ["FXNET00004-0001", "FXNET00003-0001"])  # exposedThrough order
        self.assertEqual(devices[("Data", "fx-data")], [])  # exposedThrough none
        self.assertEqual(devices[("Archive", "fx-data")], [])  # data-only group under the same reference architecture
        self.assertEqual(devices[("Edge", "")], ["FXNET00003-0001"])  # also placed there: drawn only in the row
        self.assertNotIn("FXNET00003-0001", lanes[("Edge", "")])
        self.assertNotIn(">fronts ", svg)  # one chain per row: no caption
        rects = node_rects(svg)
        row = [u for u in lanes[("Partner", "fx-public")] if u.startswith("exposure:")]
        self.assertEqual(rects[row[0]][1], rects[row[1]][1])
        self.assertLess(rects[row[0]][0], rects[row[1]][0])
        self.assertLess(rects[row[0]][1], rects["FXPRD00007-0001"][1])
        box = re.search(rf'<g class="node[^"]*" data-id="{row[1]}">.*?</g>', svg).group(0)
        self.assertIn("chip-network", box)
        self.assertIn(">FX Balancer<", box)
        self.assertIn(">FX Public Load Balancer<", box)
        # exposed groups without an inbound edge from another target: the row is drawn, no hop leaves it
        for group, zone in (("Edge", ""), ("Batch", "fx-app")):
            (dev,) = [u for u in lanes[(group, zone)] if u.startswith("exposure:")]
            self.assertNotIn(f'data-via="{dev}"', svg, group)
            self.assertNotIn(f'data-to="{dev}"', svg, group)

    def test_fixture_hops(self) -> None:
        catalog = load_catalog(FIXTURE)
        svg = deployment_svg(catalog, FIXTURE_SDP)
        pieces = edge_pieces(svg)
        rects = node_rects(svg)

        def devices(source: str, target: str) -> list:
            return [b.split(":")[-1] for _s, b, _p in pieces[(source, target)][:-1]]

        self.assertEqual(devices("FXPRD00006-0001", "FXPRD00001-0001"), ["FXNET00003-0001"])  # filled slot, other target
        self.assertEqual(devices("FXPRD00006-0001", "FXPRD00002-0001"), ["FXNET00003-0001"])
        self.assertEqual(devices("FXPRD00001-0001", "FXPRD00007-0001"), ["FXNET00004-0001", "FXNET00003-0001"])  # target chain only
        lanes = self.lane_boxes(svg)
        app_lb = pieces[("FXPRD00006-0001", "FXPRD00002-0001")][0][1]
        self.assertIn(app_lb, lanes[("Application", "fx-app")])  # the hop leaves the target group's own row
        # R4: the pieces of the two-device hop never cross one another
        segs = [(k, a, b) for k, (_s, _t, pts) in enumerate(pieces[("FXPRD00001-0001", "FXPRD00007-0001")]) for a, b in zip(pts, pts[1:])]
        for k1, (ax, ay), (bx, by) in segs:
            for k2, (cx, cy), (dx, dy) in segs:
                if k1 < k2 and ax == bx and cy == dy:  # a vertical of one piece and a horizontal of another
                    self.assertFalse(min(cx, dx) < ax < max(cx, dx) and min(ay, by) < cy < max(ay, by), (k1, k2, ax, cy))
                if k1 < k2 and ay == by and cx == dx:
                    self.assertFalse(min(ax, bx) < cx < max(ax, bx) and min(cy, dy) < ay < max(cy, dy), (k1, k2, cx, ay))
        for pair in (("FXPRD00001-0001", "FXPRD00002-0001"), ("FXNET00001-0001", "FXPRD00001-0001"),  # same target
                     ("FXPRD00002-0001", "FXDST00001-0001"), ("FXPRD00001-0001", "FXDCP00001-0001"),  # exposedThrough none
                     ("FXPRD00004-0001", "FXDCP00008-0001")):  # data-only group
            self.assertEqual(devices(*pair), [], pair)
        # each piece leaves a bottom and enters a top: the first device's top, device to device, the target's top
        for pair in (("FXPRD00006-0001", "FXPRD00001-0001"), ("FXPRD00001-0001", "FXPRD00007-0001")):
            run = pieces[pair]
            for source, target, pts in run:
                sx, sy, _sw, sh = rects[source]
                tx, ty, _tw, _th = rects[target]
                self.assertEqual(pts[0][1], sy + sh, (pair, source))
                self.assertEqual(pts[-1][1], ty, (pair, target))
                self.assertGreater(pts[1][1], pts[0][1])
                self.assertLess(pts[-2][1], pts[-1][1])
            self.assertEqual(run[-1][2][-1][0], rects[pair[1]][0] + 80)  # the target's single interface attachment
        self.assertEqual(edges_hitting_foreign_boxes(svg), [])
        self.assertEqual(side_violations(svg), [])

    def test_fixture_chain_labels(self) -> None:
        catalog = load_catalog(FIXTURE)
        svg = deployment_svg(catalog, FIXTURE_SDP)

        def callout(source: str, target: str) -> str:
            body = re.search(rf'<g class="edge" data-from="{source}" data-to="{target}">(.*?)</g>', svg, re.S).group(1)
            return xml_unescape(re.sub(r"<[^>]*>", "", re.search(r'<text class="callout"[^>]*>(.*?)</text>', body, re.S).group(1)))

        self.assertEqual(callout("FXPRD00006-0001", "FXPRD00001-0001"), "reviews storefront orders / https 443 → http 8080 via FX Public Load Balancer")
        self.assertEqual(
            callout("FXPRD00001-0001", "FXPRD00007-0001"),
            "forwards partner orders / https 443 → https 443 → http 8080 via FX Web Firewall via FX Public Load Balancer",
        )
        self.assertEqual(callout("FXPRD00001-0001", "FXPRD00002-0001"), "places orders / HTTPS JSON · http 8080")  # no hop
        logical = logical_svg(catalog, FIXTURE_SDP)
        self.assertNotIn("exposure:", logical)
        self.assertNotIn(" via ", logical)
        self.assertNotIn("FXNET00003-0001", logical)

    def test_fixture_renders_twice_identically_and_editable(self) -> None:
        catalog = load_catalog(FIXTURE)
        self.assertEqual(deployment_svg(catalog, FIXTURE_SDP), deployment_svg(catalog, FIXTURE_SDP))
        code, _out, err = run_cli(["--workspace", str(FIXTURE), "--sdp", FIXTURE_SDP, "--editable", "--output", os.devnull])
        self.assertEqual(code, 0, err)


# AC9: the SVG digests of every examples pattern as the run's base (70c4622, before interfaces-exposure) drew them.
# A pattern holding a component that declares two or more interfaces may differ (its entrances move under AC5) and is
# named in EXAMPLES_MULTI_INTERFACE_PATTERNS; every other pattern must render byte for byte as it did at the base.
EXAMPLES_BASE_SVG_SHA256 = {
    ("STCK000001-SDP1", "logical"): "69525c1f5b165f0034fcc651deb6b5ac85a60c047a904b239e9f2a3f6b2d9112",
    # Deployment bytes moved when groups that place no product component stopped
    # carrying the "substrate not recorded" caption (#499). The logical view is unchanged.
    ("STCK000001-SDP1", "deployment"): "b203b71b4a25ae49c6c3934a7bac3ce1e1c4fb9fbc7288eb72dd199ebf72b070",
}
# The examples' only multi-interface component, the OpenStack Ops Console (01KSE5V73Z-Q0A0), is drawn by no examples
# pattern today, so no pattern is exempt; the test fails if one starts drawing it without being named here.
EXAMPLES_MULTI_INTERFACE_PATTERNS: tuple = ()


class ListenerArrowheadTests(unittest.TestCase):
    """#368 S2.1: a relationship that names its listener draws one arrowhead, at the listener end; others draw as before."""

    START, END = 'marker-start="url(#{p}-start)"', 'marker-end="url(#{p}-end)"'

    def objects(self) -> list:
        names = "ABCDEFGH"
        objects = [component(f"C-{n}", n) for n in names] + [pattern({"G": [f"C-{n}" for n in names]})]
        objects += [
            listener("LS-B", "C-B", "HTTPS", 443),
            listener("LS-H", "C-H", "HTTPS", 443),
            plain("SYS-V", "system", "Vendor", catalogStatus="complete", lifecycleStatus="preferred"),
            listener("LS-V", "SYS-V", "HTTPS", 443, kind="external_system"),
        ]

        def rel(uid: str, source: str, target: str, flow: str | None, **extra: object) -> dict:
            out = {**relationship(uid, source, target, uid), **extra}
            if flow:
                out["flow"] = flow
            return out

        objects += [
            rel("R-BI", "C-A", "C-B", "bidirectional", targetListener="LS-B"),  # migrated target, legacy flow left
            rel("R-IN", "C-C", "C-B", "inbound", targetListener="LS-B"),
            rel("R-OUT", "C-D", "C-B", None, targetListener="LS-B"),
            rel("R-LEGACY-BI", "C-E", "C-F", "bidirectional"),  # not migrated: drawn as today
            rel("R-LEGACY-IN", "C-F", "C-G", "inbound"),
            rel("R-FOREIGN", "C-G", "C-F", "inbound", targetListener="LS-H"),  # LS-H is not C-F's: does not count
        ]
        ext = {k: v for k, v in rel("R-EXT", "C-H", "", "bidirectional", targetListener="LS-V").items() if k != "target"}
        ext_legacy = {k: v for k, v in rel("R-EXT-LEGACY", "C-E", "", "bidirectional").items() if k != "target"}
        objects += [{**ext, "externalTarget": "Vendor API"}, {**ext_legacy, "externalTarget": "Old Vendor"}]
        return objects

    @staticmethod
    def edge_groups(svg: str) -> dict:
        return {(s, t): body for s, t, body in re.findall(r'<g class="edge" data-from="([^"]*)" data-to="([^"]*)">(.*?)</g>', svg, re.S)}

    def marks(self, svg: str, prefix: str) -> dict:
        start, end = self.START.format(p=prefix), self.END.format(p=prefix)
        return {key: (start in attrs, end in attrs) for key, attrs in edge_paths(svg).items()}

    def test_named_listener_draws_one_head_at_the_listener_in_both_views(self) -> None:
        ext = generate_diagram.external_uid("Vendor API")
        for view, prefix in (("logical", "lg"), ("deployment", "dp")):
            svg = svg_for(self.objects(), view)
            marks = self.marks(svg, prefix)
            with self.subTest(view=view):
                for key in (("C-A", "C-B"), ("C-C", "C-B"), ("C-D", "C-B"), ("C-H", ext)):
                    self.assertEqual(marks[key], (False, True), key)

    def test_legacy_relationships_draw_as_before(self) -> None:
        old = generate_diagram.external_uid("Old Vendor")
        svg = svg_for(self.objects())
        marks = self.marks(svg, "lg")
        self.assertEqual(marks[("C-E", "C-F")], (True, True))
        self.assertEqual(marks[("C-F", "C-G")], (True, False))
        self.assertEqual(marks[("C-G", "C-F")], (True, False))  # names a listener C-F does not own
        self.assertEqual(marks[("C-E", old)], (True, True))

    def test_flow_overlay_runs_caller_to_listener(self) -> None:
        groups = self.edge_groups(svg_for(self.objects()))
        for key in (("C-A", "C-B"), ("C-C", "C-B")):
            self.assertIn('<path class="fl"', groups[key])
            self.assertNotIn('class="fl rev"', groups[key], key)
        self.assertIn('class="fl rev"', groups[("C-E", "C-F")])

    def test_edge_flow_in_the_model(self) -> None:
        flows = {e.uid: e.flow for e in model_of(self.objects()).edges}
        self.assertEqual((flows["R-BI"], flows["R-IN"], flows["R-OUT"], flows["R-EXT"]), ("outbound",) * 4)
        self.assertEqual((flows["R-LEGACY-BI"], flows["R-LEGACY-IN"], flows["R-FOREIGN"], flows["R-EXT-LEGACY"]),
                         ("bidirectional", "inbound", "inbound", "bidirectional"))

    def test_mixed_workspace_is_deterministic(self) -> None:
        objects = self.objects()
        self.assertEqual(svg_for(objects), svg_for(list(reversed(objects))))


class ListenerPortTests(unittest.TestCase):
    """#341 E5 S5.2: the Deployment view's far-end port comes from the listener the call names (targetListener)."""

    LB = EdgeDeviceChainTests.LB
    ra = staticmethod(EdgeDeviceChainTests.ra)
    group = staticmethod(EdgeDeviceChainTests.group)
    model = EdgeDeviceChainTests.model

    def target(self) -> list:
        return [
            plain("IN", "product_component", "Inside", interfaces=[{"name": "api", "protocol": "REST"}, {"name": "rpc", "protocol": "gRPC"}],
                  runtimeSpec={"ports": [{"number": 9090, "protocol": "HTTP", "name": "http"}, {"number": 9091, "protocol": "gRPC", "name": "g"}]}),
            listener("LS-HTTP", "IN", "HTTP", 8080, "/orders"),
            listener("LS-RPC", "IN", "gRPC", 8092),
            plain("SRC", "product_component", "Source"), plain("FAR", "product_component", "Far"),
        ]

    def edges(self, rels: list, extra: list = (), groups: list | None = None, follows: str = "") -> dict:
        objects = [*self.target(), *extra, *rels]
        groups = groups or [self.group("G", ["SRC", "IN"])]
        return {e.uid: e for e in self.model(objects, groups, follows=follows).deployment_edges}

    @staticmethod
    def rel(uid: str, source: str, target: str = "IN", **extra: object) -> dict:
        return plain(uid, "relationship", uid, source=source, target=target, **extra)

    def test_listener_port_wins_over_component_ports(self) -> None:
        edges = self.edges([self.rel("R1", "SRC", targetListener="LS-HTTP", targetInterface="api"),
                            self.rel("R2", "SRC", targetListener="LS-RPC", targetInterface="rpc")])
        self.assertEqual(edges["R1"].far_tech, "http 8080")
        self.assertEqual(edges["R2"].far_tech, "gRPC 8092")

    def test_interface_decides_the_port_only_without_a_listener(self) -> None:
        # the same legacy interface alone: its inbound port by family; with a listener, the listener's port wins
        edges = self.edges([self.rel("R1", "SRC", targetInterface="rpc"), self.rel("R2", "SRC", targetListener="LS-HTTP", targetInterface="rpc")])
        self.assertEqual(edges["R1"].far_tech, "gRPC 9091")
        self.assertEqual(edges["R2"].far_tech, "http 8080")

    def test_technology_line_rules_still_apply(self) -> None:
        dc = plain("DC", "data_component", "Orders", runsOn="ST", targetEngine="postgresql")
        store = plain("ST", "data_store_service", "Store", listeners=[{"name": "sql", "protocol": "SQL", "port": 9999}])
        rels = [self.rel("R1", "SRC", "DC", targetListener="LS-SQL", technology="PostgreSQL wire protocol"),
                self.rel("R2", "SRC", targetListener="LS-RPC", technology="gRPC")]
        edges = self.edges(rels, [dc, store, listener("LS-SQL", "DC", "SQL", 5432, kind="data_component")],
                           [self.group("G", ["SRC", "IN", "DC"])])
        self.assertEqual(edges["R1"].far_tech, "PostgreSQL wire protocol · SQL 5432")  # the listener, not the store's 9999
        self.assertEqual(edges["R2"].far_tech, "gRPC 8092")  # technology equal to the chain's first word prints once

    def test_hop_ports_precede_the_listener_port_and_follow_its_protocol(self) -> None:
        rels = [self.rel("R1", "FAR", targetListener="LS-HTTP", technology="HTTPS"),
                self.rel("R2", "FAR", targetListener="LS-RPC"),
                self.rel("R3", "SRC", targetListener="LS-HTTP")]
        groups = [self.group("Front", ["SRC", "IN"]), self.group("Far", ["FAR"], target="west", exposedThrough="none")]
        edges = self.edges(rels, [self.LB, self.ra({"slot": "load-balancer", "fills": "LB"})], groups, follows="RA-1")
        self.assertEqual(edges["R1"].far_tech, "https 443 → http 8080")
        self.assertEqual(edges["R1"].hop_names, ["Balancer"])
        self.assertEqual(edges["R2"].far_tech, "gRPC 8443 → gRPC 8092")  # the device listener of the called listener's family
        self.assertEqual((edges["R3"].far_tech, edges["R3"].hops), ("http 8080", []))  # same deployment target: no hop
        self.assertEqual(generate_diagram._callout_tech(edges["R1"]), "https 443 → http 8080 via Balancer")

    def test_fallback_when_the_listener_does_not_apply(self) -> None:
        other = listener("LS-ELSE", "SRC", "HTTP", 7000)
        portless = {**listener("LS-NOPORT", "IN", "HTTP", 1), "port": "eighty"}
        rels = [self.rel("R1", "SRC", targetListener="LS-ELSE", targetInterface="api"),  # owned by another object
                self.rel("R2", "SRC", targetListener="LS-NOPORT", targetInterface="api"),  # no integer port
                self.rel("R3", "SRC", targetInterface="api")]  # names none
        edges = self.edges(rels, [other, portless])
        self.assertEqual([edges[u].far_tech for u in ("R1", "R2", "R3")], ["http 9090"] * 3)

    def test_external_target_uses_its_listener(self) -> None:
        system = plain("SYS", "system", "Payments Vendor")
        ext = listener("LS-EXT", "SYS", "HTTPS", 443, "/v1/charges", kind="external_system")
        rels = [self.rel("R1", "SRC", "", externalTarget="Stripe API", targetListener="LS-EXT"),
                self.rel("R2", "SRC", "", externalTarget="Mail API", targetListener="LS-MISSING")]
        for r in rels:
            del r["target"]
        edges = self.edges(rels, [system, ext])
        self.assertEqual(edges["R1"].far_tech, "https 443")
        self.assertEqual(edges["R2"].far_tech, "")

    def test_application_view_still_shows_no_port(self) -> None:
        objects = [*self.target(), self.rel("R1", "SRC", targetListener="LS-HTTP", label="calls")]
        model = self.model(objects, [self.group("G", ["SRC", "IN"])], follows="")
        svg = generate_diagram.render_logical_svg(generate_diagram.diagram_of(model))
        self.assertNotIn("8080", svg)
        self.assertIn("8080", generate_diagram.render_deployment_svg(generate_diagram.diagram_of(model)))


class LayoutHardeningTests(unittest.TestCase):
    """AC9: no edge crosses a box it does not connect to, labels entering one box through different entrances never
    overlap, byte-identical renders, --editable renders, and examples unchanged from the base."""

    def test_no_edge_crosses_a_foreign_box_in_any_golden(self) -> None:
        goldens = sorted(harness.GOLDEN_DIR.glob("*.svg"))
        self.assertEqual(len(goldens), 2 * len(generate_diagram.sdps(load_catalog(FIXTURE))))  # every pattern, both views
        for path in goldens:
            with self.subTest(golden=path.name):
                svg = path.read_text(encoding="utf-8")
                self.assertGreater(len(edge_polylines(svg)), 0)
                self.assertEqual(edges_hitting_foreign_boxes(svg), [])
                self.assertEqual(covisible_track_clashes(svg), [])

    def test_third_interface_caller_from_the_left_enters_from_the_right(self) -> None:
        # S4's report: FX Legacy Cart (left of FX Order API) calls its third interface while FX Order Worker (right of
        # it) calls the second; arriving from the left at the third entrance crossed the second entrance's stub.
        catalog = load_catalog(FIXTURE)
        svg = logical_svg(catalog, FIXTURE_SDP)
        rects = node_rects(svg)
        legacy = edge_pieces(svg)[("FXPRD00004-0001", "FXPRD00002-0001")][-1][2]
        api_left = rects["FXPRD00002-0001"][0]
        self.assertEqual(legacy[-1][0], api_left + 90)  # the third of three entrances
        self.assertLess(rects["FXPRD00004-0001"][0], api_left)
        self.assertGreater(legacy[-3][0], legacy[-1][0])  # its in-run comes from the right
        self.assertEqual(covisible_stub_crossings(svg, logical_free_x(catalog, FIXTURE_SDP)), [])
        self.assertEqual(side_violations(svg), [])

    def test_entrance_rows_stack_one_block_per_entrance(self) -> None:
        edges = [
            (0, generate_diagram.DiagramEdge("A", "T", label="a", target_interface="x")),
            (1, generate_diagram.DiagramEdge("B", "T", label="b", target_interface="y")),
            (2, generate_diagram.DiagramEdge("B", "T", label="b2", target_interface="y")),
            (3, generate_diagram.DiagramEdge("C", "T", label="c", target_interface="z")),
            (4, generate_diagram.DiagramEdge("D", "U", label="d")),
            (5, generate_diagram.DiagramEdge("E", "U", label="e")),
        ]
        offset, needs = generate_diagram._entrance_rows(edges, {"T": ["x", "y", "z"], "U": []})
        self.assertEqual([offset[n] for n in range(6)], [0, 1, 1, 3, 0, 0])
        self.assertEqual(needs, {"T": 4, "U": 1})  # one entrance: the largest pair multiplicity, as before

    def test_entrance_rows_count_per_entrance_not_pair_wide(self) -> None:
        # #508: one source calling a target through several distinct entrances must not multiply each entrance block
        # by the pair's total edge count across all entrances.
        edges = [
            (0, generate_diagram.DiagramEdge("A", "T", label="a0", target_interface="x")),
            (1, generate_diagram.DiagramEdge("A", "T", label="a1", target_interface="y")),
            (2, generate_diagram.DiagramEdge("A", "T", label="a2", target_interface="y")),
            (3, generate_diagram.DiagramEdge("A", "T", label="a3", target_interface="z")),
            (4, generate_diagram.DiagramEdge("B", "T", label="b1", target_interface="y")),
        ]
        faces = {"T": ["x", "y", "z"]}
        offset, needs = generate_diagram._entrance_rows(edges, faces)
        target_rows, target_needs = generate_diagram._target_label_rows(edges, faces)
        slot_index, slot_mult = generate_diagram._label_pairs(edges, faces)
        self.assertEqual(needs, {"T": 4})  # 1 + 2 + 1, not 3 * 4 = 12
        self.assertEqual(target_needs, {"T": 4})
        self.assertEqual([offset[n] for n in range(5)], [0, 1, 1, 3, 1])
        self.assertEqual([slot_index[n] for n in range(5)], [0, 0, 1, 0, 0])
        self.assertEqual([target_rows[n] for n in range(5)], [0, 1, 2, 3, 1])
        self.assertEqual(slot_mult, {("A", "T", 0): 1, ("A", "T", 1): 2, ("A", "T", 2): 1, ("B", "T", 1): 1})

    def test_render_twice_identical(self) -> None:
        for root in (FIXTURE, EXAMPLES):
            catalog = load_catalog(root)
            for sdp in generate_diagram.sdps(catalog):
                for render in (logical_svg, deployment_svg):
                    with self.subTest(root=root.name, sdp=sdp["uid"], view=render.__name__):
                        self.assertEqual(render(catalog, sdp["uid"]), render(catalog, sdp["uid"]))
        outputs = {}
        for seed in ("1", "2"):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                for name, workspace in (("fixture", FIXTURE), ("examples", EXAMPLES)):
                    subprocess.run(
                        [sys.executable, "-m", "framework.tools.generate_diagram", "--workspace", str(workspace), "--all",
                         "--output-dir", str(root / name / "html"), "--svg-dir", str(root / name / "svg")],
                        cwd=str(REPO_ROOT), env=dict(os.environ, PYTHONHASHSEED=seed), check=True, capture_output=True,
                    )
                outputs[seed] = {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}
        self.assertTrue(any(k.endswith(".svg") for k in outputs["1"]))
        self.assertEqual(outputs["1"], outputs["2"], "PYTHONHASHSEED changed the bytes")

    def test_editable_renders(self) -> None:
        for root in (FIXTURE, EXAMPLES):
            for sdp in generate_diagram.sdps(load_catalog(root)):
                with self.subTest(root=root.name, sdp=sdp["uid"]):
                    page = generate_diagram.build(root, sdp["uid"], editable=True)[0]
                    self.assertIn('id="edit-panel"', page)
                    self.assertEqual(strip_editable(page), generate_diagram.build(root, sdp["uid"])[0])

    def test_examples_identical_except_multi_interface(self) -> None:
        catalog = load_catalog(EXAMPLES)
        multi = {uid for uid, obj in catalog.items() if isinstance(obj.get("interfaces"), list) and len(obj["interfaces"]) >= 2}
        drawing: set = set()
        for sdp in generate_diagram.sdps(catalog):
            model = generate_diagram.build_diagram_model(catalog, sdp, False)
            if any(n.uid in multi for n in model.nodes + model.deployment_nodes):
                drawing.add(sdp["uid"])
        self.assertEqual(drawing, set(EXAMPLES_MULTI_INTERFACE_PATTERNS), "name every examples pattern that draws a multi-interface component")
        self.assertEqual(sorted({uid for uid, _view in EXAMPLES_BASE_SVG_SHA256}), sorted(s["uid"] for s in generate_diagram.sdps(catalog)))
        for sdp in generate_diagram.sdps(catalog):
            if sdp["uid"] in EXAMPLES_MULTI_INTERFACE_PATTERNS:
                continue
            model = generate_diagram.build_diagram_model(catalog, sdp, False)
            for view, render in (("logical", generate_diagram.render_logical_svg), ("deployment", generate_diagram.render_deployment_svg)):
                with self.subTest(sdp=sdp["uid"], view=view):
                    digest = hashlib.sha256(render(model).encode("utf-8")).hexdigest()
                    self.assertEqual(digest, EXAMPLES_BASE_SVG_SHA256[(sdp["uid"], view)])


class DiagramSkillTests(unittest.TestCase):
    """The draftsman-diagram skill sends both views to the generator (plan D23, AC11, AC12)."""

    SKILL = REPO_ROOT / "framework" / "skills" / "draftsman-diagram" / "SKILL.md"
    MERMAID = REPO_ROOT / "framework" / "skills" / "draftsman-diagram" / "references" / "mermaid.md"

    def test_skill_is_at_most_200_lines(self) -> None:
        self.assertLessEqual(len(self.SKILL.read_text(encoding="utf-8").splitlines()), 200)

    def test_skill_names_generator_as_only_path_and_forbids_hand_svg(self) -> None:
        text = self.SKILL.read_text(encoding="utf-8")
        self.assertIn("framework/tools/generate_diagram.py", text)
        self.assertIn("The generator is the only path for the two views", text)
        self.assertRegex(text, r"[Hh]and-drawn SVG is forbidden")

    def test_skill_explains_derived_tiers_outside_lane_conflicts_and_warnings(self) -> None:
        text = self.SKILL.read_text(encoding="utf-8")
        for phrase in ("dashed border", "External interactions lane", "Recorded conflicts section", "Warnings to read back"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)

    def test_mermaid_reference_is_outside_determinism_guarantee(self) -> None:
        text = self.MERMAID.read_text(encoding="utf-8")
        self.assertIn("outside the determinism guarantee", text)
        self.assertIn("rendered page", text)


LAYOUT_UID = "FXDGM00001-0001"
LAYOUT_FILE = "diagram-layout-fx-storefront-pattern.yaml"
EXT_ID = "ext:f2e513630165"


def fixture_catalog_without_layout() -> dict:
    catalog = load_catalog(FIXTURE)
    del catalog[LAYOUT_UID]
    return catalog


def copy_fixture(root: Path, keep_layout: bool = True) -> Path:
    workspace = root / "ws"
    shutil.copytree(FIXTURE / "catalog", workspace / "catalog")
    if not keep_layout:
        (workspace / "catalog" / LAYOUT_FILE).unlink()
    return workspace


def run_tool(script: str, argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(REPO_ROOT / "framework" / "tools" / script)] + argv, cwd=str(REPO_ROOT), capture_output=True, text=True)


class DiagramLayoutTests(unittest.TestCase):
    """S14: diagram_layout object (D38), position ordering (D39), --write-layout (D40)."""

    def test_logical_view_honours_positions(self) -> None:  # AC23
        catalog = load_catalog(FIXTURE)
        rects = node_rects(logical_svg(catalog, FIXTURE_SDP))
        base = node_rects(logical_svg(fixture_catalog_without_layout(), FIXTURE_SDP))
        self.assertNotIn("FXNET00001-0001", rects)  # D43: the placed gateway is deployment-only
        self.assertLess(rects["FXPRD00004-0001"][0], rects["FXPRD00002-0001"][0])
        self.assertLess(rects["FXPRD00002-0001"][0], rects["FXPRD00003-0001"][0])  # unpositioned follows positioned
        self.assertLess(rects[EXT_ID][1], rects["FXPRD00010-0001"][1])
        self.assertLess(rects["FXPRD00010-0001"][1], rects["FXPRD00005-0001"][1])
        self.assertLess(base["FXPRD00002-0001"][0], base["FXPRD00004-0001"][0])  # without the layout the order differs

    def test_deployment_view_honours_positions(self) -> None:  # AC23
        catalog = load_catalog(FIXTURE)
        rects = node_rects(deployment_svg(catalog, FIXTURE_SDP))
        base = node_rects(deployment_svg(fixture_catalog_without_layout(), FIXTURE_SDP))
        self.assertLess(rects["FXPRD00003-0001"][0], rects["FXPRD00002-0001"][0])
        self.assertEqual(rects["FXPRD00003-0001"][1], rects["FXPRD00002-0001"][1])
        self.assertGreater(rects["FXDCP00001-0001"][1], rects["FXDST00001-0001"][1])  # D45: a data container follows the boxes
        self.assertLess(rects["FXPRD00010-0001"][1], rects[EXT_ID][1])
        self.assertLess(rects[EXT_ID][1], rects["FXPRD00005-0001"][1])
        self.assertLess(base["FXPRD00002-0001"][0], base["FXPRD00003-0001"][0])

    def test_positioned_nodes_sort_by_position_then_uid(self) -> None:
        self.assertEqual(generate_diagram.apply_positions(["c", "a", "b", "d"], {"d": 1, "b": 1}), ["b", "d", "c", "a"])

    def test_validate_accepts_fixture_layout_and_rejects_non_sdp_pattern(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = copy_fixture(Path(tmp))
            good = run_tool("validate.py", ["--workspace", str(workspace)])
            self.assertIn(f"PASS {workspace.resolve() / 'catalog' / LAYOUT_FILE}", good.stdout)
            layout_path = workspace / "catalog" / LAYOUT_FILE
            doc = yaml.safe_load(layout_path.read_text(encoding="utf-8"))
            doc["pattern"] = "FXPRD00001-0001"
            layout_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
            bad = run_tool("validate.py", ["--workspace", str(workspace)])
            self.assertNotEqual(bad.returncode, 0)
            lines = [line for line in bad.stdout.splitlines() if LAYOUT_FILE in line and "'pattern'" in line]
            self.assertTrue(lines, bad.stdout)
            self.assertIn("software_deployment_pattern", lines[0])

    def test_validate_warns_on_stale_ref_but_not_ext_ref(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = copy_fixture(Path(tmp))
            layout_path = workspace / "catalog" / LAYOUT_FILE
            doc = yaml.safe_load(layout_path.read_text(encoding="utf-8"))
            doc["logical"].append({"ref": "FXGONE00001-0001", "position": 9})
            layout_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
            out = run_tool("validate.py", ["--workspace", str(workspace)]).stdout
            stale = [line for line in out.splitlines() if LAYOUT_FILE in line and "no catalog object" in line]
            self.assertEqual(len(stale), 1, out)
            self.assertIn("FXGONE00001-0001", stale[0])
            self.assertNotIn(EXT_ID, stale[0])

    def test_validate_rejects_non_positive_position(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = copy_fixture(Path(tmp))
            layout_path = workspace / "catalog" / LAYOUT_FILE
            doc = yaml.safe_load(layout_path.read_text(encoding="utf-8"))
            doc["logical"][0]["position"] = 0
            layout_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
            out = run_tool("validate.py", ["--workspace", str(workspace)]).stdout
            self.assertTrue([line for line in out.splitlines() if LAYOUT_FILE in line and "position" in line], out)

    def test_duplicate_layouts_use_lowest_uid_and_warn(self) -> None:
        catalog = load_catalog(FIXTURE)
        lower = {
            "schemaVersion": "1.0", "uid": "FXDGM00000-0001", "type": "diagram_layout", "name": "Lower", "pattern": FIXTURE_SDP,
            "catalogStatus": "complete", "logical": [{"ref": "FXPRD00002-0001", "position": 1}],
        }
        catalog[lower["uid"]] = lower
        model = generate_diagram.Model(catalog, catalog[FIXTURE_SDP], False)
        self.assertIn(f"multiple diagram layouts for {FIXTURE_SDP}; using FXDGM00000-0001", model.warnings)
        rects = node_rects(generate_diagram.render_logical_svg(generate_diagram.diagram_of(model)))
        self.assertLess(rects["FXPRD00002-0001"][0], rects["FXPRD00004-0001"][0])  # the lower layout, not the fixture one, ordered it

    def test_undrawn_ref_warns_once_and_render_succeeds(self) -> None:
        catalog = load_catalog(FIXTURE)
        for view in ("logical", "deployment"):
            catalog[LAYOUT_UID][view].append({"ref": "FXGONE00001-0001", "position": 7})
        model = generate_diagram.Model(catalog, catalog[FIXTURE_SDP], False)
        self.assertEqual(model.warnings.count("layout position for undrawn object FXGONE00001-0001"), 1)
        dm = generate_diagram.diagram_of(model)
        self.assertIn("<svg", generate_diagram.render_logical_svg(dm))
        self.assertIn("<svg", generate_diagram.render_deployment_svg(dm))
        page = generate_diagram.render_page(model, dm)
        self.assertEqual(page.count("layout position for undrawn object"), 1)
        self.assertIn("<h2>Warnings</h2>", page)
        self.assertNotIn("layout position for undrawn object", figure_of(page, "fig-logical"))
        self.assertNotIn("layout position for undrawn object", figure_of(page, "fig-deployment"))

    def test_layout_never_changes_band_or_lane(self) -> None:
        catalog = load_catalog(FIXTURE)
        catalog[LAYOUT_UID]["logical"].append({"ref": "FXDCP00001-0001", "position": 1})  # a data box asking to be first
        model = generate_diagram.build_diagram_model(catalog, catalog[FIXTURE_SDP], False)
        layout = generate_diagram.layout_logical(model)
        bands = dict(zip(layout.band_names, layout.order))
        self.assertIn("FXDCP00001-0001", bands["data"])
        self.assertNotIn("FXDCP00001-0001", bands["presentation"])

    def test_write_layout_requires_sdp(self) -> None:
        code, _out, err = run_cli(["--workspace", str(FIXTURE), "--write-layout"])
        self.assertEqual(code, 2)
        self.assertIn("--write-layout requires --sdp", err)

    def test_write_layout_creates_file_and_second_run_is_identical(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = copy_fixture(Path(tmp), keep_layout=False)
            before = sorted(str(p.relative_to(workspace)) for p in workspace.rglob("*") if p.is_file())
            page = Path(tmp) / "page.html"
            argv = ["--workspace", str(workspace), "--sdp", FIXTURE_SDP, "--output", str(page), "--write-layout"]
            first = run_tool("generate_diagram.py", argv)
            self.assertEqual(first.returncode, 0, first.stderr)
            target = workspace / "catalog" / LAYOUT_FILE
            self.assertTrue(target.is_file())
            after = sorted(str(p.relative_to(workspace)) for p in workspace.rglob("*") if p.is_file())
            self.assertEqual(after, sorted(before + [f"catalog/{LAYOUT_FILE}"]))  # only the layout file is new
            doc = yaml.safe_load(target.read_text(encoding="utf-8"))
            self.assertEqual(doc["type"], "diagram_layout")
            self.assertEqual(doc["pattern"], FIXTURE_SDP)
            self.assertEqual(doc["name"], "FX Storefront Pattern diagram layout")
            self.assertEqual(doc["catalogStatus"], "complete")
            self.assertRegex(doc["uid"], r"^[0-9A-HJKMNP-TV-Z]{10}-[0-9A-HJKMNP-TV-Z]{4}$")
            plain_catalog = fixture_catalog_without_layout()
            dm = generate_diagram.build_diagram_model(plain_catalog, plain_catalog[FIXTURE_SDP], False)
            self.assertEqual(sorted(e["ref"] for e in doc["logical"]), sorted(n.uid for n in dm.nodes))
            self.assertEqual(len(doc["deployment"]), len(dm.deployment_nodes) + len(generate_diagram._deployment_store_uids(dm)))
            self.assertTrue(all(isinstance(e["position"], int) and e["position"] >= 1 for e in doc["logical"] + doc["deployment"]))
            self.assertEqual(min(e["position"] for e in doc["logical"]), 1)
            file_1, page_1 = target.read_bytes(), page.read_bytes()
            second = run_tool("generate_diagram.py", argv)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(target.read_bytes(), file_1)
            self.assertEqual(page.read_bytes(), page_1)
            plain_page = Path(tmp) / "plain.html"
            run_tool("generate_diagram.py", ["--workspace", str(workspace), "--sdp", FIXTURE_SDP, "--output", str(plain_page)])
            self.assertEqual(plain_page.read_bytes(), page_1)  # with and without the flag the page is the same
            checked = run_tool("validate.py", ["--workspace", str(workspace)])
            self.assertIn(f"PASS {target.resolve()}", checked.stdout)

    def test_write_layout_updates_in_place_keeping_uid_and_positions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = copy_fixture(Path(tmp))  # the fixture layout is already there
            target = workspace / "catalog" / LAYOUT_FILE
            doc = yaml.safe_load(target.read_text(encoding="utf-8"))
            doc["logical"] = [e for e in doc["logical"] if e["ref"] != "FXPRD00002-0001"]  # a node now missing from the layout
            doc["logical"].append({"ref": "FXGONE00001-0001", "position": 5})  # a node no longer drawn
            target.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
            argv = ["--workspace", str(workspace), "--sdp", FIXTURE_SDP, "--output", str(Path(tmp) / "p.html"), "--write-layout"]
            self.assertEqual(run_tool("generate_diagram.py", argv).returncode, 0)
            updated = yaml.safe_load(target.read_text(encoding="utf-8"))
            self.assertEqual(updated["uid"], LAYOUT_UID)
            logical = {e["ref"]: e["position"] for e in updated["logical"]}
            self.assertNotIn("FXGONE00001-0001", logical)
            self.assertEqual(logical["FXPRD00004-0001"], 1)  # kept
            self.assertEqual(logical["FXPRD00001-0001"], 1)
            # FXPRD00002 and FXPRD00003 have no position in their band; each follows the highest one there (FXPRD00006
            # is drawn between them since its interfaces-exposure edge to FXPRD00001)
            self.assertEqual(sorted(logical[u] for u in ("FXPRD00002-0001", "FXPRD00003-0001", "FXPRD00006-0001")), [2, 3, 4])
            self.assertEqual(len(updated["logical"]), 11)  # interfaces-exposure fixture: FX Partner Portal and FX Order Archive
            self.assertEqual(len(list((workspace / "catalog").glob("diagram-layout-*.yaml"))), 1)

    def test_write_layout_with_placed_only_is_a_usage_error(self) -> None:
        code, _out, err = run_cli(["--workspace", str(FIXTURE), "--sdp", FIXTURE_SDP, "--placed-only", "--write-layout"])
        self.assertEqual(code, 2)
        self.assertIn("--placed-only", err)

    def test_write_layout_refuses_to_overwrite_a_foreign_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = copy_fixture(Path(tmp), keep_layout=False)
            foreign = workspace / "catalog" / LAYOUT_FILE
            foreign.write_text("# someone else's file\nnote: keep me\n", encoding="utf-8")
            before = foreign.read_bytes()
            result = run_tool("generate_diagram.py", ["--workspace", str(workspace), "--sdp", FIXTURE_SDP, "--output", str(Path(tmp) / "p.html"), "--write-layout"])
            self.assertEqual(result.returncode, 1)
            self.assertIn("already exists", result.stderr)
            self.assertEqual(foreign.read_bytes(), before)


NODE = shutil.which("node")


def run_node(source: str) -> str:
    result = subprocess.run([NODE, "-e", source], capture_output=True, text=True)
    if result.returncode != 0:
        raise AssertionError(result.stderr)
    return result.stdout


def editable_model() -> "generate_diagram.Model":
    catalog = load_catalog(FIXTURE)
    return generate_diagram.Model(catalog, catalog[FIXTURE_SDP], False)


def strip_editable(page: str) -> str:
    """Remove everything --editable adds, leaving what the plain page holds."""
    page = re.sub(r' data-ctr="[^"]*" data-ord="\d+"(?: data-fixed="1")?', "", page)
    page = re.sub(r'<section class="sec edit" id="edit-panel".*?</section>', "", page, flags=re.S)
    page = page.replace(generate_diagram.EDIT_CSS, "")
    return page.replace(f"<script>{generate_diagram.EDIT_JS_PURE}{generate_diagram.EDIT_JS_DOM}</script>", "")


class EditableRenderTests(unittest.TestCase):
    """S19: --editable local render (D48) and --write-layout --layout-from."""

    def editable_page(self) -> str:
        return generate_diagram.build(FIXTURE, FIXTURE_SDP, editable=True)[0]

    def test_plain_page_has_no_editing_additions(self) -> None:  # AC30
        plain, _ = generate_diagram.build(FIXTURE, FIXTURE_SDP)
        for token in ("data-ctr", "data-ord", "edit-panel", "Export layout", "<textarea", "draftOrdinals"):
            self.assertNotIn(token, plain)
        self.assertEqual(plain.count("<script>"), 1)
        self.assertEqual(plain, generate_diagram.build(FIXTURE, FIXTURE_SDP, editable=False)[0])

    def test_editable_page_is_the_plain_page_plus_additions(self) -> None:  # AC30
        plain, _ = generate_diagram.build(FIXTURE, FIXTURE_SDP)
        self.assertEqual(strip_editable(self.editable_page()), plain)

    def test_browser_generator_never_sets_editable(self) -> None:
        source = (REPO_ROOT / "framework" / "tools" / "generate_browser.py").read_text(encoding="utf-8")
        self.assertNotIn("editable", source)

    def test_editable_page_carries_script_control_textarea_and_containers(self) -> None:  # AC30
        page = self.editable_page()
        self.assertEqual(page.count("<script>"), 2)
        self.assertIn("draftLayoutYaml", page)
        self.assertEqual(page.count('id="export-layout"'), 1)
        self.assertIn("Export layout", page)
        self.assertEqual(page.count("<textarea"), 1)
        self.assertNotIn("localStorage", page)
        self.assertNotIn("sessionStorage", page)
        self.assertNotIn("fetch(", page)
        self.assertNotIn("XMLHttpRequest", page)
        orders = generate_diagram.drawn_order(editable_model())
        for fig, view, prefix in (("fig-logical", "logical", "l"), ("fig-deployment", "deployment", "d")):
            svg = page.split(f'<svg id="{fig}"')[1].split("</svg>")[0]
            found: dict = {}
            for uid, ctr, number in re.findall(r'data-id="([^"]*)" data-ctr="([^"]*)" data-ord="(\d+)"', svg):
                found.setdefault(ctr, []).append((int(number), xml_unescape(uid)))
            expected = {f"{prefix}{i}": uids for i, uids in enumerate(orders[view]) if uids}
            self.assertEqual({ctr: [uid for _n, uid in sorted(items)] for ctr, items in found.items()}, expected)
            for items in found.values():
                self.assertEqual(sorted(n for n, _ in items), list(range(1, len(items) + 1)))

    def test_editable_output_is_deterministic(self) -> None:
        self.assertEqual(self.editable_page(), self.editable_page())

    def test_ordinals_python_and_javascript_agree(self) -> None:
        if NODE is None:
            self.skipTest("node is not installed")
        orders = generate_diagram.drawn_order(editable_model())
        logical = [list(uids) for uids in orders["logical"]]
        deployment = [list(uids) for uids in orders["deployment"]]
        logical[1].reverse()  # one reorder: the application band reversed
        deployment[2].reverse()
        panel = re.search(r'<section class="sec edit" id="edit-panel" data-uid="([^"]*)" data-pattern="([^"]*)" data-name="([^"]*)"', self.editable_page())
        self.assertEqual(panel.group(1), LAYOUT_UID)  # the loaded layout's uid is on the page
        meta = {"uid": "", "pattern": panel.group(2), "name": xml_unescape(panel.group(3))}
        self.assertEqual(meta["name"], "FX Storefront Pattern diagram layout")  # what --write-layout names a new layout
        for uid in ("", LAYOUT_UID):
            meta["uid"] = uid
            script = (
                generate_diagram.EDIT_JS_PURE
                + f"console.log(JSON.stringify([draftOrdinals({json.dumps(logical)}),"
                + f"draftLayoutYaml({json.dumps(meta)},{json.dumps(logical)},{json.dumps(deployment)})]));"
            )
            ordinals, text = json.loads(run_node(script))
            self.assertEqual(ordinals, generate_diagram.layout_ordinals(logical))
            expected = generate_diagram.export_layout_document(uid, FIXTURE_SDP, "FX Storefront Pattern", logical, deployment)
            self.assertEqual(yaml.safe_load(text), expected)
            self.assertEqual(expected["uid"], uid or "NEW")
            self.assertEqual(expected["name"], meta["name"])

    def test_emitted_script_parses(self) -> None:
        if NODE is None:
            self.skipTest("node is not installed")
        page = self.editable_page()
        with tempfile.TemporaryDirectory() as tmp:
            for index, chunk in enumerate(page.split("<script>")[1:]):
                path = Path(tmp) / f"s{index}.js"
                path.write_text(chunk.split("</script>")[0], encoding="utf-8")
                result = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)

    def exported(self, tmp: str, ref: str | None = None) -> Path:
        """An export-shaped document with the application band reversed, plus one extra logical entry when ``ref`` is given."""
        orders = generate_diagram.drawn_order(editable_model())
        logical = [list(uids) for uids in orders["logical"]]
        logical[1].reverse()
        document = generate_diagram.export_layout_document("NEW", FIXTURE_SDP, "FX Storefront Pattern", logical, orders["deployment"])
        if ref:
            document["logical"].append({"ref": ref, "position": 1})
        path = Path(tmp) / "exported.yaml"
        path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
        return path

    def test_layout_from_round_trip_preserves_uid_and_orders_boxes(self) -> None:  # AC30
        with tempfile.TemporaryDirectory() as tmp:
            workspace = copy_fixture(Path(tmp))
            exported = self.exported(tmp)
            page = Path(tmp) / "p.html"
            argv = ["--workspace", str(workspace), "--sdp", FIXTURE_SDP, "--output", str(page), "--write-layout", "--layout-from", str(exported)]
            result = run_tool("generate_diagram.py", argv)
            self.assertEqual(result.returncode, 0, result.stderr)
            target = workspace / "catalog" / LAYOUT_FILE
            written = yaml.safe_load(target.read_text(encoding="utf-8"))
            self.assertEqual(written["uid"], LAYOUT_UID)
            source = yaml.safe_load(exported.read_text(encoding="utf-8"))
            self.assertEqual(written["logical"], source["logical"])
            self.assertEqual(written["deployment"], source["deployment"])
            before = target.read_bytes()
            self.assertEqual(run_tool("generate_diagram.py", argv).returncode, 0)
            self.assertEqual(target.read_bytes(), before)  # a second run changes nothing
            catalog = load_catalog(workspace)
            rects = node_rects(logical_svg(catalog, FIXTURE_SDP))
            self.assertLess(rects["FXPRD00003-0001"][0], rects["FXPRD00002-0001"][0])  # the reversed application band
            self.assertLess(rects["FXPRD00002-0001"][0], rects["FXPRD00004-0001"][0])
            self.assertIn(f"PASS {target.resolve()}", run_tool("validate.py", ["--workspace", str(workspace)]).stdout)

    def test_layout_from_without_a_layout_replaces_new_with_a_fresh_uid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = copy_fixture(Path(tmp), keep_layout=False)
            exported = self.exported(tmp)
            self.assertEqual(yaml.safe_load(exported.read_text(encoding="utf-8"))["uid"], "NEW")
            argv = ["--workspace", str(workspace), "--sdp", FIXTURE_SDP, "--output", str(Path(tmp) / "p.html"), "--write-layout", "--layout-from", str(exported)]
            self.assertEqual(run_tool("generate_diagram.py", argv).returncode, 0)
            written = yaml.safe_load((workspace / "catalog" / LAYOUT_FILE).read_text(encoding="utf-8"))
            self.assertRegex(written["uid"], r"^[0-9A-HJKMNP-TV-Z]{10}-[0-9A-HJKMNP-TV-Z]{4}$")
            self.assertEqual(written["name"], "FX Storefront Pattern diagram layout")
            self.assertIn(f"PASS {(workspace / 'catalog' / LAYOUT_FILE).resolve()}", run_tool("validate.py", ["--workspace", str(workspace)]).stdout)

    def test_layout_from_rejects_an_undrawn_ref(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = copy_fixture(Path(tmp))
            target = workspace / "catalog" / LAYOUT_FILE
            before = target.read_bytes()
            exported = self.exported(tmp, ref="FXNOPE00001-0001")
            argv = ["--workspace", str(workspace), "--sdp", FIXTURE_SDP, "--output", str(Path(tmp) / "p.html"), "--write-layout", "--layout-from", str(exported)]
            result = run_tool("generate_diagram.py", argv)
            self.assertEqual(result.returncode, 1)
            self.assertIn("FXNOPE00001-0001", result.stderr)
            self.assertEqual(target.read_bytes(), before)

    def test_usage_errors(self) -> None:
        code, _out, err = run_cli(["--workspace", str(FIXTURE), "--all", "--output-dir", "x", "--editable"])
        self.assertEqual(code, 2)
        self.assertIn("--editable", err)
        code, _out, err = run_cli(["--workspace", str(FIXTURE), "--sdp", FIXTURE_SDP, "--layout-from", "x.yaml"])
        self.assertEqual(code, 2)
        self.assertIn("--layout-from requires --write-layout", err)
        code, _out, err = run_cli(["--workspace", str(FIXTURE), "--list", "--editable"])
        self.assertEqual(code, 2)

    def test_editable_cli_writes_the_editable_page(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            page = Path(tmp) / "p.html"
            result = run_tool("generate_diagram.py", ["--workspace", str(FIXTURE), "--sdp", FIXTURE_SDP, "--editable", "--output", str(page)])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Export layout", page.read_text(encoding="utf-8"))

    def run_layout_from(self, mutate, keep_layout: bool = True) -> tuple:
        """Write an export-shaped document changed by ``mutate`` and run --write-layout --layout-from; (result, layout path, bytes before)."""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        workspace = copy_fixture(Path(tmp), keep_layout=keep_layout)
        orders = generate_diagram.drawn_order(editable_model())
        document = generate_diagram.export_layout_document("NEW", FIXTURE_SDP, "FX Storefront Pattern", orders["logical"], orders["deployment"])
        mutate(document)
        source = Path(tmp) / "exported.yaml"
        source.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
        target = workspace / "catalog" / LAYOUT_FILE
        before = target.read_bytes() if target.exists() else b""
        argv = ["--workspace", str(workspace), "--sdp", FIXTURE_SDP, "--output", str(Path(tmp) / "p.html"), "--write-layout", "--layout-from", str(source)]
        return run_tool("generate_diagram.py", argv), target, before

    def test_layout_from_rejects_a_pattern_mismatch(self) -> None:
        result, target, before = self.run_layout_from(lambda d: d.update(pattern="FXPRD00001-0001"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("FXPRD00001-0001", result.stderr)
        self.assertEqual(target.read_bytes(), before)

    def test_layout_from_rejects_a_wrong_document_type(self) -> None:
        result, target, before = self.run_layout_from(lambda d: d.update(type="component"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("not a diagram_layout", result.stderr)
        self.assertEqual(target.read_bytes(), before)

    def test_layout_from_rejects_bad_positions(self) -> None:
        for bad in (0, -1, True, "2"):
            result, target, before = self.run_layout_from(lambda d, bad=bad: d["logical"][0].update(position=bad))
            self.assertEqual(result.returncode, 1, repr(bad))
            self.assertIn("positive integer", result.stderr, repr(bad))
            self.assertEqual(target.read_bytes(), before, repr(bad))

    def test_existing_layout_uid_wins_over_the_documents_uid(self) -> None:
        result, target, _before = self.run_layout_from(lambda d: d.update(uid="FXZZZ99999-0001"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(yaml.safe_load(target.read_text(encoding="utf-8"))["uid"], LAYOUT_UID)

    def test_edit_script_in_a_fake_dom(self) -> None:
        if NODE is None:
            self.skipTest("node is not installed")
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "edit.js"
            script.write_text(generate_diagram.EDIT_JS_PURE + generate_diagram.EDIT_JS_DOM, encoding="utf-8")
            harness = Path(tmp) / "harness.js"
            harness.write_text(FAKE_DOM_HARNESS, encoding="utf-8")
            result = subprocess.run([NODE, str(harness), str(script)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)


FAKE_DOM_HARNESS = r"""
const fs=require('fs'),assert=require('assert');
class El{constructor(tag,attrs){this.tag=tag;this.attrs=Object.assign({},attrs||{});this.children=[];this.parentNode=null;this.l={};this.value='';this.textContent='';
 this.classList={add(){},remove(){},toggle(){},contains(){return false}}}
 getAttribute(k){return k in this.attrs?this.attrs[k]:null} setAttribute(k,v){this.attrs[k]=String(v)} removeAttribute(k){delete this.attrs[k]} hasAttribute(k){return k in this.attrs}
 closest(){let e=this;while(e){if(e.attrs&&'data-ctr' in e.attrs)return e;e=e.parentNode}return null}
 addEventListener(t,f){(this.l[t]=this.l[t]||[]).push(f)}
 appendChild(c){if(c.parentNode)c.parentNode.removeChild(c);c.parentNode=this;this.children.push(c);return c}
 insertBefore(n,r){if(n.parentNode)n.parentNode.removeChild(n);const i=this.children.indexOf(r);n.parentNode=this;this.children.splice(i,0,n);return n}
 removeChild(c){this.children.splice(this.children.indexOf(c),1);c.parentNode=null}
 compareDocumentPosition(o){const a=this.parentNode.children;return a.indexOf(o)>a.indexOf(this)?4:2}
 getBBox(){return{x:+this.attrs.x,y:+this.attrs.y}} getScreenCTM(){return{a:2}} focus(){} select(){} setPointerCapture(){}
 querySelector(){return null}
 querySelectorAll(){return this.children.filter(c=>c.attrs&&'data-ctr' in c.attrs)}
 fire(t,e){(this.l[t]||[]).forEach(f=>f(e))}
 get ownerSVGElement(){return svg}}
const svg=new El('svg',{id:'fig-logical'});
function node(id,ctr,ord,x,fixed){const e=new El('g',Object.assign({'data-id':id,'data-ctr':ctr,'data-ord':ord,x:x,y:0},fixed?{'data-fixed':'1'}:{}));svg.appendChild(e);return e}
const A=node('A','l0',1,0),B=node('B','l0',2,100),C=node('C','l0',3,200),D=node('D','l1',1,0),E=node('E','l1',2,100),F=node('F','l1',3,200,true);
const panel=new El('s',{id:'edit-panel','data-uid':'','data-pattern':'P1','data-name':'Pat diagram layout'});
const out=new El('t'),note=new El('s'),btn=new El('b');
const ids={'edit-panel':panel,'fig-logical':svg,'layout-out':out,'edit-note':note,'export-layout':btn};
global.document={getElementById:k=>ids[k]||null,createComment:()=>new El('c')};
global.navigator={};global.setTimeout=f=>f();
eval(fs.readFileSync(process.argv[2],'utf8'));
function exported(){btn.fire('click');const rows=[...out.value.matchAll(/ref: "([^"]*)"\n    position: (\d+)/g)].map(m=>m[1]+m[2]);return rows.join(' ')}
const ev=(el,o)=>Object.assign({target:el,button:0,pointerId:1,clientX:0,clientY:0,preventDefault(){},stopPropagation(){}},o);
assert.strictEqual(exported(),'A1 B2 C3 D1 E2 F3');
// Alt+ArrowRight moves A by one slot: renumbers, swaps places, sorts the DOM
svg.fire('keydown',ev(A,{altKey:true,key:'ArrowRight'}));
assert.strictEqual(note.textContent,'A moved to position 2 of 3.');
assert.strictEqual(exported(),'B1 A2 C3 D1 E2 F3');
assert.strictEqual(A.attrs.transform,'translate(100 0)');assert.strictEqual(B.attrs.transform,'translate(-100 0)');
assert.deepStrictEqual(svg.children.map(c=>c.attrs['data-id']),['B','A','C','D','E','F']);
// a blocked move says so and changes nothing
svg.fire('keydown',ev(B,{altKey:true,key:'ArrowLeft'}));
assert.match(note.textContent,/cannot move further/);assert.strictEqual(exported(),'B1 A2 C3 D1 E2 F3');
// a fixed box stays put, and a movable box does not pass it
svg.fire('keydown',ev(F,{altKey:true,key:'ArrowLeft'}));
assert.match(note.textContent,/fixed/);assert.strictEqual(F.attrs.transform,undefined);
svg.fire('keydown',ev(E,{altKey:true,key:'ArrowRight'}));
assert.match(note.textContent,/cannot move further/);assert.strictEqual(exported(),'B1 A2 C3 D1 E2 F3');
svg.fire('pointerdown',ev(F,{clientX:0}));svg.fire('pointermove',ev(F,{clientX:-500}));svg.fire('pointerup',ev(F,{}));
assert.strictEqual(F.attrs.transform,undefined);assert.strictEqual(exported(),'B1 A2 C3 D1 E2 F3');
// a drag far outside its container (left and down, towards l1) stays in l0 and re-sorts it
svg.fire('pointerdown',ev(C,{clientX:400,clientY:0}));
svg.fire('pointermove',ev(C,{clientX:-4000,clientY:900}));
assert.strictEqual(C.attrs.transform.split(' ')[1],'0)');  // clamped: no vertical travel into another container
svg.fire('pointerup',ev(C,{}));
assert.strictEqual(exported(),'C1 B2 A3 D1 E2 F3');
// a second pointer is ignored while a drag runs
svg.fire('pointerdown',ev(D,{clientX:0,pointerId:1}));
svg.fire('pointerdown',ev(E,{clientX:0,pointerId:2}));
svg.fire('pointermove',ev(E,{clientX:-500,pointerId:2}));
assert.strictEqual(E.attrs.transform,undefined);
svg.fire('pointermove',ev(D,{clientX:400,pointerId:1}));
svg.fire('lostpointercapture',ev(D,{pointerId:1}));
assert.strictEqual(exported(),'C1 B2 A3 E1 D2 F3');
// the order never changes between containers
assert.deepStrictEqual(out.value.match(/ref: "[ABC]"/g).length,3);
console.log('ok');
"""
