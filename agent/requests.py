"""Interactive requests from the agent to the operator.

When the agent cannot proceed on its own -- it needs a permission, a
credential, a confirmation, or a concrete value that only a human has -- it
raises an *interactive request* instead of guessing or silently skipping.

Each request is stored in the ``sop_requests`` table and rendered by the
workbench as a small form.  The operator's answer is written back, and the
agent reads it on the next run to continue from where it stopped.

A request is deliberately distinct from a ``gate`` (a yes/no human review):
a gate asks "is this right?", a request asks "give me what I need to proceed".
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .roles import request_target_role

REQUEST_KINDS = ("permission", "credential", "confirm", "value", "opinion")

# Which gate kinds map to a "give me something" request rather than a plain
# yes/no review.  These are the cases where the operator must supply input.
_KIND_TO_REQUEST = {
    "file_write": ("permission", "写入权限/许可"),
    "send": ("confirm", "发送授权"),
    "financial": ("confirm", "财务/价格确认"),
    "unknown": ("value", "关键信息"),
}


@dataclass
class Request:
    request_id: str
    batch_id: str
    supplier_code: str
    sku: str
    step: int
    kind: str
    title: str
    detail: str
    evidence: list[dict[str, Any]] = field(default_factory=list)
    status: str = "open"
    answer: str = ""
    answered_at: str = ""
    answered_by: str = ""
    created_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "batch_id": self.batch_id,
            "supplier_code": self.supplier_code,
            "sku": self.sku,
            "step": self.step,
            "kind": self.kind,
            "title": self.title,
            "detail": self.detail,
            "evidence": self.evidence,
            "status": self.status,
            "answer": self.answer,
            "answered_at": self.answered_at,
            "answered_by": self.answered_by,
            "created_at": self.created_at,
            "ask_role": request_target_role({
                "title": self.title,
                "detail": self.detail,
                "kind": self.kind,
            }),
        }


def ensure_requests_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS sop_requests (
            request_id TEXT PRIMARY KEY,
            batch_id TEXT,
            supplier_code TEXT,
            sku TEXT,
            step INTEGER,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            detail TEXT,
            evidence_json TEXT,
            status TEXT NOT NULL DEFAULT 'open',
            answer TEXT,
            answered_at TEXT,
            answered_by TEXT,
            created_at TEXT NOT NULL
        );
        """
    )
    conn.commit()


def request_id_for(batch_id: str, step: int, kind: str, title: str, sku: str = "") -> str:
    import hashlib

    digest = hashlib.sha1(f"{batch_id}|{step}|{kind}|{title}|{sku}".encode("utf-8")).hexdigest()[:12]
    return f"R-{digest}"


def _now() -> str:
    from datetime import datetime, timezone, timedelta

    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")


def build_request(
    *,
    batch_id: str,
    supplier_code: str,
    sku: str,
    step: int,
    kind: str,
    title: str,
    detail: str,
    evidence: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Create a request from a gate-like need the agent cannot satisfy itself."""
    return Request(
        request_id=request_id_for(batch_id, step, kind, title, sku),
        batch_id=batch_id,
        supplier_code=supplier_code,
        sku=sku,
        step=step,
        kind=kind,
        title=title,
        detail=detail,
        evidence=(evidence or [])[:5],
        created_at=_now(),
    ).as_dict()


def _row_to_request(row: sqlite3.Row) -> Request:
    return Request(
        request_id=row["request_id"],
        batch_id=row["batch_id"] or "",
        supplier_code=row["supplier_code"] or "",
        sku=row["sku"] or "",
        step=int(row["step"] or 0),
        kind=row["kind"],
        title=row["title"],
        detail=row["detail"] or "",
        evidence=json.loads(row["evidence_json"]) if row["evidence_json"] else [],
        status=row["status"],
        answer=row["answer"] or "",
        answered_at=row["answered_at"] or "",
        answered_by=row["answered_by"] or "",
    )


def upsert_request(conn: sqlite3.Connection, request: dict[str, Any]) -> None:
    ensure_requests_schema(conn)
    conn.execute(
        """
        INSERT INTO sop_requests
            (request_id, batch_id, supplier_code, sku, step, kind, title, detail,
             evidence_json, status, answer, answered_at, answered_by, created_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(request_id) DO UPDATE SET
            title=excluded.title,
            detail=excluded.detail,
            evidence_json=excluded.evidence_json,
            kind=excluded.kind
        """,
        (
            request["request_id"],
            request.get("batch_id") or "",
            request.get("supplier_code") or "",
            request.get("sku") or "",
            int(request.get("step") or 0),
            request["kind"],
            request["title"],
            request.get("detail") or "",
            json.dumps(request.get("evidence") or [], ensure_ascii=False),
            request.get("status") or "open",
            request.get("answer") or "",
            request.get("answered_at") or "",
            request.get("answered_by") or "",
            request.get("created_at") or _now(),
        ),
    )
    conn.commit()


def list_requests(conn: sqlite3.Connection, status: str = "all") -> list[dict[str, Any]]:
    ensure_requests_schema(conn)
    conn.row_factory = sqlite3.Row
    if status and status != "all":
        rows = conn.execute("SELECT * FROM sop_requests WHERE status=? ORDER BY created_at", (status,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM sop_requests ORDER BY created_at").fetchall()
    return [_row_to_request(row).as_dict() for row in rows]


def answer_request(conn: sqlite3.Connection, request_id: str, answer: str, answered_by: str = "") -> dict[str, Any] | None:
    ensure_requests_schema(conn)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM sop_requests WHERE request_id=?", (request_id,)).fetchone()
    if not row:
        return None
    conn.execute(
        "UPDATE sop_requests SET status='answered', answer=?, answered_at=?, answered_by=? WHERE request_id=?",
        (answer, _now(), answered_by, request_id),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM sop_requests WHERE request_id=?", (request_id,)).fetchone()
    return _row_to_request(row).as_dict() if row else None


def connect_requests(db_path: Path | str) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    ensure_requests_schema(conn)
    return conn
