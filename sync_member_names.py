"""把企微群成员的「ID → 姓名」建成映射，供消息列表显示真人名而不是 wm21...。

会话存档只给 from_user（内部是 userid，外部是 wm21... 开头的外部联系人 ID），
姓名不在存档里；但客户群接口的 member_list 每个成员都带 name，
所以按群拉一遍成员就能把名字补齐。

输出：data/member_names.json  {"<userid>": "<姓名>", ...}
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
ARCH = os.path.join(_HOME, "data", "archive.db")
CACHE = os.path.join(_HOME, "data", "my_groups.json")
OUT = os.path.join(_HOME, "data", "member_names.json")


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
    corp = load_settings().credentials.get("wecom_outbound") or {}
    tok = _get(f"{API}/gettoken", {"corpid": corp["corpid"], "corpsecret": corp["secret"]})
    access = tok["access_token"]

    names = {}
    if os.path.exists(OUT):
        try:
            names = json.load(open(OUT, encoding="utf-8")).get("names") or {}
        except Exception:
            names = {}

    # 只处理库里有消息的群 + 已知 01 在的群，避免空拉几千个群
    rooms = set()
    try:
        conn = sqlite3.connect(ARCH)
        rooms |= {r[0] for r in conn.execute(
            "SELECT DISTINCT roomid FROM messages WHERE roomid<>''")}
        conn.close()
    except Exception:
        pass
    if os.path.exists(CACHE):
        try:
            for cid, v in (json.load(open(CACHE, encoding="utf-8")).get("groups") or {}).items():
                if v.get("me_in"):
                    rooms.add(cid)
        except Exception:
            pass

    print("待拉成员的群:", len(rooms))
    added = 0
    for cid in sorted(rooms):
        d = _post(f"{API}/externalcontact/groupchat/get",
                  {"chat_id": cid, "need_name": 1}, access)
        if d.get("errcode") != 0:
            print("  跳过 %s（errcode %s）" % (cid, d.get("errcode")))
            continue
        info = d.get("group_chat") or {}
        for m in info.get("member_list") or []:
            uid = str(m.get("userid") or "").strip()
            nm = str(m.get("name") or "").strip()
            if uid and nm and names.get(uid) != nm:
                names[uid] = nm
                added += 1
        time.sleep(0.1)

    # 全部群都被拒（典型是 60020 可信IP）时不要用空映射覆盖已有文件，
    # 否则界面上所有人都会退化成 wm21... 原始 ID。
    if not names and added == 0 and os.path.exists(OUT):
        print("本轮没有拿到任何成员名（检查 60020 可信IP），保留原文件不动")
        return 0

    json.dump({"fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"), "names": names},
              open(OUT, "w", encoding="utf-8"), ensure_ascii=False)
    print("映射总数: %d（本次新增/更新 %d）→ %s" % (len(names), added, OUT))
    for k, v in list(names.items())[:8]:
        print("  %-40s %s" % (k, v))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
