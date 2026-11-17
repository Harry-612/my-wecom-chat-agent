"""重拉「群名为空」的群（之前 get 失败的那些），继承后它们应该能拿到名字了。"""
from __future__ import annotations

from agent.local_paths import state_home

import json
import os
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

os.environ.setdefault("AGENT_HOME", str(state_home()))


import urllib.parse  # noqa: E402
import urllib.request  # noqa: E402

from agent.config import load_settings  # noqa: E402

API = "https://qyapi.weixin.qq.com/cgi-bin"
CACHE = str(state_home() / "data" / "my_groups.json")
DB = str(state_home() / "data" / "team.db")
ME = "Memberdcc74"


def _get(url, params):
    with urllib.request.urlopen(f"{url}?{urllib.parse.urlencode(params)}", timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def _post(url, payload, token):
    req = urllib.request.Request(f"{url}?access_token={token}",
                                 data=json.dumps(payload, ensure_ascii=False).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def main() -> int:
    data = json.load(open(CACHE, encoding="utf-8"))
    groups = data.get("groups") or {}
    blank = [c for c, v in groups.items() if not (v.get("name") or "").strip()]
    print("缓存 %d 个群，其中名字为空 %d 个，开始重拉" % (len(groups), len(blank)))

    corp = load_settings().credentials.get("wecom_outbound") or {}
    tok = _get(f"{API}/gettoken", {"corpid": corp["corpid"], "corpsecret": corp["secret"]})
    access = tok["access_token"]

    def fetch(cid):
        try:
            d = _post(f"{API}/externalcontact/groupchat/get",
                      {"chat_id": cid, "need_name": 1}, access)
            if d.get("errcode") != 0:
                return cid, None
            info = d.get("group_chat") or {}
            members = info.get("member_list") or []
            staff = [str(m.get("userid") or "") for m in members]
            return cid, {"name": str(info.get("name") or "").strip(),
                         "owner": str(info.get("owner") or "").strip(),
                         "members": len(members), "me_in": ME in staff}
        except Exception:
            return cid, None

    got, still = [], 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        for fut in as_completed([pool.submit(fetch, c) for c in blank]):
            cid, info = fut.result()
            if info and info["name"]:
                groups[cid] = info
                got.append((cid, info))
            else:
                still += 1

    json.dump({"fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"), "groups": groups},
              open(CACHE, "w", encoding="utf-8"), ensure_ascii=False)
    print("补到名字 %d 个，仍拿不到 %d 个" % (len(got), still))

    for cid, info in got:
        if info["me_in"]:
            print("  01 在群：%s（群主 %s，%d 人）" % (info["name"], info["owner"], info["members"]))

    # 01 在群且档案里没名字 → 建档
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    added = 0
    for cid, info in got:
        if not info["me_in"]:
            continue
        row = conn.execute("SELECT group_name FROM supplier_groups WHERE roomid=?",
                           (cid,)).fetchone()
        if row is None:
            conn.execute("INSERT INTO supplier_groups (roomid, group_name, supplier_code,"
                         " supplier_name, status, source, last_msg_at, created_at, updated_at)"
                         " VALUES (?,?,?,?,'active','wecom-member',0,"
                         " datetime('now','localtime'), datetime('now','localtime'))",
                         (cid, info["name"], "", ""))
            added += 1
        elif not row["group_name"]:
            conn.execute("UPDATE supplier_groups SET group_name=?, source='wecom-member',"
                         " updated_at=datetime('now','localtime') WHERE roomid=?",
                         (info["name"], cid))
            added += 1
    conn.commit()
    conn.close()
    print("建档/补名 %d 个" % added)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
