"""ProductRegistration pinning and status (#518): the policy defaults, validation and receive."""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "framework" / "tools"
sys.path.insert(0, str(TOOLS))

import registration_policy as rp  # noqa: E402
import validate  # noqa: E402
from tests import sdp_sync_identity as identity  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "sdp_sync"
REG_PATH = Path("catalog/engineering/product-registrations/product-reg-absence-service.yaml")
COMMIT = "a" * 40


def payload() -> dict:
    files = {}
    product = FIXTURES / "product_repo"
    for path in sorted((product / ".draft").rglob("*.yaml")):
        files[path.relative_to(product).as_posix()] = path.read_text(encoding="utf-8")
    return {"format": "draft-sdp-sync/1", "action": "upsert", "repository": "example-org/absence-service",
            "commit": COMMIT, "ref": "refs/heads/main", "correlationId": "run-1", "files": files}


class Workspace:
    def __init__(self, test: unittest.TestCase) -> None:
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "central_workspace"
        shutil.copytree(FIXTURES / "central_workspace", self.root)

    def set_status(self, status: str | None) -> None:
        path = self.root / REG_PATH
        lines = [line for line in path.read_text(encoding="utf-8").splitlines(keepends=True) if not line.startswith("status:")]
        if status is not None:
            lines.insert(lines.index("name: Absence Service\n") + 1, f"status: {status}\n")
        path.write_text("".join(lines), encoding="utf-8")

    def unpin(self) -> None:
        path = self.root / REG_PATH
        path.write_text("".join(line for line in path.read_text(encoding="utf-8").splitlines(keepends=True)
                                if not line.startswith(("  id: ", "  ownerId: "))), encoding="utf-8")

    def configure(self, text: str) -> None:
        (self.root / ".draft").mkdir(exist_ok=True)
        (self.root / ".draft" / "workspace.yaml").write_text(text, encoding="utf-8")

    def validate(self) -> tuple[int, str]:
        proc = subprocess.run([sys.executable, str(TOOLS / "validate.py"), "--workspace", str(self.root)],
                              capture_output=True, text=True, check=False)
        return proc.returncode, proc.stdout + proc.stderr

    def receive(self):
        return identity.receive(self.root, payload())


class PolicyTests(unittest.TestCase):
    def test_defaults_are_one_registration_per_repository_pinned_and_pending_when_new(self) -> None:
        self.assertEqual(rp.DEFAULT_POLICY, rp.Policy(True, "active", "pending"))
        self.assertEqual(rp.STATUSES, ("pending", "active", "suspended"))
        self.assertEqual(rp.SYNCING_STATUSES, {"active"})
        self.assertEqual(rp.GROUP_FIELD, "name")
        self.assertEqual(rp.policy_from_config({}), (rp.DEFAULT_POLICY, []))

    def test_the_workspace_can_override_each_tunable(self) -> None:
        policy, errors = rp.policy_from_config({"productRegistrations": {
            "requirePinnedRepository": False, "missingStatus": "pending", "newStatus": "active"}})
        self.assertEqual(errors, [])
        self.assertEqual(policy, rp.Policy(False, "pending", "active"))

    def test_bad_overrides_are_reported_and_fall_back(self) -> None:
        policy, errors = rp.policy_from_config({"productRegistrations": {
            "requirePinnedRepository": "yes", "missingStatus": "live", "grouping": "x"}})
        self.assertEqual(policy, rp.DEFAULT_POLICY)
        self.assertEqual(len(errors), 3, errors)
        self.assertEqual(rp.policy_from_config({"productRegistrations": []})[0], rp.DEFAULT_POLICY)

    def test_file_names_put_the_primary_repository_first(self) -> None:
        self.assertEqual(rp.registration_file_name("Absence Service", "absence-api", True), "product-reg-absence-service.yaml")
        self.assertEqual(rp.registration_file_name("Absence Service", "Absence_Worker", False),
                         "product-reg-absence-service-absence-worker.yaml")

    def test_only_github_registrations_need_pins(self) -> None:
        self.assertEqual(rp.unpinned_fields({"repository": {"url": "u"}}), ["id", "ownerId"])
        self.assertEqual(rp.unpinned_fields({"repository": {"provider": "gitlab", "url": "u"}}), [])
        self.assertEqual(rp.unpinned_fields({"repository": {"url": "u", "id": 1, "ownerId": 2}}), [])


class ValidationTests(unittest.TestCase):
    def test_the_pinned_active_fixture_validates(self) -> None:
        code, output = Workspace(self).validate()
        self.assertEqual(code, 0, output)
        self.assertNotIn("does not pin", output)

    def test_an_unpinned_registration_fails_unless_the_workspace_allows_it(self) -> None:
        ws = Workspace(self)
        ws.unpin()
        code, output = ws.validate()
        self.assertEqual(code, 1, output)
        self.assertIn("does not pin repository.id or repository.ownerId", output)
        ws.configure("productRegistrations:\n  requirePinnedRepository: false\n")
        code, output = ws.validate()
        self.assertEqual(code, 0, output)
        self.assertIn("allowed because productRegistrations.requirePinnedRepository is false", output)

    def test_a_missing_status_is_active_with_a_deprecation_warning(self) -> None:
        ws = Workspace(self)
        ws.set_status(None)
        code, output = ws.validate()
        self.assertEqual(code, 0, output)
        self.assertIn("has no status; it is treated as 'active'", output)

    def test_an_unknown_status_fails(self) -> None:
        ws = Workspace(self)
        ws.set_status("live")
        code, output = ws.validate()
        self.assertEqual(code, 1, output)
        self.assertIn("status", output)

    def test_a_bad_policy_section_fails(self) -> None:
        ws = Workspace(self)
        ws.configure("productRegistrations:\n  missingStatus: live\n")
        code, output = ws.validate()
        self.assertEqual(code, 1, output)
        self.assertIn("productRegistrations.missingStatus", output)

    def test_the_schema_lists_the_statuses(self) -> None:
        schema = next(s for s in validate.load_schemas(validate.SCHEMA_ROOT) if s.get("type") == "product_registration")
        self.assertEqual(schema["enumFields"]["status"], list(rp.STATUSES))
        self.assertNotIn("status", schema["requiredFields"])

    def test_the_template_writes_the_policy_status_and_the_pins(self) -> None:
        text = (ROOT / "templates" / "product-registration.yaml.tmpl").read_text(encoding="utf-8")
        self.assertIn("status: ${STATUS}", text)
        self.assertIn("  id: ${REPO_ID}", text)
        self.assertIn("  ownerId: ${OWNER_ID}", text)


class ReceiveTests(unittest.TestCase):
    def test_an_active_registration_syncs_without_warnings(self) -> None:
        result = Workspace(self).receive()
        self.assertEqual(result.status, "accepted", result.message)
        self.assertEqual(result.warnings, [])

    def test_pending_and_suspended_registrations_are_refused_and_the_product_run_is_told(self) -> None:
        for status, words in (("pending", "not yet approved to sync"), ("suspended", "is suspended")):
            with self.subTest(status):
                ws = Workspace(self)
                ws.set_status(status)
                result = ws.receive()
                self.assertEqual(result.status, "rejected")
                self.assertIn(words, result.message)
                self.assertIn("status: active", result.message)
                self.assertTrue(result.identity_verified)
                self.assertFalse((ws.root / ".draft" / "external_sdps").exists())

    def test_a_missing_status_syncs_with_a_deprecation_warning(self) -> None:
        ws = Workspace(self)
        ws.set_status(None)
        result = ws.receive()
        self.assertEqual(result.status, "accepted", result.message)
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("treated as 'active'", result.warnings[0])

    def test_missing_status_follows_the_workspace_policy(self) -> None:
        ws = Workspace(self)
        ws.set_status(None)
        ws.configure("productRegistrations:\n  missingStatus: pending\n")
        result = ws.receive()
        self.assertEqual(result.status, "rejected")
        self.assertIn("is pending", result.message)


if __name__ == "__main__":
    unittest.main()
