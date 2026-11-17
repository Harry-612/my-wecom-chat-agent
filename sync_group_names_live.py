"""同步供应商群的真实群名（含被改名的情况）。

与 refresh_blank_groups.py 的分工：
- refresh_blank_groups.py 只补「名字为空」的群（新群第一次拿到名字）；
- 本脚本对所有已建档的群都拉一次真名，**群名变了就更新**并写改动记录留痕。

背景（2026-11-11 用户要求）：供应商/开发会在群里直接改群名
（如「安哲罗&示例企业」→ 别的写法）。系统显示名必须跟着真名走，
否则运营看到的还是旧群名，对不上。
"""

from __future__ import annotations

from agent.local_paths import state_home

import json
import os
import sqlite3
import sys
import time
import urllib.parse
import urllib.request

_HOME = str(state_home()).replace("\\", "/")
os.environ.setdefault("AGENT_HOME", _HOME)
sys.path.insert(0, _HOME)

from agent.config import load_settings  # noqa: E402

API = "https://qyapi.weixin.qq.com/cgi-bin"
DB = os.path.join(_HOME, "data", "team.db")


def _get(url: str, params: dict) -> dict:
    with urllib.request.urlopen(f"{url}?{urllib.parse.urlencode(params)}", timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def _post(url: str, payload: dict, token: str) -> dict:
    req = urllib.request.Request(
        f"{url}?access_token={token}",
        data=json.dumps(payload, ensure_ascii=False).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def main() -> int:
    cfg = load_settings().credentials.get("wecom_outbound") or {}
    if not (cfg.get("corpid") and cfg.get("secret")):
        print("没有 wecom_outbound 凭据，退出")
        return 1
    tok = _get(f"{API}/gettoken", {"corpid": cfg["corpid"], "corpsecret": cfg["secret"]})
    if tok.get("errcode"):
        print("gettoken 失败:", tok.get("errcode"), tok.get("errmsg"))
        return 1
    access = tok["access_token"]

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT roomid, group_name, supplier_code, supplier_name FROM supplier_groups WHERE status != 'archived'"
    ).fetchall()

    changed = 0
    for row in rows:
        rid = str(row["roomid"] or "").strip()
        if not rid:
            continue
        try:
            res = _post(f"{API}/externalcontact/groupchat/get", {"chat_id": rid, "need_name": 1}, access)
        except Exception as exc:  # noqa: BLE001
            print("  请求失败:", rid[:20], str(exc)[:60])
            continue
        if res.get("errcode"):
            # 不在群里/群已解散等：跳过，不覆盖已有值
            continue
        live = str((res.get("group_chat") or {}).get("name") or "").strip()
        if not live:
            continue
        old = str(row["group_name"] or "").strip()
        if live == old:
            continue
        # 群名变了：更新并留痕。供应商缩写不在这里动（靠缩写表/人工确认）。
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "UPDATE supplier_groups SET group_name = ?, updated_at = ? WHERE roomid = ?",
            (live, now, rid),
        )
        try:
            conn.execute(
                "INSERT INTO changes (user_id, feedback_id, kind, target, field, old_value, new_value, path, created_at)"
                " VALUES (NULL, NULL, 'group_rename', ?, '群名称', ?, ?, '群名同步脚本', ?)",
                (
                    f"{row['supplier_code'] or rid[:12]}",
                    old or "（空）",
                    live,
                    now,
                ),
            )
        except Exception:
            # changes 表字段可能不同，留痕失败不影响主流程
            pass
        print("  改名:", (old or "（空）"), "->", live)
        changed += 1

    conn.commit()
    conn.close()
    print("群名同步完成，更新 %d 个" % changed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
