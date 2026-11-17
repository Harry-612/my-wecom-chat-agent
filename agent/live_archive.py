"""Track new archive records in the locally isolated workbench."""
import json
import logging
import sqlite3
import threading
import time
from contextlib import closing

from .sop_extract import extract_batch_declarations
from .team_messages import _text_of


def archive_sequence(db_path):
    try:
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
            row = db.execute("SELECT value FROM sync_state WHERE key='last_seq'").fetchone()
            return int(row[0]) if row else 0
    except (sqlite3.Error, ValueError):
        return 0


def collector_status(settings):
    path = settings.reports_dir / "collector-status.json"
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
        stamp = int(stored["checked_at"])
        state = stored["state"]
        if state not in {"connected", "error"}:
            raise ValueError("unrecognized collector state")
    except (OSError, ValueError, TypeError, KeyError):
        return {"state": "unconfigured", "checked_at": None, "code": None, "message": "尚未收到采集器回执，当前显示本机已归档资料。"}
    code = stored.get("code")
    if time.time() - stamp > 600:
        state = "stale"
    messages = {"connected": "企微会话存档已连接", "error": "企微拉取失败，当前显示已归档资料",
                "stale": "采集器回执已超时，当前显示已归档资料"}
    result = {"state": state, "checked_at": stamp, "code": code if isinstance(code, int) else None,
              "message": messages[state]}
    if state == "connected":
        result.update({k: stored.get(k) for k in ("last_seq", "inserted")})
    return result


def refresh_stock_gate(settings, store, batch_id):
    from .batch_evidence import build_batch_evidence
    try:
        zero = build_batch_evidence(settings, store, batch_id).get("zero_stock_skus", [])
    except ValueError:
        # Pre-registry and unassigned tasks still use the existing stock snapshot.
        return
    if zero:
        registered = store.zero_stock_batch(batch_id)
        if not registered or set(zero) - set(registered.get("skus") or []):
            store.register_zero_stock(batch_id, zero)


def index_new_archive(settings, store):
    from .batch_evidence_sources import developers, discover_batch_files
    with closing(sqlite3.connect(settings.db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        state = dict(db.execute("SELECT key,value FROM sync_state WHERE key IN "
                                "('last_seq','live_start_seq','media_revision')"))
        if "last_seq" not in state:
            return
        high = int(state["last_seq"])
        revision = int(state.get("media_revision", 0))
        with store._conn() as team:
            team.execute("CREATE TABLE IF NOT EXISTS local_archive_index (id INTEGER PRIMARY KEY, seq INTEGER NOT NULL)")
            if "media_revision" not in {r[1] for r in team.execute("PRAGMA table_info(local_archive_index)")}:
                team.execute("ALTER TABLE local_archive_index ADD COLUMN media_revision INTEGER NOT NULL DEFAULT -1")
            # Preserve curated historical registrations. Only index new WeCom sequences.
            baseline = int(state.get("live_start_seq", high))
            team.execute("INSERT OR IGNORE INTO local_archive_index VALUES(1,?,?)", (baseline, -1))
            last, indexed_revision = team.execute("SELECT seq,media_revision FROM local_archive_index WHERE id=1").fetchone()
        if last >= high and indexed_revision == revision:
            return
        devs = developers(settings)
        for low in range(last, high, 1000):
            end = min(low + 1000, high)
            rows = db.execute("""SELECT raw_json,roomid,msgtime,from_user FROM messages
                              WHERE seq>? AND seq<=? AND roomid<>'' ORDER BY seq""", (low, end))
            entries = [{"text": _text_of(raw), "roomid": room, "msgtime": stamp}
                       for raw, room, stamp, sender in rows if (sender or "").casefold() in devs]
            store.upsert_batch_registry(extract_batch_declarations(entries))
            discover_batch_files(settings, store, low, end)
        with store._conn() as team:
            batch_ids = [r[0] for r in team.execute("SELECT batch_id FROM batch_registry")]
        for batch_id in batch_ids:
            refresh_stock_gate(settings, store, batch_id)
        with store._conn() as team:
            team.execute("UPDATE local_archive_index SET seq=?,media_revision=? WHERE id=1", (high, revision))


def start_archive_index(settings, store):
    def worker():
        while True:
            try:
                index_new_archive(settings, store)
            except (OSError, ValueError, sqlite3.Error, ImportError) as exc:
                logging.warning("Archive index will retry (%s)", type(exc).__name__)
            time.sleep(15)
    threading.Thread(target=worker, name="archive-index", daemon=True).start()
