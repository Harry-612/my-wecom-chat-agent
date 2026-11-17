from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent.orchestrate import (
    build_supplier_drafts,
    confirm_draft,
    connect_drafts,
    draft_id_for,
    list_drafts,
    upsert_draft,
)


def _sample_run() -> dict:
    return {
        "batches": [
            {
                "batch_id": "VDBW20260922",
                "supplier_code": "VDBW",
                "supplier_name": "示例供应商f237",
                "roomid": "wrsamplefb0d4d76c4",
                "questions": [
                    {"question": "请提供 SKU 的最新库存数量、库存日期。"},
                    {"question": "请核对产品尺寸与包装尺寸。"},
                ],
            },
            {
                "batch_id": "PMZV20000120",
                "supplier_code": "PMZV",
                "supplier_name": "供应商B",
                "roomid": "",
                "questions": [{"question": "请确认收款账号。"}],
            },
            {
                "batch_id": "UNASSIGNED-X",
                "supplier_code": "",
                "supplier_name": "",
                "roomid": "wr21",
                "questions": [{"question": "应被跳过。"}],
                "unassigned": True,
            },
        ]
    }


class BuildDraftsTests(unittest.TestCase):
    def test_builds_drafts_from_questions(self) -> None:
        drafts = build_supplier_drafts(_sample_run())
        self.assertEqual(len(drafts), 2)
        szsy = next(d for d in drafts if d["batch_id"] == "VDBW20260922")
        self.assertFalse(szsy["missing_roomid"])
        self.assertIn("1.", szsy["content"])
        self.assertIn("2.", szsy["content"])

    def test_missing_roomid_is_flagged(self) -> None:
        drafts = build_supplier_drafts(_sample_run())
        gdqm = next(d for d in drafts if d["batch_id"] == "PMZV20000120")
        self.assertTrue(gdqm["missing_roomid"])
        self.assertEqual(gdqm["roomid"], "")

    def test_draft_id_is_stable(self) -> None:
        a = draft_id_for("B1", "S1", "你好")
        b = draft_id_for("B1", "S1", "你好")
        self.assertEqual(a, b)


class DraftPersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "d.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_upsert_and_list(self) -> None:
        conn = connect_drafts(self.db)
        drafts = build_supplier_drafts(_sample_run())
        for d in drafts:
            upsert_draft(conn, d)
        self.assertEqual(len(list_drafts(conn, "all")), 2)
        conn.close()

    def test_confirm_draft(self) -> None:
        conn = connect_drafts(self.db)
        drafts = build_supplier_drafts(_sample_run())
        upsert_draft(conn, drafts[0])
        confirmed = confirm_draft(conn, drafts[0]["draft_id"])
        self.assertEqual(confirmed["status"], "confirmed")
        self.assertTrue(confirmed["confirmed_at"])
        conn.close()

    def test_upsert_preserves_status(self) -> None:
        conn = connect_drafts(self.db)
        drafts = build_supplier_drafts(_sample_run())
        upsert_draft(conn, drafts[0])
        confirm_draft(conn, drafts[0]["draft_id"])
        upsert_draft(conn, drafts[0])  # re-run keeps confirmed
        items = list_drafts(conn, "all")
        self.assertEqual(items[0]["status"], "confirmed")
        conn.close()

    def test_confirm_missing_returns_none(self) -> None:
        conn = connect_drafts(self.db)
        self.assertIsNone(confirm_draft(conn, "D-nope"))
        conn.close()


if __name__ == "__main__":
    unittest.main()
