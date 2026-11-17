#!/usr/bin/env python3
"""Run the WeCom Finance SDK on the fixed-egress server and persist everything locally."""
from __future__ import annotations

from agent.local_paths import state_home

import base64
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from Crypto.Cipher import PKCS1_v1_5
from Crypto.PublicKey import RSA
from pyweworkfinance import WeWorkFinance


ROOT = state_home()
CFG_PATH = Path(os.environ.get("WEWORK_CREDENTIALS") or ROOT / "config" / "credentials.json")
DB_PATH = ROOT / "data" / "archive.db"
MEDIA_DIR = ROOT / "media"
REPORT_PATH = ROOT / "reports" / "latest.json"
TEXT_TYPES = {"text", "ChatRecordText"}


def db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS messages (
            msgid TEXT PRIMARY KEY, seq INTEGER NOT NULL, msgtime INTEGER,
            from_user TEXT, roomid TEXT, msgtype TEXT, raw_json TEXT NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_messages_seq ON messages(seq);
        CREATE TABLE IF NOT EXISTS nested_messages (
            parent_msgid TEXT NOT NULL, seq INTEGER NOT NULL, path TEXT NOT NULL,
            depth INTEGER NOT NULL, msgtime INTEGER, msgtype TEXT, sender TEXT,
            text TEXT, raw_json TEXT NOT NULL,
            PRIMARY KEY(parent_msgid, path)
        );
        CREATE TABLE IF NOT EXISTS media_files (
            parent_msgid TEXT NOT NULL, seq INTEGER NOT NULL, path TEXT NOT NULL,
            media_type TEXT NOT NULL, sdk_file_id TEXT NOT NULL, file_name TEXT,
            file_path TEXT, byte_size INTEGER, error TEXT,
            PRIMARY KEY(parent_msgid, path, sdk_file_id)
        );
        CREATE TABLE IF NOT EXISTS sync_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """
    )
    return conn


def state(conn: sqlite3.Connection, key: str, default: str = "0") -> str:
    row = conn.execute("SELECT value FROM sync_state WHERE key=?", (key,)).fetchone()
    return str(row[0]) if row else default


def set_state(conn: sqlite3.Connection, key: str, value: object) -> None:
    conn.execute("INSERT OR REPLACE INTO sync_state(key,value) VALUES(?,?)", (key, str(value)))


def decrypt_key(private: RSA.RsaKey, encrypted: str) -> str:
    value = PKCS1_v1_5.new(private).decrypt(base64.b64decode(encrypted), None)
    if value is None:
        raise RuntimeError("RSA random key decrypt failed")
    return value.decode("utf-8")


def json_content(value: object) -> object:
    if isinstance(value, str) and value.lstrip().startswith("{"):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", value)[:120] or "media"


def walk_nested(node: object, path: str, depth: int, parent: str, seq: int, out: list[dict[str, Any]]) -> None:
    if isinstance(node, list):
        for i, item in enumerate(node):
            walk_nested(item, f"{path}[{i}]", depth, parent, seq, out)
        return
    if not isinstance(node, dict):
        return
    kind = str(node.get("msgtype") or node.get("type") or "")
    msgtime = int(node.get("msgtime") or node.get("time") or 0)
    content = node.get("content")
    decoded = json_content(content)
    text = ""
    if kind in TEXT_TYPES and isinstance(decoded, dict):
        text = str(decoded.get("content") or "")
    elif kind in TEXT_TYPES and isinstance(decoded, str):
        text = decoded
    if kind or text:
        out.append({"parent_msgid": parent, "seq": seq, "path": path, "depth": depth, "msgtime": msgtime, "msgtype": kind, "sender": str(node.get("from") or ""), "text": text, "raw": node})
    if decoded is not content:
        walk_nested(decoded, f"{path}.content", depth + 1, parent, seq, out)
    for key, value in node.items():
        if key == "content":
            continue
        if isinstance(value, (dict, list)):
            walk_nested(value, f"{path}.{key}", depth + 1, parent, seq, out)


def find_media(node: object, path: str = "", out: list[dict[str, Any]] | None = None, hint: str | None = None) -> list[dict[str, Any]]:
    out = out if out is not None else []
    if isinstance(node, list):
        for i, item in enumerate(node):
            find_media(item, f"{path}[{i}]", out, hint)
        return out
    if not isinstance(node, dict):
        decoded = json_content(node)
        if decoded is not node:
            find_media(decoded, path, out, hint)
        return out
    kind = str(node.get("msgtype") or node.get("type") or hint or "")
    media_type = {"ChatRecordImage": "image", "ChatRecordFile": "file"}.get(kind, kind.lower())
    sdk_id = node.get("sdkfileid") or node.get("sdk_file_id")
    if sdk_id and media_type in {"image", "voice", "video", "file", "emotion"}:
        out.append({"path": path, "media_type": media_type, "sdk_file_id": str(sdk_id), "file_name": str(node.get("filename") or "")})
    for key, value in node.items():
        child_path = f"{path}.{key}" if path else key
        if key == "content":
            decoded = json_content(value)
            if decoded is not value:
                find_media(decoded, child_path, out, media_type)
        elif isinstance(value, (dict, list)):
            child_hint = key if key in {"image", "voice", "video", "file", "emotion", "ChatRecordImage", "ChatRecordFile"} else media_type
            find_media(value, child_path, out, child_hint)
    return out


def main() -> int:
    cfg = json.loads(CFG_PATH.read_text(encoding="utf-8"))['wecom_archive']
    key_path = CFG_PATH.parent / cfg['private_key_path']
    private = RSA.import_key(key_path.read_bytes())
    client = WeWorkFinance(cfg['corpid'], cfg['secret'], default_timeout=10)
    conn = db()
    start_seq = int(sys.argv[1]) if len(sys.argv) > 1 else int(state(conn, 'last_seq', '0'))
    seq = start_seq
    fetched = inserted = nested_count = media_count = 0
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    while True:
        response = client.get_chat_data(seq=seq, limit=1000, timeout=10)
        items = response.chatdata or []
        if not items:
            break
        for item in items:
            seq = max(seq, int(item.seq))
            key = decrypt_key(private, item.encrypt_random_key)
            message = client.decrypt_data(key, item.encrypt_chat_msg)
            fetched += 1
            msgid = str(message.get('msgid') or item.msgid)
            cur = conn.execute(
                "INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?,?,?,?)",
                (msgid, int(item.seq), int(message.get('msgtime') or message.get('time') or 0), str(message.get('from') or ''), str(message.get('roomid') or ''), str(message.get('msgtype') or message.get('action') or ''), json.dumps(message, ensure_ascii=False), int(time.time())),
            )
            inserted += int(cur.rowcount == 1)
            nested: list[dict[str, Any]] = []
            walk_nested(message, '$', 0, msgid, int(item.seq), nested)
            for child in nested:
                conn.execute("INSERT OR REPLACE INTO nested_messages VALUES (?,?,?,?,?,?,?,?,?)", (child['parent_msgid'], child['seq'], child['path'], child['depth'], child['msgtime'], child['msgtype'], child['sender'], child['text'], json.dumps(child['raw'], ensure_ascii=False)))
            nested_count += len(nested)
            # 先把消息与嵌套记录落盘，再开始下载媒体。
            # 媒体下载可能要几十秒（大附件分片拉取），如果这时还持着写事务，
            # 会独占 archive.db 的写锁，导致每小时的自算撞 "database is locked"
            # 整轮白跑（2026-11-02 实际发生，采集下了近 10 分钟媒体）。
            conn.commit()
            for index, media in enumerate(find_media(message)):
                ext = Path(media['file_name']).suffix or ('.jpg' if media['media_type'] == 'image' else '.bin')
                target = MEDIA_DIR / f"{item.seq}_{safe_name(msgid)}_{index}{ext}"
                error = None
                size = None
                try:
                    index_buf = None
                    with target.open('wb') as fh:
                        while True:
                            part = client.get_media_data(sdk_fileid=media['sdk_file_id'], index_buf=index_buf, timeout=30)
                            fh.write(part.data)
                            if part.is_finish:
                                break
                            index_buf = part.outindexbuf
                    size = target.stat().st_size
                    media_count += 1
                except Exception as exc:
                    error = str(exc)
                conn.execute("INSERT OR REPLACE INTO media_files VALUES (?,?,?,?,?,?,?,?,?)", (msgid, int(item.seq), media['path'], media['media_type'], media['sdk_file_id'], media['file_name'], str(target), size, error))
            set_state(conn, 'last_seq', seq)
            conn.commit()
        if len(items) < 1000:
            break
    report = {'start_seq': start_seq, 'last_seq': seq, 'fetched': fetched, 'inserted': inserted, 'nested_records': nested_count, 'media_downloaded': media_count, 'db': str(DB_PATH), 'media_dir': str(MEDIA_DIR)}
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False))
    conn.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
