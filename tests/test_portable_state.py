"""Portable snapshots retain history while generating new local authentication."""

import hashlib
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from agent.team_store import Store
from agent.collector_schema import SCHEMA as COLLECTOR_SCHEMA
from scripts.portable_state import export_snapshot, initialize, restore_snapshot


class PortableStateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / "original"
        initialize(self.state)
        self.archive = self.root / "history.zip"

    def test_initialize_creates_four_working_accounts_without_external_credentials(self):
        admin = json.loads((self.state / "local-login.json").read_text(encoding="utf-8"))
        accounts = json.loads((self.state / "role-logins.json").read_text(encoding="utf-8"))["accounts"]
        store = Store(self.state / "data" / "team.db")
        for user in [admin, *accounts]:
            result = store.login(user["username"], user["password"])
            self.assertTrue(result["ok"])
            self.assertEqual(result["user"]["role"], user["role"])
        self.assertEqual(json.loads((self.state / "config" / "credentials.local.json").read_text()), {})
        with self.assertRaises(ValueError):
            initialize(self.state)
        self.assertTrue(store.login(admin["username"], admin["password"])["ok"])

    def test_export_restore_preserves_wal_history_paths_and_audit_ids(self):
        media = self.state / "media" / "sample.txt"
        media.write_text("attachment payload")
        source = sqlite3.connect(self.state / "data" / "archive.db")
        self.addCleanup(source.close)
        source.execute("PRAGMA journal_mode=WAL")
        source.execute("PRAGMA wal_autocheckpoint=0")
        raw = json.dumps({"text": {"content": "Original business evidence"}})
        source.execute("INSERT INTO messages VALUES('msg1',3,0,'sender','room','text',?,0)", (raw,))
        source.execute("INSERT INTO media_files VALUES('msg1',3,'file','file','sdk-id','sample.txt',?,18,NULL)",
                       (r"D:\old\app\media\sample.txt",))
        source.execute("CREATE TABLE conversation_messages(id INTEGER PRIMARY KEY,media_json TEXT)")
        source.execute("INSERT INTO conversation_messages VALUES(1,?)", (json.dumps({
            "attachments": [{"file_path": "/app/media/sample.txt", "path": "mixed.item.0"}],
        }),))
        source.execute("CREATE TABLE users(id INTEGER PRIMARY KEY,password_hash TEXT,salt TEXT)")
        source.execute("INSERT INTO users VALUES(1,'old-password-hash','old-salt')")
        source.execute("CREATE TABLE sessions(token TEXT)")
        source.execute("INSERT INTO sessions VALUES('old-bearer-token')")
        source.commit()
        previous_admin = json.loads((self.state / "local-login.json").read_text(encoding="utf-8"))
        store = Store(self.state / "data" / "team.db")
        before = store.login(previous_admin["username"], previous_admin["password"])
        (self.state / "config" / "credentials.local.json").write_text('{"secret":"private-value"}')
        (self.state / "config" / "key.pem").write_text("private key fixture")
        (self.state / "reports" / "collector-status.json").write_text('{"code":301042}')
        export_snapshot(self.state, self.archive)
        with zipfile.ZipFile(self.archive) as archive:
            self.assertNotIn("config/key.pem", archive.namelist())
            self.assertNotIn("local-login.json", archive.namelist())
            self.assertNotIn("reports/collector-status.json", archive.namelist())
            self.assertEqual(json.loads(archive.read("config/credentials.local.json")), {})
            database = archive.read("data/archive.db")
            self.assertNotIn(b"old-password-hash", database)
            self.assertNotIn(b"old-bearer-token", database)
        self.assertEqual(source.execute("SELECT token FROM sessions").fetchone()[0], "old-bearer-token")
        self.assertTrue(store.login(previous_admin["username"], previous_admin["password"])["ok"])
        destination = self.root / "restored"
        restore_snapshot(self.archive, destination)
        with closing(sqlite3.connect(destination / "data" / "archive.db")) as restored:
            self.assertEqual(restored.execute("SELECT raw_json FROM messages").fetchone()[0], raw)
            self.assertEqual(restored.execute("SELECT file_path FROM media_files").fetchone()[0], "/state/media/sample.txt")
            evidence = json.loads(restored.execute("SELECT media_json FROM conversation_messages").fetchone()[0])
            self.assertEqual(evidence["attachments"][0]["file_path"], "/state/media/sample.txt")
            self.assertEqual(evidence["attachments"][0]["path"], "mixed.item.0")
            self.assertEqual(restored.execute("SELECT count(*) FROM sessions").fetchone()[0], 0)
        new_admin = json.loads((destination / "local-login.json").read_text(encoding="utf-8"))
        restored_store = Store(destination / "data" / "team.db")
        after = restored_store.login(new_admin["username"], new_admin["password"])
        self.assertTrue(after["ok"])
        self.assertEqual(before["user"]["id"], after["user"]["id"])
        self.assertFalse(restored_store.login(previous_admin["username"], previous_admin["password"])["ok"])
        self.assertEqual((destination / "media" / "sample.txt").read_text(), "attachment payload")

    def test_blank_archive_accepts_live_collector_records(self):
        with closing(sqlite3.connect(self.state / "data" / "archive.db")) as conn:
            conn.executescript(COLLECTOR_SCHEMA)
            conn.execute("INSERT INTO nested_messages VALUES('msg1',1,'chat.items[0]',1,0,'text','sender','hello','{}')")
            conn.execute("INSERT INTO media_files VALUES('msg1',1,'file','file','sdk','document.txt','/state/media/document.txt',20,NULL)")
            conn.execute("INSERT INTO media_retry VALUES('msg1','file','sdk',1,123)")
            conn.execute("INSERT INTO sync_state VALUES('last_seq','1')")
            conn.commit()
            self.assertEqual(conn.execute("SELECT file_name FROM media_files").fetchone()[0], "document.txt")

    def corrupt_archive(self, mode):
        export_snapshot(self.state, self.archive)
        bad = self.root / "bad.zip"
        with zipfile.ZipFile(self.archive) as source, zipfile.ZipFile(bad, "w") as target:
            manifest = json.loads(source.read("manifest.json"))
            for name in source.namelist():
                if name == "manifest.json":
                    continue
                content = source.read(name)
                if name == "config/participants.json" and mode == "checksum":
                    content = content.replace(b"employees", b"employeEs")
                target.writestr(name, content)
            if mode in {"traversal", "symlink"}:
                name = "../escaped.txt" if mode == "traversal" else "media/link"
                content = b"outside"
                info = zipfile.ZipInfo(name)
                if mode == "symlink":
                    info.create_system = 3
                    info.external_attr = (stat.S_IFLNK | 0o777) << 16
                target.writestr(info, content)
                manifest["files"].append({"path": name, "size": len(content), "sha256": hashlib.sha256(content).hexdigest()})
            target.writestr("manifest.json", json.dumps(manifest))
        return bad

    def test_restore_checksum_failure_is_atomic(self):
        destination = self.root / "restored"
        with self.assertRaises(ValueError):
            restore_snapshot(self.corrupt_archive("checksum"), destination)
        self.assertFalse(destination.exists())
        self.assertFalse(destination.with_name(destination.name + ".setup.lock").exists())

    def test_restore_rejects_path_traversal(self):
        with self.assertRaises(ValueError):
            restore_snapshot(self.corrupt_archive("traversal"), self.root / "restored")
        self.assertFalse((self.root / "escaped.txt").exists())

    def test_restore_rejects_symlinks(self):
        with self.assertRaises(ValueError):
            restore_snapshot(self.corrupt_archive("symlink"), self.root / "restored")

    def test_restore_preserves_existing_destination(self):
        export_snapshot(self.state, self.archive)
        original_login = (self.state / "local-login.json").read_bytes()
        with self.assertRaises(ValueError):
            restore_snapshot(self.archive, self.state)
        self.assertEqual((self.state / "local-login.json").read_bytes(), original_login)
        with self.assertRaises(FileExistsError):
            export_snapshot(self.state, self.archive)

    def test_export_preserves_unreadable_historical_zip_with_warning(self):
        original = b"PK\x03\x04incomplete original download"
        (self.state / "media" / "incomplete.zip").write_bytes(original)
        export_snapshot(self.state, self.archive)
        with zipfile.ZipFile(self.archive) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest["warnings"], [{
                "path": "media/incomplete.zip", "issue": "zip_directory_unreadable", "preserved": True,
            }])
            self.assertEqual(archive.read("media/incomplete.zip"), original)

    def test_recovery_database_keeps_history_without_old_login_secrets(self):
        recovery = self.state / "recovery" / "before-correction.db"
        with closing(sqlite3.connect(recovery)) as conn:
            conn.executescript("""
                CREATE TABLE users(id INTEGER PRIMARY KEY,password_hash TEXT,salt TEXT);
                CREATE TABLE sessions(token TEXT);
                CREATE TABLE audit(id INTEGER PRIMARY KEY,description TEXT);
                INSERT INTO users VALUES(42,'previous-private-hash','previous-salt');
                INSERT INTO sessions VALUES('previous-private-session');
                INSERT INTO audit VALUES(1,'Original correction evidence');
            """)
        export_snapshot(self.state, self.archive)
        destination = self.root / "restored"
        restore_snapshot(self.archive, destination)
        restored = destination / "recovery" / recovery.name
        self.assertNotIn(b"previous-private", restored.read_bytes())
        with closing(sqlite3.connect(restored)) as conn:
            self.assertEqual(conn.execute("SELECT id FROM users").fetchone()[0], 42)
            self.assertEqual(conn.execute("SELECT description FROM audit").fetchone()[0], "Original correction evidence")
            self.assertEqual(conn.execute("SELECT count(*) FROM sessions").fetchone()[0], 0)
        self.assertIn(b"previous-private-session", recovery.read_bytes())

    def test_rebases_nested_media_and_file_audits_without_changing_logical_paths(self):
        payload = {"media": [
            {"path": "/home/ubuntu/wecom-agent/media/missing.pdf"},
            {"path": r"D:\old\media\sample.txt"},
            {"path": "mixed.item.0"},
        ], "naming": {"files": [{"source": "/app/media/nested/photo.jpg"}]},
            "source": "Supplier discussed /media/sample.txt", "path": "relative/media/file.txt"}
        original_raw = json.dumps(payload)
        with closing(sqlite3.connect(self.state / "data" / "archive.db")) as conn:
            conn.execute("CREATE TABLE sop_tasks(id INTEGER PRIMARY KEY,payload_json TEXT,raw_json TEXT)")
            conn.execute("INSERT INTO sop_tasks VALUES(1,?,?)", (original_raw, original_raw))
            conn.commit()
        audit = json.dumps({"files": [{"file_path": "/app/media/sample.txt"}]})
        with closing(sqlite3.connect(self.state / "data" / "team.db")) as conn:
            conn.execute("CREATE TABLE historical_audit(id INTEGER PRIMARY KEY,file_audit TEXT)")
            conn.execute("INSERT INTO historical_audit VALUES(1,?)", (audit,))
            conn.commit()
            with closing(sqlite3.connect(self.state / "recovery" / "before-correction.db")) as recovery:
                conn.backup(recovery)
        export_snapshot(self.state, self.archive)
        destination = self.root / "restored"
        restore_snapshot(self.archive, destination)
        with closing(sqlite3.connect(destination / "data" / "archive.db")) as conn:
            encoded, raw = conn.execute("SELECT payload_json,raw_json FROM sop_tasks").fetchone()
        restored_payload = json.loads(encoded)
        self.assertEqual(restored_payload["media"][0]["path"], "/state/media/missing.pdf")
        self.assertEqual(restored_payload["media"][1]["path"], "/state/media/sample.txt")
        self.assertEqual(restored_payload["media"][2]["path"], "mixed.item.0")
        self.assertEqual(restored_payload["naming"]["files"][0]["source"], "/state/media/nested/photo.jpg")
        self.assertEqual(restored_payload["source"], payload["source"])
        self.assertEqual(restored_payload["path"], payload["path"])
        self.assertEqual(raw, original_raw)
        for name in ("data/team.db", "recovery/before-correction.db"):
            with closing(sqlite3.connect(destination / name)) as conn:
                restored_audit = json.loads(conn.execute("SELECT file_audit FROM historical_audit").fetchone()[0])
            self.assertEqual(restored_audit["files"][0]["file_path"], "/state/media/sample.txt")

    def multipart(self):
        export_snapshot(self.state, self.archive)
        content = self.archive.read_bytes()
        manifest = {
            "format": "wecom-local-state-parts", "version": 1,
            "archive": {"name": self.archive.name, "size": len(content), "sha256": hashlib.sha256(content).hexdigest()},
            "parts": [],
        }
        size = max(len(content) // 3, 1)
        for index, offset in enumerate(range(0, len(content), size), 1):
            part = content[offset:offset + size]
            name = f"{self.archive.name}.part{index:03d}"
            (self.root / name).write_bytes(part)
            manifest["parts"].append({"name": name, "size": len(part), "sha256": hashlib.sha256(part).hexdigest()})
        path = self.root / "history.parts.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        return path, manifest

    def test_multipart_roundtrip_uses_temporary_storage(self):
        (self.state / "media" / "example.txt").write_bytes(b"portable attachment")
        manifest_path, manifest = self.multipart()
        before = {path.name for path in self.root.iterdir()}
        destination = self.root / "restored"
        with patch("scripts.portable_state.tempfile.TemporaryDirectory", wraps=tempfile.TemporaryDirectory) as temporary:
            result = restore_snapshot(manifest_path, destination)
        temporary.assert_called_once_with(prefix=".portable-archive-")
        self.assertTrue(result["restored"])
        self.assertEqual((destination / "media" / "example.txt").read_bytes(), b"portable attachment")
        self.assertEqual({path.name for path in self.root.iterdir()}, before | {"restored"})
        account = json.loads((destination / "local-login.json").read_text(encoding="utf-8"))
        self.assertTrue(Store(destination / "data" / "team.db").login(account["username"], account["password"])["ok"])
        self.assertEqual(self.archive.stat().st_size, manifest["archive"]["size"])

    def test_multipart_tampered_part_preserves_destination(self):
        manifest_path, manifest = self.multipart()
        part = self.root / manifest["parts"][0]["name"]
        data = part.read_bytes()
        part.write_bytes(bytes([data[0] ^ 1]) + data[1:])
        destination = self.root / "restored"
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            restore_snapshot(manifest_path, destination)
        self.assertFalse(destination.exists())

    def test_multipart_missing_part_fails_before_assembly(self):
        manifest_path, manifest = self.multipart()
        (self.root / manifest["parts"][-1]["name"]).unlink()
        with patch("scripts.portable_state.tempfile.TemporaryDirectory") as temporary:
            with self.assertRaisesRegex(ValueError, "missing"):
                restore_snapshot(manifest_path, self.root / "restored")
        temporary.assert_not_called()

    def test_multipart_rejects_unsafe_duplicate_and_symbolic_paths(self):
        manifest_path, manifest = self.multipart()
        original = json.dumps(manifest)
        for name in ("../escape.part", "/absolute.part", "folder/file.part", r"folder\file.part", "C:drive.part", "CON"):
            with self.subTest(name=name):
                changed = json.loads(original)
                changed["parts"][0]["name"] = name
                manifest_path.write_text(json.dumps(changed), encoding="utf-8")
                with self.assertRaises(ValueError):
                    restore_snapshot(manifest_path, self.root / "restored")
        changed = json.loads(original)
        changed["parts"].append(changed["parts"][0])
        manifest_path.write_text(json.dumps(changed), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            restore_snapshot(manifest_path, self.root / "restored")
        manifest_path.write_text(original, encoding="utf-8")
        original_is_symlink = Path.is_symlink
        first_name = manifest["parts"][0]["name"]
        with patch.object(Path, "is_symlink", lambda path: path.name == first_name or original_is_symlink(path)):
            with self.assertRaisesRegex(ValueError, "symbolic link"):
                restore_snapshot(manifest_path, self.root / "restored")

    def test_multipart_validates_total_size_and_whole_checksum(self):
        manifest_path, manifest = self.multipart()
        manifest["archive"]["size"] += 1
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "add up"):
            restore_snapshot(manifest_path, self.root / "restored")
        manifest["archive"]["size"] -= 1
        manifest["archive"]["sha256"] = "0" * 64
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "archive SHA256"):
            restore_snapshot(manifest_path, self.root / "restored")
        self.assertFalse((self.root / "restored").exists())

    def test_multipart_occupied_destination_rejected_before_reading_parts(self):
        manifest_path, manifest = self.multipart()
        (self.root / manifest["parts"][0]["name"]).unlink()
        original = (self.state / "local-login.json").read_bytes()
        with patch("scripts.portable_state.tempfile.TemporaryDirectory") as temporary:
            with self.assertRaisesRegex(ValueError, "Destination must be absent or empty"):
                restore_snapshot(manifest_path, self.state)
        temporary.assert_not_called()
        self.assertEqual((self.state / "local-login.json").read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
