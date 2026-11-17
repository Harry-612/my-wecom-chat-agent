from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from agent.redact import (
    MARKER,
    load_leaked_secrets,
    redact_database,
    redact_payload,
    redact_text,
    redact_text_file,
    redact_workbook,
    secret_values,
)


class SecretValueCollectionTests(unittest.TestCase):
    def test_collects_secret_shaped_fields(self) -> None:
        credentials = {
            "wecom_archive": {"secret": "AAAAbbbbCCCCddddEEEEffff1234", "corpid": "ww123"},
            "cloud_server": {"ssh_password": "Passw0rd!2026xyz", "public_ip": "192.0.2.108"},
        }
        values = secret_values(credentials, None)
        self.assertIn("AAAAbbbbCCCCddddEEEEffff1234", values)
        self.assertIn("Passw0rd!2026xyz", values)
        self.assertNotIn("ww123", values)
        self.assertNotIn("192.0.2.108", values)

    def test_ignores_short_values(self) -> None:
        values = secret_values({"password": "short"}, None)
        self.assertNotIn("short", values)

    def test_loads_leaked_secrets_from_data_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "config").mkdir()
            (home / "config" / "leaked_secrets.local.txt").write_text(
                "# comment\nRotatedValue123456789\n\nanotherLeakedValue\n",
                encoding="utf-8",
            )
            values = load_leaked_secrets(home)
            self.assertIn("RotatedValue123456789", values)
            self.assertIn("anotherLeakedValue", values)
            self.assertNotIn("# comment", values)

    def test_missing_leaked_file_is_fine(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(load_leaked_secrets(Path(tmp)), [])


class RedactTextTests(unittest.TestCase):
    def test_replaces_known_secret(self) -> None:
        text = "the secret is AbCdEf0123456789abcdef end"
        out = redact_text(text, ["AbCdEf0123456789abcdef"])
        self.assertNotIn("AbCdEf0123456789abcdef", out)
        self.assertIn(MARKER, out)

    def test_leaves_other_text_intact(self) -> None:
        text = "nothing sensitive here"
        self.assertEqual(redact_text(text, ["AbCdEf0123456789abcdef"]), text)

    def test_empty_text(self) -> None:
        self.assertEqual(redact_text("", ["x" * 20]), "")


class RedactPayloadTests(unittest.TestCase):
    def test_nested_structures(self) -> None:
        payload = {
            "messages": [
                {"text": {"content": "secret=AbCdEf0123456789abcdef"}},
                {"text": {"content": "safe"}},
            ],
            "count": 2,
        }
        out = redact_payload(payload, ["AbCdEf0123456789abcdef"])
        self.assertNotIn("AbCdEf0123456789abcdef", str(out))
        self.assertEqual(out["messages"][1]["text"]["content"], "safe")
        self.assertEqual(out["count"], 2)

    def test_preserves_non_string_types(self) -> None:
        out = redact_payload({"n": 1, "f": 1.5, "b": True, "none": None}, ["x" * 20])
        self.assertEqual(out, {"n": 1, "f": 1.5, "b": True, "none": None})


class RedactTextFileTests(unittest.TestCase):
    def test_rewrites_file_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.md"
            path.write_text("key AbCdEf0123456789abcdef here", encoding="utf-8")
            changed = redact_text_file(path, ["AbCdEf0123456789abcdef"])
            self.assertTrue(changed)
            self.assertNotIn("AbCdEf0123456789abcdef", path.read_text(encoding="utf-8"))

    def test_missing_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(redact_text_file(Path(tmp) / "nope.md", ["x" * 20]))


class RedactDatabaseTests(unittest.TestCase):
    def _make_db(self, path: Path) -> None:
        conn = sqlite3.connect(str(path))
        conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, raw_json TEXT)")
        conn.execute(
            "INSERT INTO messages (raw_json) VALUES (?)",
            ('{"text": {"content": "AbCdEf0123456789abcdef"}}',),
        )
        conn.execute("INSERT INTO messages (raw_json) VALUES ('plain message')")
        conn.commit()
        conn.close()

    def test_redacts_cells_and_leaves_no_bytes_behind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "archive.db"
            self._make_db(db)
            changed = redact_database(db, ["AbCdEf0123456789abcdef"])
            self.assertGreaterEqual(changed, 1)

            conn = sqlite3.connect(str(db))
            values = [row[0] for row in conn.execute("SELECT raw_json FROM messages")]
            conn.close()
            self.assertNotIn("AbCdEf0123456789abcdef", " ".join(values))
            self.assertIn("plain message", values)

            # The rewritten row must not survive as free-page bytes.
            self.assertNotIn(b"AbCdEf0123456789abcdef", db.read_bytes())

    def test_missing_database(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(redact_database(Path(tmp) / "nope.db", ["x" * 20]), 0)

    def test_no_secrets_is_a_noop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "archive.db"
            self._make_db(db)
            self.assertEqual(redact_database(db, []), 0)


class RedactWorkbookTests(unittest.TestCase):
    def test_redacts_cells(self) -> None:
        try:
            import openpyxl
        except ImportError:
            self.skipTest("openpyxl not available")
        with tempfile.TemporaryDirectory() as tmp:
            book = openpyxl.Workbook()
            sheet = book.active
            sheet["A1"] = "AbCdEf0123456789abcdef"
            sheet["A2"] = "keep me"
            path = Path(tmp) / "book.xlsx"
            book.save(path)

            changed = redact_workbook(path, ["AbCdEf0123456789abcdef"])
            self.assertGreaterEqual(changed, 1)

            loaded = openpyxl.load_workbook(path)
            self.assertNotIn("AbCdEf0123456789abcdef", loaded.active["A1"].value)
            self.assertEqual(loaded.active["A2"].value, "keep me")


if __name__ == "__main__":
    unittest.main()
