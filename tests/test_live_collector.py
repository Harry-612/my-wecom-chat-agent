"""Exercise archive polling with synthetic envelopes, temporary media and no network."""
import base64
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

try:
    import server_archive_sync as receiver
except ModuleNotFoundError as exc:
    if exc.name not in {"Crypto", "pyweworkfinance"}:
        raise
    receiver = None


@unittest.skipIf(receiver is None, "requires the collector image's SDK and crypto packages")
class CollectorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.private = receiver.RSA.generate(1024)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        cfg = root / "config" / "credentials.json"
        cfg.parent.mkdir()
        cfg.write_text(json.dumps({"wecom_archive": {
            "corpid": "synthetic", "secret": "synthetic", "private_key_path": "key.pem",
        }}), encoding="utf-8")
        (cfg.parent / "key.pem").write_bytes(self.private.export_key())
        self.media = root / "media"
        paths = patch.multiple(receiver, CFG_PATH=cfg, DB_PATH=root / "data" / "archive.db",
                               MEDIA_DIR=self.media)
        paths.start()
        self.addCleanup(paths.stop)
        self.sdk = Mock()
        factory = patch.object(receiver, "WeWorkFinance", return_value=self.sdk)
        factory.start()
        self.addCleanup(factory.stop)
        self.conn = receiver.db()
        self.addCleanup(self.conn.close)
        self.sdk.decrypt_data.side_effect = lambda key, data: json.loads(data)
        self.envelopes = []
        self.sdk.get_chat_data.side_effect = lambda seq, **kw: SimpleNamespace(
            chatdata=[item for item in self.envelopes if item.seq > seq])

    def message(self, seq):
        message = {"msgid": f"msg-{seq}", "msgtype": "file",
                   "file": {"filename": "example.txt", "sdkfileid": f"fixture-{seq}"}}
        key = receiver.PKCS1_v1_5.new(self.private.public_key()).encrypt(b"fixture")
        self.envelopes.append(SimpleNamespace(
            seq=seq, msgid=message["msgid"], encrypt_chat_msg=json.dumps(message),
            encrypt_random_key=base64.b64encode(key).decode("ascii")))

    def count_rows(self, table):
        return self.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def test_private_relay_used_for_both_messages_and_attachments(self):
        cfg = json.loads(receiver.CFG_PATH.read_text(encoding="utf-8"))
        proxy = "http://host.docker.internal:18842"
        cfg["wecom_archive"].update(egress_proxy=proxy, egress_auth="collector:test-token")
        receiver.CFG_PATH.write_text(json.dumps(cfg), encoding="utf-8")
        self.message(7)
        self.sdk.get_media_data.return_value = SimpleNamespace(data=b"ok", outindexbuf="", is_finish=True)
        result = receiver.collect_once()
        self.assertEqual((result["inserted"], result["media_downloaded"]), (1, 1))
        for call in (self.sdk.get_chat_data, self.sdk.get_media_data):
            self.assertEqual(call.call_args.kwargs["proxy"], proxy)
            self.assertEqual(call.call_args.kwargs["passwd"], "collector:test-token")
        cfg["wecom_archive"]["egress_proxy"] = "http://other-host:18842"
        receiver.CFG_PATH.write_text(json.dumps(cfg), encoding="utf-8")
        with self.assertRaises(ValueError):
            receiver.collect_once()

    def test_interrupted_attachment_then_scheduled_retry(self):
        self.message(11)
        first = SimpleNamespace(data=b"part1", outindexbuf="next", is_finish=False)
        last = SimpleNamespace(data=b"part2", outindexbuf="", is_finish=True)
        self.sdk.get_media_data.side_effect = [first, TimeoutError(), first, last]
        with patch.object(receiver.time, "time", return_value=1000):
            report = receiver.collect_once()
            self.assertEqual((report["inserted"], report["last_seq"], report["media_downloaded"]), (1, 11, 0))
            self.assertEqual(report["pending_media"], 1)
            raw_path, error = self.conn.execute("SELECT file_path,error FROM media_files").fetchone()
            path = Path(raw_path)
            self.assertEqual(error, "TimeoutError")
            self.assertFalse(path.exists())
            self.assertEqual(list(self.media.iterdir()), [])
            self.assertEqual(self.count_rows("media_retry"), 1)
            # An explicit replay must respect the existing retry/backoff.
            receiver.collect_once(0)
            self.assertEqual(self.sdk.get_media_data.call_count, 2)
        with patch.object(receiver.time, "time", return_value=1061):
            report = receiver.collect_once()
        self.assertEqual((report["fetched"], report["media_downloaded"], report["last_seq"]), (0, 1, 11))
        self.assertEqual(report["pending_media"], 0)
        self.assertEqual(path.read_bytes(), b"part1part2")
        self.assertEqual(self.count_rows("media_retry"), 0)
        self.assertEqual(self.conn.execute("SELECT byte_size,error FROM media_files").fetchone(), (10, None))
        self.assertEqual(self.sdk.get_chat_data.call_args.kwargs["seq"], 11)

    def test_replay_reuses_completed_files_and_preserves_live_cursor(self):
        self.message(20)
        self.message(30)
        self.sdk.get_media_data.return_value = SimpleNamespace(data=b"ok", outindexbuf="", is_finish=True)
        first = receiver.collect_once()
        self.assertEqual((first["inserted"], first["last_seq"], first["media_downloaded"]), (2, 30, 2))
        # A partial historical replay only sees the first of the two messages.
        self.envelopes.pop()
        self.sdk.get_media_data.side_effect = AssertionError("replayed attachment fetched a second time")
        replay = receiver.collect_once(0)
        self.assertEqual((replay["inserted"], replay["fetched"], replay["last_seq"]), (0, 1, 30))
        for table in ("messages", "nested_messages", "media_files"):
            self.assertEqual(self.count_rows(table), 2)
        self.assertEqual(self.count_rows("media_retry"), 0)
        self.assertEqual(self.sdk.get_media_data.call_count, 2)
        self.assertTrue(all(path.read_bytes() == b"ok" for path in self.media.iterdir()))
        self.assertEqual(receiver.collect_once()["start_seq"], 30)
        self.assertEqual(self.sdk._destroy.call_count, 3)

    def test_structured_and_encoded_forwarded_content(self):
        item = {"type": "ChatRecordFile", "content": {"filename": "part.pdf", "sdkfileid": "fixture"}}
        nested = {"msgtype": "chatrecord", "chatrecord": {"item": [item]}}
        for content in (nested, json.dumps(nested)):
            raw = {"msgtype": "mixed", "mixed": {"item": [{"type": "chatrecord", "content": content}]}}
            files = receiver.find_media(raw)
            self.assertEqual([(f["sdk_file_id"], f["file_name"]) for f in files], [("fixture", "part.pdf")])
            rows = []
            receiver.walk_nested(raw, "$", 0, "synthetic", 1, rows)
            self.assertEqual(sum(r["msgtype"] == "ChatRecordFile" for r in rows), 1)

    def test_decrypt_failure_preserves_previous_cursor_and_releases_sdk(self):
        self.message(9)
        self.message(10)
        self.sdk.get_media_data.return_value = SimpleNamespace(data=b"ok", outindexbuf="", is_finish=True)
        self.sdk.decrypt_data.side_effect = [json.loads(self.envelopes[0].encrypt_chat_msg), ValueError("fixture")]
        with self.assertRaises(ValueError) as caught:
            receiver.collect_once()
        self.assertEqual(caught.exception.collector_stage, "decrypt")
        self.assertEqual(receiver.state(self.conn, "last_seq"), "9")
        self.assertEqual(self.count_rows("messages"), 1)
        self.sdk._destroy.assert_called_once()
        self.sdk.decrypt_data.side_effect = lambda key, data: json.loads(data)
        self.assertEqual(receiver.collect_once()["last_seq"], 10)
        self.assertEqual(self.count_rows("messages"), 2)


if __name__ == "__main__":
    unittest.main()
