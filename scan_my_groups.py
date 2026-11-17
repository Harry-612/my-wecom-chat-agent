"""全量扫描：01 号（Memberdcc74）在哪些客户群，自动建档进群列表。

思路：groupchat/list 给全量 chat_id，逐个 get 拿成员列表，判断本人在不在群里。
在群的写进 supplier_groups（source=wecom-member），下拉列表就不会漏；
消息等采集器按 roomid 拉，采到就有条数，没采到显示 0 条。

输出：data/my_groups.json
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

os.environ.setdefault("AGENT_HOME", str(state_home()))


from agent.config import load_settings  # noqa: E402

API = "https://qyapi.weixin.qq.com/cgi-bin"
DB = str(state_home() / "data" / "team.db")
OUT = str(state_home() / "data" / "my_groups.json")
ME = "Memberdcc74"
APPLY = "--apply" in sys.argv


def _get(url, params):
    with urllib.request.urlopen(f"{url}?{urllib.parse.urlencode(params)}", timeout=25) as r:
        return json.loads(r.read().decode("utf-8"))


def _post(url, payload, token):
    req = urllib.request.Request(f"{url}?access_token={token}",
                                 data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode("utf-8"))


def main() -> int:
    corp = load_settings().credentials.get("wecom_outbound") or {}
    tok = _get(f"{API}/gettoken", {"corpid": corp["corpid"], "corpsecret": corp["secret"]})
    access = tok["access_token"]

    ids, cursor = [], ""
    while True:
        body = {"limit": 1000, "status_filter": 0}
        if cursor:
            body["cursor"] = cursor
        res = _post(f"{API}/externalcontact/groupchat/list", body, access)
        if res.get("errcode") != 0:
            print("list 失败:", res.get("errmsg"))
            break
        ids.extend(x.get("chat_id") for x in (res.get("group_chat_list") or []))
        cursor = res.get("next_cursor") or ""
        if not cursor:
            break
    print("客户群总数:", len(ids))

    cache = {}
    if os.path.exists(OUT):
        try:
            cache = json.load(open(OUT, encoding="utf-8")).get("groups") or {}
        except Exception:
            cache = {}

    mine = []
    todo = [c for c in ids if c not in cache]
    print("已扫描:", len(cache), " 待扫描:", len(todo))
    for i, cid in enumerate(todo, 1):
        try:
            d = _post(f"{API}/externalcontact/groupchat/get",
                      {"chat_id": cid, "need_name": 1}, access)
            info = d.get("group_chat") or {}
            members = info.get("member_list") or []
            staff = [str(m.get("userid") or "") for m in members]
            cache[cid] = {
                "name": str(info.get("name") or "").strip(),
                "owner": str(info.get("owner") or "").strip(),
                "members": len(members),
                "me_in": ME in staff,
            }
        except Exception as exc:  # noqa: BLE001
            cache[cid] = {"name": "", "owner": "", "members": 0, "me_in": False,
                          "error": str(exc)[:60]}
        if i % 100 == 0:
            json.dump({"fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"), "groups": cache},
                      open(OUT, "w", encoding="utf-8"), ensure_ascii=False)
            print("  进度 %d/%d，01 在群 %d 个"
                  % (i, len(todo), sum(1 for v in cache.values() if v.get("me_in"))))
        time.sleep(0.08)

    json.dump({"fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"), "groups": cache},
              open(OUT, "w", encoding="utf-8"), ensure_ascii=False)

    mine = [(cid, v) for cid, v in cache.items() if v.get("me_in") and v.get("name")]
    print("\n01 号在群里、且有名字的群：%d 个" % len(mine))
    for cid, v in sorted(mine, key=lambda x: -x[1].get("members", 0)):
        print("  %-34s 群主%-10s 成员%-3s %s"
              % (v["name"], v["owner"], v.get("members"), cid))

    if APPLY and mine:
        conn = sqlite3.connect(DB)
        conn.row_factory = sqlite3.Row
        n_new = n_upd = 0
        for cid, v in mine:
            row = conn.execute("SELECT group_name FROM supplier_groups WHERE roomid=?",
                               (cid,)).fetchone()
            if row is None:
                conn.execute("INSERT INTO supplier_groups (roomid, group_name, supplier_code,"
                             " supplier_name, status, source, last_msg_at, created_at, updated_at)"
                             " VALUES (?,?,?,?,'active','wecom-member',0,"
                             " datetime('now','localtime'), datetime('now','localtime'))",
                             (cid, v["name"], "", ""))
                n_new += 1
            elif not row["group_name"]:
                conn.execute("UPDATE supplier_groups SET group_name=?, source='wecom-member',"
                             " updated_at=datetime('now','localtime') WHERE roomid=?",
                             (v["name"], cid))
                n_upd += 1
        conn.commit()
        conn.close()
        print("已建档：新增 %d 个，补名 %d 个" % (n_new, n_upd))
    else:
        print("预览模式，加 --apply 写入群档案")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
