from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent.requests import (
    answer_request,
    build_request,
    connect_requests,
    list_requests,
    upsert_request,
)


class RequestsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "test.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_build_and_list(self) -> None:
        conn = connect_requests(self.db)
        req = build_request(batch_id="B1", supplier_code="S1", sku="SKU1", step=11, kind="permission", title="网盘权限", detail="Permission denied")
        upsert_request(conn, req)
        open_reqs = list_requests(conn, "open")
        self.assertEqual(len(open_reqs), 1)
        self.assertEqual(open_reqs[0]["kind"], "permission")
        self.assertEqual(open_reqs[0]["status"], "open")
        conn.close()

    def test_answer_roundtrip(self) -> None:
        conn = connect_requests(self.db)
        req = build_request(batch_id="B1", supplier_code="S1", sku="", step=2, kind="value", title="SKU 清单", detail="缺具体 SKU")
        upsert_request(conn, req)
        updated = answer_request(conn, req["request_id"], "6447NN, 2004FF", "memberdcc74")
        self.assertIsNotNone(updated)
        self.assertEqual(updated["status"], "answered")
        self.assertEqual(updated["answer"], "6447NN, 2004FF")
        self.assertEqual(updated["answered_by"], "memberdcc74")
        conn.close()

    def test_upsert_preserves_answer(self) -> None:
        """A re-run must not wipe the operator's answer."""
        conn = connect_requests(self.db)
        req = build_request(batch_id="B1", supplier_code="S1", sku="", step=2, kind="value", title="SKU 清单", detail="缺具体 SKU")
        upsert_request(conn, req)
        answer_request(conn, req["request_id"], "已答复", "memberdcc74")
        # Second run regenerates the same request with status=open.
        upsert_request(conn, build_request(batch_id="B1", supplier_code="S1", sku="", step=2, kind="value", title="SKU 清单", detail="缺具体 SKU"))
        items = list_requests(conn, "all")
        self.assertEqual(items[0]["status"], "answered")
        self.assertEqual(items[0]["answer"], "已答复")
        conn.close()

    def test_answer_missing_returns_none(self) -> None:
        conn = connect_requests(self.db)
        self.assertIsNone(answer_request(conn, "R-does-not-exist", "x"))
        conn.close()

    def test_request_id_is_stable(self) -> None:
        a = build_request(batch_id="B1", supplier_code="S1", sku="", step=2, kind="value", title="SKU 清单", detail="x")
        b = build_request(batch_id="B1", supplier_code="S1", sku="", step=2, kind="value", title="SKU 清单", detail="x")
        self.assertEqual(a["request_id"], b["request_id"])


if __name__ == "__main__":
    unittest.main()
