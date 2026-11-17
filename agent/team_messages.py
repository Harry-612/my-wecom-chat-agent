"""给团队系统读聊天记录（开发与数据共享；运营不在那个群里，不给看）。

数据直接读归档库 archive.db，和整理流程用的是同一份，不复制。

消息正文保留原始换行；附件（图片/文件/视频等）从 raw_json 的 mixed.item 或
image/file 字段里解析出来，并关联 media_files 表拿到本地文件路径，供前端预览。
"""

from __future__ import annotations

from .local_paths import state_home

import json
import os
import sqlite3
import time as _t
from pathlib import Path
from typing import Any


def _member_names() -> dict[str, str]:
    """外部成员 ID → 姓名（由 sync_member_names.py 定时刷新）。

    会话存档只存 from_user：内部是 userid（Member43f72/Member8950a），外部是客户 ID（wm21...）。
    姓名只在客户群成员列表里，所以单独同步一份映射过来。
    """
    p = state_home() / "data" / "member_names.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("names") or {}
    except Exception:
        return {}

# 附件类型 → 中文标签（前端预览用）
_TYPE_LABEL = {
    "image": "图片",
    "file": "文件",
    "video": "视频",
    "voice": "语音",
    "emotion": "表情",
    "link": "链接",
}


def _text_of(raw: str) -> str:
    """取消息正文，保留原始换行，不截断。mixed 消息的文字在 mixed.item 里。"""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return ""
    for key in ("text", "content"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            inner = value.get("content")
            if isinstance(inner, str) and inner.strip():
                return inner.strip()
    # mixed 消息：文字在 mixed.item 里 type=text 的 content 中
    mixed = data.get("mixed")
    if isinstance(mixed, dict):
        items = mixed.get("item")
        if isinstance(items, list):
            texts = []
            for it in items:
                if isinstance(it, dict) and str(it.get("type") or "") == "text":
                    c = it.get("content")
                    if isinstance(c, str):
                        try:
                            c = json.loads(c)
                        except (TypeError, ValueError):
                            pass
                    if isinstance(c, dict):
                        c = c.get("content")
                    if isinstance(c, str) and c.strip():
                        texts.append(c.strip())
            if texts:
                return "\n".join(texts)
    return ""


def _size_text(n: int) -> str:
    if not n:
        return ""
    n = int(n)
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / 1024 / 1024:.1f} MB"


def _parse_attachment_item(item: dict[str, Any]) -> dict[str, Any] | None:
    """把 mixed.item 里的一项解析成附件描述。text 是纯文字项，不算附件。"""
    itype = str(item.get("type") or "").strip()
    if not itype or itype == "text":
        return None
    content = item.get("content")
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except (TypeError, ValueError):
            content = {}
    content = content or {}
    name = ""
    size = 0
    if isinstance(content, dict):
        name = str(content.get("filename") or content.get("name") or "").strip()
        size = content.get("filesize") or content.get("size") or 0
    try:
        size = int(size)
    except (TypeError, ValueError):
        size = 0
    return {
        "type": itype,
        "label": _TYPE_LABEL.get(itype, itype),
        "name": name,
        "size": size,
        "size_text": _size_text(size) if size else "",
    }


def _attachments_of(raw: str) -> list[dict[str, Any]]:
    """从 raw_json 提取附件列表。mixed 消息在 mixed.item，单文件消息在对应类型字段。"""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    out: list[dict[str, Any]] = []

    mixed = data.get("mixed")
    if isinstance(mixed, dict):
        items = mixed.get("item")
        if isinstance(items, list):
            for it in items:
                if isinstance(it, dict):
                    att = _parse_attachment_item(it)
                    if att:
                        out.append(att)

    if not out:
        for key in ("image", "file", "video", "voice", "emotion"):
            v = data.get(key)
            if isinstance(v, dict):
                att = _parse_attachment_item({"type": key, "content": v})
                if att:
                    out.append(att)

    return out


def recent_messages(
    db_path: Path,
    limit: int = 100,
    batch_id: str = "",
    roomid: str = "",
    scope: str = "all",
    user: str = "",
) -> list[dict[str, Any]]:
    """读聊天记录。

    scope: all=全部 / group=只看群聊 / direct=只看私聊。
    roomid: 指定某个群。
    user: 指定私聊对象（私聊消息 roomid 是空串，只能用 from/tolist 匹配人名）。
    """
    if not db_path.exists():
        return []
    member_names = _member_names()
    limit = max(1, min(int(limit or 100), 500))
    sql = "SELECT msgid, msgtime, from_user, roomid, msgtype, raw_json FROM messages"
    where: list[str] = []
    args: list[Any] = []
    if batch_id:
        where.append("raw_json LIKE ?")
        args.append(f"%{batch_id}%")
    if user:
        # 私聊没有 roomid，靠「谁发的」+「发给谁」两条一起认。
        # 只看 from_user 会漏掉自己发出去的那一半。
        where.append("(roomid IS NULL OR roomid = '') AND (from_user = ? OR raw_json LIKE ?)")
        args.extend([user, f'%"{user}"%'])
    elif roomid:
        if roomid == "__direct__":
            where.append("(roomid IS NULL OR roomid = '')")
        else:
            where.append("roomid = ?")
            args.append(roomid)
    elif scope == "group":
        where.append("roomid IS NOT NULL AND roomid != ''")
    elif scope == "direct":
        where.append("(roomid IS NULL OR roomid = '')")
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY msgtime DESC LIMIT ?"
    args.append(limit)

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(sql, args).fetchall()
        media_cols = {r[1] for r in conn.execute("PRAGMA table_info(media_files)").fetchall()} if rows else set()
        media_key = "parent_msgid" if "parent_msgid" in media_cols else "msgid"
        media_rows: dict[str, list[dict[str, Any]]] = {}
        if rows:
            ids = [r["msgid"] for r in rows]
            q = f"SELECT {media_key} AS mid, media_type, file_path, byte_size FROM media_files WHERE {media_key} IN ({','.join('?' * len(ids))})"
            for mr in conn.execute(q, ids).fetchall():
                media_rows.setdefault(mr["mid"], []).append(dict(mr))
    finally:
        conn.close()

    out = []
    for r in rows:
        stamp = ""
        if r["msgtime"]:
            stamp = _t.strftime("%m-%d %H:%M", _t.localtime(int(r["msgtime"]) / 1000))
        media = media_rows.get(r["msgid"], [])
        attachments = _attachments_of(r["raw_json"])
        for i, att in enumerate(attachments):
            if i < len(media):
                att["path"] = media[i].get("file_path") or ""
                if not att.get("size") and media[i].get("byte_size"):
                    att["size"] = media[i]["byte_size"]
                    att["size_text"] = _size_text(media[i]["byte_size"])
        if not attachments and media:
            for m in media:
                attachments.append({
                    "type": m.get("media_type") or "file",
                    "label": _TYPE_LABEL.get(m.get("media_type") or "", m.get("media_type") or "文件"),
                    "name": Path(m.get("file_path") or "").name if m.get("file_path") else "",
                    "size": m.get("byte_size") or 0,
                    "size_text": _size_text(m.get("byte_size")) if m.get("byte_size") else "",
                    "path": m.get("file_path") or "",
                })

        raw_from = str(r["from_user"] or "")
        out.append({
            "msgid": r["msgid"],
            "time": stamp,
            # 会话存档里外部成员是 wm21... 这样的 ID，直接显示没法看。
            # 姓名从客户群成员列表里同步（sync_member_names.py），查不到就保留原值。
            "from": (member_names.get(raw_from) or raw_from)[:24],
            # room 是给界面显示的短 id（16 位）；roomid 是完整值，绑定批次/群时必须用它
            "room": (r["roomid"] or "")[:16],
            "roomid": r["roomid"] or "",
            "type": r["msgtype"] or "",
            "text": _text_of(r["raw_json"]),
            "attachments": attachments,
        })
    return out


def resolve_media_path(raw: str, media_root: Path | str | None = None) -> str:
    """媒体路径适配：本机路径存在就用；否则取文件名映射到本机 media 目录（云端场景）。

    archive.db 里的 file_path 是采集机的绝对路径（如 D:\\ds\\data\\media\\x.jpg），
    云端只同步了 media 目录本身，因此按 basename 在 media_root 下找。
    """
    if not raw:
        return raw
    p = Path(raw)
    if p.exists():
        return str(p)
    if media_root:
        cand = Path(media_root) / p.name
        if cand.exists():
            return str(cand)
    return raw


def attachment_file(db_path: Path, msgid: str, index: int, media_root: Path | str | None = None) -> dict[str, Any] | None:
    """取某条消息第 index 个附件的本地文件，返回 {path, type, name, size}。"""
    if not msgid or not db_path.exists():
        return None
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        media_cols = {r[1] for r in conn.execute("PRAGMA table_info(media_files)").fetchall()}
        media_key = "parent_msgid" if "parent_msgid" in media_cols else "msgid"
        # 消息表 msgid 可能带分片序号尾巴（_0/_1），媒体表的 parent_msgid 没有尾巴——两种都查
        import re as _re

        base_msgid = _re.sub(r"_\d+$", "", msgid)
        rows = conn.execute(
            f"SELECT media_type, file_path, byte_size FROM media_files WHERE {media_key} IN (?, ?) ORDER BY rowid",
            (msgid, base_msgid),
        ).fetchall()
    finally:
        conn.close()
    if not rows or index >= len(rows):
        return None
    r = rows[index]
    return {
        "type": r["media_type"] or "file",
        "path": resolve_media_path(r["file_path"] or "", media_root),
        "size": r["byte_size"] or 0,
        "name": Path(r["file_path"]).name if r["file_path"] else "",
    }


def list_direct_contacts(db_path: Path) -> list[dict[str, Any]]:
    """私聊联系人清单：谁跟 01 私聊过、往来共多少条、最后一条是什么时候。

    数量按「双方往来」统计：只数对方发的会显示成 3 条，
    点进去却有 6 条，对不上。
    """
    if not db_path.exists():
        return []
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        names = [
            r["from_user"]
            for r in conn.execute(
                "SELECT DISTINCT from_user FROM messages "
                "WHERE (roomid IS NULL OR roomid = '') AND from_user != ''"
            ).fetchall()
        ]
        out = []
        for name in names:
            row = conn.execute(
                "SELECT COUNT(*) AS n, MAX(msgtime) AS last FROM messages "
                "WHERE (roomid IS NULL OR roomid = '') "
                "AND (from_user = ? OR raw_json LIKE ?)",
                (name, f'%"{name}"%'),
            ).fetchone()
            out.append({"name": name, "count": row["n"], "last": row["last"] or 0})
    finally:
        conn.close()
    out.sort(key=lambda x: -(x.get("count") or 0))
    return out


def list_group_rooms(db_path: Path) -> list[dict[str, Any]]:
    """群清单：有消息的群 + 消息数 + 最后时间（群名由调用方补）。"""
    if not db_path.exists():
        return []
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT roomid, COUNT(*) AS n, MAX(msgtime) AS last "
            "FROM messages WHERE roomid IS NOT NULL AND roomid != '' "
            "GROUP BY roomid ORDER BY last DESC"
        ).fetchall()
    finally:
        conn.close()
    return [
        {"roomid": r["roomid"], "count": r["n"], "last": r["last"] or 0}
        for r in rows
    ]
