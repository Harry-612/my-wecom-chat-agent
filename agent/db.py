from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Iterable


SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    msgid TEXT PRIMARY KEY,
    seq INTEGER NOT NULL,
    msgtime INTEGER,
    from_user TEXT,
    roomid TEXT,
    msgtype TEXT,
    raw_json TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_seq ON messages(seq);
CREATE INDEX IF NOT EXISTS idx_messages_msgtime ON messages(msgtime);
CREATE TABLE IF NOT EXISTS sync_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_files (
    msgid TEXT NOT NULL,
    sdk_file_id TEXT NOT NULL,
    media_type TEXT NOT NULL,
    file_path TEXT,
    byte_size INTEGER,
    downloaded_at INTEGER,
    error TEXT,
    PRIMARY KEY (msgid, sdk_file_id)
);
"""


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    # 采集（写消息/媒体）与自算（重建会话表）会同时访问本库：
    # 撞上对方的写事务时让 SQLite 自己排队等待，而不是立刻抛
    # "database is locked" 让整轮自算白跑（发生过，每小时一次）。
    conn = sqlite3.connect(path, timeout=60)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=60000")
    try:
        # WAL 让读写可以并发，写写仍需排队；老库可能是 delete 模式，顺手升级
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError:
        pass
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def get_state(conn: sqlite3.Connection, key: str, default: str = "0") -> str:
    row = conn.execute("SELECT value FROM sync_state WHERE key=?", (key,)).fetchone()
    return str(row[0]) if row else default


def set_state(conn: sqlite3.Connection, key: str, value: object) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO sync_state(key,value) VALUES (?,?)",
        (key, str(value)),
    )
    conn.commit()


def insert_message(conn: sqlite3.Connection, msg: dict, seq: int) -> bool:
    msgid = str(msg.get("msgid") or f"seq:{seq}")
    cur = conn.execute(
        """INSERT OR IGNORE INTO messages
           (msgid,seq,msgtime,from_user,roomid,msgtype,raw_json,created_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (
            msgid,
            int(seq),
            int(msg.get("msgtime") or 0),
            str(msg.get("from") or ""),
            str(msg.get("roomid") or ""),
            str(msg.get("msgtype") or ""),
            json.dumps(msg, ensure_ascii=False),
            int(time.time()),
        ),
    )
    return cur.rowcount == 1


def recent_messages(conn: sqlite3.Connection, limit: int = 100) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM messages ORDER BY seq DESC LIMIT ?", (int(limit),)
        ).fetchall()
    )

