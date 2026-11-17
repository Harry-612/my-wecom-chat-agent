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
import tempfile
from contextlib import closing, contextmanager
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
    conn = sqlite3.connect(DB_PATH, timeout=20)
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
        CREATE TABLE IF NOT EXISTS media_retry (
            parent_msgid TEXT NOT NULL, path TEXT NOT NULL, sdk_file_id TEXT NOT NULL,
            attempts INTEGER NOT NULL, next_attempt INTEGER NOT NULL,
            PRIMARY KEY(parent_msgid, path, sdk_file_id)
        );
        CREATE TABLE IF NOT EXISTS sync_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """
    )
    return conn


def state(conn: sqlite3.Connection, key: str, default: str = "0") -> str:
    row = conn.execute("SELECT value FROM sync_state WHERE key=?", (key,)).fetchone()
    return str(row[0]) if row else default


def advance_cursor(conn: sqlite3.Connection, seq: int) -> None:
    conn.execute(
        """INSERT INTO sync_state(key, value) VALUES ('last_seq', ?)
           ON CONFLICT(key) DO UPDATE SET value=excluded.value
           WHERE CAST(excluded.value AS INTEGER) > CAST(sync_state.value AS INTEGER)""",
        (str(seq),),
    )


def decrypt_key(private: RSA.RsaKey, encrypted: str) -> str:
    sentinel = os.urandom(32)
    value = PKCS1_v1_5.new(private).decrypt(base64.b64decode(encrypted, validate=True), sentinel)
    if not value or value == sentinel:
        raise ValueError("RSA random key decrypt failed")
    return value.decode("utf-8")


@contextmanager
def collection_stage(name):
    """Classify the failure without copying SDK messages or credentials to the UI."""
    try:
        yield
    except Exception as exc:
        exc.collector_stage = name
        raise


def json_content(value: object) -> object:
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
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
    if isinstance(decoded, (dict, list)):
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
            if isinstance(decoded, (dict, list)):
                find_media(decoded, child_path, out, media_type)
        elif isinstance(value, (dict, list)):
            child_hint = key if key in {"image", "voice", "video", "file", "emotion", "ChatRecordImage", "ChatRecordFile"} else media_type
            find_media(value, child_path, out, child_hint)
    return out


def download_media(client, sdk_id: str, target: Path, expected_size=None, *, activity=None, sdk_route=None) -> int:
    # An interrupted download must never be visible to readers as a finished file.
    ext = ".part"
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=ext, delete=False) as output:
        temporary = Path(output.name)
    try:
        with temporary.open("wb") as output:
            cursor = None
            while True:
                if activity:
                    activity()
                part = client.get_media_data(sdk_fileid=sdk_id, index_buf=cursor, timeout=30, **(sdk_route or {}))
                output.write(part.data)
                if part.is_finish:
                    break
                if not part.outindexbuf or part.outindexbuf == cursor:
                    raise ValueError("media pagination did not advance")
                cursor = part.outindexbuf
        size = temporary.stat().st_size
        if expected_size and size != int(expected_size):
            raise ValueError("media size mismatch")
        temporary.replace(target)
        return size
    finally:
        temporary.unlink(missing_ok=True)


def retry_media(conn, client, *, activity=None, sdk_route=None) -> int:
    jobs = conn.execute(
        """SELECT r.parent_msgid,r.path,r.sdk_file_id,r.attempts,m.file_path
           FROM media_retry r JOIN media_files m USING(parent_msgid,path,sdk_file_id)
           WHERE r.next_attempt <= ? ORDER BY r.next_attempt LIMIT 12""", (int(time.time()),)
    ).fetchall()
    recovered = 0
    for parent, path, sdk_id, attempts, raw_target in jobs:
        target = Path(raw_target)
        if target.parent.resolve() != MEDIA_DIR.resolve():
            raise ValueError("invalid media retry target")
        try:
            size = download_media(client, sdk_id, target, activity=activity, sdk_route=sdk_route)
        except Exception:
            delay = min(6 * 3600, 60 * 2 ** min(attempts, 8))
            conn.execute("UPDATE media_retry SET attempts=attempts+1, next_attempt=? "
                         "WHERE parent_msgid=? AND path=? AND sdk_file_id=?",
                         (int(time.time()) + delay, parent, path, sdk_id))
        else:
            conn.execute("UPDATE media_files SET byte_size=?, error=NULL "
                         "WHERE parent_msgid=? AND path=? AND sdk_file_id=?", (size, parent, path, sdk_id))
            conn.execute("DELETE FROM media_retry WHERE parent_msgid=? AND path=? AND sdk_file_id=?",
                         (parent, path, sdk_id))
            conn.execute("""INSERT INTO sync_state(key,value) VALUES('media_revision','1')
                         ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1""")
            recovered += 1
        conn.commit()
    return recovered


def media_accounted_for(conn, identity, target):
    row = conn.execute(
        """SELECT m.byte_size, m.error, r.attempts FROM media_files m
           LEFT JOIN media_retry r USING(parent_msgid,path,sdk_file_id)
           WHERE m.parent_msgid=? AND m.path=? AND m.sdk_file_id=?""", identity,
    ).fetchone()
    if row is None:
        return False
    size, error, retry_attempts = row
    if retry_attempts is not None:
        return True
    return not error and size is not None and target.is_file() and target.stat().st_size == size


def collect(conn, client, private, start_seq: int, *, activity=None, sdk_route=None) -> dict:
    seq = start_seq
    fetched = inserted = nested_count = media_count = 0
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    while True:
        if activity:
            activity()
        with collection_stage("pull"):
            response = client.get_chat_data(seq=seq, limit=1000, timeout=10, **(sdk_route or {}))
        items = response.chatdata or []
        if not items:
            break
        for item in items:
            if activity:
                activity()
            seq = max(seq, int(item.seq))
            with collection_stage("decrypt"):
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
                ext = Path(media['file_name']).suffix.lower()
                if not re.fullmatch(r"\.[a-z0-9]{1,12}", ext):
                    ext = '.jpg' if media['media_type'] == 'image' else '.bin'
                target = MEDIA_DIR / f"{item.seq}_{safe_name(msgid)}_{index}{ext}"
                identity = (msgid, media['path'], media['sdk_file_id'])
                if media_accounted_for(conn, identity, target):
                    continue
                error = size = None
                try:
                    size = download_media(client, media["sdk_file_id"], target, activity=activity, sdk_route=sdk_route)
                    media_count += 1
                except Exception as exc:
                    # A concurrent replay may have finished this file while our request failed.
                    conn.execute("BEGIN IMMEDIATE")
                    if media_accounted_for(conn, identity, target):
                        conn.commit()
                        continue
                    error = type(exc).__name__
                    conn.execute("INSERT OR IGNORE INTO media_retry VALUES (?,?,?,?,?)",
                                 (msgid, media['path'], media['sdk_file_id'], 1, int(time.time()) + 60))
                else:
                    conn.execute("DELETE FROM media_retry WHERE parent_msgid=? AND path=? AND sdk_file_id=?", identity)
                conn.execute("INSERT OR REPLACE INTO media_files VALUES (?,?,?,?,?,?,?,?,?)",
                             (msgid, int(item.seq), media['path'], media['media_type'], media['sdk_file_id'],
                              media['file_name'], str(target), size, error))
                conn.commit()
            advance_cursor(conn, seq)
            conn.commit()
        if len(items) < 1000:
            break
    media_count += retry_media(conn, client, activity=activity, sdk_route=sdk_route)
    pending = conn.execute("SELECT count(*) FROM media_retry").fetchone()[0]
    report = {'start_seq': start_seq, 'last_seq': int(state(conn, 'last_seq')), 'fetched': fetched, 'inserted': inserted, 'nested_records': nested_count, 'media_downloaded': media_count, 'db': str(DB_PATH), 'media_dir': str(MEDIA_DIR)}
    report['pending_media'] = pending
    return report


def collect_once(start_seq=None, *, activity=None):
    with collection_stage("configuration"):
        cfg = json.loads(CFG_PATH.read_text(encoding="utf-8-sig"))["wecom_archive"]
        corpid, secret, key_path = cfg["corpid"], cfg["secret"], cfg["private_key_path"]
        sdk_route = {}
        proxy, auth = cfg.get("egress_proxy"), cfg.get("egress_auth")
        if proxy or auth:
            from urllib.parse import urlsplit
            endpoint = urlsplit(proxy or "")
            if (endpoint.scheme != "http" or endpoint.hostname != "host.docker.internal"
                    or not endpoint.port or endpoint.netloc != f"host.docker.internal:{endpoint.port}"
                    or endpoint.path or endpoint.query or endpoint.fragment or not auth):
                raise ValueError("Invalid private collector relay configuration")
            sdk_route = {"proxy": proxy, "passwd": auth}
        if not all(isinstance(value, str) and value.strip() for value in (corpid, secret, key_path)):
            raise ValueError("Incomplete archive configuration")
    with collection_stage("private_key"):
        private = RSA.import_key((CFG_PATH.parent / key_path).read_bytes())
        if not private.has_private():
            raise ValueError("RSA private key required")
    with collection_stage("sdk_init"):
        client = WeWorkFinance(corpid, secret, default_timeout=10)
    try:
        with closing(db()) as conn:
            seq = int(state(conn, "last_seq", "0")) if start_seq is None else int(start_seq)
            conn.execute("INSERT OR IGNORE INTO sync_state VALUES(?,?)", ("live_start_seq",str(seq)))
            conn.commit()
            return collect(conn, client, private, seq, activity=activity, sdk_route=sdk_route)
    finally:
        # pyweworkfinance 1.1.0 exposes only this idempotent native handle release.
        client._destroy()


def main() -> int:
    report = collect_once(sys.argv[1] if len(sys.argv) > 1 else None)
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
