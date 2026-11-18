"""Shared SQLite schema for the live collector and a new local installation."""

SCHEMA = """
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
