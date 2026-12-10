#!/usr/bin/env python3
"""Render the SDP sync workflow templates for one drafting table.

GitHub does not expand expressions in a ``workflow_run`` trigger, so the merge workflow's
``workflows: [...]`` list cannot read a variable. The validation workflow's display name is
therefore written into the copied files instead. This renders the validation, receiver and merge
templates with one name, everywhere it appears, so the places that must agree (the validation
workflow's name, the merge trigger, the merge step and the receiver's publish step) cannot drift apart.

The templates ship with the framework's own name, ``Validate Catalog``. A drafting table whose
validation workflow has another ``name:`` renders them with ``--validate-workflow``.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional

_TOOLS_ROOT = Path(__file__).resolve().parent


def _default_templates_root() -> Path:
    """templates/github in a vendored .draft/framework/ copy, else at the root of the framework repository."""
    candidates = (_TOOLS_ROOT.parent / "templates" / "github", _TOOLS_ROOT.parents[1] / "templates" / "github")
    for candidate in candidates:
        if (candidate / "drafting-table-receiver.yml.tmpl").exists():
            return candidate
    return candidates[-1]


TEMPLATES_ROOT = _default_templates_root()

# The name the templates ship with. sdp_sync.VALIDATE_WORKFLOW_NAME holds the same value.
DEFAULT_VALIDATE_WORKFLOW = "Validate Catalog"
# Same rule sdp_sync.py applies to --validate-workflow, so a rendered name is always accepted at run time.
WORKFLOW_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,200}$")

# Template file -> the path it is copied to on the drafting table, relative to the repository root.
CENTRAL_WORKFLOWS: Dict[str, str] = {
    "drafting-table-validate.yml.tmpl": ".github/workflows/draft-validate.yml",
    "drafting-table-receiver.yml.tmpl": ".github/workflows/draft-sdp-receiver.yml",
    "drafting-table-sync-merge.yml.tmpl": ".github/workflows/draft-sdp-sync-merge.yml",
}


class TemplateError(ValueError):
    pass


def _placeholders(name: str) -> List[tuple]:
    quoted = json.dumps(name)
    return [
        (f"workflows: [{json.dumps(DEFAULT_VALIDATE_WORKFLOW)}]", f"workflows: [{quoted}]"),
        (f"name: {json.dumps(DEFAULT_VALIDATE_WORKFLOW)}", f"name: {quoted}"),
        (f"VALIDATE_WORKFLOW: {json.dumps(DEFAULT_VALIDATE_WORKFLOW)}", f"VALIDATE_WORKFLOW: {quoted}"),
        (f"${{VALIDATE_WORKFLOW:-{DEFAULT_VALIDATE_WORKFLOW}}}", f"${{VALIDATE_WORKFLOW:-{name}}}"),
    ]


def check_workflow_name(name: str) -> str:
    chosen = (name or "").strip()
    if not WORKFLOW_NAME.match(chosen):
        raise TemplateError(
            "the validation workflow name must start with a letter or digit and use only letters, digits, "
            "spaces, '.', '_' and '-' (at most 201 characters)"
        )
    return chosen


def render(text: str, validate_workflow: str = DEFAULT_VALIDATE_WORKFLOW) -> str:
    """Return ``text`` with every occurrence of the shipped validation workflow name replaced."""
    name = check_workflow_name(validate_workflow)
    for old, new in _placeholders(name):
        text = text.replace(old, new)
    return text


def render_template(template: str, validate_workflow: str = DEFAULT_VALIDATE_WORKFLOW,
                    templates_root: Path = TEMPLATES_ROOT) -> str:
    path = templates_root / template
    text = path.read_text(encoding="utf-8")
    if not any(old in text for old, _ in _placeholders(DEFAULT_VALIDATE_WORKFLOW)):
        raise TemplateError(f"{template} does not name the validation workflow; nothing to render")
    rendered = render(text, validate_workflow)
    if check_workflow_name(validate_workflow) != DEFAULT_VALIDATE_WORKFLOW and any(
        old in rendered for old, _ in _placeholders(DEFAULT_VALIDATE_WORKFLOW)
    ):
        raise TemplateError(f"{template} still names {DEFAULT_VALIDATE_WORKFLOW!r} after rendering")
    return rendered


def render_central_workflows(workspace: Path, validate_workflow: str = DEFAULT_VALIDATE_WORKFLOW,
                             templates_root: Path = TEMPLATES_ROOT, check: bool = False) -> Dict[str, str]:
    """Write (or with ``check``, only compare) the receiver and merge workflows in ``workspace``.

    Returns ``{relative path: "created" | "updated" | "unchanged" | "differs" | "missing"}``. Writing is
    idempotent: an unchanged file is not rewritten.
    """
    results: Dict[str, str] = {}
    for template, relative in CENTRAL_WORKFLOWS.items():
        rendered = render_template(template, validate_workflow, templates_root)
        target = workspace / relative
        current: Optional[str] = target.read_text(encoding="utf-8") if target.exists() else None
        if current == rendered:
            results[relative] = "unchanged"
        elif check:
            results[relative] = "missing" if current is None else "differs"
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(rendered, encoding="utf-8")
            results[relative] = "created" if current is None else "updated"
    return results


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workspace", type=Path, default=Path("."), help="drafting table repository root (default: .)")
    parser.add_argument("--validate-workflow", default=DEFAULT_VALIDATE_WORKFLOW,
                        help=f"display name (name:) of the drafting table's validation workflow (default: {DEFAULT_VALIDATE_WORKFLOW})")
    parser.add_argument("--templates", type=Path, default=TEMPLATES_ROOT, help="templates/github folder to render from")
    parser.add_argument("--check", action="store_true", help="report whether the installed files match; write nothing")
    args = parser.parse_args(argv)
    try:
        results = render_central_workflows(args.workspace, args.validate_workflow, args.templates, args.check)
    except TemplateError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for relative, state in results.items():
        print(f"{relative}: {state}")
    if args.check and any(state != "unchanged" for state in results.values()):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
