from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from agent.netdisk_auth import (
    check_portable_bundle,
    credential_file_contains_plaintext,
    load_credentials,
    mask_username,
    parse_credential_text,
    portable_protect,
    portable_unprotect,
    save_credentials,
    save_portable_credentials,
    unlock_portable_to_local,
)


class CredentialParsingTests(unittest.TestCase):
    def test_parse_account_and_password(self) -> None:
        username, password = parse_credential_text("账号：nas-user\r\n密码：p@ss:word")
        self.assertEqual(username, "nas-user")
        self.assertEqual(password, "p@ss:word")

    def test_mask_username(self) -> None:
        self.assertEqual(mask_username("ab"), "**")
        self.assertEqual(mask_username("nas-user"), "na****er")


@unittest.skipUnless(sys.platform == "win32", "DPAPI is provided by Windows")
class DpapiTests(unittest.TestCase):
    def test_roundtrip_and_no_plaintext(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "netdisk.credentials.enc"
            password = "unit-test-password-123"
            username = "unit-test-user"
            save_credentials("192.0.2.42", "示例企业", username, password, target)
            loaded = load_credentials(target)
            self.assertEqual(loaded["username"], username)
            self.assertEqual(loaded["password"], password)
            self.assertTrue(target.exists())
            self.assertFalse(credential_file_contains_plaintext(password, target))
            self.assertNotIn(username, target.read_text(encoding="utf-8"))
            self.assertIn("dpapi", target.read_text(encoding="utf-8"))


class PortableCredentialTests(unittest.TestCase):
    """The portable bundle is what travels with the employee package."""

    def test_encrypt_decrypt_roundtrip(self) -> None:
        payload = b'{"username":"u","password":"p"}'
        document = portable_protect(payload, "correct horse", rounds=1000)
        self.assertEqual(portable_unprotect(document, "correct horse"), payload)

    def test_wrong_passphrase_is_rejected(self) -> None:
        document = portable_protect(b"secret-bytes", "right-pass", rounds=1000)
        with self.assertRaises(ValueError):
            portable_unprotect(document, "wrong-pass")

    def test_tampered_ciphertext_is_rejected(self) -> None:
        import base64

        document = portable_protect(b"secret-bytes", "right-pass", rounds=1000)
        raw = bytearray(base64.b64decode(document["data"]))
        raw[0] ^= 0xFF
        document["data"] = base64.b64encode(bytes(raw)).decode("ascii")
        with self.assertRaises(ValueError):
            portable_unprotect(document, "right-pass")

    def test_bundle_contains_no_plaintext(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "netdisk.credentials.portable.json"
            save_portable_credentials(
                "192.0.2.42", "示例企业", "portable-user", "portable-pass",
                "bundle-passphrase", target,
            )
            text = target.read_text(encoding="utf-8")
            self.assertNotIn("portable-pass", text)
            self.assertNotIn("portable-user", text)
            self.assertNotIn("bundle-passphrase", text)
            self.assertIn("portable", text)
            state = check_portable_bundle(target)
            self.assertTrue(state["exists"])
            self.assertTrue(state["valid"])

    @unittest.skipUnless(sys.platform == "win32", "DPAPI is provided by Windows")
    def test_unlock_to_local_creates_dpapi_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "netdisk.credentials.portable.json"
            local = Path(tmp) / "netdisk.credentials.enc"
            save_portable_credentials(
                "192.0.2.42", "示例企业", "u2", "p2", "pass-phrase", bundle,
            )
            result = unlock_portable_to_local(bundle, local, "pass-phrase")
            self.assertTrue(result["ok"])
            self.assertTrue(local.exists())
            self.assertIn("dpapi", local.read_text(encoding="utf-8"))
            loaded = load_credentials(local)
            self.assertEqual(loaded["username"], "u2")
            self.assertEqual(loaded["password"], "p2")

    def test_unlock_with_wrong_passphrase_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "netdisk.credentials.portable.json"
            local = Path(tmp) / "netdisk.credentials.enc"
            save_portable_credentials(
                "192.0.2.42", "示例企业", "u3", "p3", "right", bundle,
            )
            result = unlock_portable_to_local(bundle, local, "wrong")
            self.assertFalse(result["ok"])
            self.assertFalse(local.exists())

    def test_missing_bundle_reports_not_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = check_portable_bundle(Path(tmp) / "nope.json")
            self.assertFalse(state["exists"])


if __name__ == "__main__":
    unittest.main()
