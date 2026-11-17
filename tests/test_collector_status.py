import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent.live_archive import collector_status
from scripts import collect_live


class CollectorStatusTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.path = root / "collector-status.json"
        self.pulse = root / "pulse"
        self.settings = SimpleNamespace(reports_dir=root)
        locations = patch.multiple(collect_live, STATUS=self.path, PULSE=self.pulse)
        locations.start()
        self.addCleanup(locations.stop)

    def poll(self, now, outcome, *, continuous=True):
        def receive(activity):
            activity()
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        with patch.object(collect_live, "receive", receive), patch("time.time", return_value=now):
            with redirect_stdout(io.StringIO()):
                receipt = collect_live.poll(continuous=continuous)
            return receipt, collector_status(self.settings)

    def test_partial_then_error_then_recovery(self):
        report = dict(start_seq=6, last_seq=7, fetched=1, inserted=1, media_downloaded=0, pending_media=2)
        receipt, status = self.poll(100000, report)
        self.assertEqual(status["state"], "partial")
        self.assertEqual(status["pending_media"], 2)
        self.assertEqual(status["last_success_at"], 100000)
        self.assertEqual(status["next_retry_at"], 100060)
        self.assertTrue(self.pulse.is_file())

        failure = RuntimeError("private data must not be copied to receipt")
        failure.err_code = 10001
        failure.collector_stage = "pull"
        receipt, status = self.poll(100060, failure)
        self.assertEqual((status["state"], status["code"]), ("error", 10001))
        self.assertIn("网络", status["message"])
        self.assertNotIn("可信 IP", status["message"])
        self.assertEqual(status["last_success_at"], 100000)
        self.assertEqual(status["next_retry_at"], 100240)
        self.assertNotIn("private data", self.path.read_text(encoding="utf-8"))

        report.update(pending_media=0)
        receipt, status = self.poll(100240, report, continuous=False)
        self.assertEqual(status["state"], "connected")
        self.assertEqual(status["last_success_at"], 100240)
        self.assertIsNone(status["next_retry_at"])

    def test_wecom_reported_address_without_raw_error(self):
        failure = RuntimeError("private archive error")
        failure.err_code = 301042
        failure.err_msg = "ip not match, from ip: 192.0.2.7, trace: private-material"
        receipt, status = self.poll(100000, failure)
        self.assertEqual(receipt["reported_egress_ip"], "192.0.2.7")
        self.assertIn("192.0.2.7", status["message"])
        self.assertNotIn("private-material", self.path.read_text(encoding="utf-8"))

    def test_stage_and_sdk_diagnostics(self):
        for failure, stage, code, expected in [
            (ValueError(), "decrypt", None, "解密"),
            (OSError(), "private_key", None, "私钥"),
            (ImportError(), None, None, "SDK"),
            (sqlite3.OperationalError(), None, None, "归档"),
            (RuntimeError(), "pull", 10009, "可信 IP"),
        ]:
            with self.subTest(stage=stage, code=code):
                if stage:
                    failure.collector_stage = stage
                failure.err_code = code
                receipt, status = self.poll(100000, failure)
                self.assertIn(expected, status["message"])
                self.assertEqual(status["code"], code)

    def test_older_stale_and_malformed_receipts(self):
        self.assertEqual(collector_status(self.settings)["state"], "unconfigured")
        self.path.write_text("{", encoding="utf-8")
        self.assertEqual(collector_status(self.settings)["state"], "error")
        self.path.write_text(json.dumps({"state":"connected", "checked_at":100000}), encoding="utf-8")
        with patch("time.time", return_value=100620):
            status = collector_status(self.settings)
        self.assertEqual(status["state"], "stale")
        self.assertEqual(status["last_success_at"], 100000)
        self.assertIsNone(status["next_retry_at"])
