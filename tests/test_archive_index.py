"""Index only messages received since the curated snapshot was connected."""
from contextlib import closing
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent.live_archive import index_new_archive
from agent.team_store import Store


class ArchiveIndexTests(unittest.TestCase):
    def test_existing_registry_survives_startup_and_new_developer_batch_is_indexed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            participants = root / "participants.json"
            participants.write_text(json.dumps({"developers": [{"id": "dev1"}]}), encoding="utf-8")
            settings = SimpleNamespace(db_path=root / "archive.db", participants_path=participants)
            store = Store(root / "team.db")
            with closing(sqlite3.connect(settings.db_path)) as db, db:
                db.executescript("""
                    CREATE TABLE sync_state (key TEXT PRIMARY KEY, value TEXT);
                    INSERT INTO sync_state VALUES ('live_start_seq','8'),('last_seq','10');
                    CREATE TABLE messages(msgid TEXT,seq INTEGER,msgtime INTEGER,from_user TEXT,
                                          roomid TEXT,msgtype TEXT,raw_json TEXT);
                """)
                for seq, sender in ((8, "dev1"), (9, "dev1"), (10, "outsider")):
                    body = {"text":{"content":f"供应商：LAMP 批次编号：LAMP202611{seq:02}"}}
                    db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?)",
                               (str(seq),seq,seq,sender,"room","text",json.dumps(body)))
            with patch("agent.live_archive.refresh_stock_gate") as refresh:
                index_new_archive(settings, store)
                registered = {r["batch_id"] for r in store.list_batch_registry()}
                self.assertEqual(registered, {"LAMP20261109"})
                self.assertEqual(refresh.call_count, 1)
                index_new_archive(settings, store)
                self.assertEqual(refresh.call_count, 1)
                with closing(sqlite3.connect(settings.db_path)) as db, db:
                    db.execute("INSERT INTO sync_state VALUES('media_revision','1')")
                index_new_archive(settings, store)
                self.assertEqual(refresh.call_count, 2)
