from __future__ import annotations

"""Outbound orchestration: draft -> confirm -> send.

This module ties together the three existing pieces:

* ``outreach`` builds deterministic supplier-question drafts from field gaps;
* ``model_gateway`` can rewrite a draft into a more natural tone with the
  TokenHub model (optional, gated by config and by balance);
* ``wecom_outbound`` actually sends, but only after every safety gate passes.

The orchestrator itself never sends.  It produces a *draft* stored in the
``outbound_drafts`` table; the operator confirms in the workbench, and only
then does the outbound client send.  The model is used to phrase the message,
never to decide *whether* to send it -- that decision stays human.
"""

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SHANGHAI = timezone(timedelta(hours=8))


def _now() -> str:
    return datetime.now(SHANGHAI).isoformat(timespec="seconds")


@dataclass
class OutboundDraft:
    draft_id: str
    batch_id: str
    supplier_code: str
    roomid: str
    content: str
    status: str = "draft"          # draft | confirmed | sent | failed | skipped
    source: str = "rules"          # rules | model
    model: str = ""
    missing_roomid: bool = False
    created_at: str = ""
    confirmed_at: str = ""
    sent_at: str = ""
    send_result: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "draft_id": self.draft_id,
            "batch_id": self.batch_id,
            "supplier_code": self.supplier_code,
            "roomid": self.roomid,
            "content": self.content,
            "status": self.status,
            "source": self.source,
            "model": self.model,
            "missing_roomid": self.missing_roomid,
            "created_at": self.created_at,
            "confirmed_at": self.confirmed_at,
            "sent_at": self.sent_at,
            "send_result": self.send_result,
        }


def ensure_drafts_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS outbound_drafts (
            draft_id TEXT PRIMARY KEY,
            batch_id TEXT,
            supplier_code TEXT,
            roomid TEXT,
            content TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'draft',
            source TEXT NOT NULL DEFAULT 'rules',
            model TEXT,
            missing_roomid INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            confirmed_at TEXT,
            sent_at TEXT,
            send_result TEXT
        );
        """
    )
    conn.commit()


def connect_drafts(db_path: Path | str) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    ensure_drafts_schema(conn)
    return conn


def _digest(*parts: str) -> str:
    import hashlib

    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:12]


def draft_id_for(batch_id: str, supplier_code: str, content: str) -> str:
    return "D-" + _digest(batch_id, supplier_code, content[:120])


def build_supplier_drafts(run: dict[str, Any]) -> list[dict[str, Any]]:
    """Turn the run's questions + notification drafts into outbound drafts.

    Each batch's open questions become a supplier-group message.  Batches
    without a roomid produce a draft flagged ``missing_roomid`` so the
    operator can supply the group before confirming.
    """
    drafts: list[dict[str, Any]] = []
    for batch in run.get("batches") or []:
        if batch.get("unassigned"):
            continue
        batch_id = str(batch.get("batch_id") or "")
        supplier_code = str(batch.get("supplier_code") or "")
        supplier_name = str(batch.get("supplier_name") or supplier_code)
        roomid = str(batch.get("roomid") or "").strip()
        questions = batch.get("questions") or []
        if not questions:
            continue
        lines = [
            f"您好，我们正在整理 {supplier_name}（供应商代码：{supplier_code}）批次 {batch_id} 的资料，"
            "麻烦按 SKU 补充以下信息：",
        ]
        lines.extend(f"{index}. {str(q.get('question') or '')}" for index, q in enumerate(questions, 1) if q.get("question"))
        lines.append("请在回复中保留 SKU 与文件的对应关系，谢谢。")
        content = "\n".join(lines)
        drafts.append(OutboundDraft(
            draft_id=draft_id_for(batch_id, supplier_code, content),
            batch_id=batch_id,
            supplier_code=supplier_code,
            roomid=roomid,
            content=content,
            missing_roomid=not roomid,
            created_at=_now(),
        ).as_dict())
    return drafts


def draft_with_model(
    drafts: list[dict[str, Any]],
    *,
    settings: Any = None,
    credentials: dict[str, Any] | None = None,
    environ: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Rewrite each draft into natural supplier-facing Chinese via the model.

    This is strictly a phrasing pass -- the facts and the SKU/field list come
    from the deterministic draft.  If the model is unreachable or out of
    balance, the original rule-based draft is kept unchanged.

    Employee packages hold no model key: they go through the cloud proxy.  The
    local key path is kept for the dev machine.
    """
    client = None
    if settings is not None:
        from .llm_proxy import ProxyClient

        client = ProxyClient.from_settings(settings)
    if client is None:
        from .model_gateway import TokenHubClient, load_tokenhub_config

        try:
            config = load_tokenhub_config(credentials, environ=environ)
        except Exception:
            return drafts
        if not config.enabled or not config.api_key:
            return drafts
        client = TokenHubClient(config)
    result: list[dict[str, Any]] = []
    for draft in drafts:
        content = str(draft.get("content") or "")
        if not content:
            result.append(draft)
            continue
        messages = [
            {"role": "system", "content": (
                "你是企业微信里与供应商对接的资料整理助手。把下面这份结构化追问改写为礼貌、"
                "简洁、专业的自然中文消息。必须保留所有 SKU、字段和编号，不得增删事实、"
                "不得虚构数据。只输出消息正文，不要加任何解释或前缀。"
            )},
            {"role": "user", "content": content},
        ]
        try:
            response = client.chat(messages, temperature=0.3, max_tokens=800)
            choices = response.get("choices") or []
            rewritten = (choices[0].get("message") or {}).get("content") if choices else ""
            rewritten = str(rewritten or "").strip()
            if rewritten:
                draft["content"] = rewritten
                draft["source"] = "model"
                draft["model"] = config.model
        except Exception:
            # Keep the deterministic draft on any model failure.
            pass
        result.append(draft)
    return result


def upsert_draft(conn: sqlite3.Connection, draft: dict[str, Any]) -> None:
    ensure_drafts_schema(conn)
    conn.execute(
        """
        INSERT INTO outbound_drafts
            (draft_id, batch_id, supplier_code, roomid, content, status, source, model,
             missing_roomid, created_at, confirmed_at, sent_at, send_result)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(draft_id) DO UPDATE SET
            content=excluded.content, source=excluded.source, model=excluded.model
        """,
        (
            draft["draft_id"], draft.get("batch_id") or "", draft.get("supplier_code") or "",
            draft.get("roomid") or "", draft.get("content") or "", draft.get("status") or "draft",
            draft.get("source") or "rules", draft.get("model") or "",
            1 if draft.get("missing_roomid") else 0, draft.get("created_at") or _now(),
            draft.get("confirmed_at") or "", draft.get("sent_at") or "", draft.get("send_result") or "",
        ),
    )
    conn.commit()


def list_drafts(conn: sqlite3.Connection, status: str = "all") -> list[dict[str, Any]]:
    ensure_drafts_schema(conn)
    conn.row_factory = sqlite3.Row
    if status and status != "all":
        rows = conn.execute("SELECT * FROM outbound_drafts WHERE status=? ORDER BY created_at", (status,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM outbound_drafts ORDER BY created_at").fetchall()
    out = []
    for row in rows:
        out.append({
            "draft_id": row["draft_id"], "batch_id": row["batch_id"], "supplier_code": row["supplier_code"],
            "roomid": row["roomid"], "content": row["content"], "status": row["status"],
            "source": row["source"], "model": row["model"], "missing_roomid": bool(row["missing_roomid"]),
            "created_at": row["created_at"], "confirmed_at": row["confirmed_at"],
            "sent_at": row["sent_at"], "send_result": row["send_result"],
        })
    return out


def confirm_draft(conn: sqlite3.Connection, draft_id: str) -> dict[str, Any] | None:
    ensure_drafts_schema(conn)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM outbound_drafts WHERE draft_id=?", (draft_id,)).fetchone()
    if not row:
        return None
    conn.execute("UPDATE outbound_drafts SET status='confirmed', confirmed_at=? WHERE draft_id=?", (_now(), draft_id))
    conn.commit()
    row = conn.execute("SELECT * FROM outbound_drafts WHERE draft_id=?", (draft_id,)).fetchone()
    return {
        "draft_id": row["draft_id"], "batch_id": row["batch_id"], "supplier_code": row["supplier_code"],
        "roomid": row["roomid"], "content": row["content"], "status": row["status"],
        "source": row["source"], "model": row["model"], "missing_roomid": bool(row["missing_roomid"]),
        "created_at": row["created_at"], "confirmed_at": row["confirmed_at"],
        "sent_at": row["sent_at"], "send_result": row["send_result"],
    }


def send_confirmed_draft(
    conn: sqlite3.Connection,
    draft_id: str,
    *,
    credentials: dict[str, Any],
    human_confirmed: bool = False,
) -> dict[str, Any]:
    """Send a confirmed draft through the gated outbound client.

    The human confirmation flag is passed through to the client, which still
    requires its own config + allowlist + environment switches.
    """
    from .wecom_outbound import OutboundBlocked, WeComOutboundClient

    ensure_drafts_schema(conn)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM outbound_drafts WHERE draft_id=?", (draft_id,)).fetchone()
    if not row:
        return {"ok": False, "error": f"draft not found: {draft_id}"}
    roomid = (row["roomid"] or "").strip()
    if not roomid:
        return {"ok": False, "error": "该草稿缺少 roomid，无法发送；请先在群聊核验中补全"}
    client = WeComOutboundClient(credentials)
    identity = client.inspect_group(roomid)
    try:
        result = client.send_customer_group_text(
            identity=identity,
            content=row["content"],
            supplier_code=row["supplier_code"] or "",
            human_confirmed=human_confirmed,
        )
    except OutboundBlocked as exc:
        conn.execute("UPDATE outbound_drafts SET status='failed', send_result=? WHERE draft_id=?", (str(exc), draft_id))
        conn.commit()
        return {"ok": False, "error": str(exc)}
    conn.execute(
        "UPDATE outbound_drafts SET status='sent', sent_at=?, send_result=? WHERE draft_id=?",
        (_now(), json.dumps(result, ensure_ascii=False), draft_id),
    )
    conn.commit()
    return {"ok": True, "draft_id": draft_id, "result": result}
