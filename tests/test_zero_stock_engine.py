import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent.config import Settings
from agent.sop_engine import build_sop_run
from agent.team_store import Store


class ZeroStockEngineTests(unittest.TestCase):
    def test_mixed_skus_hold_whole_batch_and_preserve_operator_decision(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            db = root / "data" / "archive.db"
            store = Store(root / "data" / "team.db")
            settings = Settings(root/"config/credentials.json",root/"config/participants.json",db,
                                root/"rules.yaml",root/"media",root/"reports",root/"lib")
            settings.reports_dir.mkdir()
            settings.credentials_path.parent.mkdir()
            settings.credentials_path.write_text("{}", encoding="utf-8")
            settings.participants_path.write_text("{}", encoding="utf-8")
            raw = {"batch_id":"B123","batch_no":"B123","supplier_code":"EXM","skus":["PROD01","PROD02"]}
            msg = {"sender":{"role":"supplier"},"media":[{"file_path":"inventory.xlsx"}],"text":"","time":""}
            stock = [{"sku":"PROD01","stock":0},{"sku":"PROD02","stock":90}]
            classification={"conversations":[]}
            with patch.dict(os.environ,{"AGENT_NO_AI_EVIDENCE":"1"}), \
                 patch("agent.sop_engine.build_batches", return_value=[raw]), \
                 patch("agent.sop_engine._batch_messages", return_value=[msg]), \
                 patch("agent.sop_engine.parse_excel_file", return_value={"rows":stock}), \
                 patch("agent.sop_engine.inspect_media", side_effect=AssertionError("paused batch reached file review")), \
                 patch("agent.sop_engine.build_manifest", side_effect=AssertionError("paused batch reached archive")):
                run = build_sop_run(settings, classification)
                self.assertEqual(run["batches"], [])
                self.assertEqual(run["ota_rows"], [])
                self.assertEqual(run["netdisk"]["manifest"], [])
                self.assertEqual(run["zero_stock_reviews"][0]["skus"], ["PROD01"])
                store.set_zero_stock_decision("b123", "no_plan", "operator", expected_skus=["PROD01"])
                stock[0]["stock"] = 70
                again = build_sop_run(settings, classification)
                self.assertEqual(again["batches"], [])
                self.assertEqual(again["zero_stock_reviews"][0]["decision"], "no_plan")
                self.assertEqual(store.replace_kdocs_rows("B123",[{"sku":"PROD02","fields":{"stock":90}}]), 0)

    def test_new_zero_sku_reopens_only_previous_has_plan(self):
        with tempfile.TemporaryDirectory() as temp:
            store=Store(Path(temp)/"team.db")
            store.register_zero_stock(" b123 ",["x"])
            store.set_zero_stock_decision("B123","has_plan","operator",expected_skus=["X"])
            self.assertFalse(store.zero_stock_blocked("b123"))
            store.register_zero_stock("B123",["X","Y"])
            self.assertTrue(store.zero_stock_blocked("b123"))
            item=store.zero_stock_batch("b123")
            self.assertEqual(item["skus"],["X","Y"])
            self.assertEqual(item["history"][0]["skus"],["X"])
            with self.assertRaises(ValueError):
                store.set_zero_stock_decision("B123","has_plan","operator",expected_skus=["X"])
