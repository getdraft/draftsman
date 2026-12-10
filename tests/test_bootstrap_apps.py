"""The dispatch and receiver Apps: manifests, the App JWT, consent screens, installation checks (#516)."""
from __future__ import annotations

import base64
import hashlib
import json
import threading
import unittest
import urllib.request

from tests.bootstrap_fakes import AppGitHub, _der_len, test_private_key_pem, test_public_key

import bootstrap_apps as apps  # noqa: E402

PEM = test_private_key_pem()


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class ManifestAndKeyTests(unittest.TestCase):
    def test_manifests_ask_for_the_minimum(self) -> None:
        dispatch = apps.manifest("dispatch", "Example DRAFT Dispatch", "https://github.com/example-org/drafting-table", "http://x/cb")
        receiver = apps.manifest("receiver", "Example DRAFT Receiver", "https://github.com/example-org/drafting-table", "http://x/cb")
        self.assertEqual(dispatch["default_permissions"], {"contents": "write"})
        self.assertEqual(receiver["default_permissions"], {"contents": "write", "pull_requests": "write"})
        for item in (dispatch, receiver):
            self.assertFalse(item["public"])
            self.assertEqual(item["default_events"], [])
            self.assertFalse(item["hook_attributes"]["active"])
            self.assertNotIn("administration", item["default_permissions"])
            self.assertNotIn("organization_administration", item["default_permissions"])

    def test_app_names_respect_githubs_limit(self) -> None:
        with self.assertRaises(apps.AppError):
            apps.manifest("dispatch", "x" * 35, "u", "r")
        self.assertEqual(apps.default_app_name("example-org", "receiver"), "example-org DRAFT Receiver")

    def test_jwt_is_rs256_signed_by_the_app_key(self) -> None:
        token = apps.app_jwt(1234, PEM, now=1_700_000_000)
        header, claims, signature = token.split(".")
        self.assertEqual(json.loads(b64url_decode(header)), {"alg": "RS256", "typ": "JWT"})
        body = json.loads(b64url_decode(claims))
        self.assertEqual(body["iss"], "1234")
        self.assertLessEqual(body["exp"] - body["iat"], 600)  # GitHub allows at most ten minutes
        n, e = test_public_key()
        k = (n.bit_length() + 7) // 8
        decoded = pow(int.from_bytes(b64url_decode(signature), "big"), e, n).to_bytes(k, "big")
        self.assertTrue(decoded.endswith(hashlib.sha256(f"{header}.{claims}".encode()).digest()))
        self.assertTrue(decoded.startswith(b"\x00\x01\xff"))

    def test_pkcs8_keys_load_too(self) -> None:
        pkcs1 = base64.b64decode("".join(PEM.strip().splitlines()[1:-1]))
        algorithm = bytes.fromhex("300d06092a864886f70d0101010500")
        octet = b"\x04" + _der_len(len(pkcs1)) + pkcs1
        body = bytes.fromhex("020100") + algorithm + octet
        der = b"\x30" + _der_len(len(body)) + body
        pem = "-----BEGIN PRIVATE KEY-----\n" + base64.b64encode(der).decode() + "\n-----END PRIVATE KEY-----\n"
        self.assertEqual(apps.load_rsa_private_key(pem), apps.load_rsa_private_key(PEM))

    def test_not_a_key(self) -> None:
        with self.assertRaises(apps.AppError):
            apps.load_rsa_private_key("not a key")


class InstallationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = AppGitHub()
        self.fake.offer_app("c", "example-draft-receiver", PEM)
        self.app_id = self.fake.apps["c"]["id"]
        self.perms = {"contents": "write", "pull_requests": "write", "metadata": "read"}

    def verify(self):
        return apps.verify_installation(self.fake, "receiver", self.app_id, PEM, "example-org", "drafting-table")

    def test_only_the_drafting_table_passes(self) -> None:
        self.fake.install(self.app_id, ["drafting-table"], "selected", self.perms)
        self.assertEqual(self.verify()[0], "done")

    def test_not_installed_yet_is_waiting(self) -> None:
        state, message = self.verify()
        self.assertEqual(state, "waiting")
        self.assertIn("approved the request", message)

    def test_all_repositories_fails(self) -> None:
        self.fake.install(self.app_id, ["drafting-table", "payroll-service"], "all", self.perms)
        self.assertEqual(self.verify()[0], "failed")

    def test_extra_repository_fails(self) -> None:
        self.fake.install(self.app_id, ["drafting-table", "payroll-service"], "selected", self.perms)
        state, message = self.verify()
        self.assertEqual(state, "failed")
        self.assertIn("payroll-service", message)

    def test_extra_permission_fails(self) -> None:
        self.fake.install(self.app_id, ["drafting-table"], "selected", dict(self.perms, administration="write"))
        self.assertIn("administration", self.verify()[1])

    def test_tokens_never_reach_a_recorded_call(self) -> None:
        self.fake.install(self.app_id, ["drafting-table"], "selected", self.perms)
        self.verify()
        self.assertTrue(all("installation-" not in path and "." not in path.split("?")[0] for _, path in self.fake.app_calls))


class BrowserRoundTripTests(unittest.TestCase):
    def test_local_page_posts_the_manifest_and_catches_the_code(self) -> None:
        seen = {}

        class Browser:
            def open_url(self, url: str) -> None:
                def visit() -> None:
                    page = urllib.request.urlopen(url, timeout=5).read().decode()
                    seen["page"] = page
                    redirect = json.loads(page.split("value='")[1].split("'>")[0].replace("&quot;", '"'))["redirect_url"]
                    urllib.request.urlopen(f"{redirect}?code=abc123&state=s3cret", timeout=5).read()
                threading.Thread(target=visit, daemon=True).start()

        manifest = apps.manifest("dispatch", "Example DRAFT Dispatch", "https://github.com/example-org/drafting-table", "")
        code = apps.browser_manifest_code(Browser(), manifest, "https://github.com/settings/apps/new?state=s3cret", timeout=10)
        self.assertEqual(code, "abc123")
        self.assertIn("https://github.com/settings/apps/new?state=s3cret", seen["page"])
        self.assertIn("method='post'", seen["page"])


if __name__ == "__main__":
    unittest.main()
