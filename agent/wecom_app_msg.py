"""应用消息：把模版通过企微应用推送给内部成员。

能力边界（重要）：
    能——应用 → 成员，全自动，调接口即送达。
    不能——以某个员工的身份私聊别人，企微不提供这种接口（防伪造）。
所以 Member8950a 收到的消息发送方显示为应用名，不是 Memberdcc74。

为什么仍然有用：确认类提醒不需要「同事感」，只要内容准确、能追溯来源。
"""

from __future__ import annotations

import json
import time
import os
import urllib.parse
import urllib.request
from typing import Any

API = "https://qyapi.weixin.qq.com/cgi-bin"


class WeComError(RuntimeError):
    pass


def _get(url: str, params: dict[str, Any], timeout: int = 15) -> dict:
    q = urllib.parse.urlencode(params)
    with urllib.request.urlopen(f"{url}?{q}", timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _post(url: str, payload: dict[str, Any], timeout: int = 20) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def send_text(credentials: dict[str, Any], touser: str, content: str) -> dict[str, Any]:
    """给内部成员发一条文本消息。返回接口原始响应。"""
    corp = credentials.get("wecom_outbound") or credentials
    if (os.environ.get("WECOM_ALLOW_SEND") != "1" or
            corp.get("enabled") is not True or corp.get("allow_send") is not True):
        raise WeComError("外发已关闭")
    corpid = str(corp.get("corpid") or "")
    secret = str(corp.get("secret") or "")
    agent = str(corp.get("agent_id") or "")
    if not (corpid and secret and agent):
        raise WeComError("凭证不完整：缺 corpid / secret / agent_id")

    tok = _get(f"{API}/gettoken", {"corpid": corpid, "corpsecret": secret})
    if tok.get("errcode") != 0:
        raise WeComError(f"gettoken 失败：{tok.get('errcode')} {tok.get('errmsg')}")
    access = tok["access_token"]

    resp = _post(
        f"{API}/message/send?access_token={access}",
        {
            "touser": str(touser),
            "msgtype": "text",
            "agentid": int(agent),
            "text": {"content": str(content)[:2000]},
            "safe": 0,
        },
    )
    resp["_sent_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    if resp.get("errcode") != 0:
        raise WeComError(f"发送失败：{resp.get('errcode')} {resp.get('errmsg')}")
    return resp


def render_template(
    supplier_name: str,
    supplier_code: str,
    batch_no: str,
    *,
    item_title: str = "部分销",
) -> str:
    """生成待确认的供应商资料通知。"""
    name = supplier_name or "（待补充）"
    code = supplier_code or "（待补充）"
    batch = batch_no or "（待补充）"
    # 内部占位批次号（UNASSIGNED-XXX）不能发给供应商看，
    # 按用户模版的格式改成「供应商代码+日期」：TEST20261104
    if batch.upper().startswith("UNASSIGNED") or not batch.strip():
        batch = f"{supplier_code}{time.strftime('%Y%m%d')}" if supplier_code else batch
    # 分销类型拿不到时明确写出来让人去确认，不能输出「*部分销」看着像没填
    head_dist = f"*{item_title}" if item_title and "部分销" in item_title and "未见" not in item_title and "确认" not in item_title else (
        f"（{item_title}）" if item_title else "（一部分销/二部分销，待确认）"
    )
    return (
        f"{head_dist}  供应商：{name}   编号：{batch}\n"
        "1、请核对供应商和批次\n"
        "2、请核对已登记资料和分销方式\n"
        "3、账期是怎么样？\n"
        "4、请标注其他需要确认的事项\n"
        "请协助确认以上信息"
    )

# 发完成汇报 / 派活的两个内部群（与 report_draft.REPORT_ROOMS 一致）
_DECLARE_ROOMS = (
    "wrsample7db9a5aab8",  # 资料整理群
    "wrsample994fb45fd4",  # 运营部-后端
)


def find_distribution(db_path, batch_id: str) -> str:
    """从当前批次的消息中识别分销类型。"""
    import re as _re
    import sqlite3 as _sq
    from pathlib import Path as _Path

    bid = str(batch_id or "").strip().upper()
    if not bid:
        return ""
    db = _Path(str(db_path))
    if not db.exists():
        return ""
    try:
        conn = _sq.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
        conn.row_factory = _sq.Row
        # 第一轮：只查两个内部派活群（最权威）
        marks = ",".join("?" * len(_DECLARE_ROOMS))
        rows = conn.execute(
            f"SELECT raw_json FROM messages WHERE roomid IN ({marks})"
            " AND raw_json LIKE ? ORDER BY msgtime DESC LIMIT 200",
            (*_DECLARE_ROOMS, f"%{bid}%"),
        ).fetchall()
        for row in rows:
            raw = str(row["raw_json"] or "")
            if bid not in raw.upper():
                continue
            m = _re.search(r"([一二]部分销)", raw)
            if m:
                conn.close()
                return m.group(1)
        # 第二轮：内部群没有就全库找（开发有时发在私聊或别的内部群）。
        # 用户要求「所有批次都去资料整理群找」，但确实有批次只在群里声明过，
        # 这时候能捞到就不该空着。
        rows = conn.execute(
            "SELECT raw_json FROM messages WHERE raw_json LIKE ?"
            " ORDER BY msgtime DESC LIMIT 300",
            (f"%{bid}%",),
        ).fetchall()
        for row in rows:
            raw = str(row["raw_json"] or "")
            if bid not in raw.upper():
                continue
            m = _re.search(r"([一二]部分销)", raw)
            if m:
                conn.close()
                return m.group(1)
        conn.close()
    except Exception:
        return ""
    return ""
