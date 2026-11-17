from __future__ import annotations

import json
import mimetypes
import os
import time
from pathlib import Path

from .config import Settings
from .db import connect, get_state, insert_message, set_state
from .wecom import WeComArchiveClient, media_ids


def _extension(media_type: str) -> str:
    return {
        "image": ".jpg",
        "voice": ".amr",
        "video": ".mp4",
        "file": ".bin",
        "emotion": ".bin",
        "link": ".bin",
    }.get(media_type, ".bin")


def sync(settings: Settings, limit: int = 1000) -> dict:
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    conn = connect(settings.db_path)
    start_seq = int(get_state(conn, "last_seq", "0"))
    client = WeComArchiveClient(settings.credentials, settings.sdk_deps_dir)
    fetched = inserted = media_count = 0
    last_seq = start_seq
    try:
        for seq, message in client.fetch_decrypted(start_seq, limit=limit):
            fetched += 1
            last_seq = max(last_seq, seq)
            if insert_message(conn, message, seq):
                inserted += 1
            msgid = str(message.get("msgid") or f"seq:{seq}")
            # 回补历史时媒体可能有几百个视频，逐个下载会把一次同步拖成几十分钟。
            # 设 AGENT_SKIP_MEDIA=1 只入库文本，媒体留给正常增量同步补齐。
            if os.environ.get("AGENT_SKIP_MEDIA") == "1":
                conn.commit()
                set_state(conn, "last_seq", last_seq)
                continue
            for media_type, sdk_file_id in media_ids(message):
                path = settings.media_dir / f"{seq}_{msgid}_{media_type}{_extension(media_type)}"
                try:
                    size = client.download_media(sdk_file_id, path)
                    conn.execute(
                        """INSERT OR REPLACE INTO media_files
                           (msgid,sdk_file_id,media_type,file_path,byte_size,downloaded_at,error)
                           VALUES (?,?,?,?,?,?,NULL)""",
                        (msgid, sdk_file_id, media_type, str(path), size, int(time.time())),
                    )
                    media_count += 1
                except Exception as exc:  # keep message sync progressing
                    conn.execute(
                        """INSERT OR REPLACE INTO media_files
                           (msgid,sdk_file_id,media_type,file_path,byte_size,downloaded_at,error)
                           VALUES (?,?,?,?,?,?,?)""",
                        (msgid, sdk_file_id, media_type, str(path), None, None, str(exc)),
                    )
            conn.commit()
            set_state(conn, "last_seq", last_seq)
    finally:
        conn.close()
    return {"start_seq": start_seq, "last_seq": last_seq, "fetched": fetched, "inserted": inserted, "media_downloaded": media_count}

