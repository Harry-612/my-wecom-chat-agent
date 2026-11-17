"""图片角色识别：判断一张产品图是白底主图、场景图，还是尺寸标注图。

为什么需要：网盘命名规范要求「正面白底图排第一、尺寸图排最后」。文件名是随机
ID，靠名字判断不出内容，只能看图片本身。这里用视觉模型识别，结果缓存到
team.db，同一张图只分析一次。

模型不可用时返回空，调用方按原顺序处理——不能让识别失败挡住上传。
"""

from __future__ import annotations

import base64
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

PROMPT = (
    "这张图属于哪一类产品资料？只回一个词，不要解释：\n"
    "白底 = 纯白或纯色背景、产品居中、用于电商主图\n"
    "场景 = 有使用场景、背景杂乱、或多角度拼图\n"
    "尺寸 = 图上标注了长宽高尺寸线或参数表格\n"
    "其他 = 以上都不是（截图、聊天图、logo 等）"
)

VALID = {"白底", "场景", "尺寸", "其他"}


def _db_path(team_db: Path) -> Path:
    return team_db


def ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS media_analysis ("
        " file_name TEXT PRIMARY KEY, role TEXT NOT NULL,"
        " model TEXT NOT NULL DEFAULT '', analyzed_at TEXT NOT NULL)"
    )


def cached(conn: sqlite3.Connection, file_name: str) -> str:
    row = conn.execute(
        "SELECT role FROM media_analysis WHERE file_name = ?", (file_name,)
    ).fetchone()
    return str(row[0]) if row else ""


def save(conn: sqlite3.Connection, file_name: str, role: str, model: str = "") -> None:
    conn.execute(
        "INSERT INTO media_analysis (file_name, role, model, analyzed_at) VALUES (?,?,?,?)"
        " ON CONFLICT(file_name) DO UPDATE SET role=excluded.role,"
        " model=excluded.model, analyzed_at=excluded.analyzed_at",
        (file_name, role, model, time.strftime("%Y-%m-%d %H:%M:%S")),
    )


def analyze(client: Any, path: Path) -> tuple[str, str]:
    """返回 (角色, 使用的模型)。失败返回 ("", "")。"""
    if client is None or not path.is_file():
        return "", ""
    try:
        data = base64.b64encode(path.read_bytes()).decode()
        suffix = path.suffix.lower().lstrip(".") or "jpeg"
        if suffix == "jpg":
            suffix = "jpeg"
        messages = [{
            "role": "user",
            "content": [
                {"type": "text", "text": PROMPT},
                {"type": "image_url",
                 "image_url": {"url": f"data:image/{suffix};base64,{data}"}},
            ],
        }]
        resp = client.chat(messages, vision=True, max_tokens=20, temperature=0)
        raw = (resp.get("choices") or [{}])[0].get("message", {}).get("content", "")
        text = str(raw).strip()
        for word in VALID:
            if word in text:
                return word, str(resp.get("_model_used") or "")
        return "其他", str(resp.get("_model_used") or "")
    except Exception:
        return "", ""
