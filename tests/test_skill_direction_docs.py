"""#521: skills work discovery first, and the docs promise only what the code does."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ACTIONS = ROOT / "framework" / "draft-actions"
ROUTER = (ROOT / "framework" / "commands" / "draft.md").read_text(encoding="utf-8")
AUDIT = (ROOT / "framework" / "docs" / "skill-and-command-audit.md").read_text(encoding="utf-8")


def doc_files() -> list:
    files = [ROOT / "README.md", *(ROOT / "framework" / "docs").rglob("*.md"), *(ROOT / "framework" / "skills").rglob("*.md"),
             *ACTIONS.glob("*.md")]
    return [p for p in files if p.name != "skill-and-command-audit.md"]


class DocsMatchCodeTests(unittest.TestCase):
    def test_no_doc_offers_a_draft_init_verb(self) -> None:
        for path in doc_files():
            with self.subTest(path.relative_to(ROOT).as_posix()):
                self.assertNotIn("/draft init", path.read_text(encoding="utf-8"))

    def test_no_doc_says_a_command_scaffolds_the_sync_workflow(self) -> None:
        pattern = re.compile(r"scaffold[^.\n]*draft-sync\.yml", re.I)
        for path in doc_files():
            with self.subTest(path.relative_to(ROOT).as_posix()):
                self.assertIsNone(pattern.search(path.read_text(encoding="utf-8")))

    def test_every_routed_verb_has_its_action_file_and_is_in_the_audit(self) -> None:
        verbs = re.findall(r"^\| `([a-z-]+)` \| `draft-actions/([a-z-]+\.md)`", ROUTER, re.M)
        self.assertIn(("register", "register.md"), verbs)
        for verb, action in verbs:
            with self.subTest(verb):
                self.assertTrue((ACTIONS / action).is_file())
                self.assertIn(f"`/draft {verb}`", AUDIT)
                if verb != "validate":
                    self.assertIn(f"`/draft {verb}`", ROUTER.split("## Show the verb list", 1)[1])

    def test_register_routes_to_explicit_skill_paths_and_discovers_first(self) -> None:
        text = (ACTIONS / "register.md").read_text(encoding="utf-8").split("---", 2)[2]
        self.assertIn(".draft/framework/skills/", text)
        self.assertIn("Do not use `.claude/skills/`", text)
        self.assertLess(text.index("discover_product.py --workspace ."), text.index("--write --open-pr"))

    def test_the_author_skill_discovers_before_it_interviews(self) -> None:
        text = (ROOT / "framework" / "skills" / "draftsman-author" / "SKILL.md").read_text(encoding="utf-8")
        self.assertLess(text.index("**Discover first.**"), text.index("**Interview second.**"))
        self.assertIn("framework/tools/discover_product.py", text)

    def test_product_repositories_are_told_to_validate_with_the_preview(self) -> None:
        for relative in ("framework/skills/draftsman-core/references/onboarding.md",
                         "framework/skills/draftsman-core/references/role.md", "framework/docs/engineering-onboarding.md"):
            with self.subTest(relative):
                self.assertIn("team_ci.py preview", (ROOT / relative).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
