"""并发版：扫描 01 号在哪些客户群，自动建档进下拉列表。

串行版会被企微限频挂住（跑到第 100 个就不动了），这里用 6 个并发 + 重试，
1869 个群约 2~3 分钟。结果写 data/my_groups.json，并在 --apply 时写入群档案。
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
from concurrent.futures import ThreadPoolExecutor, as_completed

os.environ.setdefault("AGENT_HOME", str(state_home()))


from agent.config import load_settings  # noqa: E402

API = "https://qyapi.weixin.qq.com/cgi-bin"
DB = str(state_home() / "data" / "team.db")
OUT = str(state_home() / "data" / "my_groups.json")
ME = "Memberdcc74"
APPLY = "--apply" in sys.argv


def _get(url, params):
    with urllib.request.urlopen(f"{url}?{urllib.parse.urlencode(params)}", timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def _post(url, payload, token, timeout=20):
    req = urllib.request.Request(f"{url}?access_token={token}",
                                 data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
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
    print("客户群总数:", len(ids), flush=True)

    cache = {}
    if os.path.exists(OUT):
        try:
            cache = json.load(open(OUT, encoding="utf-8")).get("groups") or {}
        except Exception:
            cache = {}
    todo = [c for c in ids if c not in cache or "error" in (cache.get(c) or {})]
    print("已缓存:", len(cache), " 待拉取:", len(todo), flush=True)

    def fetch(cid: str) -> tuple[str, dict]:
        for attempt in range(3):
            try:
                d = _post(f"{API}/externalcontact/groupchat/get",
                          {"chat_id": cid, "need_name": 1}, access, timeout=15)
                if d.get("errcode") == 0:
                    info = d.get("group_chat") or {}
                    members = info.get("member_list") or []
                    staff = [str(m.get("userid") or "") for m in members]
                    return cid, {"name": str(info.get("name") or "").strip(),
                                 "owner": str(info.get("owner") or "").strip(),
                                 "members": len(members),
                                 "me_in": ME in staff}
                if d.get("errcode") in (45009, 45033):  # 限频：退避
                    time.sleep(1 + attempt)
                    continue
                return cid, {"name": "", "owner": "", "members": 0, "me_in": False,
                             "errcode": d.get("errcode")}
            except Exception as exc:  # noqa: BLE001
                if attempt == 2:
                    return cid, {"name": "", "owner": "", "members": 0, "me_in": False,
                                 "error": str(exc)[:50]}
                time.sleep(0.5)
        return cid, {"name": "", "owner": "", "members": 0, "me_in": False}

    done = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(fetch, c) for c in todo]
        for fut in as_completed(futures):
            cid, info = fut.result()
            cache[cid] = info
            done += 1
            if done % 200 == 0:
                print("  进度 %d/%d，01 在群 %d 个"
                      % (done, len(todo),
                         sum(1 for v in cache.values() if v.get("me_in"))), flush=True)
                json.dump({"fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"), "groups": cache},
                          open(OUT, "w", encoding="utf-8"), ensure_ascii=False)

    json.dump({"fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"), "groups": cache},
              open(OUT, "w", encoding="utf-8"), ensure_ascii=False)

    mine = [(cid, v) for cid, v in cache.items() if v.get("me_in") and v.get("name")]
    print("\n01 号在群里、且有名字的群：%d 个" % len(mine), flush=True)
    for cid, v in sorted(mine, key=lambda x: -x[1].get("members", 0)):
        print("  %-34s 群主%-10s 成员%-3s" % (v["name"], v["owner"], v.get("members")), flush=True)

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
        print("已建档：新增 %d 个，补名 %d 个" % (n_new, n_upd), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
