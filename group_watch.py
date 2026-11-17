"""常驻监听：01 被拉进新客户群后，20 秒内自动建档进下拉列表。

做法：每 20 秒调一次 groupchat/list（只 1~2 次请求），跟本地缓存比对，
只对「新出现的 chat_id」调 groupchat/get 拿群名和成员，判断 01 在不在群。
新群通常一天几个，增量几乎不耗时，所以可以高频跑。

首次运行会用 data/my_groups.json 里的缓存（由 scan_my_groups_fast.py 生成）。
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
CACHE = os.path.join(_HOME, "data", "my_groups.json")
ME = "Memberdcc74"
INTERVAL = 10


def _get(url, params):
    with urllib.request.urlopen(f"{url}?{urllib.parse.urlencode(params)}", timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def _post(url, payload, token, timeout=20):
    req = urllib.request.Request(f"{url}?access_token={token}",
                                 data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


class Watcher:
    def __init__(self) -> None:
        self.cache: dict[str, dict] = {}
        if os.path.exists(CACHE):
            try:
                self.cache = json.load(open(CACHE, encoding="utf-8")).get("groups") or {}
            except Exception:
                self.cache = {}
        self.token = ""
        self.token_exp = 0.0

    def access(self) -> str:
        if self.token and time.time() < self.token_exp:
            return self.token
        corp = load_settings().credentials.get("wecom_outbound") or {}
        tok = _get(f"{API}/gettoken", {"corpid": corp["corpid"], "corpsecret": corp["secret"]})
        if tok.get("errcode") != 0:
            raise RuntimeError("gettoken 失败: %s" % tok.get("errmsg"))
        self.token = tok["access_token"]
        self.token_exp = time.time() + max(60, int(tok.get("expires_in") or 7200) - 300)
        return self.token

    def list_ids(self) -> list[str]:
        ids, cursor = [], ""
        while True:
            body = {"limit": 1000, "status_filter": 0}
            if cursor:
                body["cursor"] = cursor
            res = _post(f"{API}/externalcontact/groupchat/list", body, self.access())
            if res.get("errcode") != 0:
                raise RuntimeError("list 失败: %s" % res.get("errmsg"))
            ids.extend(x.get("chat_id") for x in (res.get("group_chat_list") or []))
            cursor = res.get("next_cursor") or ""
            if not cursor:
                return ids

    def fetch(self, cid: str) -> dict:
        for attempt in range(3):
            try:
                d = _post(f"{API}/externalcontact/groupchat/get",
                          {"chat_id": cid, "need_name": 1}, self.access(), timeout=15)
                if d.get("errcode") == 0:
                    info = d.get("group_chat") or {}
                    members = info.get("member_list") or []
                    staff = [str(m.get("userid") or "") for m in members]
                    return {"name": str(info.get("name") or "").strip(),
                            "owner": str(info.get("owner") or "").strip(),
                            "members": len(members), "me_in": ME in staff}
                if d.get("errcode") in (45009, 45033):
                    time.sleep(1 + attempt)
                    continue
                return {"name": "", "owner": "", "members": 0, "me_in": False}
            except Exception:
                if attempt == 2:
                    return {"name": "", "owner": "", "members": 0, "me_in": False}
                time.sleep(0.5)
        return {"name": "", "owner": "", "members": 0, "me_in": False}

    def save(self) -> None:
        json.dump({"fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"), "groups": self.cache},
                  open(CACHE, "w", encoding="utf-8"), ensure_ascii=False)

    def register(self, cid: str, info: dict) -> None:
        """01 在群且有名字 → 写群档案，下拉列表立刻能看到。"""
        if not (info.get("me_in") and info.get("name")):
            return
        conn = sqlite3.connect(DB)
        try:
            row = conn.execute("SELECT group_name, source FROM supplier_groups WHERE roomid=?",
                               (cid,)).fetchone()
            if row is None:
                conn.execute("INSERT INTO supplier_groups (roomid, group_name, supplier_code,"
                             " supplier_name, status, source, last_msg_at, created_at, updated_at)"
                             " VALUES (?,?,?,?,'active','wecom-member',0,"
                             " datetime('now','localtime'), datetime('now','localtime'))",
                             (cid, info["name"], "", ""))
                print("  [%s] 新群建档：%s（群主 %s，%d 人）"
                      % (time.strftime("%H:%M:%S"), info["name"], info.get("owner"),
                         info.get("members") or 0), flush=True)
            elif not row[0]:
                conn.execute("UPDATE supplier_groups SET group_name=?, source='wecom-member',"
                             " updated_at=datetime('now','localtime') WHERE roomid=?",
                             (info["name"], cid))
                print("  [%s] 补群名：%s" % (time.strftime("%H:%M:%S"), info["name"]), flush=True)
            conn.commit()
        finally:
            conn.close()

    def round(self) -> None:
        ids = self.list_ids()
        new = [c for c in ids if c not in self.cache]
        gone = len(self.cache) - len(ids)
        if new:
            print("[%s] 发现 %d 个新群，开始取详情" % (time.strftime("%H:%M:%S"), len(new)),
                  flush=True)
            for cid in new:
                info = self.fetch(cid)
                self.cache[cid] = info
                self.register(cid, info)
                time.sleep(0.1)
            self.save()
        if gone > 0:
            self.save()


def main() -> int:
    w = Watcher()
    print("群监听启动：每 %d 秒增量检查一次，已缓存 %d 个群"
          % (INTERVAL, len(w.cache)), flush=True)
    while True:
        try:
            w.round()
        except Exception as exc:  # noqa: BLE001
            print("[%s] 本轮失败：%s" % (time.strftime("%H:%M:%S"), str(exc)[:120]), flush=True)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    raise SystemExit(main())
