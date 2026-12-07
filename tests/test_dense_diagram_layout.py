"""A dense pattern must not grow a label row per connection.

``make_dense.py`` writes a workspace of 28 placed components, 3 zones and 101
relationships with protocols. The generated catalog is not committed (it is over
the review diff limit); the test builds it. Before the cap the logical view was
1340 by 6270 and the deployment view was 1170 by 6870, with label text stacked
from the first tier to the last. Small diagrams (six label rows or fewer beside
one box) are unchanged; the golden and example hashes cover those.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.dom.minidom
from pathlib import Path

from framework.tools import generate_diagram
from generate_c4 import load_catalog

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "dense_diagram_workspace"
MAKE_DENSE = FIXTURE / "make_dense.py"
# Recorded before the label-row cap, from generate_diagram on this fixture.
BEFORE_LOGICAL = (1340, 6270)
BEFORE_DEPLOYMENT = (1170, 6870)


def _viewbox(svg: str) -> tuple[int, int]:
    match = re.search(r'viewBox="0 0 (\d+) (\d+)"', svg)
    assert match, "svg has no viewBox"
    return int(match.group(1)), int(match.group(2))


def _label_boxes(svg: str) -> list[tuple[float, float, float, float]]:
    found = []
    for body in re.findall(r'<g class="edge".*?</g>', svg, re.S):
        for _kind, x, base, anchor, text in re.findall(
            r'<text class="lb lb-([st])" x="([\d.]+)" y="([\d.]+)" text-anchor="(start|end)">(.*?)</text>',
            body,
        ):
            lines = re.findall(r"<tspan[^>]*>(.*?)</tspan>", text)
            width = max(len(re.sub(r"<[^>]*>", "", line)) for line in lines) * 6.2 + 4
            height = 14 * len(lines)
            left = float(x) - 2 if anchor == "start" else float(x) - width + 2
            found.append((left, float(base) - 10, width, height))
    return found


def _node_boxes(svg: str) -> list[tuple[float, float, float, float]]:
    return [
        tuple(float(value) for value in match)
        for match in re.findall(r'<rect class="box" x="([\d.]+)" y="([\d.]+)" width="([\d.]+)" height="([\d.]+)"', svg)
    ]


def _overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    return max(0.0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])) * max(0.0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))


def _logical_content_height(model: generate_diagram.DiagramModel) -> int:
    """Height of the boxes, tracks and band chrome, with the label bands subtracted.

    That is the figure without the connection-label stack. The drawn height should
    stay under three times this.
    """
    layout = generate_diagram.layout_logical(model)
    label_px = sum(above + below for above, below, _rise in layout.gap_bands.values())
    return layout.height - label_px


def _deployment_content_height(svg: str) -> int:
    """Boxes, container captions and the minimum band between box rows. No label stack."""
    rows = len(set(re.findall(r'<rect class="box" x="\d+" y="(\d+)"', svg)))
    containers = sum(len(re.findall(rf'<rect class="{kind}"', svg)) for kind in ("tgt", "grp", "zl"))
    return (
        rows * generate_diagram.LOGICAL_BOX_H
        + containers * 80
        + max(0, rows - 1) * generate_diagram.DEPLOY_MIN_BAND
        + 2 * generate_diagram.LOGICAL_MARGIN
    )


def _workspace(root: Path) -> Path:
    """A temp DRAFT workspace whose catalog is the output of make_dense.py."""
    draft = root / ".draft"
    draft.mkdir(parents=True)
    shutil.copy(FIXTURE / ".draft" / "workspace.yaml", draft / "workspace.yaml")
    subprocess.run([sys.executable, str(MAKE_DENSE), str(root)], check=True, cwd=str(REPO_ROOT))
    return root


class DenseDiagramLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.workspace = _workspace(Path(cls._tmp.name))
        catalog = load_catalog(cls.workspace)
        sdp = next(obj for obj in catalog.values() if isinstance(obj, dict) and obj.get("type") == "software_deployment_pattern")
        cls.model = generate_diagram.build_diagram_model(catalog, sdp, False)
        cls.logical = generate_diagram.render_logical_svg(cls.model)
        cls.deployment = generate_diagram.render_deployment_svg(cls.model)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_make_dense_is_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            subprocess.run([sys.executable, str(MAKE_DENSE), first], check=True, cwd=str(REPO_ROOT))
            subprocess.run([sys.executable, str(MAKE_DENSE), second], check=True, cwd=str(REPO_ROOT))
            one = (Path(first) / "catalog" / "dense-pattern.yaml").read_bytes()
            two = (Path(second) / "catalog" / "dense-pattern.yaml").read_bytes()
        self.assertEqual(one, two)
        self.assertLess(len(one), 80_000)

    def test_fixture_is_the_dense_shape(self) -> None:
        placed = [node for node in self.model.nodes if node.placed]
        self.assertEqual(len(placed), 28)
        self.assertEqual(len(self.model.edges), 101)
        self.assertEqual(len({node.band for node in placed}), 3)

    def test_logical_height_stays_within_three_times_the_boxes_and_bands(self) -> None:
        _width, height = _viewbox(self.logical)
        content = _logical_content_height(self.model)
        self.assertGreater(content, 0)
        self.assertLess(height, 3 * content, f"logical {height} is not under 3x the {content}px of boxes and bands")
        self.assertLess(height, BEFORE_LOGICAL[1] // 2, f"logical height {height} is still in the uncapped range")

    def test_deployment_height_stays_within_three_times_the_boxes_and_bands(self) -> None:
        _width, height = _viewbox(self.deployment)
        content = _deployment_content_height(self.deployment)
        self.assertGreater(content, 0)
        self.assertLess(height, 3 * content, f"deployment {height} is not under 3x the {content}px of boxes and bands")
        self.assertLess(height, BEFORE_DEPLOYMENT[1] // 2)

    def test_labels_do_not_overlap_boxes(self) -> None:
        for name, svg in (("logical", self.logical), ("deployment", self.deployment)):
            xml.dom.minidom.parseString(svg)
            nodes = _node_boxes(svg)
            for label in _label_boxes(svg):
                for node in nodes:
                    self.assertEqual(_overlap(label, node), 0, (name, label, node))

    def test_render_is_deterministic(self) -> None:
        self.assertEqual(self.logical, generate_diagram.render_logical_svg(self.model))
        self.assertEqual(self.deployment, generate_diagram.render_deployment_svg(self.model))

    def test_cli_and_browser_render_the_capped_diagram(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            diagram = subprocess.run(
                [sys.executable, str(REPO_ROOT / "framework" / "tools" / "generate_diagram.py"),
                 "--workspace", str(self.workspace), "--sdp", "FX Dense Pattern",
                 "--svg-dir", str(root / "svg"), "--output", str(root / "page.html")],
                cwd=str(REPO_ROOT), capture_output=True, text=True, check=False,
            )
            self.assertEqual(diagram.returncode, 0, diagram.stderr)
            logical = next((root / "svg").glob("*-logical.svg")).read_text(encoding="utf-8")
            deployment = next((root / "svg").glob("*-deployment.svg")).read_text(encoding="utf-8")
            self.assertEqual(_viewbox(logical), _viewbox(self.logical))
            self.assertEqual(_viewbox(deployment), _viewbox(self.deployment))
            browser = subprocess.run(
                [sys.executable, str(REPO_ROOT / "framework" / "tools" / "generate_browser.py"),
                 "--workspace", str(self.workspace), "--output", str(root / "browser" / "index.html"),
                 "--skip-user-manual"],
                cwd=str(REPO_ROOT), capture_output=True, text=True, check=False,
            )
            self.assertEqual(browser.returncode, 0, browser.stderr)
            pages = list((root / "browser" / "diagrams").glob("*.svg"))
            self.assertGreaterEqual(len(pages), 2, browser.stdout)
            browser_logical = next(path for path in pages if path.name.endswith("-logical.svg")).read_text(encoding="utf-8")
            self.assertEqual(_viewbox(browser_logical), _viewbox(self.logical))


if __name__ == "__main__":
    unittest.main()
